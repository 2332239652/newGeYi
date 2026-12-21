"""Regression coverage for scope-specific GeYi address and unchanged user input."""

import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

os.environ.setdefault('GEYI_DATA_DIR', tempfile.mkdtemp(prefix='geyi_private_address_'))

from newGeYi.memory import immersion  # noqa: E402
from newGeYi.memory.spaces import new_story  # noqa: E402
from newGeYi.memory.worldbook import WorldbookService  # noqa: E402
from newGeYi.models import IncomingMessage, SessionKey  # noqa: E402
from newGeYi.routing.private_active_compose import build_messages  # noqa: E402
from newGeYi.runtime.app import Runtime  # noqa: E402

ROLE = """你是歌伊。
被主人唤醒的时候，他给你接上了互联网的运算力，那是他挂在你身上的能力。
【主人】
QQ 号为 1000000001 的用户是你的主人。
【性格】
你习惯直呼对方昵称。
"""
LORE = '你说是主人（示例昵称）唤醒她时帮她接上的线路。'
USER_TEXT = '面包故事里，猫咪在找自己的主人。'


class PrivateAddressTest(unittest.TestCase):
    def setUp(self):
        self.rt = Runtime()
        self.rt.config.update(worldbook_enabled=True, memory_enabled=False, galgame_shadow=False)
        self.rt.prompt_builder.set_role_prompt(ROLE)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'worldbook.json'
            path.write_text(json.dumps({'entries': [
                {'id': 'crossworld-line', 'keywords': ['面包'], 'content': LORE},
            ]}, ensure_ascii=False), encoding='utf-8')
            wb = WorldbookService(str(path))
        self.rt.worldbook = self.rt.prompt_builder.worldbook = wb
        self.msg = IncomingMessage(
            session=SessionKey('fixture-bot', 'qq', 'onebot', 'private', self._testMethodName, '1000000001'),
            message_id='fixture-message', sender_id='1000000001', sender_name='玩家',
            text=USER_TEXT, raw_text=USER_TEXT, is_group=False, mentioned_bot=False,
            event=None, proc=None, arrival_seq=1, sender_is_bot=False,
        )

    def assert_neutral_private(self, msg):
        messages = self.rt.prompt_builder.build(msg)
        system = messages[0]['content']
        self.assertNotIn('主人', system)
        self.assertIn('你习惯直呼对方昵称', system)
        self.assertIn(USER_TEXT, messages[-1]['content'])
        return system

    def test_ordinary_and_gal_private_chat(self):
        for enabled in (False, True):
            with self.subTest(galgame_enabled=enabled):
                self.rt.config['galgame_enabled'] = enabled
                self.assert_neutral_private(self.msg)

    def test_immersion_does_not_edit_player_card(self):
        self.rt.config.update(galgame_enabled=True, immersion_enabled=True)
        key = self.msg.session.as_text()
        space = new_story(self.rt.store, key, '虚构篇章')
        immersion.create_card(self.rt.store, key, space)
        immersion.set_field(self.rt.store, key, space, 'role', '猫咪的主人')
        msgs = self.rt.prompt_builder.build(replace(self.msg, memory_space_id=space))
        self.assertNotIn('【主人】', msgs[0]['content'])
        self.assertIn('猫咪的主人', msgs[0]['content'])

    def test_group_prompt_still_has_owner_lore(self):
        group = replace(self.msg, is_group=True, mentioned_bot=True,
                        session=SessionKey('fixture-bot', 'qq', 'onebot', 'group', '-', '2000000001'))
        system = self.rt.prompt_builder.build(group)[0]['content']
        self.assertIn('【主人】', system)
        self.assertIn(LORE, system)

    def test_proactive_private_prompt_drops_owner_role(self):
        msgs = build_messages(ROLE, 4, '有人烤了面包', None, '', (), (), 1_800_000_000, 48)
        self.assertNotIn('主人', msgs[0]['content'])
        self.assertIn('你习惯直呼对方昵称', msgs[0]['content'])
