# -*- encoding: utf-8 -*-
"""群聊熟悉感的离线回归测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from newGeYi.context.live_context import LiveContextStore
from newGeYi.context.prompt_builder import GROUP_FAMILIAR_TONE, PromptBuilder, active_instruction
from newGeYi.memory.repository import MemoryRepository
from newGeYi.memory.worldbook import WorldbookService
from newGeYi.models import IncomingMessage, SessionKey
from newGeYi.relationship.service import RelationshipService
from newGeYi.routing.permissions import Permissions
from newGeYi.storage.database import SQLiteStore


FRIEND = '10001'
STRANGER = '10002'
OWNER = '10003'
GROUP = SessionKey('bot-hash', 'qq', 'onebot', 'group', target_id='20001')
PRIVATE = SessionKey('bot-hash', 'qq', 'onebot', 'private', target_id=FRIEND)


def group_msg(uid=FRIEND, session=GROUP, text='你知道雾谷吗？'):
    event = SimpleNamespace(platform={'platform': session.platform, 'sdk': session.sdk},
                            data=SimpleNamespace(user_id=uid))
    return IncomingMessage(session, 'm2', uid, '同名群友', text, text, True, True,
                           event, None, arrival_seq=2)


class GroupFamiliarityTest(unittest.TestCase):
    def setUp(self):
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='geyi_group_familiarity_')))
        self.store = SQLiteStore(str(scratch / 'state.sqlite3'))
        self.addCleanup(self.store.close)
        self.cfg = {
            'galgame_enabled': True,
            'worldbook_enabled': True,
            'memory_enabled': True,
            'memory_private_enabled': True,
            'memory_private_to_group': False,
            'time_awareness_enabled': False,
            'owner_ids': [OWNER],
        }
        worldbook_path = scratch / 'worldbook.json'
        worldbook_path.write_text(json.dumps([
            {'id': 'public', 'keywords': ['雾谷'], 'content': '雾谷在清泉镇附近。', 'max_stage': 0},
            {'id': 'stage_secret', 'always': True, 'content': '阶段门槛专用秘密。', 'min_stage': 4},
            {'id': 'private_secret', 'always': True, 'content': '仅私聊可见的设定。', 'scope': 'private'},
        ]), encoding='utf-8')
        worldbook = WorldbookService(str(worldbook_path))
        self.service = RelationshipService(self.cfg, self.store, worldbook=worldbook,
                                           permissions=Permissions(self.cfg))
        self.addCleanup(self.service.shutdown)
        self.live = LiveContextStore()
        self.builder = PromptBuilder(self.cfg, self.store, MemoryRepository(self.store, self.cfg),
                                     worldbook, self.live)
        self.builder.relationship = self.service

    def record_private_turn(self, session=PRIVATE, sender_id=FRIEND):
        self.store.add_turn(session.as_text(), 'user', '私聊历史独有标记', sender_id, '私聊昵称独有标记')

    def test_only_stages_four_and_five_inherit_identical_tone(self):
        self.record_private_turn()
        msg = group_msg()
        ordinary = self.builder.build(msg)
        for stage in range(4):
            with self.subTest(stage=stage):
                self.service.force_stage(FRIEND, stage)
                self.assertEqual(self.builder.build(msg), ordinary)
        familiar = []
        for stage in (4, 5):
            self.service.force_stage(FRIEND, stage)
            familiar.append(self.builder.build(msg))
        self.assertEqual(familiar[0], familiar[1])
        self.assertIn(GROUP_FAMILIAR_TONE, familiar[0][0]['content'])
        familiar[0][0]['content'] = familiar[0][0]['content'].replace('\n\n' + GROUP_FAMILIAR_TONE, '')
        self.assertEqual(familiar[0], ordinary)

    def test_familiarity_of_other_group_speakers_does_not_apply(self):
        self.record_private_turn()
        self.service.force_stage(FRIEND, 5)
        self.live.append_user(replace(group_msg(), arrival_seq=1))
        text = f'引用一下，同名群友({FRIEND})：歌伊你还记得吗'
        messages = self.builder.build(group_msg(STRANGER, text=text), is_active=True)
        self.assertNotIn(GROUP_FAMILIAR_TONE, messages[0]['content'])
        self.assertIn(f'同名群友({FRIEND})：', messages[1]['content'])
        self.assertIn(f'同名群友({STRANGER})：', messages[-1]['content'])

    def test_missing_or_mismatching_current_identity_skips_storage(self):
        msg = group_msg()
        with patch.object(self.store, '_conn') as connect:
            for candidate in (
                group_msg(''), group_msg('-'), group_msg('１０００１'), replace(msg, event=None),
                replace(msg, sender_is_bot=True), group_msg(session=replace(GROUP, platform='discord')),
                group_msg(session=replace(GROUP, bot_hash='default')),
                replace(msg, event=SimpleNamespace(platform={'sdk': 'onebot'}, data=msg.event.data)),
                replace(msg, event=group_msg(STRANGER).event),
            ):
                with self.subTest(candidate=candidate):
                    self.assertFalse(self.service.group_familiar_with(candidate))
            self.assertFalse(self.service.group_familiar_with(group_msg(OWNER)))
            self.cfg['galgame_enabled'] = False
            self.assertFalse(self.service.group_familiar_with(msg))
            connect.assert_not_called()

    def test_same_bot_private_sender_metadata_is_required(self):
        self.service.force_stage(FRIEND, 5)
        msg = group_msg()
        self.record_private_turn(replace(PRIVATE, bot_hash='other-bot'))
        self.record_private_turn(replace(PRIVATE, sdk='other-sdk'))
        self.record_private_turn(sender_id=STRANGER)
        self.assertFalse(self.service.group_familiar_with(msg))
        self.record_private_turn()
        self.assertTrue(self.service.group_familiar_with(msg))
        self.record_private_turn(replace(PRIVATE, bot_hash='other-bot', platform='discord'))
        self.assertFalse(self.service.group_familiar_with(msg))

    def test_exempt_owner_does_not_inherit_even_with_private_history(self):
        session = replace(PRIVATE, target_id=OWNER)
        self.record_private_turn(session, sender_id=OWNER)
        self.service.force_stage(OWNER, 5)
        self.assertNotIn(GROUP_FAMILIAR_TONE, self.builder.build(group_msg(OWNER))[0]['content'])

    def test_active_and_direct_prompts_keep_private_content_and_worldbook_gates(self):
        self.record_private_turn()
        self.service.force_stage(FRIEND, 5)
        self.store.add_user_fact(PRIVATE.as_text(), FRIEND, '私聊事实独有标记')
        self.store.add_self_memory(PRIVATE.as_text(), '私聊里程碑独有标记')
        self.store.set_user_impression(FRIEND, '私聊印象独有标记', scope='private')
        self.store.add_user_fact(GROUP.as_text(), FRIEND, '当前群公开事实标记')
        msg = group_msg()
        for active in (False, True):
            with self.subTest(active=active):
                messages = self.builder.build(msg, is_active=active)
                system = messages[0]['content']
                all_text = '\n'.join(m['content'] for m in messages)
                self.assertIn(GROUP_FAMILIAR_TONE, system)
                self.assertIn('当前群公开事实标记', system)
                self.assertIn('雾谷在清泉镇附近。', system)
                for secret in ('阶段门槛专用秘密', '仅私聊可见的设定', '私聊历史独有标记',
                               '私聊昵称独有标记', '私聊事实独有标记', '私聊里程碑独有标记',
                               '私聊印象独有标记', '此刻你与对方的关系'):
                    self.assertNotIn(secret, all_text)
                self.assertEqual(active_instruction() in system, active)
        self.assertIsNone(self.service.stage_for(msg))

    def test_group_prompt_and_post_delivery_do_not_write_relationship_state(self):
        self.record_private_turn()
        self.service.force_stage(FRIEND, 4)
        relation = self.service.load(FRIEND)
        relation.flags.update(stage_up_cue=4, pending_event='F', event_turns=0)
        self.service.save(relation)
        before = self.service.load(FRIEND).to_row()
        msg = group_msg()
        with patch.object(self.service._pool, 'submit') as submit:
            self.builder.build(msg)
            self.service.commit_prompt_effects(msg)
            self.service.after_reply(msg, '哈哈，这个梗我懂。')
            submit.assert_not_called()
        self.assertEqual(self.service.load(FRIEND).to_row(), before)
        self.assertEqual(self.service.recent_log(FRIEND), [])


if __name__ == '__main__':
    unittest.main()
