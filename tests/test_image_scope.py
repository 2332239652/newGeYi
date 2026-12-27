# -*- encoding: utf-8 -*-
"""生图任务的空间/代次/卡/遗忘/许可绑定：任务在切篇、改卡、遗忘或撤权后取消并退额度。离线。"""

import json
import os
import sys
import tempfile
import time
import unittest
import uuid

_SCRATCH = tempfile.mkdtemp(prefix='geyi_image_scope_tests_')
os.environ.setdefault('GEYI_DATA_DIR', _SCRATCH)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from newGeYi.imagegen import quota  # noqa: E402
from newGeYi.memory import immersion  # noqa: E402
from newGeYi.runtime import image_scope  # noqa: E402
from newGeYi.runtime import image_service as svc  # noqa: E402
from newGeYi.tests.test_image_service import (  # noqa: E402
    UID,
    FakeClient,
    FakeRuntime,
    FakeStore,
    HoldExecutor,
    SyncExecutor,
    make_msg,
)


class RecordingStore(FakeStore):
    def __init__(self):
        super().__init__()
        self.added = []

    def add_turn(self, session_key, role, content, metadata=None):
        self.added.append({'session_key': session_key, 'role': role, 'content': content,
                           'metadata': dict(metadata or {})})


class ForgetStore(FakeStore):
    def __init__(self):
        super().__init__()
        self.forget = {}

    def forget_generation(self, scope, user_id):
        return self.forget.get((str(scope), str(user_id)), 0)


def scoped_service(executor=None, runtime=None, **cfg):
    runtime = runtime or FakeRuntime(**cfg)
    client = FakeClient()
    executor = executor or HoldExecutor()
    service = svc.ImageService(runtime, client_factory=lambda: client, executor=executor)
    return service, runtime, client, executor


def run_jobs(executor):
    for fn, args in list(executor.jobs):
        fn(*args)


def story_settings(runtime, msg, space_id, generation='2', card=None, ledger=None):
    session_key = msg.session.as_text()
    runtime.store.settings['memory.space:' + session_key] = space_id
    runtime.store.settings['scene.generation:' + session_key] = generation
    if card is not None:
        runtime.store.settings[immersion.card_key(session_key, space_id)] = json.dumps(card, ensure_ascii=False)
    if ledger is not None:
        runtime.store.settings['story.ledger:' + session_key + ':' + space_id] = json.dumps(
            ledger, ensure_ascii=False)


class ScopeBindingTest(unittest.TestCase):
    def test_generation_change_cancels_task_and_refunds(self):
        service, runtime, client, executor = scoped_service()
        msg = make_msg()
        self.assertIn('半分钟', service.request(msg, svc.SELFIE_REQUEST))
        self.assertEqual(1, len(executor.jobs))
        runtime.store.settings['scene.generation:' + msg.session.as_text()] = '1'
        run_jobs(executor)
        self.assertEqual([], client.requests)
        self.assertEqual(0, quota.used_this_week(runtime.store, UID))
        self.assertEqual([], runtime.replies)

    def test_card_change_cancels_story_task(self):
        service, runtime, client, executor = scoped_service()
        msg = make_msg()
        space_id = 'story:' + str(uuid.uuid4())
        story_settings(runtime, msg, space_id, card={'fields': {'scene': '礼拜堂'}, 'updated_at': 1})
        self.assertIn('半分钟', service.request(msg, svc.SELFIE_REQUEST))
        card_key = immersion.card_key(msg.session.as_text(), space_id)
        runtime.store.settings[card_key] = json.dumps({'fields': {'scene': '花园'}, 'updated_at': 2})
        run_jobs(executor)
        self.assertEqual([], client.requests)
        self.assertEqual(0, quota.used_this_week(runtime.store, UID))
        self.assertEqual([], runtime.replies)

    def test_forget_change_cancels_task_and_refunds(self):
        store = ForgetStore()
        runtime = FakeRuntime()
        runtime.store = store
        service, runtime, client, executor = scoped_service(runtime=runtime)
        msg = make_msg()
        service.request(msg, svc.SELFIE_REQUEST)
        store.forget[(msg.session.as_text(), str(UID))] = 1
        run_jobs(executor)
        self.assertEqual([], client.requests)
        self.assertEqual(0, quota.used_this_week(store, UID))

    def test_revoked_permission_cancels_task_and_refunds(self):
        service, runtime, client, executor = scoped_service()
        msg = make_msg()
        service.request(msg, svc.SELFIE_REQUEST)
        runtime.config['sponsor_tier1_ids'] = []
        run_jobs(executor)
        self.assertEqual([], client.requests)
        self.assertEqual(0, quota.used_this_week(runtime.store, UID))

    def test_switching_space_cancels_task_before_reply(self):
        service, runtime, client, executor = scoped_service()
        msg = make_msg()
        service.request(msg, svc.SELFIE_REQUEST)
        runtime.store.settings['memory.space:' + msg.session.as_text()] = 'story:' + str(uuid.uuid4())
        run_jobs(executor)
        self.assertEqual([], client.requests)
        self.assertEqual([], runtime.replies)


class StoryMaterialTest(unittest.TestCase):
    def test_story_material_and_current_generation_dialogue(self):
        service, runtime, client, executor = scoped_service()
        msg = make_msg()
        space_id = 'story:' + str(uuid.uuid4())
        ledger = {'summary': '她在礼拜堂擦长椅', 'plan': '', 'threads': [], 'history': [],
                  'narrations': [{'text': '她抬头看了一眼门口'}],
                  'scene': {'place': '礼拜堂', 'time': '傍晚', 'present': '两人'}}
        story_settings(runtime, msg, space_id, card={'fields': {'role': '见习修女'}}, ledger=ledger)
        now = time.time()
        runtime.store.turns = [
            {'role': 'assistant', 'content': '旧篇动作', 'metadata': {'space_id': space_id, 'space_generation': 1},
             'created_at': now},
            {'role': 'assistant', 'content': '私聊里的心情', 'metadata': {'space_id': 'chat'}, 'created_at': now},
            {'role': 'assistant', 'content': '现在在擦长椅',
             'metadata': {'space_id': space_id, 'space_generation': 2}, 'created_at': now},
        ]
        scope = service._capture_scope(msg, mode='user', permission=service._permission(msg, 'user', 40, False))
        sit = service.build_situation({'msg': msg, 'uid': UID, 'request': '', 'mode': 'user', 'now': now,
                                       'scope': scope})
        self.assertIn('见习修女', sit.scene_brief)
        self.assertIn('礼拜堂', sit.scene_brief)
        self.assertIn('她抬头看了一眼门口', sit.scene_brief)
        self.assertIn('现在在擦长椅', [text for _, text in sit.dialogue])
        self.assertNotIn('旧篇动作', [text for _, text in sit.dialogue])
        self.assertNotIn('私聊里的心情', [text for _, text in sit.dialogue])

    def test_group_does_not_read_private_mood_or_image_rows_for_others(self):
        service, runtime, client, executor = scoped_service()
        runtime.relationship = type('Rel', (), {'snapshot': lambda self, uid: {'stage': 4, 'mood': '吃醋'}})()
        msg = make_msg(group=True)
        now = time.time()
        runtime.store.turns = [
            {'role': 'assistant', 'content': '（给对方发了一张图：某人的图）',
             'metadata': {'space_id': 'chat', 'image': True, 'recipient_id': '1000000009'}, 'created_at': now},
            {'role': 'assistant', 'content': '（给对方发了一张图：我的图）',
             'metadata': {'space_id': 'chat', 'image': True, 'recipient_id': UID}, 'created_at': now},
        ]
        scope = service._capture_scope(msg, mode='user', permission=service._permission(msg, 'user', 40, False))
        sit = service.build_situation({'msg': msg, 'uid': UID, 'request': '', 'mode': 'user', 'now': now,
                                       'scope': scope})
        self.assertEqual((2, ''), (sit.stage, sit.mood))
        texts = [text for _, text in sit.dialogue]
        self.assertIn('我的图', texts[-1])
        self.assertFalse(any('某人的图' in text for text in texts))

    def test_group_image_record_keeps_recipient_and_space(self):
        store = RecordingStore()
        runtime = FakeRuntime()
        runtime.store = store
        service, runtime, client, executor = scoped_service(executor=SyncExecutor(), runtime=runtime)
        msg = make_msg(group=True)
        service.request(msg, svc.SELFIE_REQUEST)
        record = store.added[-1]
        self.assertEqual(('assistant', UID), (record['role'], record['metadata']['recipient_id']))
        self.assertEqual('chat', record['metadata']['space_id'])
        self.assertEqual(True, record['metadata']['image'])


class PendingOutfitScopeTest(unittest.TestCase):
    def test_pending_outfit_is_bound_to_original_space(self):
        store = FakeStore()
        msg = make_msg()
        session_key = msg.session.as_text()
        scope = image_scope.capture(store, session_key, UID)
        pending = image_scope.PendingOutfits()
        pending.remember(msg, '穿白色礼服', 100.0, 60.0, scope)
        self.assertEqual('穿白色礼服', pending.take(msg, 110.0, store))
        pending.remember(msg, '穿白色礼服', 100.0, 60.0, scope)
        store.settings['memory.space:' + session_key] = 'story:' + str(uuid.uuid4())
        self.assertIsNone(pending.take(msg, 110.0, store))

    def test_pending_outfit_expires(self):
        store = FakeStore()
        msg = make_msg()
        pending = image_scope.PendingOutfits()
        pending.remember(msg, '穿白色礼服', 100.0, 60.0, image_scope.capture(store, msg.session.as_text(), UID))
        self.assertIsNone(pending.take(msg, 161.0, store))


class ProactiveScopeTest(unittest.TestCase):
    def test_proactive_source_removed_cancels_task(self):
        service, runtime, client, executor = scoped_service(
            image_proactive_chance=1.0, image_proactive_enabled=True, private_active_enabled=True,
            private_enabled=True)
        msg = make_msg()
        now = time.time()
        runtime.store.turns = [{'role': 'assistant', 'content': '刚想你了', 'metadata': {'space_id': 'chat'},
                                'created_at': now}]
        self.assertTrue(service.maybe_proactive(msg, '刚想你了', 4, now=now))
        runtime.store.turns = []
        run_jobs(executor)
        self.assertEqual([], client.requests)
        self.assertEqual([], runtime.replies)


if __name__ == '__main__':
    unittest.main()
