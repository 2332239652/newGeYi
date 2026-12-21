"""隔离执行队列模拟插件卸载、后台生图完成与多线程首次提交。"""

import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from newGeYi.imagegen import quota
from newGeYi.runtime import image_service
from newGeYi.tests.test_image_service import NOW, UID, make_msg, make_service


class ImageLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(image_service.time, 'time', return_value=NOW))
        self.service, self.runtime, self.client = make_service(
            sync=False, image_proactive_enabled=True, image_proactive_chance=1.0)
        self.msg = make_msg()
        self.addCleanup(self.service.shutdown)

    def run_job(self):
        fn, args = self.service._executor.jobs.pop()
        fn(*args)

    def assert_released(self):
        self.assertFalse(self.runtime.replies)
        self.assertFalse(self.runtime.tracked)
        self.assertEqual(quota.used_this_week(self.runtime.store, UID, NOW), 0)
        self.assertEqual(quota.proactive_used(self.runtime.store, UID, NOW), 0)
        self.assertEqual(self.service._pending, 0)
        self.assertFalse(self.service._busy)

    def test_shutdown_discards_queued_request_and_returns_unit(self):
        self.service.request(self.msg, '山间小路')
        self.service.shutdown()
        self.run_job()
        self.assertEqual(len(self.runtime.gateway.requests), 0)
        self.assertEqual(len(self.client.requests), 0)
        self.assert_released()

    def test_shutdown_during_generation_drops_result_and_refunds(self):
        generate = self.client.generate

        def stop(request):
            result = generate(request)
            self.service.shutdown()
            return result

        self.client.generate = stop
        self.service.request(self.msg, '山间小路')
        self.run_job()
        self.assertEqual(len(self.client.requests), 1)
        self.assert_released()

    def test_closed_service_rejects_manual_and_proactive_work(self):
        self.service.shutdown()
        self.assertFalse(self.service.request(self.msg, '山间小路'))
        self.assertFalse(self.service.maybe_proactive(self.msg, '你好', 3, now=NOW))
        self.assertFalse(self.service._executor.jobs)
        self.assert_released()

    def test_shutdown_discards_queued_proactive_and_returns_daily_unit(self):
        self.assertTrue(self.service.maybe_proactive(self.msg, '你好', 3, now=NOW))
        self.service.shutdown()
        self.run_job()
        self.assertFalse(self.client.requests)
        self.assert_released()

    def situation(self, *, group=False):
        return self.service.build_situation({'msg': make_msg(group=group), 'uid': UID, 'mode': 'user', 'now': NOW})

    def test_reply_to_another_member_is_not_the_requesters_last_line(self):
        self.runtime.store.turns = [
            {'role': 'assistant', 'content': '一起去看海', 'metadata': {'recipient_id': UID}},
            {'role': 'assistant', 'content': '别人提到的办公室', 'metadata': {'recipient_id': '1000000003'}},
        ]
        sit = self.situation(group=True)
        self.assertEqual(sit.her_last_text, '一起去看海')
        self.assertEqual(sit.dialogue, [('assistant', '一起去看海')])

    def test_story_brief_does_not_mix_with_daily_dialogue(self):
        key = self.msg.session.as_text()
        self.runtime.store.set_setting('memory.space:' + key, 'story:fixture')
        self.runtime.store.set_setting('scene:' + key, json.dumps({
            'space_id': 'story:fixture', 'updated_at': NOW, 'text': '另一个篇章的地点'}))
        self.assertEqual(self.situation().scene_brief, '')

    def test_later_scene_and_messages_are_not_taken_from_queue_wait(self):
        key = self.msg.session.as_text()
        self.runtime.store.set_setting('scene:' + key, json.dumps({'updated_at': NOW + 2, 'text': '后来的场景'}))
        self.runtime.store.turns = [
            {'role': 'user', 'content': '请求之前', 'created_at': NOW - 1},
            {'role': 'user', 'content': '排队之后', 'created_at': NOW + 1},
        ]
        sit = self.situation()
        self.assertEqual(sit.dialogue, [('user', '请求之前')])
        self.assertEqual(sit.scene_brief, '')

    def test_overlapping_first_requests_share_a_pool(self):
        service = image_service.ImageService(self.runtime)
        ready = threading.Barrier(4)
        release_factory = threading.Event()

        def factory(**kwargs):
            release_factory.wait(timeout=0.1)  # 模拟首次创建线程池较慢
            return object()

        def worker(_):
            ready.wait(timeout=3)
            return service._pool()

        with patch.object(image_service, 'ThreadPoolExecutor', side_effect=factory) as create:
            with ThreadPoolExecutor(max_workers=4) as pool:
                pools = list(pool.map(worker, range(4)))
        self.assertEqual(create.call_count, 1)
        self.assertTrue(all(item is pools[0] for item in pools))
