import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from newGeYi.models import ModelRequest, ModelResult
from newGeYi.runtime.quota_notice import notify_group_quota
from newGeYi.storage.safety import Safety
from newGeYi.tests.test_gateway_failover import build


class GroupDailyQuotaTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.s = Safety(Path(tmp.name))
        self.s.change('trial_hours', 0)

    def test_80_front_attempts_background_excluded(self):
        for key in ('member_day', 'user_day', 'group_minute', 'user_minute'):
            self.s.change(key, 200)
        for _ in range(85):
            self.assertTrue(self.s.check('71', '11', 'scene'))
        for _ in range(80):
            self.assertTrue(self.s.check('71', '11', 'passive'))
        denial = []
        self.assertFalse(self.s.check('71', '11', 'passive', denial=denial))
        self.assertEqual(denial, ['群次数'])
        self.assertTrue(self.s.check('71', '11', 'memory_curate'))

    def test_white_group_consumption_does_not_block_regular_member(self):
        for k,v in [('group_day',1),('user_day',1),('member_day',1),('group_tokens',2),('71','allow')]:
            self.s.change(k,v)
        for _ in range(4):
            self.assertTrue(self.s.check('71', '11', 'active', amount=10))
        self.assertTrue(self.s.check('72', '11', 'passive', amount=1))
        self.assertFalse(self.s.check('72', '11', 'passive', amount=1))
        self.s.change('paused', 1)
        self.assertFalse(self.s.check('71', '11', 'passive'))

    def test_notice_once_and_survives_reload(self):
        self.s.change('group_day', 0)
        m = SimpleNamespace(is_group=True, session=SimpleNamespace(target_id='71'))
        denied = ModelResult(False, error_code='safety_limit', error_message='群次数')
        reply = Mock(return_value=True)
        runtime = SimpleNamespace(store=SimpleNamespace(safety=self.s), reply=reply)
        notify_group_quota(runtime, m, denied)
        runtime.store.safety = Safety(self.s.path.parent)
        notify_group_quota(runtime, m, denied)
        reply.assert_called_once()
        m.session.target_id = '72'
        notify_group_quota(runtime, m, ModelResult(False, error_code='timeout'))
        self.assertEqual(reply.call_count, 1)
        reply.return_value = False
        notify_group_quota(runtime, m, denied)
        reply.return_value = True
        notify_group_quota(runtime, m, denied)
        notify_group_quota(runtime, m, denied)
        self.assertEqual(reply.call_count, 3)
        with patch('time.time', return_value=time.time() + 86400):
            notify_group_quota(runtime, m, denied)
        self.assertEqual(reply.call_count, 4)

    def test_group_cap_reason_survives_gateway_and_does_not_call_api(self):
        self.s.change('group_day', 0)
        gw, store, session, _ = build()
        store.safety = self.s
        r = gw.chat(ModelRequest([], 'x'), 'passive', 'fake:qq:onebot:group:-:71')
        self.assertEqual((r.error_code, r.error_message), ('safety_limit', '群次数'))
        self.assertFalse(session.posts)
