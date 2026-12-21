# -*- coding: utf-8 -*-
"""赞助时限（按月计）：到期语义、续费/减月/改档规划、启动迁移、命令与面板入口。

到期是静默逻辑（错了只表现为「该享受的没享受 / 过期的还在享受」），所以每条权益都单独锁一遍。
"""

from __future__ import annotations

import os
import tempfile
import time
import types
import unittest
from datetime import date
from unittest.mock import patch

os.environ.setdefault('GEYI_DATA_DIR', tempfile.mkdtemp(prefix='geyi_sponsor_expiry_'))

from newGeYi import config as plugin_config  # noqa: E402
from newGeYi.models import IncomingMessage, SessionKey  # noqa: E402
from newGeYi.panel import WRITE_ACTIONS, Panel  # noqa: E402
from newGeYi.panel_helpers import PanelError  # noqa: E402
from newGeYi.routing.commands import CommandRouter  # noqa: E402
from newGeYi.runtime import sponsors  # noqa: E402


def ts(y, m, d, hour=12):
    return time.mktime((y, m, d, hour, 0, 0, 0, 0, -1))


def cfg(**extra):
    base = {'sponsor_tier1_ids': [], 'sponsor_tier2_ids': [], 'sponsor_ids': [], 'beta_ids': [],
            'private_daily_quota_sponsor_tier1': 100, 'private_daily_quota_sponsor_tier2': 120,
            'sponsor_memory_keep': True, 'sponsor_fact_floor': 8,
            'card_image_enabled': False}  # 本文件断言文字回复；图片版见 test_cards.py
    base.update(extra)
    return base


class CalendarTest(unittest.TestCase):
    def test_add_months_clamps_to_month_end_and_crosses_years(self):
        self.assertEqual(sponsors.add_months(date(2026, 11, 14), 1), date(2026, 12, 14))
        self.assertEqual(sponsors.add_months(date(2026, 12, 14), 1), date(2027, 1, 14))
        self.assertEqual(sponsors.add_months(date(2026, 1, 31), 1), date(2026, 2, 28))
        self.assertEqual(sponsors.add_months(date(2028, 1, 31), 1), date(2028, 2, 29))
        self.assertEqual(sponsors.add_months(date(2026, 3, 31), -1), date(2026, 2, 28))
        self.assertEqual(sponsors.add_months(date(2026, 1, 15), -2), date(2025, 11, 15))

    def test_parse_day_rejects_garbage(self):
        self.assertEqual(sponsors.parse_day('2026-12-14'), date(2026, 12, 14))
        for bad in ('', None, '2026/12/14', '2026-13-01', '2026-12-1', '26-12-14', 20261214):
            self.assertIsNone(sponsors.parse_day(bad), bad)


class ExpiryEffectTest(unittest.TestCase):
    """到期只在 tier_of 一处生效，所有权益都跟着失效。"""

    def setUp(self):
        self.c = cfg(sponsor_tier2_ids=['222'], sponsor_tier1_ids=['111'],
                     sponsor_expiry={'222': '2026-12-14', '111': '2026-12-14'})
        self.before = ts(2026, 12, 14, 23)       # 到期日当天：还有效（含当天）
        self.after = ts(2026, 12, 15, 0)

    def test_last_day_is_inclusive_and_next_day_expires(self):
        self.assertEqual(sponsors.tier_of(self.c, '222', self.before), 2)
        self.assertEqual(sponsors.tier_of(self.c, '111', self.before), 1)
        self.assertEqual(sponsors.tier_of(self.c, '222', self.after), 0)
        self.assertEqual(sponsors.tier_of(self.c, '111', self.after), 0)
        # 名单还在，只是不生效
        self.assertEqual(sponsors.raw_tier_of(self.c, '222'), 2)
        self.assertIn('222', sponsors.all_members(self.c))
        self.assertNotIn('222', sponsors.all_sponsors(self.c, self.after))
        self.assertIn('222', sponsors.all_sponsors(self.c, self.before))

    def test_no_expiry_record_means_permanent_and_garbage_is_ignored(self):
        c = cfg(sponsor_tier1_ids=['111', '333'], sponsor_expiry={'111': '不是日期', '999': '2000-01-01'})
        far = ts(2099, 1, 1)
        self.assertEqual(sponsors.tier_of(c, '111', far), 1)       # 脏日期 = 没有记录
        self.assertEqual(sponsors.tier_of(c, '333', far), 1)
        self.assertEqual(sponsors.tier_of(cfg(sponsor_expiry='坏了'), '111', far), 0)
        # 对不在名单里的人，到期表没有意义
        self.assertEqual(sponsors.tier_of(c, '999', ts(2026, 1, 1)), 0)

    def test_legacy_list_follows_expiry_as_tier1(self):
        c = cfg(sponsor_ids=['444'], sponsor_expiry={'444': '2026-12-14'})
        self.assertEqual(sponsors.tier_of(c, '444', self.before), 1)
        self.assertEqual(sponsors.tier_of(c, '444', self.after), 0)

    def test_every_benefit_lapses_with_expiry(self):
        import newGeYi.runtime.sponsors as mod
        real_today = mod.today_of
        try:
            mod.today_of = lambda now=None: date(2026, 12, 15)
            self.assertEqual(sponsors.quota_for(self.c, '222'), 0)
            self.assertFalse(sponsors.memory_keep(self.c, '222'))
            self.assertEqual(sponsors.protected_ids(self.c), set())
            self.assertEqual(sponsors.fact_floor(self.c, '222'), 0)
            self.assertFalse(sponsors.is_beta(self.c, '222'))
            self.assertEqual(sponsors.thanks_ids(self.c), [])
            self.assertEqual(sponsors.tier_name(self.c, '222'), '')
            mod.today_of = lambda now=None: date(2026, 12, 14)
            self.assertEqual(sponsors.quota_for(self.c, '222'), 120)
            self.assertTrue(sponsors.memory_keep(self.c, '222'))
            self.assertEqual(sponsors.protected_ids(self.c), {'222'})
            self.assertEqual(sponsors.fact_floor(self.c, '222'), 8)
            self.assertTrue(sponsors.is_beta(self.c, '222'))
            self.assertEqual(sponsors.thanks_ids(self.c), ['222', '111'])
        finally:
            mod.today_of = real_today

    def test_beta_ids_survive_tier_expiry(self):
        c = cfg(sponsor_tier2_ids=['222'], sponsor_expiry={'222': '2020-01-01'}, beta_ids=['222'])
        self.assertTrue(sponsors.is_beta(c, '222'))              # 手加的内测名单与赞助无关


class PlanTest(unittest.TestCase):
    NOW = ts(2026, 11, 21)

    def plan(self, c, uid, **kw):
        return sponsors.plan_member(c, uid, now=self.NOW, **kw)

    def test_new_member_defaults_to_tier1_one_month_from_today(self):
        changes = self.plan(cfg(), '123')
        self.assertEqual(changes['sponsor_tier1_ids'], ['123'])
        self.assertEqual(changes['sponsor_expiry'], {'123': '2026-12-21'})
        self.assertTrue(changes['sponsor_expiry_migrated'])

    def test_renew_extends_from_current_expiry_not_from_today(self):
        c = cfg(sponsor_tier2_ids=['123'], sponsor_expiry={'123': '2026-12-14'})
        changes = self.plan(c, '123', months=2)
        self.assertEqual(changes['sponsor_expiry']['123'], '2027-02-14')
        self.assertEqual(changes['sponsor_tier2_ids'], ['123'])        # 档位不变

    def test_renew_after_lapse_counts_from_today(self):
        c = cfg(sponsor_tier1_ids=['123'], sponsor_expiry={'123': '2026-10-01'})
        self.assertEqual(self.plan(c, '123', months=1)['sponsor_expiry']['123'], '2026-12-21')

    def test_permanent_member_renew_starts_from_today(self):
        c = cfg(sponsor_tier1_ids=['123'])
        self.assertEqual(self.plan(c, '123', months=1)['sponsor_expiry']['123'], '2026-12-21')

    def test_subtract_months_can_push_into_the_past(self):
        c = cfg(sponsor_tier1_ids=['123'], sponsor_expiry={'123': '2026-12-14'})
        changes = self.plan(c, '123', months=-1)
        self.assertEqual(changes['sponsor_expiry']['123'], '2026-11-14')
        self.assertEqual(changes['sponsor_tier1_ids'], ['123'])        # 减到过期也不删名单
        merged = dict(c, **changes)
        self.assertEqual(sponsors.tier_of(merged, '123', self.NOW), 0)

    def test_tier_change_moves_between_lists_and_keeps_expiry(self):
        c = cfg(sponsor_tier1_ids=['123', '9'], sponsor_expiry={'123': '2026-12-14'})
        changes = self.plan(c, '123', tier=2)
        self.assertEqual(changes['sponsor_tier2_ids'], ['123'])
        self.assertEqual(changes['sponsor_tier1_ids'], ['9'])
        self.assertEqual(changes['sponsor_expiry']['123'], '2026-12-14')

    def test_legacy_list_member_is_moved_out_when_retiered(self):
        c = cfg(sponsor_ids=['123'], sponsor_expiry={'123': '2026-12-14'})
        changes = self.plan(c, '123', tier=2)
        self.assertEqual(changes['sponsor_ids'], [])
        self.assertEqual(changes['sponsor_tier2_ids'], ['123'])

    def test_explicit_expiry_wins_over_months(self):
        c = cfg(sponsor_tier1_ids=['123'], sponsor_expiry={'123': '2026-12-14'})
        changes = self.plan(c, '123', months=5, expiry=date(2027, 6, 30))
        self.assertEqual(changes['sponsor_expiry']['123'], '2027-06-30')

    def test_validation(self):
        with self.assertRaises(ValueError):
            self.plan(cfg(), 'abc')
        with self.assertRaises(ValueError):
            self.plan(cfg(), '123', months=61)
        with self.assertRaises(ValueError):
            self.plan(cfg(), '123', months=-61)

    def test_plan_does_not_mutate_the_config(self):
        c = cfg(sponsor_tier1_ids=['9'], sponsor_expiry={'9': '2026-12-14'})
        self.plan(c, '123', months=1)
        self.assertEqual(c['sponsor_tier1_ids'], ['9'])
        self.assertEqual(c['sponsor_expiry'], {'9': '2026-12-14'})

    def test_remove_clears_lists_and_expiry(self):
        c = cfg(sponsor_tier2_ids=['123', '5'], sponsor_expiry={'123': '2026-12-14', '5': '2026-12-14'})
        changes = sponsors.plan_remove(c, '123')
        self.assertEqual(changes['sponsor_tier2_ids'], ['5'])
        self.assertEqual(changes['sponsor_expiry'], {'5': '2026-12-14'})
        self.assertIsNone(sponsors.plan_remove(c, '777'))

    def test_describe_orders_active_first_and_labels_status(self):
        c = cfg(sponsor_tier1_ids=['1', '3'], sponsor_tier2_ids=['2'],
                sponsor_expiry={'1': '2026-12-14', '2': '2026-10-01'})
        rows = sponsors.describe(c, self.NOW)
        self.assertEqual([r['user_id'] for r in rows], ['1', '3', '2'])
        self.assertEqual([r['status'] for r in rows], ['active', 'permanent', 'expired'])
        self.assertEqual(rows[0]['days_left'], 23)
        self.assertLess(rows[2]['days_left'], 0)


class MigrationTest(unittest.TestCase):
    def test_existing_sponsors_become_nov14_plus_one_month(self):
        loaded = {'sponsor_tier1_ids': ['1'], 'sponsor_tier2_ids': ['2', '3']}
        merged = dict(plugin_config.DEFAULT_CONFIG)
        merged.update(loaded)
        out = plugin_config._migrate_legacy_keys(loaded, merged)
        self.assertEqual(out['sponsor_expiry'], {'1': '2026-12-14', '2': '2026-12-14', '3': '2026-12-14'})
        self.assertTrue(out['sponsor_expiry_migrated'])
        # 迁移当天（11-21）他们都还有效，12-14 当天最后一天，12-15 起失效
        self.assertEqual(sponsors.tier_of(out, '2', ts(2026, 11, 21)), 2)
        self.assertEqual(sponsors.tier_of(out, '2', ts(2026, 12, 14, 23)), 2)
        self.assertEqual(sponsors.tier_of(out, '2', ts(2026, 12, 15)), 0)

    def test_runs_once_and_never_overrides_existing_records(self):
        loaded = {'sponsor_tier2_ids': ['2'], 'sponsor_expiry': {'2': '2027-03-01'}}
        merged = dict(plugin_config.DEFAULT_CONFIG)
        merged.update(loaded)
        out = plugin_config._migrate_legacy_keys(loaded, merged)
        self.assertEqual(out['sponsor_expiry']['2'], '2027-03-01')
        # 已迁移过的配置：之后手写进名单、没有记录的人是长期有效，不会被再次迁移
        loaded2 = {'sponsor_tier2_ids': ['2', '8'], 'sponsor_expiry': {'2': '2027-03-01'},
                   'sponsor_expiry_migrated': True}
        merged2 = dict(plugin_config.DEFAULT_CONFIG)
        merged2.update(loaded2)
        out2 = plugin_config._migrate_legacy_keys(loaded2, merged2)
        self.assertNotIn('8', out2['sponsor_expiry'])
        self.assertEqual(sponsors.tier_of(out2, '8', ts(2099, 1, 1)), 2)

    def test_empty_config_gets_flag_without_inventing_members(self):
        merged = dict(plugin_config.DEFAULT_CONFIG)
        out = plugin_config._migrate_legacy_keys({}, merged)
        self.assertEqual(out['sponsor_expiry'], {})
        self.assertTrue(out['sponsor_expiry_migrated'])

    def test_defaults_are_declared(self):
        self.assertEqual(plugin_config.DEFAULT_CONFIG['sponsor_expiry'], {})
        self.assertIs(plugin_config.DEFAULT_CONFIG['sponsor_expiry_migrated'], False)


def private_message(text, uid='900'):
    return IncomingMessage(
        session=SessionKey('bot', 'qq', 'onebot', 'private', '', uid),
        message_id='m', sender_id=uid, sender_name='骰主', text=text, raw_text=text,
        is_group=False, mentioned_bot=False, event=None, proc=None)


class CommandTest(unittest.TestCase):
    def setUp(self):
        self.replies = []
        self.config = cfg()
        self.config['sponsor_expiry_migrated'] = True
        self.saved = []

        def commit(candidate):
            self.saved.append(candidate)
            self.config.clear()
            self.config.update(candidate)

        self.runtime = types.SimpleNamespace(
            config=self.config, store=None, commit_config=commit,
            permissions=types.SimpleNamespace(is_master=lambda m: True, is_group_admin=lambda m: True),
            reply=lambda msg, text: self.replies.append(text))
        self.router = CommandRouter(self.runtime)

    def run_cmd(self, text):
        self.assertTrue(self.router.try_handle(private_message(text)), text)
        return self.replies[-1]

    def expiry(self, uid):
        return sponsors.expiry_of(self.config, uid)

    def test_add_defaults_to_one_month_and_reports_date(self):
        out = self.run_cmd('赞助加 123')
        today = sponsors.today_of()
        self.assertEqual(self.expiry('123'), sponsors.add_months(today, 1))
        self.assertIn(self.expiry('123').isoformat(), out)
        self.assertEqual(sponsors.raw_tier_of(self.config, '123'), 1)

    def test_add_with_tier_and_months(self):
        self.run_cmd('赞助加 123 2 3')
        self.assertEqual(sponsors.raw_tier_of(self.config, '123'), 2)
        self.assertEqual(self.expiry('123'), sponsors.add_months(sponsors.today_of(), 3))
        self.run_cmd('赞助加 124 二档 2个月')
        self.assertEqual(self.expiry('124'), sponsors.add_months(sponsors.today_of(), 2))

    def test_add_existing_member_renews_instead_of_resetting(self):
        self.run_cmd('赞助加 123 2 1')
        first = self.expiry('123')
        self.run_cmd('赞助加 123 2 1')
        self.assertEqual(self.expiry('123'), sponsors.add_months(first, 1))

    def test_bad_arguments_change_nothing(self):
        for text in ('赞助加 abc', '赞助加 123 9', '赞助加 123 2 0', '赞助加 123 2 99', '赞助加 123 2 x'):
            self.saved.clear()
            self.run_cmd(text)
            self.assertEqual(self.saved, [], text)

    @patch.object(sponsors, 'today_of', return_value=date(2026, 11, 29))
    def test_renew_add_and_subtract(self, _today):
        self.run_cmd('赞助加 123 1 1')
        self.assertEqual(self.expiry('123'), date(2026, 12, 29))
        self.assertIn('续费', self.run_cmd('赞助续 123 2'))
        self.assertEqual(self.expiry('123'), date(2027, 2, 28))
        self.assertIn('减', self.run_cmd('赞助续 123 -1'))
        self.assertEqual(self.expiry('123'), date(2027, 1, 28))

    def test_renew_unknown_member_and_bad_format(self):
        self.assertIn('不在赞助名单', self.run_cmd('赞助续 123 1'))
        self.run_cmd('赞助加 123')
        for text in ('赞助续 123', '赞助续 123 0', '赞助续 123 abc', '赞助续 abc 1', '赞助续 123 99'):
            self.saved.clear()
            out = self.run_cmd(text)
            self.assertEqual(self.saved, [], text)
            self.assertTrue('格式' in out or '以内' in out, text)

    def test_list_shows_expiry_and_expired_members_without_deleting_them(self):
        self.config.update(sponsor_tier2_ids=['222'], sponsor_tier1_ids=['111'],
                           sponsor_expiry={'222': '2099-01-01', '111': '2000-01-01'})
        out = self.run_cmd('赞助名单')
        self.assertIn('222', out)
        self.assertIn('2099-01-01', out)
        self.assertIn('已到期（2000-01-01）', out)
        self.assertIn('已到期 1 人', out)

    def test_remove_clears_expiry_too(self):
        self.run_cmd('赞助加 123')
        self.run_cmd('赞助删 123')
        self.assertNotIn('123', self.config['sponsor_expiry'])
        self.assertEqual(sponsors.raw_tier_of(self.config, '123'), 0)

    def test_renew_is_owner_only(self):
        self.runtime.permissions.is_master = lambda m: False
        self.assertIn('只有骰主', self.run_cmd('赞助续 123 1'))


class PanelActionTest(unittest.TestCase):
    def setUp(self):
        self.config = cfg(sponsor_tier2_ids=['222'], sponsor_expiry={'222': '2026-12-14'},
                          sponsor_expiry_migrated=True)
        self.committed = []

        def commit(candidate, persist=True):
            self.committed.append(candidate)
            self.config.clear()
            self.config.update(candidate)

        self.panel = Panel.__new__(Panel)
        self.panel.runtime = types.SimpleNamespace(config=self.config, commit_config=commit)
        self._orig_save = plugin_config.save_config
        self.saved = []
        plugin_config.save_config = lambda value, force=False: self.saved.append(value)

    def tearDown(self):
        plugin_config.save_config = self._orig_save

    def call(self, **params):
        return self.panel._dispatch(params)

    def test_actions_are_registered_as_write_actions(self):
        self.assertTrue({'sponsor_update', 'sponsor_remove'} <= WRITE_ACTIONS)
        self.assertNotIn('sponsor_list', WRITE_ACTIONS)

    def test_list_includes_expired_and_counts(self):
        self.config.update(sponsor_tier1_ids=['111'], sponsor_expiry={'222': '2099-01-01', '111': '2000-01-01'})
        data = self.call(action='sponsor_list')
        self.assertEqual((data['active'], data['expired'], data['total']), (1, 1, 2))
        self.assertEqual([r['user_id'] for r in data['items']], ['222', '111'])
        self.assertEqual(data['max_months'], sponsors.MAX_MONTHS)

    def test_update_requires_confirm(self):
        with self.assertRaises(PanelError) as ctx:
            self.call(action='sponsor_update', user_id='222', months=1)
        self.assertEqual(ctx.exception.code, 'confirmation_required')
        self.assertEqual(self.saved, [])

    @patch.object(sponsors, 'today_of', return_value=date(2026, 12, 1))
    def test_update_adds_months_persists_and_applies(self, _today):
        data = self.call(action='sponsor_update', user_id='222', months=1, confirm=True)
        self.assertEqual(self.config['sponsor_expiry']['222'], '2027-01-14')
        self.assertEqual(len(self.saved), 1)
        self.assertEqual(len(self.committed), 1)
        self.assertEqual(next(r for r in data['items'] if r['user_id'] == '222')['expires'], '2027-01-14')

    def test_update_new_member_and_tier_change_and_explicit_expiry(self):
        self.call(action='sponsor_update', user_id='333', tier=2, months=2, confirm=True)
        self.assertEqual(sponsors.raw_tier_of(self.config, '333'), 2)
        self.assertEqual(sponsors.expiry_of(self.config, '333'),
                         sponsors.add_months(sponsors.today_of(), 2))
        self.call(action='sponsor_update', user_id='333', tier=1, confirm=True)
        self.assertEqual(sponsors.raw_tier_of(self.config, '333'), 1)
        self.call(action='sponsor_update', user_id='333', expiry='2030-05-06', confirm=True)
        self.assertEqual(self.config['sponsor_expiry']['333'], '2030-05-06')

    def test_update_validation(self):
        for params in ({'user_id': 'x1', 'months': 1}, {'user_id': '1', 'months': 61},
                       {'user_id': '1', 'months': '1'}, {'user_id': '1', 'tier': 3},
                       {'user_id': '1', 'expiry': '2026/1/1'}, {'user_id': '1'}):
            with self.assertRaises(PanelError, msg=params):
                self.call(action='sponsor_update', confirm=True, **params)
        self.assertEqual(self.saved, [])

    def test_remove(self):
        data = self.call(action='sponsor_remove', user_id='222', confirm=True)
        self.assertEqual(data['total'], 0)
        self.assertNotIn('222', self.config['sponsor_expiry'])
        with self.assertRaises(PanelError) as ctx:
            self.call(action='sponsor_remove', user_id='222', confirm=True)
        self.assertEqual(ctx.exception.code, 'not_found')
        with self.assertRaises(PanelError):
            self.call(action='sponsor_remove', user_id='222')


if __name__ == '__main__':
    unittest.main()


class NicknameTest(unittest.TestCase):
    """面板/命令里认人用的 QQ 昵称：来自最近一次发言，查不到不影响名单。"""

    def setUp(self):
        from newGeYi.storage.database import SQLiteStore
        self.tmp = tempfile.TemporaryDirectory(prefix='geyi_sponsor_names_')
        self.store = SQLiteStore(os.path.join(self.tmp.name, 's.sqlite3'))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def private_turn(self, uid, name):
        self.store.add_turn('bot:qq:onebot:private:-:%s' % uid, 'user', '你好', uid, name)

    def test_latest_name_wins_and_unknown_ids_are_absent(self):
        self.private_turn('111', '旧名字')
        self.private_turn('111', '新名字')
        self.private_turn('222', '小星')
        names = self.store.latest_sender_names(['111', '222', '333', ''])
        self.assertEqual(names, {'111': '新名字', '222': '小星'})
        self.assertEqual(self.store.latest_sender_names([]), {})

    def test_falls_back_to_group_buffer_and_ignores_bot_rows_and_blank_names(self):
        self.store.buffer_append('bot:qq:onebot:group:-:777', 'user', '群里的话', '444', '群友乙')
        self.store.buffer_append('bot:qq:onebot:group:-:777', 'assistant', '回复', '444', '歌伊')
        self.private_turn('555', '')                                  # 空昵称不算
        names = self.store.latest_sender_names(['444', '555'])
        self.assertEqual(names, {'444': '群友乙'})

    def test_private_history_takes_precedence_over_group_buffer(self):
        self.private_turn('111', '私聊昵称')
        self.store.buffer_append('bot:qq:onebot:group:-:777', 'user', 'x', '111', '群名片')
        self.assertEqual(self.store.latest_sender_names(['111']), {'111': '私聊昵称'})

    def test_panel_list_carries_name_and_alias_and_survives_lookup_failure(self):
        from newGeYi.context import aliases
        self.private_turn('222', '小星')
        aliases.set_alias(self.store, '222', '星星')
        config = cfg(sponsor_tier2_ids=['222', '333'], sponsor_expiry={'222': '2099-01-01'},
                     sponsor_expiry_migrated=True)
        panel = Panel.__new__(Panel)
        panel.runtime = types.SimpleNamespace(config=config, store=self.store)
        rows = {r['user_id']: r for r in panel._sponsor_list()['items']}
        self.assertEqual((rows['222']['name'], rows['222']['alias']), ('小星', '星星'))
        self.assertEqual((rows['333']['name'], rows['333']['alias']), ('', ''))   # 没发过言：空，不报错
        broken = types.SimpleNamespace(latest_sender_names=lambda ids: (_ for _ in ()).throw(RuntimeError('x')),
                                       get_setting=lambda *a, **k: '')
        panel.runtime = types.SimpleNamespace(config=config, store=broken)
        self.assertEqual(len(panel._sponsor_list()['items']), 2)                 # 昵称查询失败不影响名单

    def test_command_list_shows_nickname_escaped(self):
        self.private_turn('222', '小[OP:at,id=all]星')
        config = cfg(sponsor_tier2_ids=['222'], sponsor_tier1_ids=['333'], sponsor_expiry_migrated=True)
        replies = []
        router = CommandRouter(types.SimpleNamespace(
            config=config, store=self.store,
            permissions=types.SimpleNamespace(is_master=lambda m: True, is_group_admin=lambda m: True),
            reply=lambda msg, text: replies.append(text)))
        self.assertTrue(router.try_handle(private_message('赞助名单')))
        out = replies[-1]
        self.assertIn('222（', out)
        self.assertNotIn('[OP:', out)
        self.assertIn('333  ', out)                                  # 没有昵称记录的号码照常列出
