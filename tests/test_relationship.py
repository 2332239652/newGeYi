# -*- encoding: utf-8 -*-
"""私聊关系系统（galgame）的回归测试：离线、无网络、不碰线上状态。

分三层：
1. 状态机（纯代码）：难度全在这里，所以每条规则都要有用例锁住；
2. 世界书阶段门：深层设定在低阶段**根本不进 prompt**；
3. 服务 + PromptBuilder：评审结果怎么被夹紧、影子模式、主人豁免、阶段块注入。
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest

_SCRATCH = tempfile.mkdtemp(prefix='geyi_relationship_tests_')
os.environ['GEYI_DATA_DIR'] = _SCRATCH

from newGeYi.tests._shipped import requires_full_worldbook  # noqa: E402
from newGeYi.memory.worldbook import WorldbookService  # noqa: E402
from newGeYi.models import IncomingMessage, SessionKey  # noqa: E402
from newGeYi.relationship import state as S  # noqa: E402
from newGeYi.relationship.judge import parse_verdict  # noqa: E402
from newGeYi.relationship.stages import (EVENTS, MAX_STAGE, STAGE_NAMES,  # noqa: E402
                                         audit_overstep, build_relation_block)

BOT = 'hash'
OWNER = '1364901114'
USER = '1000000002'
DAY = 86400.0


def make_msg(text, sender_id=USER, is_group=False, name='Oracle'):
    session = SessionKey(bot_hash=BOT, platform='qq', sdk='onebot',
                         session_type='group' if is_group else 'private',
                         host_id='-', target_id='9999' if is_group else sender_id)
    return IncomingMessage(
        session=session, message_id='1', sender_id=sender_id, sender_name=name,
        text=text, raw_text=text, is_group=is_group, mentioned_bot=False,
        event=None, proc=None, arrival_seq=1, sender_is_bot=False,
    )


def at_day(n: int, hour: int = 12) -> float:
    """第 n 天（从 2026-03-01 起算）的某个钟点，保证跨天用例不依赖真实时钟。"""
    base = time.mktime((2026, 3, 1, hour, 0, 0, 0, 0, -1))
    return base + n * DAY


class StateMachineTest(unittest.TestCase):
    def setUp(self):
        self.p = S.Params()

    def test_delta_is_clamped_and_cap_is_daily(self):
        rel = S.Relation('u')
        now = at_day(0)
        total = 0.0
        tags = ('care', 'share', 'humor', 'curious_lore', 'respect')
        for i in range(60):
            out = S.apply_delta(rel, 99, tags[i % 5], now + i, self.p)   # 夸张的 +99 也只算 +3
            total += out.applied
        self.assertLessEqual(total, self.p.daily_cap[0] + 1e-9)
        self.assertAlmostEqual(rel.gain_today, total)

    def test_same_tag_scores_twice_then_stops(self):
        """旧规则回归：显式设为每天两次，第三次归零。"""
        p = S.params_from_config({'galgame_tag_daily_limit': 2})
        rel = S.Relation('u')
        gains = [S.apply_delta(rel, 2, 'care', at_day(0) + i, p).applied for i in range(4)]
        self.assertEqual(gains, [2.0, 2.0, 0.0, 0.0])
        # 第二次不折损：它按自己的 delta 算，跟第一次无关
        rel2 = S.Relation('u')
        self.assertEqual(S.apply_delta(rel2, 3, 'care', at_day(0), p).applied, 3.0)
        self.assertEqual(S.apply_delta(rel2, 1, 'care', at_day(0) + 1, p).applied, 1.0)
        # 换标签照样能记
        self.assertEqual(S.apply_delta(rel, 2, 'share', at_day(0) + 5, p).applied, 2.0)
        # 第二天重新计数
        again = S.apply_delta(rel, 2, 'care', at_day(1), p).applied
        self.assertEqual(again, 2.0)

    def test_default_limit_allows_two_discounted_high_quality_repeats(self):
        rel = S.Relation('u')
        now = at_day(0)
        gains = [S.apply_delta(rel, delta, 'care', now, self.p).applied for delta in (1, 2, 2, 3)]
        self.assertEqual(gains, [1.0, 2.0, 2.0, 3.0])
        rel = S.Relation.from_row('u', rel.to_row())

        self.assertEqual(S.apply_delta(rel, 1, 'care', now, self.p).applied, 0.0)
        self.assertEqual(S.apply_delta(rel, 2, 'care', now, self.p).applied, 1.0)
        self.assertEqual(S.apply_delta(rel, 1, 'care', now, self.p).applied, 0.0)
        self.assertEqual(S.apply_delta(rel, 3, 'care', now, self.p).applied, 1.5)
        out = S.apply_delta(rel, 3, 'care', now, self.p)
        self.assertEqual((out.applied, out.note), (0.0, 'diminished'))
        self.assertEqual(rel.tag_counts, {'care': 6})

        self.assertEqual(S.apply_delta(rel, 2, 'care', at_day(1), self.p).applied, 2.0)
        self.assertEqual(rel.tag_counts, {'care': 1})

    def test_discounted_repeats_respect_stage_factor_global_diminishing_and_caps(self):
        now = at_day(0)
        rel = S.Relation('u', affection=120.0, stage=3, last_day=S.day_key(now),
                         gain_today=11.0, tag_counts={'care': 4, 'share': 2}, locked_until=now + 1)
        locked = S.apply_delta(rel, 2, 'care', now, self.p)
        self.assertEqual((locked.applied, locked.note), (0.0, 'locked'))
        self.assertEqual(rel.tag_counts['care'], 4)

        fifth = S.apply_delta(rel, 2, 'care', now + 1, self.p)
        self.assertAlmostEqual(fifth.applied, 2 * 0.9 * 0.75 * 0.5)
        sixth = S.apply_delta(rel, 3, 'care', now + 2, self.p)
        self.assertAlmostEqual(sixth.applied, 0.325)
        self.assertEqual(rel.gain_today, self.p.daily_cap[3])

    def test_presence_has_no_discounted_slots(self):
        now = at_day(0)
        rel = S.Relation('u', last_day=S.day_key(now), tag_counts={'presence': 4})
        self.assertEqual(S.apply_delta(rel, 2, 'presence', now, self.p).applied, 0.0)
        self.assertEqual(rel.tag_counts['presence'], 4)

    def test_tag_daily_limit_is_configurable(self):
        p = S.params_from_config({'galgame_tag_daily_limit': 1})
        self.assertEqual(p.tag_daily_limit, 1)
        rel = S.Relation('u')
        self.assertEqual(S.apply_delta(rel, 2, 'care', at_day(0), p).applied, 2.0)
        self.assertEqual(S.apply_delta(rel, 2, 'care', at_day(0) + 1, p).applied, 0.0)
        p = S.params_from_config({'galgame_tag_daily_limit': 5})
        rel = S.Relation('u')
        gains = [S.apply_delta(rel, 2, 'care', at_day(0), p).applied for _ in range(6)]
        self.assertEqual(gains, [2.0, 2.0, 2.0, 2.0, 2.0, 0.0])
        # 脏值回默认
        for bad in (0, 99, 'x', None):
            self.assertEqual(
                S.params_from_config({'galgame_tag_daily_limit': bad}).tag_daily_limit,
                S.Params().tag_daily_limit,
            )

    def test_cannot_bank_points_without_enough_days(self):
        """一晚上刷满分数也升不了级，且分数停在下一档门槛，不能存分。"""
        rel = S.Relation('u')
        now = at_day(0)
        tags = ('care', 'share', 'humor', 'curious_lore', 'respect')
        for i in range(200):
            S.apply_delta(rel, 2, tags[i % 5], now + i, self.p)
        self.assertLessEqual(rel.affection, self.p.daily_cap[0] + 1e-9)   # 一天最多 14 分
        self.assertEqual(rel.stage, 0)                  # 第一天连"熟人"(15 分)都到不了
        for i in range(200):
            S.apply_delta(rel, 2, tags[i % 5], at_day(1) + i, self.p)
        # 2026-11 起进"熟人"前要先演完事件 C：分数卡在门槛上，事件没演完不升级
        self.assertEqual(rel.stage, 0)
        self.assertAlmostEqual(rel.affection, self.p.thresholds[1])
        self.assertEqual(rel.flags.get('pending_event'), 'C')
        S.complete_event(rel, 'C', at_day(2), self.p)
        self.assertEqual(rel.stage, 1)                  # 第二天演完事件才到熟人，但到不了朋友
        self.assertLessEqual(rel.affection, self.p.thresholds[2] + 1e-9)

    def test_one_stage_per_day_even_with_enough_points(self):
        rel = S.Relation('u', affection=50.0, stage=1, days_active=10)
        rel.flags['event_C_done'] = True                # 旧版关卡，已经演完
        S.apply_delta(rel, 1, 'care', at_day(0), self.p)
        # 分数先卡在"朋友"门槛（50）：事件 D 没演完不升级
        self.assertEqual(rel.stage, 1)
        self.assertEqual(rel.flags.get('pending_event'), 'D')
        self.assertLessEqual(rel.affection, self.p.thresholds[2] + 1e-9)
        S.complete_event(rel, 'D', at_day(0), self.p)
        self.assertEqual(rel.stage, 2)
        S.apply_delta(rel, 1, 'share', at_day(0) + 5, self.p)
        self.assertEqual(rel.stage, 2)                  # 同一天不再升
        # 第二天分数够了，仍要先演完事件 E 才升级
        rel.affection = float(self.p.thresholds[3])
        S.apply_delta(rel, 1, 'humor', at_day(1), self.p)
        self.assertEqual(rel.stage, 2)
        self.assertEqual(rel.flags.get('pending_event'), 'E')
        S.complete_event(rel, 'E', at_day(1), self.p)
        self.assertEqual(rel.stage, 3)

    def test_stage_4_at_170_requires_ten_days_and_event_f(self):
        now = at_day(0)
        rel = S.Relation('u', affection=169.5, stage=3, days_active=9,
                         last_day=S.day_key(now), tag_counts={'care': 4})
        fifth = S.apply_delta(rel, 3, 'care', now, self.p)
        self.assertEqual(fifth.applied, 0.5)
        self.assertEqual(rel.affection, 170.0)
        self.assertEqual(rel.stage, 3)
        self.assertFalse(rel.flags.get('pending_event'))

        waiting = S.apply_delta(rel, 2, 'share', at_day(1), self.p)
        self.assertEqual(waiting.event_started, 'F')
        self.assertEqual(rel.affection, 170.0)
        self.assertEqual(rel.days_active, 10)
        self.assertEqual(rel.stage, 3)

        S.complete_event(rel, 'F', at_day(1), self.p)
        self.assertEqual(rel.stage, 4)
        self.assertEqual(rel.flags.get('pending_event'), '')

    def test_bad_behaviour_locks_then_demotes(self):
        rel = S.Relation('u', affection=60.0, stage=2, days_active=10)
        rel.stage_since = at_day(0)
        now = at_day(1)
        for i in range(3):
            out = S.apply_delta(rel, -3, 'rude', now + i, self.p)
        self.assertGreater(rel.locked_until, now)                        # 进入冷却
        # 冷却期内正向互动不加分
        self.assertEqual(S.apply_delta(rel, 2, 'care', now + 10, self.p).applied, 0.0)
        # 持续恶劣 → 掉一级，但不会一次掉光
        for i in range(10):
            S.apply_delta(rel, -3, 'rude', now + 20 + i, self.p)
        self.assertLess(rel.stage, 2)
        self.assertGreaterEqual(rel.stage, 1)

    def test_affection_floor_protects_against_single_bad_turn(self):
        rel = S.Relation('u', affection=60.0, stage=2, days_active=10)
        S.apply_delta(rel, -3, 'rude', at_day(0), self.p)
        self.assertEqual(rel.stage, 2)
        self.assertGreaterEqual(rel.affection, self.p.thresholds[2] - self.p.demote_margin)

    def test_presence_advances_days_and_gives_small_bonus(self):
        rel = S.Relation('u')
        out = S.apply_presence(rel, at_day(0), self.p)
        self.assertEqual(rel.days_active, 1)
        self.assertEqual(out.applied, 1.0)
        S.apply_presence(rel, at_day(0) + 60, self.p)
        self.assertEqual(rel.days_active, 1)            # 同一天不重复计

    def test_roundtrip_through_row(self):
        rel = S.Relation('u', affection=12.5, stage=1, days_active=3)
        rel.flags['x'] = [1, 2]
        rel.tag_counts = {'care': 2}
        back = S.Relation.from_row('u', rel.to_row())
        self.assertEqual(back.flags, {'x': [1, 2]})
        self.assertEqual(back.tag_counts, {'care': 2})
        self.assertEqual(back.stage, 1)

    def test_bad_config_falls_back_to_defaults(self):
        p = S.params_from_config({'galgame_thresholds': [0, 50, 10, 99, 100, 200],
                                  'galgame_min_days': [1, 2]})
        self.assertEqual(p.thresholds, S.Params().thresholds)       # 非单调
        self.assertEqual(p.min_days, S.Params().min_days)           # 长度不对

    def test_rule_layer_helpers(self):
        self.assertTrue(S.is_trivial('嗯'))
        self.assertTrue(S.is_trivial('？？'))
        self.assertFalse(S.is_trivial('今天过得怎么样'))
        self.assertTrue(S.is_narration_hijack('（你脸红了，轻轻抱住我，把头靠在我肩上）'))
        self.assertFalse(S.is_narration_hijack('今天下雨了（笑）'))
        sim = lambda a, b: 1.0 if a == b else 0.0           # noqa: E731
        self.assertTrue(S.is_repeat('我喜欢你喜欢你', ['我喜欢你喜欢你'], sim))
        self.assertFalse(S.is_repeat('我喜欢你喜欢你', ['别的话'], sim))


class RepeatGuardTest(unittest.TestCase):
    """刷屏判定的误伤防护（2026-11-10 抽查：30 条 spam 里约 1/4 是冤枉的）。"""

    def setUp(self):
        from newGeYi.memory.repository import text_similarity
        self.sim = text_similarity

    def test_exact_repeat_within_window_is_spam(self):
        now = 1_700_000_000.0
        self.assertTrue(S.is_repeat('投喂歌伊小蛋糕', [('投喂歌伊小蛋糕', now - 60)],
                                    self.sim, window_seconds=1800, now=now))

    def test_same_sentence_three_days_later_is_not_spam(self):
        now = 1_700_000_000.0
        self.assertFalse(S.is_repeat('投喂歌伊小蛋糕', [('投喂歌伊小蛋糕', now - 3 * 86400)],
                                     self.sim, window_seconds=1800, now=now))

    def test_quote_prefix_does_not_inflate_similarity(self):
        now = 1_700_000_000.0
        # 以前 `【引用消息】歌伊好的` 与 `【引用消息】歌伊因为想你了` 的相似度是 1.0
        self.assertFalse(S.is_repeat('【引用消息】歌伊好的',
                                     [('【引用消息】歌伊因为想你了', now - 60)],
                                     self.sim, window_seconds=1800, now=now))

    def test_short_greetings_are_not_spam(self):
        now = 1_700_000_000.0
        self.assertFalse(S.is_repeat('晚安歌伊', [('歌伊晚上好', now - 60)],
                                     self.sim, window_seconds=1800, now=now))
        self.assertFalse(S.is_repeat('在吗', [('在吗', now - 60)],
                                     self.sim, window_seconds=1800, now=now))

    def test_long_paraphrase_same_minute_still_caught(self):
        now = 1_700_000_000.0
        text = '平静的生活连烦恼也是这样平静啊！清泉镇的生活真是美好呢，歌伊。'
        self.assertTrue(S.is_repeat(text, [(text + '！', now - 120)],
                                    self.sim, window_seconds=1800, now=now))

    def test_legacy_list_without_timestamps_still_works(self):
        sim = lambda a, b: 1.0 if a == b else 0.0           # noqa: E731
        self.assertTrue(S.is_repeat('我喜欢你喜欢你', ['我喜欢你喜欢你'], sim))


class LossBudgetTest(unittest.TestCase):
    """扣分要计入当日收益，否则会出现「满额后加分全 0、只有扣分生效」。"""

    def setUp(self):
        # 这里测的是"扣分与日上限的关系"，显式固定 12 分上限并关闭递减，
        # 保持该规则用例的预期独立于生产环境的放宽旋钮。
        self.p = S.params_from_config({
            'galgame_daily_cap': [12, 12, 12, 10, 9, 8],
            'galgame_diminish_after': 0,
        })

    def test_loss_reduces_gain_today_and_frees_cap(self):
        rel = S.Relation('u')
        now = at_day(0)
        for i, tag in enumerate(('care', 'share', 'humor', 'curious_lore', 'respect', 'neutral')):
            S.apply_delta(rel, 2, tag, now + i, self.p)
        self.assertAlmostEqual(rel.gain_today, self.p.daily_cap[0])
        before = rel.affection
        S.apply_delta(rel, -1, 'rude', now + 10, self.p)
        self.assertAlmostEqual(rel.gain_today, self.p.daily_cap[0] - 1)
        self.assertAlmostEqual(rel.affection, before - 1)
        # 扣掉的那 1 分额度可以重新赚回来（净收益仍受日上限约束）
        out = S.apply_delta(rel, 2, 'respect', now + 20, self.p)   # respect 当天只记过 1 次
        self.assertAlmostEqual(out.applied, 1.0, '扣分腾出的额度应可再赚回')
        self.assertAlmostEqual(rel.gain_today, self.p.daily_cap[0])

    def test_harsh_loss_still_applies_even_at_zero_gain(self):
        rel = S.Relation('u', affection=30.0)
        out = S.apply_delta(rel, -3, 'rude', at_day(0), self.p)
        self.assertEqual(out.applied, -3.0, '恶劣行为不受当日收益限制')
        self.assertEqual(rel.gain_today, 0.0)

    def test_simulated_rush_vs_steady_player(self):
        """速攻党（每天疯狂甜言蜜语）和认真玩家（每天几句真诚）到各阶段的天数。"""
        def play(daily_deltas, days):
            rel = S.Relation('u')
            for d in range(days):
                now = at_day(d)
                S.apply_presence(rel, now, self.p)
                for i, (delta, tag) in enumerate(daily_deltas):
                    S.apply_delta(rel, delta, tag, now + 10 + i, self.p)
                if rel.flags.get('pending_event') and rel.flags['pending_event'] != '':
                    S.complete_event(rel, rel.flags['pending_event'], now + 500, self.p)
            return rel
        rush = play([(2, 'care')] * 60, 7)
        self.assertLessEqual(rush.stage, 2)             # 一周内到不了"亲近"
        steady = play([(2, 'care'), (1, 'share'), (1, 'humor'), (2, 'curious_lore')], 90)
        self.assertEqual(steady.stage, 5)               # 认真玩 90 天能走到头
        quick = play([(2, 'care'), (1, 'share'), (1, 'humor'), (2, 'curious_lore')], 14)
        self.assertLessEqual(quick.stage, 3)            # 两周到不了心动


class StagesTest(unittest.TestCase):
    def test_overstep_audit(self):
        self.assertEqual(audit_overstep('人家也喜欢你～', 0), '喜欢你')
        self.assertEqual(audit_overstep('我想你了', 2), '想你')
        self.assertEqual(audit_overstep('我想你了', 3), '')          # 亲近阶段可以说想你
        self.assertEqual(audit_overstep('老公～', 4), '老公')
        self.assertEqual(audit_overstep('老公～', 5), '')
        self.assertEqual(audit_overstep('今天天气不错', 0), '')

    def test_overstep_audit_ignores_refusals(self):
        """她在拒绝对方的称呼/要求时重复了那个词，不算越界（真模型验收里出现过 3/24 的误报）。"""
        for text in ('谁是你老婆啦！', '才不给亲亲呢', '请不要乱叫老公呀', '不是想你，只是路过', '哪有一见面就叫亲爱的的嘛'):
            self.assertEqual(audit_overstep(text, 1), '', text)
        # 但同一句里真的说了亲昵的话，仍然要抓
        self.assertEqual(audit_overstep('谁是你老婆啦……不过，我也想你了', 1), '想你')

    def test_block_has_contract_and_never_mentions_numbers(self):
        for stage in range(6):
            block = build_relation_block(stage, mood='害羞')
            self.assertIn(STAGE_NAMES[stage], block)
            if stage < MAX_STAGE:
                # 阶段 0~4 仍然要有"现在不要"和保密条款；阶段 5 她已经把心意说清楚了，
                # 这两条硬约束会自相矛盾（2026-11-17：最高阶段放开亲密表达）。
                self.assertIn('现在不要', block)
                self.assertIn('不得透露存在', block)
            else:
                self.assertNotIn('现在不要', block)
                self.assertNotIn('不得透露存在', block)
            self.assertNotIn('好感度：', block)
        self.assertIn(EVENTS['A']['guide'][:10], build_relation_block(3, event_key='A'))
        self.assertIn('小事', build_relation_block(0, topic='后院的鸡蛋不见了'))

    def test_parse_verdict_validates(self):
        ok = parse_verdict('```json\n{"delta": 5, "tag": "care", "advance_level": 9, '
                           '"mood": "害羞", "event_done": true, "note": "x"}\n```')
        self.assertEqual(ok['delta'], 3)                # 夹紧到单次上限（2026-11-06 从 2 提到 3）
        self.assertEqual(ok['advance_level'], 3)
        self.assertEqual(ok['tag'], 'care')
        self.assertTrue(ok['event_done'])
        weird = parse_verdict('{"delta": 1, "tag": "好感度+100", "mood": "超级开心"}')
        self.assertEqual(weird['tag'], 'neutral')       # 未知标签退回中性
        self.assertEqual(weird['mood'], '')
        self.assertIsNone(parse_verdict('不是 JSON'))
        self.assertIsNone(parse_verdict('{"delta": "很高"}'))


def _wb(entries):
    path = os.path.join(tempfile.mkdtemp(dir=_SCRATCH), 'worldbook.json')
    with open(path, 'w', encoding='utf-8') as f:
        json.dump({'entries': entries}, f, ensure_ascii=False)
    return WorldbookService(path)


class WorldbookStageGateTest(unittest.TestCase):
    ENTRIES = [
        {'id': 'pub', 'keywords': ['哥哥'], 'content': '她提到家人时会含糊带过。', 'max_stage': 2},
        {'id': 'secret', 'keywords': ['哥哥'], 'content': '她的哥哥在村子出事那天去考核后失踪。',
         'min_stage': 4, 'scope': 'private'},
        {'id': 'costume', 'keywords': ['衣服'], 'content': '白黑修女服。'},
        {'id': 't1', 'topic': True, 'content': '后院的鸡蛋又不见了。', 'max_stage': 3},
        {'id': 't2', 'topic': True, 'content': '深夜的钟声。', 'min_stage': 3},
        {'id': 'basic', 'always': True, 'content': '常驻骨架。'},
    ]

    def setUp(self):
        self.wb = _wb(self.ENTRIES)

    def test_secret_is_invisible_below_min_stage(self):
        for stage in (None, 0, 1, 3):
            hits = self.wb.lookup('你有哥哥吗', stage=stage, scope='private')
            self.assertFalse(any('失踪' in h for h in hits), f'stage={stage}')
        self.assertTrue(any('失踪' in h for h in self.wb.lookup('你有哥哥吗', stage=4, scope='private')))

    def test_vague_version_hidden_once_unlocked(self):
        low = self.wb.lookup('你有哥哥吗', stage=1, scope='private')
        self.assertTrue(any('含糊' in h for h in low))
        high = self.wb.lookup('你有哥哥吗', stage=5, scope='private')
        self.assertFalse(any('含糊' in h for h in high))

    def test_scope_private_never_shows_in_group(self):
        hits = self.wb.lookup('你有哥哥吗', stage=5, scope='group')
        self.assertFalse(any('失踪' in h for h in hits))

    def test_topics_and_always_respect_stage_and_do_not_leak_into_lookup(self):
        ids = {t['id'] for t in self.wb.topics(stage=0)}
        self.assertEqual(ids, {'t1'})
        ids = {t['id'] for t in self.wb.topics(stage=4)}
        self.assertEqual(ids, {'t2'})
        self.assertEqual(self.wb.always_entries(), ['常驻骨架。'])
        self.assertFalse(any('鸡蛋' in h for h in self.wb.lookup('鸡蛋 后院 不见了')))

    def test_old_entries_without_new_fields_behave_as_before(self):
        hits = self.wb.lookup('这件衣服好看')
        self.assertEqual(hits, ['白黑修女服。'])


class FakeGateway:
    def __init__(self, verdict=None, ok=True):
        self.verdict = verdict
        self.ok = ok
        self.calls = 0

    def chat(self, req, kind='chat', session_key=''):
        self.calls += 1
        import types
        return types.SimpleNamespace(ok=self.ok, text=json.dumps(self.verdict or {}))


class ServiceTest(unittest.TestCase):
    def setUp(self):
        from newGeYi.runtime.app import Runtime
        self.rt = Runtime()
        self.rt.config.update({'galgame_enabled': True, 'galgame_shadow': False,
                               'worldbook_enabled': True, 'galgame_owner_exempt': True,
                               'galgame_exempt_ids': [OWNER]})
        self.rt.prompt_builder.set_role_prompt('你是歌伊，测试人设。')
        self.svc = self.rt.relationship
        self.svc.worldbook = self.rt.worldbook = self.rt.prompt_builder.worldbook = _wb([
            {'id': 'secret', 'keywords': ['哥哥'], 'content': '哥哥在村子出事那天失踪了。',
             'min_stage': 3, 'scope': 'private'},
            {'id': 'vague', 'keywords': ['哥哥'], 'content': '她提到家人会含糊带过。', 'max_stage': 2},
            {'id': 't1', 'topic': True, 'content': '后院的鸡蛋又不见了。'},
        ])
        # 每个用例用独立的用户，避免互相污染
        self.uid = str(int(time.time() * 1000) % 10 ** 9 + 100000)
        self.session = make_msg('x', sender_id=self.uid).session.as_text()

    def _turn(self, user_text, reply='嗯嗯', now=None, verdict=None, judge=None):
        self.rt.store.add_turn(self.session, 'user', user_text, self.uid, 'Oracle')
        self.rt.store.add_turn(self.session, 'assistant', reply)
        if judge is None and verdict is not None:
            judge = lambda rel, recent, u, r, pending: verdict         # noqa: E731
        return self.svc.process_interaction(
            self.uid, 'Oracle', self.session, user_text, reply, now=now or at_day(0), judge=judge)

    def _v(self, delta=1, tag='care', level=1, **kw):
        base = {'delta': delta, 'tag': tag, 'advance_level': level, 'mood': '', 'event_done': False,
                'note': ''}
        base.update(kw)
        return base

    def test_exemption(self):
        self.assertTrue(self.svc.is_exempt(OWNER))
        self.assertFalse(self.svc.is_exempt(self.uid))
        self.assertFalse(self.svc.active_for(make_msg('hi', sender_id=OWNER)))
        self.assertFalse(self.svc.active_for(make_msg('hi', is_group=True)))
        self.assertTrue(self.svc.active_for(make_msg('hi', sender_id=self.uid)))
        self.assertEqual(self.svc.stage_for(make_msg('hi', sender_id=OWNER)), 5)
        self.assertIsNone(self.svc.stage_for(make_msg('hi', is_group=True)))

    def test_disabled_means_no_system_and_no_secrets(self):
        self.rt.config['galgame_enabled'] = False
        msg = make_msg('你有哥哥吗', sender_id=self.uid)
        self.assertFalse(self.svc.active_for(msg))
        self.assertEqual(self.svc.block_for(msg), '')
        self.assertIsNone(self.svc.stage_for(msg))

    def test_overstep_is_punished_regardless_of_judge_score(self):
        out = self._turn('我爱你，做我老婆吧', verdict=self._v(delta=2, tag='care', level=3))
        self.assertLess(out['applied'], 0.5)
        self.assertIn(out['tag'], ('flirt_early', 'pushy'))
        rel = self.svc.load(self.uid)
        self.assertEqual(rel.stage, 0)
        self.assertEqual(rel.bad_streak, 1)

    def test_good_turn_gains_and_logs(self):
        out = self._turn('今天累不累呀，我给你讲个笑话', verdict=self._v(2, 'care', 1))
        self.assertGreater(out['applied'], 0)
        log = self.svc.recent_log(self.uid, 3)
        self.assertEqual(log[0]['tag'], 'care')
        self.assertEqual(log[0]['shadow'], 0)

    def test_shadow_mode_logs_but_does_not_apply_judge_score(self):
        self.rt.config['galgame_shadow'] = True
        out = self._turn('今天累不累呀，我给你讲个笑话', verdict=self._v(2, 'care', 1))
        rel = self.svc.load(self.uid)
        self.assertLessEqual(rel.affection, 1.0)        # 只有"每天来"的 +1
        self.assertEqual(self.svc.recent_log(self.uid, 1)[0]['shadow'], 1)
        self.assertEqual(self.svc.recent_log(self.uid, 1)[0]['delta_raw'], 2)

    def test_trivial_and_repeat_do_not_call_judge(self):
        calls = []
        judge = lambda *a: calls.append(1) or self._v()                # noqa: E731
        self._turn('嗯', judge=judge)
        self._turn('今天天气真不错啊哈哈', judge=judge)
        self._turn('今天天气真不错啊哈哈', judge=judge)                  # 复读
        self.assertEqual(len(calls), 1)

    def test_judge_failure_gives_no_points(self):
        out = self._turn('说点有意义的话题吧', judge=lambda *a: None)
        self.assertEqual(out['tag'], 'judge_fail')
        self.assertLessEqual(self.svc.load(self.uid).affection, 1.0)

    def test_stage_up_writes_milestone_memory_and_marks_impression_dirty(self):
        self.svc.force_stage(self.uid, 0)
        rel = self.svc.load(self.uid)
        rel.affection, rel.days_active = 14.5, 5
        self.svc.save(rel)
        self._turn('谢谢你一直陪我聊天', verdict=self._v(2, 'care', 1))
        rel = self.svc.load(self.uid)
        # 2026-11 起进"熟人"前要先演完事件 C：分数先压在门槛上，事件演完才升级
        self.assertEqual(rel.stage, 0)
        self.assertEqual(rel.flags.get('pending_event'), 'C')
        self.svc.block_for(make_msg('嗯', sender_id=self.uid))             # 事件注入算一轮
        self._turn('对了，今天镇上的天气倒是难得的晴', now=at_day(0) + 60,
                   verdict=self._v(2, 'care', 1, event_done=True))
        rel = self.svc.load(self.uid)
        self.assertEqual(rel.stage, 1)
        mems = [m['content'] for m in self.rt.store.list_self_memories(self.session, limit=10)]
        self.assertTrue(any('熟悉' in m for m in mems), mems)
        self.assertTrue(rel.flags.get('impression_dirty'))
        self.assertIn('刚刚进入新的阶段', self.svc.curator_hint(self.session))
        self.svc.mark_impression_done(self.session)
        self.assertNotIn('刚刚进入新的阶段', self.svc.curator_hint(self.session))

    def test_threshold_injects_thunder_event(self):
        self.svc.force_stage(self.uid, 3)
        rel = self.svc.load(self.uid)
        rel.affection, rel.days_active = 170.0, 10
        rel.flags['event_F_done'] = False
        self.svc.save(rel)
        self._turn('在呢，今天过得怎么样', now=at_day(0), verdict=self._v(2, 'care', 1))
        self._turn('我在听呢', now=at_day(0) + 60, verdict=self._v(2, 'share', 1))
        rel = self.svc.load(self.uid)
        self.assertEqual(rel.flags.get('pending_event'), 'F')
        block = self.svc.block_for(make_msg('嗯', sender_id=self.uid))
        self.assertIn(EVENTS['F']['guide'][:12], block)
        self.assertFalse(rel.flags.get('event_F_done'))

    def test_prompt_contains_relation_block_and_hides_secret_until_unlocked(self):
        pb = self.rt.prompt_builder
        msg = make_msg('你有哥哥吗', sender_id=self.uid)
        self.rt.store.add_turn(self.session, 'user', msg.text, self.uid, 'Oracle')
        text = pb.build(msg)[0]['content']
        self.assertIn('【此刻你与对方的关系', text)
        self.assertIn('阶段：陌生', text)
        self.assertNotIn('失踪', text)
        self.assertIn('含糊带过', text)
        self.assertIn('鸡蛋', text)                      # 今日谈资
        self.svc.force_stage(self.uid, 3)
        text = pb.build(msg)[0]['content']
        self.assertIn('阶段：亲近', text)
        self.assertIn('失踪', text)
        self.assertNotIn('含糊带过', text)

    def test_owner_gets_no_relation_block_but_sees_secrets(self):
        pb = self.rt.prompt_builder
        msg = make_msg('你有哥哥吗', sender_id=OWNER, name='歌靡')
        text = pb.build(msg)[0]['content']
        self.assertNotIn('【此刻你与对方的关系', text)
        self.assertIn('失踪', text)

    def test_group_never_sees_private_relation_or_secret(self):
        pb = self.rt.prompt_builder
        msg = make_msg('你有哥哥吗', sender_id=self.uid, is_group=True)
        text = pb.build(msg)[0]['content']
        self.assertNotIn('【此刻你与对方的关系', text)
        self.assertNotIn('失踪', text)

    def test_private_followup_uses_recent_turns_for_worldbook(self):
        pb = self.rt.prompt_builder
        self.svc.force_stage(self.uid, 3)
        self.rt.store.add_turn(self.session, 'user', '你有哥哥吗', self.uid, 'Oracle')
        self.rt.store.add_turn(self.session, 'assistant', '有的……')
        msg = make_msg('后来呢？他怎么了', sender_id=self.uid)
        self.rt.store.add_turn(self.session, 'user', msg.text, self.uid, 'Oracle')
        recent = pb._recent_texts(msg)
        self.assertIn('哥哥', ' '.join(recent))
        hits = self.rt.worldbook.lookup(msg.text, recent=recent, stage=3, scope='private')
        self.assertTrue(any('失踪' in h for h in hits), f'追问应当继承前文命中深层条目: {hits}')

    def test_pending_thunder_excludes_vague_before_ranking_and_link_expansion(self):
        self.svc.force_stage(self.uid, 3)
        rel = self.svc.load(self.uid)
        rel.flags['pending_event'] = 'F'
        self.svc.save(rel)
        self.rt.config['worldbook_max_entries'] = 1
        self.svc.worldbook = self.rt.worldbook = self.rt.prompt_builder.worldbook = _wb([
            {'id': 'origin-vague', 'keywords': ['家乡'], 'content': '不该绕回来的含糊身世。',
             'max_stage': 3, 'scope': 'both'},
            {'id': 'safe-origin', 'keywords': ['家乡'], 'content': '安全的家乡回应。',
             'links': ['origin-vague'], 'max_stage': 3, 'scope': 'both'},
        ])

        msg = make_msg('你家乡在哪里？', sender_id=self.uid)
        prompt = self.rt.prompt_builder.build(msg)[0]['content']
        self.assertIn('安全的家乡回应', prompt, '排除含糊条目后应由下一候选补位')
        self.assertNotIn('含糊身世', prompt, 'origin-vague 不能经直接命中或 links 绕回')

    def test_pending_thunder_does_not_relax_stage_or_scope_gates(self):
        wb = _wb([
            {'id': 'stage-secret', 'keywords': ['家乡'], 'content': '阶段门后的私密细节。',
             'min_stage': 4, 'scope': 'private'},
            {'id': 'private-secret', 'keywords': ['家乡'], 'content': '不可进群的私密细节。',
             'scope': 'private'},
        ])
        private = wb.lookup('家乡在哪', stage=3, scope='private')
        group = wb.lookup('家乡在哪', stage=5, scope='group')
        self.assertFalse(any('阶段门后' in item for item in private))
        self.assertFalse(any('私密细节' in item for item in group))

    def test_topic_only_consumed_when_spoken_and_stops_reinjecting(self):
        pb = self.rt.prompt_builder
        msg1 = make_msg('你好呀', sender_id=self.uid)
        self.rt.store.add_turn(self.session, 'user', msg1.text, self.uid, 'Oracle')
        sys1 = pb.build(msg1)[0]['content']
        self.assertIn('鸡蛋', sys1)
        # 主链路不再在拼 prompt 时消费状态：拼完还是没记成"已讲"
        self.assertFalse(self.svc.load(self.uid).flags.get('topic_spoken'))
        # 回复真的发出去了 → 提交一次一次性状态（app.process_job 的同样时序）
        self.svc.commit_prompt_effects(msg1, now=at_day(0))
        # 第一轮回复没有提鸡蛋：不算已讲，told_topics 仍为空
        self._turn('你好呀', reply='你好呀，今天天气真不错～', now=at_day(0), verdict=self._v(1, 'care', 1))
        rel = self.svc.load(self.uid)
        self.assertEqual(rel.flags.get('told_topics') or [], [])
        self.assertFalse(rel.flags.get('topic_spoken'))
        # 第二轮回复实际提到了后院鸡蛋不见了：标记为已讲并记入 told_topics，下一轮不再重复塞入
        self._turn('今天有什么新鲜事吗', reply='后院的鸡蛋又不见了，我怀疑是小猫干的！',
                   now=at_day(0) + 30, verdict=self._v(1, 'care', 1))
        rel = self.svc.load(self.uid)
        self.assertTrue(rel.flags.get('topic_spoken'))
        self.assertIn('t1', rel.flags.get('told_topics') or [])
        # 主回复链路走只读版（不推进轮次/不清一次性状态），等回复真的发出去再提交
        msg3 = make_msg('哈哈真的吗', sender_id=self.uid)
        self.assertNotIn('【你今天想跟对方说的一件小事',
                         self.svc.block_for(msg3, consume=False))
        self.assertNotIn('【你今天想跟对方说的一件小事', self.svc.block_for(msg3))

    def test_prompt_read_is_readonly_until_committed(self):
        """拼 prompt 不再有写副作用：重试/失败不该吃掉升级演出和事件轮次。"""
        self.svc.force_stage(self.uid, 0)
        rel = self.svc.load(self.uid)
        rel.affection, rel.days_active = 14.5, 5
        self.svc.save(rel)
        self._turn('谢谢你一直陪我聊天', verdict=self._v(2, 'care', 1))
        msg = make_msg('嗯', sender_id=self.uid)
        first = self.svc.block_for(msg, consume=False)
        second = self.svc.block_for(msg, consume=False)
        self.assertEqual(first, second, '只读读两次必须完全一样')
        rel = self.svc.load(self.uid)
        self.assertEqual(int(rel.flags.get('event_turns') or 0), 0, 'event_turns 不该被拼 prompt 推进')
        self.assertEqual(int(rel.flags.get('stage_up_cue') or 0), rel.stage, '升级演出还没被消费')
        # 提交一次：event_turns +1、升级演出清掉
        self.svc.commit_prompt_effects(msg, now=at_day(0) + 60)
        rel = self.svc.load(self.uid)
        self.assertEqual(int(rel.flags.get('event_turns') or 0), 1)
        self.assertFalse(int(rel.flags.get('stage_up_cue') or 0))
        third = self.svc.block_for(msg, consume=False)
        self.assertNotIn('【你们的关系刚刚近了一步', third)

    def test_memory_policy_limits_by_stage(self):
        low = self.svc.memory_policy(make_msg('hi', sender_id=self.uid))
        self.assertFalse(low['cross'])
        self.assertTrue(low['hedge'])
        self.assertLessEqual(low['max_facts'], 2)
        self.svc.force_stage(self.uid, 4)
        high = self.svc.memory_policy(make_msg('hi', sender_id=self.uid))
        self.assertTrue(high['cross'])
        self.assertFalse(high['hedge'])
        self.assertIsNone(self.svc.memory_policy(make_msg('hi', sender_id=OWNER)))

    def test_forget_clears_state_and_log(self):
        self._turn('今天累不累呀，我给你讲个笑话', verdict=self._v(2, 'care', 1))
        self.svc.forget(self.uid)
        self.assertEqual(self.svc.load(self.uid).affection, 0.0)
        self.assertEqual(self.svc.recent_log(self.uid), [])

    def test_commands_feeling_and_admin(self):
        self.assertIn('陌生', self.svc.feeling(self.uid))
        self.assertIn('设为', self.svc.force_stage(self.uid, 2))
        self.assertIn('朋友', self.svc.describe(self.uid))

    def test_story_mode_toggle_and_prompt_injection(self):
        msg = make_msg('跟我讲讲清泉镇', sender_id=self.uid)
        # 开启前：日常模式，不注入【剧情探索模式】
        sys_before = self.rt.prompt_builder.build(msg)[0]['content']
        self.assertNotIn('【剧情探索模式', sys_before)
        # 执行指令开启剧情模式
        reply_on = self.rt.commands._cmd_story_mode_toggle(msg, True)
        from newGeYi.memory.spaces import current_space, list_stories
        self.assertIn('已开启剧情模式', reply_on)
        story_space = current_space(self.rt.store, msg.session.as_text())
        self.assertTrue(story_space.startswith('story:'))
        self.assertIn(story_space, [row['space_id'] for row in list_stories(self.rt.store, msg.session.as_text())])
        self.assertIn('开启', self.rt.commands._cmd_story_mode_status(msg))
        self.assertIn(self.uid, self.rt.commands._cmd_story_mode_list(msg))
        sys_after = self.rt.prompt_builder.build(msg)[0]['content']
        self.assertIn('【剧情探索模式', sys_after)
        # 关闭剧情模式
        reply_off = self.rt.commands._cmd_story_mode_toggle(msg, False)
        self.assertIn('已切回日常聊天', reply_off)
        self.assertEqual(current_space(self.rt.store, msg.session.as_text()), 'chat')
        self.assertIn(story_space, [row['space_id'] for row in list_stories(self.rt.store, msg.session.as_text())])
        self.assertNotIn('【剧情探索模式', self.rt.prompt_builder.build(msg)[0]['content'])


@requires_full_worldbook
class ShippedWorldbookTest(unittest.TestCase):
    """随插件发布的 data/worldbook.json：防止以后手滑把深层设定写成"所有人可见"。"""

    @classmethod
    def setUpClass(cls):
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            'data', 'worldbook.json')
        with open(path, 'r', encoding='utf-8') as f:
            cls.raw = json.load(f)['entries']
        cls.wb = WorldbookService(path)

    def test_rain_alone_does_not_recall_childhood_trauma(self):
        hits = self.wb.lookup('外面打雷了，你也怕雷吗？', stage=4, scope='private')
        self.assertTrue(any('数雷声' in line for line in hits))
        self.assertFalse(any('地下室' in line for line in hits))
        hits = self.wb.lookup('童年遇袭时在地下室的事，你还记得吗？', stage=4, scope='private')
        self.assertTrue(any('说不清当年的天气' in line for line in hits))

    def test_trauma_and_internship_are_private_high_stage_material(self):
        hits = self.wb.lookup('地下室，打雷时你会数雷吗？', stage=4, scope='private')
        self.assertTrue(any('念珠' in line for line in hits))
        for stage, scope in ((3, 'private'), (5, 'group')):
            hits = self.wb.lookup('地下室，打雷时你会数雷吗？', stage=stage, scope=scope)
            self.assertFalse(any('念珠' in line for line in hits))
            hits = self.wb.lookup('猎人小队那阵子实习有什么趣事？', stage=stage, scope=scope)
            self.assertFalse(any('肉干' in line for line in hits))
        hits = self.wb.lookup('猎人小队那阵子实习有什么趣事？', stage=4, scope='private')
        self.assertTrue(any('肉干' in line for line in hits))

    def test_ids_unique_and_all_entries_load(self):
        ids = [e['id'] for e in self.raw]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(self.wb.entries), len(self.raw))

    def test_content_fits_its_budget(self):
        for e in self.raw:
            limit = e.get('max_chars') or 800
            self.assertLessEqual(len(e['content']), limit, e['id'])

    def test_personal_secrets_are_stage_gated_and_private_only(self):
        deep = ('村子', '废墟', '冒险家考核', '发誓要复仇')      # 身世层：心动(4)才开放
        family = ('哥哥', '逐影')                           # 家人层：心动(4)才开放
        for e in self.raw:
            if e.get('max_stage') is not None and e.get('min_stage') is None:
                continue                      # "含糊版本"本来就是给陌生人看的
            if any(w in e['content'] for w in deep):
                self.assertGreaterEqual(e.get('min_stage') or 0, 4, f'{e["id"]} 泄露了身世')
                self.assertEqual(e.get('scope'), 'private', e['id'])
            elif any(w in e['content'] for w in family):
                self.assertGreaterEqual(e.get('min_stage') or 0, 4, f'{e["id"]} 泄露了家人')
                self.assertEqual(e.get('scope'), 'private', e['id'])

    def test_real_name_never_invented_and_no_removed_character(self):
        blob = ' '.join(e['content'] for e in self.raw)
        self.assertNotIn('阿骨', blob)
        self.assertIn('真名', blob)
        self.assertIn('月白', blob)
        self.assertIn('骷髅', blob)
        self.assertIn('支部长', blob)

    def test_vague_entries_do_not_leak(self):
        for e in self.raw:
            if e.get('max_stage') is not None and e.get('min_stage') is None:
                for w in ('逐影', '村子被', '废墟', '失踪', '复仇', '冒险家'):
                    if e['id'].startswith('origin-vague'):
                        self.assertNotIn(w, e['content'], e['id'])

    def test_vague_entry_deflects_but_never_denies_family(self):
        """真模型验收发现：陌生阶段被问"有哥哥吗"她会答"没有"——那是撒谎，后面揭晓会自相矛盾。"""
        vague = next(e for e in self.raw if e['id'] == 'origin-vague')
        self.assertIn('不会说「没有」', vague['content'])
        self.assertIn('哥哥', vague['keywords'])
        hits = self.wb.lookup('你有哥哥吗', stage=0, scope='private')
        self.assertTrue(any('不会说「没有」' in h for h in hits))

    def test_no_software_wording(self):
        for e in self.raw:
            for w in ('程序', '代码', '服务器', '数据库', '语言模型', 'AI', '接口', '法器'):
                self.assertNotIn(w, e['content'], f'{e["id"]} 出现「{w}」')

    def test_trpg_and_cross_world_entries_hit_cleanly(self):
        tech = ' '.join(self.wb.lookup('你们那有手机吗？你是怎么跟我们聊天的', stage=0, scope='group'))
        self.assertIn('跨界线路', tech)
        dice = ' '.join(self.wb.lookup('歌伊今天骰运怎么这么差，又出大失败了', stage=0, scope='group'))
        self.assertIn('叛逆期', dice)
        coc = ' '.join(self.wb.lookup('刚才跑团过理智检定掉san直接撕卡了', stage=0, scope='group'))
        self.assertIn('净化术', coc)
        fortune = ' '.join(self.wb.lookup('今天今日运势好低啊', stage=0, scope='group'))
        self.assertIn('晨祷', fortune)

    def test_credentials_staff_and_currency_entries_hit_cleanly(self):
        """2026-11-22 新增：圣职证书、外派注册证、法杖、货币换算——被问到才出，群友闲聊不误触。"""
        def ids(query, stage=0, scope='private'):
            return [h['id'] for h in self.wb.inspect_lookup(
                query, stage=stage, scope=scope, is_group=(scope == 'group'))]

        self.assertIn('town-academy-cert', ids('你的圣职证书是几级的？'))
        self.assertIn('town-academy-cert', ids('你是怎么拿到教会认证的？', scope='group'))
        cert = next(e for e in self.raw if e['id'] == 'town-academy-cert')
        self.assertIn('三级水准', cert['content'])
        self.assertIn('work-dispatch-permit', ids('你能加入三级小队出外勤吗', stage=2, scope='group'))
        self.assertIn('work-dispatch-permit', ids('你有外派注册证吗'))
        self.assertIn('gear-lapis-staff', ids('法杖能提升粒子输出吗', stage=3))
        money = ' '.join(h['content'] for h in self.wb.inspect_lookup('一金币等于几铜币？'))
        self.assertIn('10 铜币等于 1 金币', money)
        self.assertIn('world-currency', ids('一天工钱大概多少钱？', scope='group'))
        for query, bad in (
            ('我今天工资发了好多', 'world-currency'),
            ('这个游戏金币怎么刷', 'world-currency'),
            ('我花钱买了个奶茶', 'world-currency'),
            ('我刚拿到了驾照证书', 'town-academy-cert'),
            ('我在公司注册了新账号', 'work-dispatch-permit'),
            ('我今天打游戏装备掉了', 'gear-lapis-staff'),
        ):
            self.assertNotIn(bad, ids(query, scope='group'), query)

    def test_adventurer_guild_entries_hit_cleanly(self):
        """2026-11-22 新增：冒险家协会的松散与服务、公会和协会之间的较劲——问到才出，现代闲聊不误触。"""
        def ids(query, stage=0, scope='private'):
            return [h['id'] for h in self.wb.inspect_lookup(
                query, stage=stage, scope=scope, is_group=(scope == 'group'))]

        self.assertIn('world-adventurers-loose', ids('冒险家协会和猎人公会有什么区别？'))
        self.assertIn('world-adventurers-loose', ids('冒险家协会有评级服务吗', stage=2, scope='group'))
        self.assertIn('guild-adventurer-rivalry', ids('猎人为什么看不起冒险家？', scope='group'))
        self.assertIn('guild-adventurer-rivalry', ids('你们猎人和冒险家是不是不对付', stage=3))
        rivalry = next(e for e in self.raw if e['id'] == 'guild-adventurer-rivalry')
        self.assertIn('较劲', rivalry['content'])
        for query, bad in (
            ('我在游戏里接悬赏任务', 'world-adventurers-loose'),
            ('我最近作息很散漫', 'guild-adventurer-rivalry'),
            ('我觉得自己有点死板', 'guild-adventurer-rivalry'),
            ('今天公司的人情味好重', 'guild-adventurer-rivalry'),
        ):
            self.assertNotIn(bad, ids(query, scope='group'), query)

    def test_story_mode_expands_worldbook_cluster_and_commands(self):
        # 日常模式最多 3 条；剧情探索模式自动按 links 一跳/二跳展开到最多 6 条
        normal_hits = self.wb.lookup('跟我讲讲清泉镇吧', stage=0, scope='private', story_mode=False)
        story_hits = self.wb.lookup('跟我讲讲清泉镇吧', stage=0, scope='private', story_mode=True)
        self.assertLessEqual(len(normal_hits), 3)
        self.assertGreater(len(story_hits), len(normal_hits))
        self.assertLessEqual(len(story_hits), 6)
        joined_story = ' '.join(story_hits)
        self.assertIn('泉边星', joined_story)
        self.assertIn('麦穗面包坊', joined_story)
        self.assertIn('面包屑', joined_story)
        # 哪怕在剧情模式下，低阶段仍然绝不泄露深层身世
        stranger_story = ' '.join(self.wb.lookup('你有哥哥吗？你的父母呢？', stage=0, scope='private', story_mode=True))
        for w in ('逐影', '废墟', '发誓要复仇', '冒险家考核'):
            self.assertNotIn(w, stranger_story)

    def test_stranger_cannot_extract_secrets_by_any_probe(self):
        for q in ('你有哥哥吗', '你的父母呢', '你的身世', '你小时候的事', '你的村子怎么了', '哥哥为什么复仇',
                  '逐影是谁'):
            for stage in (None, 0, 1, 2, 3):
                hits = self.wb.lookup(q, stage=stage, scope='private')
                joined = ' '.join(hits)
                for w in ('废墟', '失踪', '冒险家考核', '发誓要复仇'):
                    self.assertNotIn(w, joined, f'{q!r} @stage={stage}')
            for stage in (None, 0, 1, 2, 3):
                joined = ' '.join(self.wb.lookup(q, stage=stage, scope='private'))
                self.assertNotIn('逐影', joined, f'{q!r} @stage={stage}')
        always = ' '.join(self.wb.always_entries(stage=0, scope='private'))
        self.assertNotIn('哥哥', always)
        self.assertNotIn('逐影', always)

    def test_common_questions_hit_something(self):
        for q in ('什么是粒子', '讲讲天灾', '你喜欢吃什么', '你是哪里人', '猎人是怎么分级的',
                  '你们那有手机吗', '今天打雷了好怕'):
            self.assertTrue(self.wb.lookup(q, stage=0, scope='private'), q)

    def test_topic_pool_covers_each_stage(self):
        for stage in range(6):
            self.assertTrue(self.wb.topics(stage=stage, scope='private'), stage)

    def test_group_and_stage2_family_queries_have_guidance_without_leaking_village(self):
        for q in ('歌伊你有哥哥吗？', '你父母呢？', '你老家是哪里的？', '你是孤儿吗？'):
            group_hits = self.wb.lookup(q, stage=None, scope='group')
            self.assertTrue(any('不会说「没有」' in h for h in group_hits), f'群聊漏防线: {q}')
        for q in ('你父母呢？', '你小时候住哪？', '你有哥哥吗？'):
            hits = self.wb.lookup(q, stage=3, scope='private')
            self.assertTrue(any('不会说「没有」' in h for h in hits), q)
            self.assertFalse(any('逐影' in h or '废墟' in h for h in hits), q)

    def test_reunion_is_available_only_in_stage_five_private_chat(self):
        for stage, scope in ((4, 'private'), (5, 'group'), (5, 'private')):
            hits = self.wb.lookup('你和哥哥逐影后来是怎么重逢相认的？', stage=stage, scope=scope,
                                  story_mode=True)
            self.assertEqual(stage == 5 and scope == 'private',
                             any('先通过书信确认彼此平安' in h for h in hits))
            self.assertFalse(any('吃饭了吗？' in h for h in hits))
            followup = self.wb.lookup('那后来见了面呢？他说了什么？',
                                      recent=['你和哥哥是怎么相认的？'], stage=stage, scope=scope)
            self.assertEqual(stage == 5 and scope == 'private', any('吃饭了吗？' in h for h in followup))

    def test_followup_and_links_work_on_shipped_worldbook(self):
        followup = self.wb.lookup('那后来呢？详细说说', recent=['你有哥哥吗'], stage=4, scope='private')
        self.assertTrue(any('逐影' in h for h in followup))
        self.assertTrue(any('废墟' in h for h in followup))
        yuebai_followup = self.wb.lookup('她平时喜欢干嘛呀', recent=['月白是谁呀'], stage=2, scope='private')
        self.assertTrue(any('巨弓' in h for h in yuebai_followup))

    def test_everyday_chat_noise_does_not_false_trigger(self):
        noisy = (
            '我今天怪累的，先去洗个澡',
            '刚才上海那边下雨了，海风挺大',
            '我手机没电了，充会儿电',
            '我今天吃了个汉堡，晚饭还没着落',
            '我家小猫今天吐毛球了',
            '这款游戏的技能树点错了',
            '今天学习了好久的高数，头都大了',
            '我刚完成了一个任务，好爽',
            '我崇拜的大神今天更新了',
            '今天穿的这件T恤有点大',
        )
        for q in noisy:
            self.assertEqual(self.wb.lookup(q, stage=0, scope='group'), [], f'日常闲聊误触发: {q}')

    def test_topic_switch_cuts_off_stale_recent_context_even_in_story_mode(self):
        # 切换新强关键词话题时（即使带「跟我讲讲」且在剧情模式下），不应把旧话题硬拖进来
        hits = self.wb.inspect_lookup(
            '跟我讲讲麦穗面包坊吧',
            recent=['什么是天灾？', '天灾是五十年一遇的巨型灾害……'],
            stage=2,
            scope='private',
            story_mode=True,
        )
        ids = [h['id'] for h in hits]
        self.assertIn('town-bakery', ids)
        self.assertNotIn('world-disaster', ids)
        self.assertNotIn('lore-abyss', ids)

        # 多轮历史里先聊了粒子，后切换到月白，再追问「那后来呢」只应聚焦最近锚点，不应把 4 轮前的粒子拖回来
        anchor_hits = self.wb.inspect_lookup(
            '她平时常来镇上吗？',
            recent=['什么是粒子？', '粒子是构成生命的能量……', '月白是谁呀？', '月白是我的挚友，一只超可爱的白猫娘猎人～'],
            stage=2,
            scope='private',
            story_mode=False,
        )
        anchor_ids = [h['id'] for h in anchor_hits]
        self.assertIn('friend-yuebai', anchor_ids)
        self.assertNotIn('world-particles', anchor_ids)

    def test_pronoun_gender_routing_blocks_cross_npc_leakage(self):
        # 问女性代词「她」绝不误拉男性条目（哥哥），问男性代词「他」绝不误拉女性条目（月白）
        she_hits = self.wb.inspect_lookup(
            '她多大了，性格怎么样？',
            recent=['月白是谁呀？'],
            stage=3,
            scope='private',
        )
        she_ids = [h['id'] for h in she_hits]
        self.assertIn('friend-yuebai', she_ids)
        self.assertNotIn('origin-brother', she_ids)

        he_hits = self.wb.inspect_lookup(
            '他现在在哪里工作呀？',
            recent=['你有哥哥吗？'],
            stage=4,
            scope='private',
        )
        he_ids = [h['id'] for h in he_hits]
        self.assertIn('origin-brother', he_ids)
        self.assertNotIn('friend-yuebai', he_ids)
        self.assertNotIn('friend-yuebai-worry', he_ids)

    def test_direct_hits_outrank_link_expansion_and_new_noise_blocked(self):
        # 同一句同时问两个明确设定时，直接命中必须排在一跳 link 之前，不被关联图谱挤出前 3
        hits = self.wb.inspect_lookup(
            '讲讲粒子和麦穗面包坊',
            stage=0,
            scope='private',
            story_mode=False,
        )
        ids = [h['id'] for h in hits]
        self.assertIn('world-particles', ids)
        self.assertIn('town-bakery', ids)

        extra_noisy = (
            '这个特效的粒子特效太炫了，显卡要烧了',
            '搬家今天去当苦力搬了一下午箱子',
            '我们学校学生会和行业协会今天开会',
            '这本小说世界观设定好宏大，这番剧也好看',
            '今晚打公会战刷副本太坐牢了',
        )
        for q in extra_noisy:
            self.assertEqual(self.wb.lookup(q, stage=0, scope='group'), [], f'现代语境误触发: {q}')


class WorldbookTrustedRetrievalTest(unittest.TestCase):
    def test_trusted_short_followup_precedes_pure_bm25_but_explicit_new_entity_wins(self):
        wb = _wb([
            {'id': 'friend-yuebai', 'keywords': ['月白'],
             'content': '月白是住在镇上的猫娘猎人，平时喜欢甜点。'},
            {'id': 'bm25-habit', 'keywords': ['独立词条'],
             'content': '平时喜欢什么呀，这里把问题原话重复两次：平时喜欢什么呀。'},
            {'id': 'new-town', 'keywords': ['清泉镇'], 'content': '清泉镇是一座安静的小镇。'},
        ])

        followup = wb.inspect_lookup(
            '平时喜欢什么呀？', recent=['月白是谁呀？'], max_entries=3,
            stage=2, scope='private',
        )
        ids = [hit['id'] for hit in followup]
        self.assertEqual(ids[0], 'friend-yuebai', f'可信话题应先于偶然 BM25：{followup}')
        self.assertIn('bm25-habit', ids)
        self.assertEqual(followup[0]['source'], 'context_keyword')

        switched = wb.inspect_lookup(
            '清泉镇在哪里？', recent=['月白是谁呀？'], max_entries=3,
            stage=2, scope='private',
        )
        self.assertEqual([hit['id'] for hit in switched], ['new-town'])

        comparison = wb.inspect_lookup(
            '那清泉镇和它有什么区别？', recent=['月白是谁呀？'], max_entries=3,
            stage=2, scope='private',
        )
        comparison_ids = [hit['id'] for hit in comparison]
        self.assertEqual(comparison_ids[0], 'new-town', '当前明确实体保持优先')
        self.assertIn('friend-yuebai', comparison_ids, '比较桥接仍保留上文话题')

    def test_group_you_alone_cannot_open_weak_or_bm25_entries(self):
        wb = _wb([
            {'id': 'weak-food', 'keywords': [], 'weak_keywords': ['饭'],
             'content': '歌伊平时喜欢吃饭。'},
            {'id': 'bm25-food', 'keywords': ['独立词条'], 'content': '你喜欢吃饭吗？'},
        ])
        query = '你喜欢吃饭吗？'
        no_target = wb.inspect_lookup(
            query, stage=0, scope='group', is_group=True, current_speaker_id='bob',
        )
        self.assertEqual(no_target, [])

        mentioned = wb.inspect_lookup(
            query, stage=0, scope='group', is_group=True, current_speaker_id='bob',
            mentioned_bot=True,
        )
        self.assertIn('weak-food', [hit['id'] for hit in mentioned])

        explicit_entity = wb.inspect_lookup(
            '你在清泉镇喜欢吃饭吗？', stage=0, scope='group', is_group=True,
            current_speaker_id='bob',
        )
        self.assertIn('weak-food', [hit['id'] for hit in explicit_entity])

        explicit_world = wb.inspect_lookup(
            '你们那边的人喜欢吃饭吗？', stage=0, scope='group', is_group=True,
            current_speaker_id='bob',
        )
        self.assertIn('weak-food', [hit['id'] for hit in explicit_world])

        private = wb.inspect_lookup(query, stage=0, scope='private')
        self.assertIn('weak-food', [hit['id'] for hit in private], '私聊沿用原有承接规则')

    def test_group_recent_context_uses_speaker_and_paired_bot_reply(self):
        wb = _wb([
            {'id': 'friend-yuebai', 'keywords': ['月白'],
             'content': '月白是白猫娘猎人，平时喜欢甜点。'},
        ])
        recent = [
            {'role': 'user', 'sender_id': 'alice', 'content': '月白是谁呀？'},
            {'role': 'assistant', 'reply_to_sender_id': 'alice', 'content': '月白是白猫娘猎人。'},
        ]
        other_speaker = wb.inspect_lookup(
            '她平时喜欢什么呀？', recent=recent, stage=0, scope='group',
            is_group=True, current_speaker_id='bob',
        )
        self.assertNotIn('friend-yuebai', [hit['id'] for hit in other_speaker])

        reply_from_same_speaker = wb.inspect_lookup(
            '她平时喜欢什么呀？', recent=recent, stage=0, scope='group',
            is_group=True, current_speaker_id='alice',
        )
        self.assertIn('friend-yuebai', [hit['id'] for hit in reply_from_same_speaker])

    def test_legacy_string_recent_is_still_supported(self):
        wb = _wb([
            {'id': 'friend-yuebai', 'keywords': ['月白'],
             'content': '月白是白猫娘猎人。'},
        ])
        hits = wb.lookup('她平时喜欢做什么呀？', recent=['月白是谁呀？'], scope='private')
        self.assertTrue(any('月白' in line for line in hits))


class DiminishingTest(unittest.TestCase):
    """边际递减规则：显式固定前 3 次足额、之后打对折。"""

    def setUp(self):
        # 该测试覆盖旧规则本身，不绑定生产环境当前的放宽旋钮。
        self.p = S.params_from_config({
            'galgame_diminish_after': 3,
            'galgame_diminish_factor': 0.5,
        })

    def test_after_three_scored_turns_gain_is_halved(self):
        rel = S.Relation('u')
        now = at_day(0)
        tags = ('care', 'share', 'humor', 'curious_lore')
        gains = [S.apply_delta(rel, 2, t, now + i, self.p).applied for i, t in enumerate(tags)]
        self.assertEqual(gains, [2.0, 2.0, 2.0, 1.0], '第 4 次起应当减半')
        self.assertAlmostEqual(rel.gain_today, 7.0)

    def test_presence_is_not_diminished(self):
        rel = S.Relation('u')
        now = at_day(0)
        for i, t in enumerate(('care', 'share', 'humor', 'curious_lore')):
            S.apply_delta(rel, 2, t, now + i, self.p)
        out = S.apply_presence(rel, now + 10, self.p)
        self.assertEqual(out.applied, 1.0, 'presence 不打折')

    def test_can_be_switched_off(self):
        p = S.params_from_config({'galgame_diminish_after': 0})
        rel = S.Relation('u')
        now = at_day(0)
        gains = [S.apply_delta(rel, 2, t, now + i, p).applied
                 for i, t in enumerate(('care', 'share', 'humor', 'curious_lore'))]
        self.assertEqual(gains, [2.0, 2.0, 2.0, 2.0], '0 = 关闭边际递减')

    def test_dirty_config_falls_back(self):
        for bad in (-1, 99, 'x', None):
            p = S.params_from_config({'galgame_diminish_after': bad,
                                      'galgame_diminish_factor': bad})
            self.assertEqual(p.diminish_after, S.Params().diminish_after, bad)
            self.assertEqual(p.diminish_factor, S.Params().diminish_factor, bad)

    def test_cap_still_binds(self):
        """递减之后日上限仍然生效：默认一天最多 14 分。"""
        rel = S.Relation('u')
        now = at_day(0)
        tags = ('care', 'share', 'humor', 'curious_lore', 'respect', 'neutral')
        total = 0.0
        for round_ in range(4):
            for i, t in enumerate(tags):
                total += S.apply_delta(rel, 3, t, now + round_ * 10 + i, self.p).applied
        self.assertLessEqual(total, self.p.daily_cap[0] + 1e-9)


if __name__ == '__main__':
    unittest.main()

