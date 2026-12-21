# -*- encoding: utf-8 -*-
"""私聊额度权重：剧情探索按 1.2 条扣、十分位精确、回滚兼容。

为什么必须有测试（2026-11-27）：
- 额度从「整数条」变成「十分位」以后，判断式是 `已用 + 本次权重 <= 上限`。
  算错一位的表现不是报错，而是**悄悄少挡一条**（超卖）或**提前一天不让聊**，
  两种在线上都只能靠人抱怨才发现。
- 旧键 `priv.use:<会话>` / `priv.gday` 还要能被旧版本 `int()` 解析（回滚不清零），
  这条兼容是有意为之，必须有测试钉住，否则很容易被"顺手清理"掉。
"""

from __future__ import annotations

import itertools
import os
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

_SCRATCH = tempfile.mkdtemp(prefix='geyi_pquota_tests_')
os.environ.setdefault('GEYI_DATA_DIR', _SCRATCH)

from newGeYi.models import IncomingMessage, SessionKey  # noqa: E402
from newGeYi.runtime.private_gate import (  # noqa: E402
    WEIGHT_EXPLORE10,
    WEIGHT_NORMAL10,
    PrivateGate,
    format_tenths,
)
from newGeYi.storage.database import SQLiteStore  # noqa: E402

_SEQ = itertools.count(4100001)

BASE_CFG = {
    'triggers': ['歌伊'],
    'assistant_name': '歌伊',
    'private_trigger_extra': [],
    'private_trigger_only': False,
    'private_min_interval': 0,
    'private_burst_window': 0,
    'private_burst_max': 0,
    'private_daily_quota': 0,
    'private_daily_quota_global': 0,
}


def make_msg(uid: str = '1111', *, explore: bool | None = None,
             text: str = '在吗') -> IncomingMessage:
    session = SessionKey(bot_hash='h', platform='qq', sdk='onebot',
                         session_type='private', host_id='', target_id=uid)
    return IncomingMessage(
        session=session, message_id=str(next(_SEQ)), sender_id=uid, sender_name='测试',
        text=text, raw_text=text, is_group=False, mentioned_bot=False,
        event=types.SimpleNamespace(send=lambda *a, **k: None), proc=None,
        arrival_seq=next(_SEQ), sender_is_bot=False,
        story_mode_enabled=explore,
    )


def today() -> str:
    return time.strftime('%Y%m%d')


class _GateCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='geyi_pquota_db_')
        self.store = SQLiteStore(os.path.join(self.tmp, 'gate.sqlite3'))
        self.config = dict(BASE_CFG)
        self.gate = PrivateGate(self.store, self.config)

    def tearDown(self):
        try:
            self.store.close()
        except Exception:  # noqa: BLE001 - 清理失败不影响断言结论
            pass

    def charge(self, uid: str, *, explore: bool | None = None) -> None:
        """走一遍真实入口：先 allow 拿冻结权重，再 commit 同一个权重。"""
        msg = make_msg(uid, explore=explore)
        cost10 = self.gate.cost10_for(msg)
        allowed, _why = self.gate.allow(msg, cost10=cost10)
        self.assertTrue(allowed)
        self.gate.commit(msg.session.as_text(), cost10)


class FormatTest(unittest.TestCase):
    def test_integer_values_have_no_decimal_point(self):
        self.assertEqual(format_tenths(0), '0')
        self.assertEqual(format_tenths(10), '1')
        self.assertEqual(format_tenths(120), '12')

    def test_fraction_keeps_one_digit(self):
        self.assertEqual(format_tenths(12), '1.2')
        self.assertEqual(format_tenths(126), '12.6')

    def test_negative_is_clamped(self):
        self.assertEqual(format_tenths(-30), '0')


class WeightTest(_GateCase):
    def test_normal_reply_costs_one(self):
        self.assertEqual(self.gate.cost10_for(make_msg('1111', explore=False)), WEIGHT_NORMAL10)

    def test_exploration_reply_costs_one_point_two(self):
        self.assertEqual(self.gate.cost10_for(make_msg('1111', explore=True)), WEIGHT_EXPLORE10)

    def test_frozen_message_flag_wins_over_session_lookup(self):
        """消息上冻结了开关，就不再回头看会话状态（整轮口径一致）。"""
        self.gate.exploration_lookup = lambda _sk: True
        self.assertEqual(self.gate.cost10_for(make_msg('1111', explore=False)), WEIGHT_NORMAL10)

    def test_session_lookup_used_when_flag_missing(self):
        self.gate.exploration_lookup = lambda sk: sk.endswith('1111')
        self.assertEqual(self.gate.cost10_for(make_msg('1111')), WEIGHT_EXPLORE10)
        self.assertEqual(self.gate.cost10_for(make_msg('2222')), WEIGHT_NORMAL10)

    def test_broken_lookup_falls_back_to_normal(self):
        def boom(_sk):
            raise RuntimeError('开关读挂了')

        self.gate.exploration_lookup = boom
        self.assertEqual(self.gate.cost10_for(make_msg('1111')), WEIGHT_NORMAL10)


class TenthsAccountingTest(_GateCase):
    def test_exploration_accumulates_tenths_not_whole_replies(self):
        for _ in range(5):
            self.charge('1111', explore=True)
        self.assertEqual(self.gate.used_today10('h:qq:onebot:private:-:1111'), 60)
        self.assertEqual(self.gate.used_today('h:qq:onebot:private:-:1111'), 6)

    def test_quota_six_allows_exactly_five_exploration_replies(self):
        """6 条额度 = 5 次 1.2；第六次会因为 6.0+1.2 > 6 被挡住，而不是超卖到 7.2。"""
        self.config['private_daily_quota'] = 6
        for _ in range(5):
            self.charge('1111', explore=True)
        allowed, why = self.gate.allow(make_msg('1111', explore=True))
        self.assertEqual((allowed, why), (False, 'quota_user'))

    def test_mixed_weights_stop_at_the_boundary(self):
        """5 条日常（5.0）之后再想开一条探索（+1.2）就超了 6 条上限。"""
        self.config['private_daily_quota'] = 6
        for _ in range(5):
            self.charge('1111', explore=False)
        allowed, why = self.gate.allow(make_msg('1111', explore=True))
        self.assertEqual((allowed, why), (False, 'quota_user'))
        # 日常那条仍进得来：5.0 + 1.0 = 6.0 <= 6
        self.charge('1111', explore=False)
        self.assertEqual(self.gate.used_today10('h:qq:onebot:private:-:1111'), 60)

    def test_zero_quota_means_unlimited(self):
        self.config['private_daily_quota'] = 0
        for _ in range(50):
            self.charge('1111', explore=True)
        allowed, _why = self.gate.allow(make_msg('1111', explore=True))
        self.assertTrue(allowed)

    def test_global_quota_blocks_when_weight_overflows(self):
        self.config['private_daily_quota_global'] = 2
        self.charge('1111', explore=True)           # 全局 1.2
        allowed, why = self.gate.allow(make_msg('2222'))
        self.assertEqual((allowed, why), (False, 'quota_global'))

    def test_sponsor_still_ignores_global_quota_with_weights(self):
        self.config['private_daily_quota_global'] = 2
        self.config['sponsor_tier2_ids'] = ['1111']
        self.charge('2222', explore=True)           # 全局 1.2，还差 0.8 满 2
        allowed, _why = self.gate.allow(make_msg('1111', explore=True))   # 1.2+1.2 > 2，但赞助豁免
        self.assertTrue(allowed)


class FrozenCostTest(_GateCase):
    def test_commit_uses_passed_weight_even_if_switch_changed(self):
        """allow 时是日常、commit 前刚开了探索——必须按 allow 那份 1 条记账。"""
        self.config['private_daily_quota'] = 10
        msg = make_msg('1111', explore=False)
        cost10 = self.gate.cost10_for(msg)
        allowed, _why = self.gate.allow(msg, cost10=cost10)
        self.assertTrue(allowed)
        self.gate.commit(msg.session.as_text(), cost10)
        self.assertEqual(self.gate.used_today10(msg.session.as_text()), 10)

    def test_commit_without_cost_defaults_to_normal(self):
        """旧调用方（只传 session_key）行为不变。"""
        self.gate.commit('h:qq:onebot:private:-:1111')
        self.assertEqual(self.gate.used_today10('h:qq:onebot:private:-:1111'), 10)

    def test_allow_without_cost_reads_the_message(self):
        self.config['private_daily_quota'] = 2
        msg = make_msg('1111', explore=True)
        allowed, why = self.gate.allow(msg)          # 不传 cost10，按消息自己判 1.2
        self.assertTrue(allowed)
        self.assertEqual(why, '')
        self.gate.commit(msg.session.as_text(), self.gate.cost10_for(msg))
        allowed, why = self.gate.allow(make_msg('1111', explore=False))
        self.assertEqual((allowed, why), (False, 'quota_user'))   # 1.2 + 1.0 > 2


class RollbackCompatTest(_GateCase):
    def test_legacy_key_is_written_as_whole_replies(self):
        """旧键必须还是 `YYYYMMDD:整数`，旧版本 int() 才解析得出来。"""
        self.charge('1111', explore=True)
        raw = self.store.get_setting('priv.use:h:qq:onebot:private:-:1111')
        day, _, value = str(raw).partition(':')
        self.assertEqual(day, today())
        self.assertEqual(value, '1')                 # 1.2 条 → 旧键记 1 条（向下取整）
        raw_global = str(self.store.get_setting('priv.gday'))
        self.assertEqual(raw_global.partition(':')[2], '1')

    def test_precise_key_keeps_the_fraction(self):
        self.charge('1111', explore=True)
        self.assertEqual(
            str(self.store.get_setting('priv.use10:h:qq:onebot:private:-:1111')),
            '%s:12' % today())

    def test_upgrade_day_starts_from_legacy_integer(self):
        """升级当天只有旧键：按整点换算，不清零。"""
        key = 'h:qq:onebot:private:-:1111'
        self.store.set_setting('priv.use:' + key, '%s:3' % today())
        self.assertEqual(self.gate.used_today10(key), 30)

    def test_old_day_value_is_ignored(self):
        key = 'h:qq:onebot:private:-:1111'
        self.store.set_setting('priv.use:' + key, '19700101:99')
        self.assertEqual(self.gate.used_today10(key), 0)

    def test_rollback_increment_is_added_back(self):
        """回滚跑过旧代码：旧键被 +1，精确键没动 → 升级回来要把这条算回去。"""
        key = 'h:qq:onebot:private:-:1111'
        self.store.set_setting('priv.use10:' + key, '%s:12' % today())
        self.store.set_setting('priv.use:' + key, '%s:2' % today())
        self.assertEqual(self.gate.used_today10(key), 22)     # 12 → 12 + (20-10) = 22

    def test_rollback_increment_applies_to_global_counter(self):
        self.store.set_setting('priv.gday10', '%s:12' % today())
        self.store.set_setting('priv.gday', '%s:2' % today())
        self.assertEqual(self.gate.used_global10(), 22)

    def test_both_counters_advance_together(self):
        self.charge('1111', explore=True)
        self.charge('2222', explore=True)
        self.assertEqual(self.gate.used_global10(), 24)
        self.assertEqual(self.gate.used_today10('h:qq:onebot:private:-:1111'), 12)
        self.assertEqual(self.gate.used_today10('h:qq:onebot:private:-:2222'), 12)


class RolloverTest(_GateCase):
    def test_midnight_during_commit_uses_one_day_for_all_counters(self):
        key = make_msg('1000000001').session.as_text()
        day = '20261212'
        with patch('newGeYi.runtime.private_gate._today', return_value=day):
            self.gate.commit(key, 12)
        with patch('newGeYi.runtime.private_gate._today', side_effect=[day] + ['20261213'] * 4):
            self.gate.commit(key, 10)
        for name in ('priv.use10:' + key, 'priv.gday10'):
            self.assertEqual(self.store.get_setting(name), day + ':22')
        for name in ('priv.use:' + key, 'priv.gday'):
            self.assertEqual(self.store.get_setting(name), day + ':2')

    def test_failed_reset_preserves_both_representations(self):
        key = make_msg('1000000001').session.as_text()
        self.gate.commit(key, 12)
        before = self.store.get_setting('priv.use:' + key)
        write = self.store.set_setting

        def fail_second(name, value):
            if name == 'priv.use10:' + key:
                raise OSError('fixture')
            write(name, value)

        with patch.object(self.store, 'set_setting', side_effect=fail_second), self.assertLogs(level='ERROR'):
            self.gate.reset(key)
        self.assertEqual(self.store.get_setting('priv.use:' + key), before)

    def test_counters_reset_next_day(self):
        key = 'h:qq:onebot:private:-:1111'
        self.store.set_setting('priv.use10:' + key, '19700101:120')
        self.store.set_setting('priv.gday10', '19700101:120')
        self.assertEqual(self.gate.used_today10(key), 0)
        self.assertEqual(self.gate.used_global10(), 0)

    def test_reset_clears_both_representations(self):
        self.charge('1111', explore=True)
        key = 'h:qq:onebot:private:-:1111'
        self.gate.reset(key)
        self.assertEqual(self.gate.used_today10(key), 0)
        self.gate.reset()
        self.assertEqual(self.gate.used_global10(), 0)


class UsageTextTest(_GateCase):
    def test_remaining_counts_actual_replies_not_fractions(self):
        """剩 4.8 条额度只能再聊 4 句（探索 1.2/句），不能写成「还能聊 4.8 条」。"""
        self.config['private_daily_quota'] = 5
        self.charge('1111', explore=True)                    # 已用 1.2
        self.gate.exploration_lookup = lambda _sk: True
        text = self.gate.user_usage_text('h:qq:onebot:private:-:1111')
        self.assertIn('已用 1.2 / 5 条', text)
        self.assertIn('今天还能聊 3 条', text)               # (50-12)//12 = 3
        self.assertNotIn('0.8 条', text)

    def test_exploration_note_is_shown(self):
        self.config['private_daily_quota'] = 5
        self.gate.exploration_lookup = lambda _sk: True
        text = self.gate.user_usage_text('h:qq:onebot:private:-:1111')
        self.assertIn('1.2 条', text)

    def test_no_note_when_not_exploring(self):
        self.config['private_daily_quota'] = 5
        text = self.gate.user_usage_text('h:qq:onebot:private:-:1111')
        self.assertNotIn('剧情探索', text)

    def test_usage_text_shows_fraction_usage(self):
        self.config['private_daily_quota'] = 5
        self.charge('1111', explore=True)
        text = self.gate.usage_text('h:qq:onebot:private:-:1111')
        self.assertIn('回复 1.2 条', text)
        self.assertIn('限额 5', text)

    def test_usage_text_keeps_global_percentage(self):
        self.config['private_daily_quota_global'] = 10
        self.charge('1111', explore=True)
        text = self.gate.usage_text('h:qq:onebot:private:-:1111')
        self.assertIn('已用 12%', text)


class ConcurrencyTest(_GateCase):
    def test_guard_prevents_two_sessions_overselling_the_last_slot(self):
        """额度只剩 1 条时，两个会话同时抢：必须恰好一个成功。"""
        self.config['private_daily_quota_global'] = 1
        start = threading.Barrier(2)
        passed: list[str] = []
        lock = threading.Lock()

        def worker(uid: str) -> None:
            msg = make_msg(uid)
            start.wait(5)
            with self.gate.quota_guard():
                cost10 = self.gate.cost10_for(msg)
                allowed, _why = self.gate.allow(msg, cost10=cost10)
                if allowed:
                    self.gate.commit(msg.session.as_text(), cost10)
                    with lock:
                        passed.append(uid)

        threads = [threading.Thread(target=worker, args=(uid,)) for uid in ('1111', '2222')]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(len(passed), 1)
        self.assertEqual(self.gate.used_global10(), 10)


if __name__ == '__main__':
    unittest.main()
