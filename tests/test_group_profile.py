"""按群人数计算的限额不能作用于私聊，人数刷新失败时仍可继续处理消息。"""

import threading
from unittest.mock import Mock, patch

from newGeYi.tests.test_runtime_guards import _RuntimeCase, make_msg


class GroupProfileTest(_RuntimeCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(self.rt.store.close)
        self.addCleanup(self.rt.relationship.shutdown)
        self.addCleanup(self.rt.scheduler.shutdown)
        self.rt.config.update(group_quota_enabled=True, group_quota_default=1)
        self.profile = self.rt.group_profile
        self.key = self.group.as_text()

    def test_group_cap_only_blocks_group(self):
        for session in (self.group, self.private):
            self.rt.store.add_api_call(session.as_text(), 'passive', 'fixture', 1, 1, 1, True)
            self.rt.process_job(make_msg(session)[0], 'passive')
            self.assertEqual(len(self.calls), int(session == self.private))

    def test_background_usage_is_excluded_and_cached_size_expires(self):
        self.rt.store.add_api_call(self.key, 'memory_curate', 'fixture', 1, 1, 1, True)
        self.assertTrue(self.profile.allow(self.key)[0])
        self.rt.config['group_profile_ttl_seconds'] = 60
        with patch('newGeYi.context.group_profile.time.time', return_value=1000):
            self.profile.save(self.key, 100)
            self.assertEqual(self.profile.quota_for(self.key)['quota'], 70)
        with patch('newGeYi.context.group_profile.time.time', return_value=1061):
            self.assertFalse(self.profile.quota_for(self.key)['known'])

    def test_failed_thread_start_does_not_stick_or_interrupt_routing(self):
        with patch.object(threading.Thread, 'start', side_effect=RuntimeError('fixture')):
            self.profile.refresh_async(self.key, None, self.group.target_id)
        self.assertNotIn(self.key, self.profile._inflight)

    def test_worker_releases_connection_and_caches_actual_size(self):
        event = Mock()
        event.get_group_member_list.return_value = {'active': True, 'data': [{}] * 5}
        with patch.object(self.rt.store, 'close', wraps=self.rt.store.close) as close:
            worker = threading.Thread(target=self.profile._fetch_worker, args=(self.key, event, self.group.target_id))
            worker.start()
            worker.join(timeout=3)
            self.assertFalse(worker.is_alive())
            self.assertEqual(self.profile.cached(self.key), 5)
            close.assert_called_once_with()
