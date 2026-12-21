"""隔离账本与假网关，覆盖并发、重放、归属与分级限额。"""
import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault('GEYI_DATA_DIR', tempfile.mkdtemp(prefix='geyi_safety_'))

from newGeYi.models import ModelRequest
from newGeYi.storage.safety import OWNER, Safety, day_at
from newGeYi.tests.test_gateway_failover import build
from newGeYi.tools.safety_panel import VIEWS, report

KEY = 'fake:qq:onebot:group:-:71'


class SafetyTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name) / 'newGeYi'
        self.folder.mkdir()
        self.s = Safety(self.folder)
        token = OWNER.set('11')
        self.addCleanup(OWNER.reset, token)

    def test_admit_and_duplicate(self):
        msg = SimpleNamespace(is_group=True, sender_id='11', session=SimpleNamespace(target_id='71'),
                              message_id='one')
        self.assertTrue(self.s.enter(msg))
        self.assertFalse(Safety(self.folder).enter(msg))
        self.s.change('allow_only', 1)
        self.assertFalse(self.s.send('group', '71'))
        self.s.change('71', 'allow')
        self.assertTrue(self.s.send('group', '71'))
        self.s.change('paused', 1)
        self.assertFalse(self.s.send('private', '22'))
        self.assertFalse(self.s.reserve(KEY, 'passive', 'x', {}))
        self.s.change('paused', 0)
        self.s.change('71', 'deny')
        self.assertFalse(self.s.send('group', '71'))

    def test_guard_overrides_allow(self):
        path = self.folder.parent / 'BotGuard' / 'holds' / '71'
        path.parent.mkdir(parents=True)
        self.s.change('71', 'allow')
        path.write_text(str(int(time.time() + 10)))
        self.assertFalse(self.s.send('group', '71'))
        self.assertFalse(self.s.reserve(KEY, 'active', 'x', {}))
        path.write_text('0')
        self.assertTrue(self.s.send('group', '71'))

    def test_new_groups_pool(self):
        self.s.change('trial_pool', 2)
        self.assertFalse(self.s.check('71', '', 'active'))
        self.assertTrue(self.s.check('71', '11', 'passive'))
        self.assertTrue(self.s.check('72', '12', 'passive'))
        self.assertFalse(self.s.check('73', '13', 'passive'))
        self.s.change('73', 'allow')
        self.assertTrue(self.s.check('73', '13', 'passive'))
        self.s.change('member_day', 1)
        self.assertTrue(self.s.check('73', '13', 'passive'))

    def test_group_and_member(self):
        self.s.change('trial_member', 1)
        self.assertTrue(self.s.check('71', '11', 'passive'))
        self.assertFalse(self.s.check('71', '11', 'passive'))
        self.assertTrue(self.s.check('72', '11', 'passive'))
        self.s.change('user_day', 2)
        self.assertFalse(self.s.check('73', '11', 'passive'))
        self.s.change('group_minute', 1)
        self.assertFalse(self.s.check('71', '12', 'passive'))
        self.assertTrue(self.s.check('73', '12', 'passive'))

    def test_restart_and_concurrent(self):
        self.s.change('day_tokens', 100)
        self.s.change('trial_hours', 0)
        self.s.change('user_minute', 100)
        self.s.change('group_minute', 100)
        instances = [Safety(self.folder) for _ in range(4)]
        with ThreadPoolExecutor(8) as pool:
            rows = list(pool.map(lambda i: instances[i % 4].check('71', '11', 'chat', amount=25), range(24)))
        self.assertEqual(sum(bool(x) for x in rows), 4)
        ticket = next(x for x in rows if x)
        self.s.settle(ticket, 'ok', (10, 5, 3))
        self.s.settle(ticket, 'ok', (1, 1, 0))
        self.assertTrue(self.s.check('71', '11', 'chat', amount=10))
        self.assertFalse(self.s.check('71', '11', 'chat', amount=1))
        for name in VIEWS:
            self.assertTrue(report(self.s, name, day_at(time.time()))[0])
        self.assertEqual(report(self.s, '总览', day_at(time.time()))[1][0][3:], (10, 5, 3, 85, 100))

    def test_rollover_and_trial(self):
        self.s.change('day_calls', 1)
        self.assertTrue(self.s.check('71', '11', 'chat'))
        now = time.time()
        with patch('time.time', return_value=now + 86400):
            self.assertFalse(self.s.check('71', '11', 'active'))
            self.assertTrue(self.s.check('71', '11', 'chat'))
        with patch('time.time', return_value=now + 4 * 86400):
            self.assertTrue(self.s.check('71', '11', 'active'))

    def test_gateway_threads_and_no_failover(self):
        gw, store, session, notes = build()
        store.safety = self.s
        self.s.change('day_calls', 1)
        result = gw.chat(ModelRequest([], 'x'), 'passive', KEY)
        self.assertEqual(result.error_code, 'safety_limit')
        self.assertEqual(len(session.posts), 1)
        daily = report(self.s, '流水', day_at(time.time()))[1]
        self.assertEqual(daily[0][2:5], ('71', '11', 'passive'))
        self.assertEqual(daily[0][6], 'estimated:http_500')
        self.assertFalse(notes)

    def test_retry_and_usage(self):
        gw, store, session, _ = build()
        store.safety = self.s
        gw.config['max_retries'] = 1
        good = {'choices': [{'message': {'content': 'ok'}}],
                'usage': {'prompt_tokens': 25, 'completion_tokens': 8}}
        bad = SimpleNamespace(status_code=500)
        with patch.object(session, 'post', side_effect=[bad, SimpleNamespace(status_code=200, json=lambda: good)]):
            self.assertTrue(gw.chat(ModelRequest([], 'x'), 'passive', KEY).ok)
        rows = report(self.s, '流水', day_at(time.time()))[1]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][7:9], (25, 8))
        self.assertEqual(rows[0][-1], 33)
        self.assertGreater(rows[1][-1], 0)

    def test_send_limit(self):
        self.s.change('group_send_minute', 1)
        self.s.change('send_minute', 2)
        self.assertTrue(self.s.send('group', '71'))
        self.assertFalse(self.s.send('group', '71'))
        self.assertTrue(self.s.send('group', '72'))
        self.assertFalse(self.s.send('private', '15'))

    def test_pending_job_after_guard_change(self):
        guard = self.folder.parent / 'BotGuard'
        guard.mkdir()
        self.s.change('71', 'allow')
        self.assertTrue(self.s.send('group', '71'))
        (guard / 'blacklist.json').write_text('{"groups":{"71":{}}}')
        self.assertFalse(self.s.send('group', '71'))
        self.assertFalse(self.s.reserve(KEY, 'passive', 'x', {}))

    def test_output_and_background(self):
        self.s.change('day_output', 120)
        self.s.change('background_tokens', 10)
        self.assertFalse(self.s.reserve(KEY, 'scene', 'x', {'max_tokens': 10}))
        self.assertTrue(self.s.reserve(KEY, 'passive', 'x', {'max_tokens': 120}))
        self.assertFalse(self.s.reserve(KEY, 'passive', 'x', {'max_tokens': 1}))

    def test_image_prompt_does_not_consume_shared_daily_budgets(self):
        with self.s.transaction() as db:
            self.assertEqual(self.s.settings(db)['background_tokens'], 20000000)
        for key in ('background_tokens', 'background_output', 'background_calls', 'day_tokens'):
            self.s.change(key, 0)
        denied = []
        self.assertFalse(self.s.reserve(KEY, 'scene', 'x', {}, denial=denied))
        self.assertEqual(denied, ['后台调用上限'])
        self.assertFalse(self.s.reserve(KEY, 'passive', 'x', {}))
        ticket = self.s.reserve(KEY, 'image_prompt', 'x', {'max_tokens': 30})
        self.assertTrue(ticket)
        self.s.settle(ticket, 'ok', (5, 4, 0))
        self.s.change('background_calls', 1)
        self.s.change('background_output', 100)
        self.s.change('background_tokens', 100)
        self.assertTrue(self.s.reserve(KEY, 'scene', 'x', {'max_tokens': 5}))
        self.s.change('request_tokens', 1)
        self.assertFalse(self.s.reserve(KEY, 'image_prompt', 'x', {'max_tokens': 30}))
        self.s.change('request_tokens', 100)
        self.s.change('71', 'deny')
        self.assertFalse(self.s.reserve(KEY, 'image_prompt', 'x', {'max_tokens': 30}))

    def test_old_groups_seed(self):
        import sqlite3
        from contextlib import closing

        folder = self.folder / 'old'
        folder.mkdir()
        with closing(sqlite3.connect(folder / 'geyi.sqlite3')) as db, db:
            db.execute('CREATE TABLE turns(session_key TEXT,role TEXT,created_at INTEGER)')
            db.execute("INSERT INTO turns VALUES(?,'assistant',1)", (KEY,))
        fresh = Safety(folder)
        self.assertTrue(fresh.check('71', '', 'active'))
        self.assertFalse(fresh.check('72', '', 'active'))

    def test_lane_limits(self):
        s = self.s
        s.change('day_calls', 1)
        s.change('day_output', 10)
        s.change('background_calls', 2)
        s.change('background_output', 20)
        self.assertTrue(s.check('', '', 'scene', amount=10, out=10))
        self.assertFalse(s.check('', '', 'gate', amount=11, out=11))
        self.assertTrue(s.check('', '', 'gate', amount=10, out=10))
        self.assertFalse(s.check('', '', 'scene'))
        self.assertTrue(s.check('71', '11', 'passive', amount=10, out=10))
        self.assertFalse(s.check('71', '11', 'passive'))

    def test_ordinary_budget_excludes_background_allowlisted_and_private(self):
        s = self.s
        s.change('day_tokens', 100)
        s.change('day_output', 10)
        s.change('day_calls', 1)
        s.change('72', 'allow')
        s.change('user_tokens', 100)
        s.config.update(daily_call_budget=1, daily_output_token_budget=10)
        self.assertTrue(s.check('71', '11', 'scene', amount=1000, out=100))
        self.assertTrue(s.check('72', '11', 'passive', amount=1000, out=100))
        self.assertTrue(s.check('', '11', 'passive', amount=1000, out=100))
        self.assertTrue(s.check('71', '11', 'passive', amount=100, out=10))
        self.assertFalse(s.check('73', '12', 'passive', amount=1))
        self.assertTrue(s.check('72', '11', 'passive', amount=1000, out=100))
        self.assertTrue(s.check('', '11', 'passive', amount=1000, out=100))
        self.assertTrue(s.check('71', '11', 'scene', amount=1000, out=100))
        self.assertEqual(len(report(s, '流水', day_at(time.time()))[1]), 7)

    def test_ordinary_budget_reserves_passive_and_preserves_per_request_limit(self):
        s = self.s
        s.change('day_tokens', 100)
        s.change('trial_hours', 0)
        s.change('request_tokens', 100)
        self.assertTrue(s.check('71', '11', 'passive', amount=86))
        self.assertFalse(s.check('71', '11', 'active', amount=1))
        self.assertTrue(s.check('71', '11', 'passive', amount=14))
        self.assertFalse(s.check('71', '11', 'passive', amount=1))
        self.assertFalse(s.check('', '11', 'passive', amount=101))
