# -*- encoding: utf-8 -*-
"""私聊主动搭话的 2026-11-21 口径 + 升段剧情的端到端（离线）。

骰主要求：
  1. 只有心动（4）和特别的人（5）偶尔主动找人：心动约 3 天一次、特别的人约 2 天一次；
  2. 好感第一次触及下一档门槛（升段事件挂起）30 分钟后，主动发起第一次升段剧情尝试；
  3. 确认升段剧情（C/D/E/F/B）能正常跑。
核心回归：候选人从数据库发现，不再依赖「插件启动后说过话的人」的缓存（重载就清空）。
"""
from __future__ import annotations

import os
import tempfile
import time
import types
import unittest

os.environ.setdefault('GEYI_DATA_DIR', tempfile.mkdtemp(prefix='geyi_pa_events_'))

from newGeYi.models import IncomingMessage, SessionKey  # noqa: E402
from newGeYi.relationship.service import RelationshipService  # noqa: E402
from newGeYi.relationship.stages import (  # noqa: E402
    EVENT_OPENERS, EVENTS, MAX_STAGE, STAGE_NAMES, audit_overstep)
from newGeYi.relationship.state import params_from_config  # noqa: E402
from newGeYi.routing import private_active as pa  # noqa: E402
from newGeYi.routing.private_active import (  # noqa: E402
    GENERIC_TEMPLATES, KEY_BUSY, KEY_COLD, KEY_CONSENT, KEY_SEEN, KEY_SEND,
    PrivateActivePlanner, PrivateActiveService)
from newGeYi.storage.database import SQLiteStore  # noqa: E402

HOUR = 3600.0
DAY = 86400.0
UID = '1000000002'
BOT = '53da3460cc454e12667452872284f47d'
SESSION = f'{BOT}:qq:onebot:private:-:{UID}'
# 本地时间 2026-05-06 中午 12 点：避开安静时段（23:00–08:00），判定与机器时区无关
NOON = time.mktime((2026, 5, 6, 12, 0, 0, 0, 0, -1))

# 升段事件 → 它的目标阶段（stages 里 event_stages 的反向表）
EVENT_TARGET = {'C': 1, 'D': 2, 'E': 3, 'F': 4, 'B': 5}


class FakeStore:
    def __init__(self, settings=None):
        self.settings = dict(settings or {})

    def get_setting(self, key, default=None):
        value = self.settings.get(key)
        return default if value is None else value

    def set_setting(self, key, value):
        self.settings[key] = str(value)


def planner(config=None, settings=None):
    cfg = {'private_active_enabled': True}
    cfg.update(config or {})
    store = FakeStore(settings)
    return PrivateActivePlanner(store, cfg, None), store


def event_state(**kw):
    state = {'stage': 3, 'pending_event': 'F', 'event_turns': 0, 'event_started_at': NOON,
             'event_attempts': 0, 'event_last_at': 0.0, 'exempt': False, 'locked': False}
    state.update(kw)
    return state


# ==================== 阶段规则、默认同意、按阶段的间隔 ====================

class StageRulesTest(unittest.TestCase):
    def decide(self, p, stage, now, silence=100 * HOUR, **kw):
        return p.decide(SESSION, UID, 'chat', stage, now=now, silence=silence, **kw)

    def test_only_heart_flutter_and_above_are_contacted_by_default(self):
        p, _ = planner()
        self.assertEqual(4, p.min_stage())
        for stage in (1, 2, 3):
            self.assertEqual((None, 'stage_low', ''), self.decide(p, stage, NOON), stage)
        for stage in (4, 5):
            self.assertIsNotNone(self.decide(p, stage, NOON)[0], stage)

    def test_the_minimum_stage_is_configurable(self):
        p, _ = planner({'private_active_min_stage': 5})
        self.assertEqual('stage_low', self.decide(p, 4, NOON)[1])
        self.assertIsNotNone(self.decide(p, 5, NOON)[0])

    def test_consent_defaults_to_allowed_and_can_be_withdrawn(self):
        p, store = planner()
        self.assertTrue(p.has_consent(SESSION, 4))                                  # 以前心动及以上要先发「允许主动私聊」
        store.set_setting(KEY_CONSENT + SESSION, '0')
        self.assertTrue(not p.has_consent(SESSION, 5))
        self.assertEqual('consent', self.decide(p, 5, NOON)[1])
        store.set_setting(KEY_CONSENT + SESSION, '1')
        self.assertTrue(p.has_consent(SESSION, 5))

    def test_heart_flutter_every_three_days_special_person_every_two(self):
        for stage, hours_ok in ((4, 72), (5, 48)):
            p, store = planner()
            store.set_setting(KEY_SEND + SESSION, int(NOON))
            just_before = NOON + (hours_ok - 24) * HOUR       # 差一天不到间隔（仍落在中午，避开安静时段）
            self.assertEqual('active_interval', self.decide(p, stage, just_before)[1], stage)
            self.assertIsNotNone(self.decide(p, stage, NOON + hours_ok * HOUR)[0], stage)

    def test_intervals_are_configurable(self):
        p, store = planner({'private_active_interval_hours_stage4': 24})
        store.set_setting(KEY_SEND + SESSION, int(NOON))
        self.assertIsNotNone(self.decide(p, 4, NOON + DAY)[0])

    def test_rolling_two_per_week_cap_is_gone_so_stage5_really_gets_every_two_days(self):
        p, store = planner()
        store.set_setting(pa.KEY_HISTORY + SESSION, ','.join(str(int(NOON - k * 2 * DAY)) for k in (1, 2, 3)))
        store.set_setting(KEY_SEND + SESSION, int(NOON - 2 * DAY))
        self.assertIsNotNone(self.decide(p, 5, NOON)[0])           # 近 7 天已发 3 次，但距上次满 2 天

    def test_no_memory_falls_back_to_generic_openers_for_high_stages_only(self):
        p, _ = planner()
        for stage in (4, 5):
            number, text, hook = self.decide(p, stage, NOON)
            self.assertEqual((6, ''), (number, hook))
            self.assertIn(text, GENERIC_TEMPLATES[stage])
        low, _ = planner({'private_active_min_stage': 1})
        self.assertEqual('no_memory', self.decide(low, 2, NOON)[1])                  # 低阶段保持原样：没记忆就不说

    def test_generic_openers_rotate_instead_of_repeating(self):
        p, store = planner()
        seen = set()
        for k in range(4):
            store.set_setting(KEY_SEND + SESSION, int(NOON - 6 * DAY))               # 距上次足够久
            store.set_setting(pa.KEY_HISTORY + SESSION, ','.join(str(int(NOON - (6 - i) * DAY)) for i in range(k)))
            seen.add(self.decide(p, 4, NOON)[1])
        self.assertGreaterEqual(len(seen), 2)

    def test_generic_and_event_openers_respect_the_stage_ceiling_and_hide_the_mechanics(self):
        texts = [(4, t) for t in GENERIC_TEMPLATES[4]] + [(5, t) for t in GENERIC_TEMPLATES[5]]
        texts += [(EVENT_TARGET[k] - 1, t) for k, t in EVENT_OPENERS.items() if k in EVENT_TARGET]
        for stage, text in texts:
            self.assertEqual('', audit_overstep(text, stage), f'{stage}: {text}')      # 不说超出阶段的亲昵词
            for leak in ('好感', '阶段', '评分', '分数', '羁绊', '事件', '剧情', '规则'):
                self.assertNotIn(leak, text)
            self.assertLessEqual(len(text), 60)

    def test_every_gated_event_has_an_opener(self):
        for key in EVENT_TARGET:
            self.assertIn(key, EVENT_OPENERS)
            self.assertIn(key, EVENTS)


# ==================== 升段剧情的主动尝试：时间线 ====================

class EventTimelineTest(unittest.TestCase):
    def decide(self, p, state=None, now=NOON, stage=3, space='chat', text='', **kw):
        return p.decide_event(SESSION, UID, space, stage, state or event_state(), now=now, last_user_text=text)

    def test_first_attempt_is_exactly_thirty_minutes_after_first_touching_the_threshold(self):
        p, _ = planner()
        self.assertEqual((None, 'event_not_due'), self.decide(p, now=NOON + 29 * 60))
        event, text = self.decide(p, now=NOON + 30 * 60)
        self.assertEqual(('F', EVENT_OPENERS['F']), (event, text))

    def test_delay_is_configurable(self):
        p, _ = planner({'private_active_event_delay_minutes': 5})
        self.assertEqual('F', self.decide(p, now=NOON + 5 * 60)[0])

    def test_only_entries_into_heart_flutter_and_special_person_are_proactive_by_default(self):
        p, _ = planner()
        for key, stage in (('C', 0), ('D', 1), ('E', 2)):
            self.assertEqual((None, 'event_stage_low'), self.decide(p, event_state(pending_event=key, stage=stage),
                                                                    now=NOON + HOUR, stage=stage), key)
        self.assertEqual('F', self.decide(p, event_state(stage=3), now=NOON + HOUR, stage=3)[0])
        self.assertEqual('B', self.decide(p, event_state(pending_event='B', stage=4), now=NOON + HOUR, stage=4)[0])
        wide, _ = planner({'private_active_event_min_target_stage': 1})
        self.assertEqual('C', self.decide(wide, event_state(pending_event='C', stage=0), now=NOON + HOUR, stage=0)[0])

    def test_night_defers_the_attempt_until_the_quiet_hours_end(self):
        p, _ = planner()
        started = time.mktime((2026, 5, 6, 22, 50, 0, 0, 0, -1))
        state = event_state(event_started_at=started)
        self.assertEqual((None, 'quiet'), self.decide(p, state, now=started + 30 * 60))          # 23:20
        morning = time.mktime((2026, 5, 7, 8, 5, 0, 0, 0, -1))
        self.assertEqual('F', self.decide(p, state, now=morning)[0])                              # 次日 08:05 补上

    def test_vetoes(self):
        now = NOON + HOUR
        p, store = planner()
        self.assertEqual('no_event', self.decide(p, event_state(pending_event=''), now=now)[1])
        self.assertEqual('no_event', self.decide(p, event_state(pending_event='A'), now=now)[1])   # 没挂到任何阶段的旧事件
        self.assertEqual('exempt_or_locked', self.decide(p, event_state(exempt=True), now=now)[1])
        self.assertEqual('exempt_or_locked', self.decide(p, event_state(locked=True), now=now)[1])
        # 普通剧情模式（只是换了记忆空间和世界书条目）不影响升段开场白；沉浸篇章（挂了设定卡）里事件才暂停
        self.assertEqual('F', self.decide(p, now=now, space='story:abc')[0])
        from newGeYi.memory.immersion import card_key
        store.set_setting(card_key(SESSION, 'story:abc'), '{"fields": {}, "created_at": 1}')
        self.assertEqual('story_space', self.decide(p, now=now, space='story:abc')[1])
        self.assertEqual('negative', self.decide(p, now=now, text='别烦我')[1])
        self.assertEqual('event_clock_unset', self.decide(p, event_state(event_started_at=0), now=now)[1])
        store.set_setting(KEY_CONSENT + SESSION, '0')
        self.assertEqual('consent', self.decide(p, now=now)[1])
        store.set_setting(KEY_CONSENT + SESSION, '')
        store.set_setting(KEY_COLD + SESSION, 2)
        self.assertEqual('circuit', self.decide(p, now=now)[1])                                    # 连续两次没回应就停
        store.set_setting(KEY_COLD + SESSION, 0)
        store.set_setting(KEY_BUSY + SESSION, int(now - HOUR))
        self.assertEqual('busy', self.decide(p, now=now)[1])                                       # 刚说过「睡了/去忙了」
        store.set_setting(KEY_BUSY + SESSION, 0)
        store.set_setting(pa.KEY_DAY + SESSION, '%s:1' % pa._today(now))
        self.assertEqual('daily_limit', self.decide(p, now=now)[1])

    def test_user_who_just_spoke_is_left_to_the_normal_conversation(self):
        p, store = planner()
        store.set_setting(KEY_SEEN + SESSION, int(NOON + HOUR - 5 * 60))
        self.assertEqual((None, 'recently_active'), self.decide(p, now=NOON + HOUR))

    def test_retries_wait_a_day_and_stop_after_max_attempts(self):
        p, _ = planner()
        first = NOON + 30 * 60
        state = event_state(event_attempts=1, event_last_at=first, event_turns=1)
        self.assertEqual((None, 'event_not_due'), self.decide(p, state, now=first + 23 * HOUR))
        self.assertEqual('F', self.decide(p, state, now=first + 24 * HOUR)[0])
        spent = event_state(event_attempts=3, event_last_at=first, event_turns=3)
        self.assertEqual((None, 'event_attempts_exhausted'), self.decide(p, spent, now=first + 10 * DAY))

    def test_already_in_progress_in_normal_chat_is_nudged_only_after_a_day_of_silence(self):
        p, store = planner()
        talked = NOON + 2 * HOUR
        store.set_setting(KEY_SEEN + SESSION, int(talked))
        state = event_state(event_turns=2, event_attempts=0)       # 正常对话里已经演过两轮，然后用户走了
        self.assertEqual((None, 'event_not_due'), self.decide(p, state, now=talked + 23 * HOUR))
        self.assertEqual('F', self.decide(p, state, now=talked + 24 * HOUR)[0])


# ==================== 关系层：开始时间戳、候选人、记一次尝试 ====================

def private_message(uid=UID, text='嗯'):
    return IncomingMessage(
        session=SessionKey(BOT, 'qq', 'onebot', 'private', '-', uid), message_id='m', sender_id=uid,
        sender_name='玩家', text=text, raw_text=text, is_group=False, mentioned_bot=False, event=None, proc=None,
        sender_is_bot=False)


class RelationBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='geyi_pa_rel_')
        self.store = SQLiteStore(os.path.join(self.tmp.name, 's.sqlite3'))
        self.config = {'galgame_enabled': True, 'galgame_shadow': False, 'galgame_owner_exempt': True,
                       'galgame_exempt_ids': ['999']}
        self.svc = RelationshipService(self.config, self.store, gateway=None, worldbook=None, permissions=None)
        self.params = params_from_config(self.config)
        self.day = 0

    def tearDown(self):
        self.svc._pool.shutdown(wait=False)
        self.store.close()
        self.tmp.cleanup()

    def at(self, days=0, minutes=0):
        return NOON + days * DAY + minutes * 60

    def put(self, uid=UID, stage=3, affection=None, days=None, **flags):
        """直接摆一个关系状态：默认摆在「下一档门槛前 0.5 分、有效日刚好够」。"""
        rel = self.svc.load(uid)
        rel.stage = stage
        nxt = min(MAX_STAGE, stage + 1)
        rel.affection = self.params.thresholds[nxt] - 0.5 if affection is None else affection
        rel.days_active = self.params.min_days[nxt] if days is None else days
        rel.flags.update(flags)
        self.svc.save(rel)
        return rel

    def disclose(self, uid, now):
        """模拟「她在回复里讲出了童年那段」：雷声事件（F）只有披露之后对方的回应才算数。"""
        rel = self.svc.load(uid)
        rel.flags.update({'event_F_disclosure': '我小时候被藏进地下室，门合上前那句别出声',
                          'event_F_disclosed_at': float(now), 'event_F_response_turns': 0})
        self.svc.save(rel)

    def turn(self, now, verdict=None, uid=UID, text='今天一起做点什么好呢，我想认真陪你一会儿'):
        base = {'delta': 2, 'tag': 'care', 'advance_level': 1, 'mood': '', 'event_done': False, 'note': ''}
        base.update(verdict or {})
        rel = self.svc.load(uid)
        extra = {}
        if rel.thunder_pending and rel.flags.get('event_F_disclosed_at'):
            extra['thunder_disclosed_at'] = rel.flags['event_F_disclosed_at']
        return self.svc.process_interaction(uid, '玩家', SESSION if uid == UID else SESSION.replace(UID, uid),
                                            text, '嗯嗯', now=now, judge=lambda *a: dict(base), history=(), **extra)


class RelationshipSupportTest(RelationBase):
    def test_touching_the_threshold_starts_the_event_and_stamps_the_time(self):
        self.put(stage=3)
        out = self.turn(self.at(0))
        self.assertEqual('F', self.svc.load(UID).flags.get('pending_event'))
        flags = self.svc.load(UID).flags
        self.assertEqual(self.at(0), flags['event_started_at'])                      # 「第一次触及门槛」的时刻
        self.assertEqual(0, flags['pa_event_attempts'])
        self.assertEqual('F', self.svc.proactive_state(UID)['pending_event'])
        self.assertEqual(3, out['stage'])                                            # 事件没演完不升段

    def test_a_new_event_resets_the_attempt_counters(self):
        self.put(stage=3, pa_event_attempts=3, pa_event_last_at=123.0)
        self.turn(self.at(0))
        flags = self.svc.load(UID).flags
        self.assertEqual((0, None), (flags['pa_event_attempts'], flags.get('pa_event_last_at')))

    def test_candidates_cover_high_stages_and_pending_entries_but_not_owner_or_locked(self):
        self.put('1', stage=4)
        self.put('2', stage=5)
        self.put('3', stage=3)                                   # 亲近、没有待演事件：不是候选
        self.put('4', stage=3, pending_event='F')                # 进心动的升段事件：是候选
        self.put('5', stage=2, pending_event='E')                # 进亲近（目标 3 < 4）：不是候选
        self.put('999', stage=5)                                 # 主人豁免
        rel = self.put('6', stage=4)
        rel.locked_until = time.time() + 3600
        self.svc.save(rel)
        found = {uid: (stage, pending) for uid, stage, pending in self.svc.proactive_candidates(4, 4)}
        self.assertEqual({'1': (4, False), '2': (5, False), '4': (3, True)}, found)

    def test_ensure_started_at_only_fills_a_missing_clock(self):
        self.put(stage=3, pending_event='F')
        self.assertEqual(self.at(1), self.svc.ensure_event_started_at(UID, self.at(1)))
        self.assertEqual(self.at(1), self.svc.ensure_event_started_at(UID, self.at(5)))   # 已有就不改
        self.put('7', stage=3)
        self.assertEqual(0.0, self.svc.ensure_event_started_at('7', self.at(1)))          # 没有待演事件就什么都不做

    def test_marking_an_attempt_counts_a_round_so_the_users_reply_can_complete_the_event(self):
        self.put(stage=1)
        self.turn(self.at(0))                                                           # 触发事件 D（分他茶点）
        # 没有任何一轮演出时，评审给 event_done 也不算（至少演过一轮）
        self.turn(self.at(0, 1), {'event_done': True, 'delta': 0, 'tag': 'neutral'})
        self.assertEqual(1, self.svc.load(UID).stage)
        self.svc.mark_event_attempt(UID, self.at(0, 31))                                # 她主动开场了
        state = self.svc.proactive_state(UID)
        self.assertEqual((1, 1, self.at(0, 31)), (state['event_attempts'], state['event_turns'], state['event_last_at']))
        out = self.turn(self.at(0, 40), {'event_done': True, 'delta': 1})
        self.assertEqual(2, out['stage'])                                               # 用户回应后升段
        self.assertTrue(self.svc.load(UID).flags.get('event_D_done'))

    def test_thunder_event_needs_her_disclosure_before_the_reply_can_complete_it(self):
        """升心动的雷声事件（F）：光是主动开场、对方答应陪她还不够，她得讲出那段童年，对方接住了才算。"""
        self.put(stage=3)
        self.turn(self.at(0))                                                           # 触发事件 F
        self.svc.mark_event_attempt(UID, self.at(0, 31))                                # 她主动开了口
        out = self.turn(self.at(0, 40), {'event_done': True, 'delta': 1})               # 对方答应陪她：还没讲回忆
        self.assertEqual(3, out['stage'])
        self.disclose(UID, self.at(0, 45))                                              # 她讲了地下室那段
        out = self.turn(self.at(0, 50), {'event_done': True, 'delta': 1})               # 对方接住了
        self.assertEqual(4, out['stage'])
        self.assertTrue(self.svc.load(UID).flags.get('event_F_done'))

    def test_marking_does_not_eat_the_stage_up_cue(self):
        self.put(stage=3, pending_event='F', stage_up_cue=3)
        self.svc.mark_event_attempt(UID, self.at(0))
        self.assertEqual(3, self.svc.load(UID).flags.get('stage_up_cue'))             # 留给下一次真实回复


# ==================== 服务端到端：不靠缓存，30 分钟后主动开场 ====================

class FakeRuntime:
    def __init__(self, store, relationship, config, maker=True):
        self.store = store
        self.relationship = relationship
        self.config = config
        self.replies = []
        self.tracked = []
        self.made = []
        if maker:
            self.make_proactive_event = self._make

    def _make(self, bot_hash):
        self.made.append(bot_hash)
        return types.SimpleNamespace(tag='fake-event')

    def reply(self, msg, text):
        self.replies.append((msg.event, text))
        return types.SimpleNamespace(accepted=True, error='')

    def _track_self_sent(self, session, text, is_group, space_id=''):
        self.tracked.append((session.as_text(), text, space_id))


class EndToEndTest(RelationBase):
    def setUp(self):
        super().setUp()
        self.config.update({'private_active_enabled': True, 'private_enabled': True})
        self.rt = FakeRuntime(self.store, self.svc, self.config)
        self.service = PrivateActiveService(self.rt, self.config)
        # 这个人以前聊过天（turns 里有他的私聊），但**插件刚重载：缓存是空的**
        self.store.add_turn(SESSION, 'user', '晚安', UID, '玩家')
        self.assertEqual({}, self.service._messages)

    def test_threshold_touch_then_thirty_minutes_later_she_opens_the_event_without_any_cache(self):
        self.put(stage=3)
        self.turn(self.at(0))                                                           # 好感触及门槛 → 事件 F 挂起
        self.service.planner._set(KEY_SEEN + SESSION, int(self.at(0)))
        self.assertEqual([], self.service.tick(now=self.at(0, 29)))                     # 29 分钟：还没到
        sent = self.service.tick(now=self.at(0, 31))
        self.assertEqual([(SESSION, EVENT_OPENERS['F'])], sent)
        event, text = self.rt.replies[0]
        self.assertEqual('fake-event', event.tag)                                        # 用造出来的事件发送，不依赖缓存
        self.assertEqual([BOT], self.rt.made)
        self.assertEqual(text, EVENT_OPENERS['F'])
        state = self.svc.proactive_state(UID)
        self.assertEqual((1, 1), (state['event_attempts'], state['event_turns']))
        self.assertEqual([(SESSION, EVENT_OPENERS['F'], 'chat')], self.rt.tracked)         # 记进「她说过什么」
        # 同一天不会再发第二条（每日上限 + 24 小时重试间隔）
        self.assertEqual([], self.service.tick(now=self.at(0, 90)))
        self.assertEqual(1, len(self.rt.replies))

    def test_user_answers_and_the_stage_up_completes(self):
        self.put(stage=3)
        self.turn(self.at(0))
        self.service.planner._set(KEY_SEEN + SESSION, int(self.at(0)))
        self.service.tick(now=self.at(0, 31))
        self.service.planner.note_user_message(SESSION, '好，我来了', now=self.at(0, 40))   # 对方回话：熔断解除
        self.disclose(UID, self.at(0, 40))                                                # 她接着讲了雷声里那段童年
        out = self.turn(self.at(0, 41), {'event_done': True, 'delta': 1}, text='我在，别怕，慢慢说')
        self.assertEqual(4, out['stage'])
        self.assertEqual(0, self.service.planner.cold_count(SESSION))

    def test_night_defers_and_morning_catches_up(self):
        self.put(stage=3)
        night = time.mktime((2026, 5, 6, 22, 40, 0, 0, 0, -1))
        self.turn(night)
        self.service.planner._set(KEY_SEEN + SESSION, int(night))
        self.assertEqual([], self.service.tick(now=night + 31 * 60))                     # 23:11 安静时段
        morning = time.mktime((2026, 5, 7, 8, 10, 0, 0, 0, -1))
        self.assertEqual(1, len(self.service.tick(now=morning)))

    def test_event_started_before_this_feature_gets_a_clock_then_waits_thirty_minutes(self):
        self.put(stage=3, pending_event='F')                       # 旧事件：没有 event_started_at
        self.service.planner._set(KEY_SEEN + SESSION, int(self.at(0)))
        self.assertEqual([], self.service.tick(now=self.at(0, 0)))                      # 这一轮只是起表
        self.assertEqual(self.at(0, 0), self.svc.proactive_state(UID)['event_started_at'])
        self.assertEqual([], self.service.tick(now=self.at(0, 20)))
        self.assertEqual(1, len(self.service.tick(now=self.at(0, 31))))

    def test_nothing_is_sent_when_no_account_can_be_found(self):
        rt = FakeRuntime(self.store, self.svc, self.config)
        rt._make = lambda bot_hash: None
        rt.make_proactive_event = rt._make
        service = PrivateActiveService(rt, self.config)
        self.put(stage=3)
        self.turn(self.at(0))
        service.planner._set(KEY_SEEN + SESSION, int(self.at(0)))
        self.assertEqual([], service.tick(now=self.at(0, 31)))
        self.assertEqual([], rt.replies)
        self.assertEqual(0, self.svc.proactive_state(UID)['event_attempts'])              # 没发出去就不计一次尝试

    def test_periodic_ping_for_heart_flutter_after_three_days_without_any_cache(self):
        self.put(stage=4, affection=200, pending_event='')
        self.service.planner._set(KEY_SEEN + SESSION, int(self.at(0)))
        self.assertEqual([], self.service.tick(now=self.at(0, 60)))                       # 才 1 小时：静默不够
        sent = self.service.tick(now=self.at(1))                                          # 一天后：首次主动（从没发过）
        self.assertEqual(1, len(sent))
        self.assertIn(sent[0][1], GENERIC_TEMPLATES[4])
        self.assertEqual([], self.service.tick(now=self.at(2)))                           # 距上次 24h < 72h
        self.assertEqual(1, len(self.service.tick(now=self.at(4))))                       # 满 3 天

    def test_special_person_gets_pinged_after_two_days(self):
        self.put(stage=5, affection=290, pending_event='')
        self.service.planner._set(KEY_SEEN + SESSION, int(self.at(0)))
        self.assertEqual(1, len(self.service.tick(now=self.at(1))))
        self.assertEqual([], self.service.tick(now=self.at(2)))                           # 24h
        self.service.planner._set(KEY_COLD + SESSION, 0)
        self.assertEqual(1, len(self.service.tick(now=self.at(3))))                       # 48h

    def test_stage_three_without_a_pending_event_is_never_contacted(self):
        self.put(stage=3, affection=100)
        self.service.planner._set(KEY_SEEN + SESSION, int(self.at(0)))
        self.assertEqual([], self.service.tick(now=self.at(10)))

    def test_user_who_opted_out_is_never_contacted_even_for_the_stage_up_event(self):
        self.store.set_setting(KEY_CONSENT + SESSION, '0')
        self.put(stage=3)
        self.turn(self.at(0))
        self.service.planner._set(KEY_SEEN + SESSION, int(self.at(0)))
        self.assertEqual([], self.service.tick(now=self.at(0, 31)))
        self.assertEqual([], self.rt.replies)

    def test_disabled_service_is_silent(self):
        self.config['private_active_enabled'] = False
        self.put(stage=3)
        self.turn(self.at(0))
        self.assertEqual([], self.service.tick(now=self.at(0, 31)))

    def test_session_lookup_is_cached_and_ignores_group_sessions(self):
        self.store.add_turn(f'{BOT}:qq:onebot:group:-:{UID}', 'user', '群里的话', UID, '玩家')
        self.assertEqual(SESSION, self.service._session_of(UID))
        self.assertEqual(SESSION, self.store.get_setting('privactive.sess:' + UID))
        self.assertEqual('', self.service._session_of('424242'))


# ==================== 升段剧情本身：五个事件逐个走一遍 ====================

class StageUpEventsTest(RelationBase):
    """确认升段剧情能正常跑：到门槛 → 事件挂起（分数被封顶）→ 演出一轮 → 评审确认 → 升段。"""

    def test_each_gated_event_runs_from_threshold_to_stage_up(self):
        for event, target in EVENT_TARGET.items():
            uid = f'20{target}'
            session = SESSION.replace(UID, uid)
            self.put(uid, stage=target - 1)
            day = target * 10
            # 1) 触及门槛：事件挂起，且是这一档该演的那个
            out = self.turn(self.at(day), uid=uid)
            rel = self.svc.load(uid)
            self.assertEqual(event, rel.flags.get('pending_event'), f'{STAGE_NAMES[target]}')
            self.assertEqual(target - 1, rel.stage)
            self.assertEqual(self.at(day), rel.flags['event_started_at'])
            # 2) 事件指引进了下一轮的 prompt（关系块里），且不泄露机制
            block = self.svc.block_for(private_message(uid), consume=False)
            self.assertIn(EVENTS[event]['guide'][:12], block)
            for leak in ('好感度', 'event_', '评审'):
                self.assertNotIn(leak, block.replace('不得透露存在"好感度/阶段/评分"这回事', ''))
            # 3) 分数被门槛封顶：事件没演完之前存不了分
            for k in range(3):
                self.turn(self.at(day + 1, k * 10), uid=uid)
            self.assertLessEqual(self.svc.load(uid).affection, self.params.thresholds[target] + 1e-6)
            # 4) 回复发出去 = 演了一轮；评审确认完成 → 升段
            self.svc.commit_prompt_effects(private_message(uid), now=self.at(day + 1))
            self.assertGreaterEqual(self.svc.load(uid).flags['event_turns'], 1)
            if event == 'F':                                                             # 雷声事件：先得讲出那段童年
                self.disclose(uid, self.at(day + 1, 30))
            out = self.turn(self.at(day + 2), {'event_done': True, 'delta': 1}, uid=uid)
            rel = self.svc.load(uid)
            self.assertEqual(target, rel.stage, f'{event} 完成后没有升段')
            self.assertTrue(rel.flags.get(f'event_{event}_done'))
            self.assertEqual('', rel.flags.get('pending_event') or '')
            self.assertEqual(target, rel.flags.get('stage_up_cue'))                      # 下一轮演「关系近了一步」
            del session

    def test_a_stuck_event_requires_evidence_after_timeout(self):
        self.put(stage=1)
        self.turn(self.at(0))
        for k in range(self.params.event_timeout_turns):
            self.svc.mark_event_attempt(UID, self.at(0, k))
        out = self.turn(self.at(2), {'delta': 1})
        self.assertEqual(1, out['stage'])
        out = self.turn(self.at(3), {'delta': 1, 'event_done': True}, text='约好的事我做到了')
        self.assertEqual(2, out['stage'])

    def test_a_player_who_is_rude_while_the_event_waits_does_not_get_it_for_free(self):
        self.put(stage=3)
        self.turn(self.at(0))
        for k in range(self.params.event_timeout_turns):
            self.svc.mark_event_attempt(UID, self.at(0, k))
        out = self.turn(self.at(2), {'delta': -2, 'tag': 'rude', 'advance_level': 1})
        self.assertEqual(3, out['stage'])

    def test_event_g_is_not_attached_to_any_stage(self):
        """事件 G（下次晴天）有完整台词和判据，但没挂到任何一档——是没用上的内容，不是 bug。"""
        self.assertIn('G', EVENTS)
        self.assertNotIn('G', self.params.event_stages.values())
        self.assertEqual({'C', 'D', 'E', 'F', 'B'}, set(self.params.event_stages.values()))

    def test_lowering_the_heart_flutter_threshold_takes_effect_for_people_already_past_it(self):
        config = dict(self.config, galgame_thresholds=[0, 15, 50, 110, 170, 280])
        svc = RelationshipService(config, self.store, gateway=None, worldbook=None, permissions=None)
        rel = svc.load(UID)
        rel.stage, rel.affection, rel.days_active = 3, 169.5, 17
        svc.save(rel)
        svc.process_interaction(UID, '玩家', SESSION, '今天也想好好陪你聊聊', '嗯嗯', now=self.at(0),
                                judge=lambda *a: {'delta': 1, 'tag': 'care', 'advance_level': 1, 'mood': '',
                                                  'event_done': False, 'note': ''}, history=())
        self.assertEqual('F', svc.load(UID).flags.get('pending_event'))                  # 170 触及 → 事件 F
        svc._pool.shutdown(wait=False)
        # 同样的分数在 190 的门槛下不会触发
        old = RelationshipService(dict(self.config, galgame_thresholds=[0, 15, 50, 110, 190, 280]), self.store,
                                  gateway=None, worldbook=None, permissions=None)
        rel = old.load('88')
        rel.stage, rel.affection, rel.days_active = 3, 175, 17
        old.save(rel)
        old.process_interaction('88', '玩家', SESSION.replace(UID, '88'), '今天也想好好陪你聊聊', '嗯嗯', now=self.at(0),
                                judge=lambda *a: {'delta': 1, 'tag': 'care', 'advance_level': 1, 'mood': '',
                                                  'event_done': False, 'note': ''}, history=())
        self.assertEqual('', old.load('88').flags.get('pending_event') or '')
        old._pool.shutdown(wait=False)


class SweepTest(RelationBase):
    """补触发：门槛调低后，已经越过门槛的人不用等下一次互动就能开始升段剧情的计时。"""

    def setUp(self):
        super().setUp()
        self.config['galgame_thresholds'] = [0, 15, 50, 110, 170, 280]        # 骰主把心动调到 170
        self.svc = RelationshipService(self.config, self.store, gateway=None, worldbook=None, permissions=None)
        self.params = params_from_config(self.config)

    def test_someone_already_past_the_new_threshold_gets_the_event_and_a_clock(self):
        self.put(stage=3, affection=170.1, days=17)
        self.assertEqual([(UID, 'F')], self.svc.sweep_event_starts(4, self.at(0)))
        state = self.svc.proactive_state(UID)
        self.assertEqual(('F', self.at(0), 0), (state['pending_event'], state['event_started_at'], state['event_turns']))
        self.assertEqual(3, state['stage'])                                    # 只挂事件，不替他升段
        self.assertEqual([], self.svc.sweep_event_starts(4, self.at(0, 5)))      # 幂等：已挂起就不再动

    def test_people_who_do_not_qualify_are_left_alone(self):
        self.put('1', stage=3, affection=169.9, days=17)                     # 差一点没到
        self.put('2', stage=3, affection=180, days=3)                        # 有效日不够
        self.put('3', stage=3, affection=180, days=17, event_F_done=True)    # 事件已经演过
        self.put('4', stage=3, affection=180, days=17, pending_event='F')    # 已经挂着
        self.put('5', stage=2, affection=120, days=17)                       # 目标是亲近(3)：不在主动范围
        self.put('999', stage=3, affection=180, days=17)                     # 主人
        rel = self.put('6', stage=3, affection=180, days=17)
        rel.locked_until = time.time() + 3600
        self.svc.save(rel)
        rel = self.put('7', stage=3, affection=180, days=17)
        rel.last_advance_day = time.strftime('%Y-%m-%d', time.localtime(self.at(0)))   # 今天刚升过段
        self.svc.save(rel)
        self.assertEqual([], self.svc.sweep_event_starts(4, self.at(0)))
        # 放宽到「目标阶段 >= 1」时，只有第 5 号（朋友→亲近，分数和有效日都够）会被补触发，
        # 其余人各自不满足的条件（差一点、有效日不够、事件已演过/已挂起、主人、冷却、今天刚升段）依然拦着
        self.assertEqual([('5', 'E')], self.svc.sweep_event_starts(1, self.at(0)))

    def test_same_score_does_not_trigger_under_the_old_threshold(self):
        old = RelationshipService(dict(self.config, galgame_thresholds=[0, 15, 50, 110, 190, 280]), self.store,
                                  gateway=None, worldbook=None, permissions=None)
        self.put(stage=3, affection=175, days=17)
        self.assertEqual([], old.sweep_event_starts(4, self.at(0)))
        old._pool.shutdown(wait=False)

    def test_full_chain_threshold_lowered_then_sweep_then_thirty_minutes_then_the_opener(self):
        self.config.update({'private_active_enabled': True, 'private_enabled': True})
        rt = FakeRuntime(self.store, self.svc, self.config)
        service = PrivateActiveService(rt, self.config)
        self.store.add_turn(SESSION, 'user', '晚安', UID, '玩家')
        self.put(stage=3, affection=170.125, days=17)                        # 线上那位：好感 170.1、有效日 17
        service.planner._set(KEY_SEEN + SESSION, int(self.at(0) - 3 * HOUR))
        self.assertEqual([], service.tick(now=self.at(0)))                   # 第一次巡检：补挂事件，起表
        self.assertEqual(self.at(0), self.svc.proactive_state(UID)['event_started_at'])
        self.assertEqual([], service.tick(now=self.at(0, 20)))
        sent = service.tick(now=self.at(0, 31))
        self.assertEqual([(SESSION, EVENT_OPENERS['F'])], sent)
        self.assertEqual(1, self.svc.proactive_state(UID)['event_attempts'])

    def test_sweep_can_be_switched_off(self):
        self.config.update({'private_active_enabled': True, 'private_enabled': True, 'private_active_event_sweep': False})
        service = PrivateActiveService(FakeRuntime(self.store, self.svc, self.config), self.config)
        self.put(stage=3, affection=180, days=17)
        service.tick(now=self.at(0))
        self.assertEqual('', self.svc.proactive_state(UID)['pending_event'])

    def test_sweep_runs_at_most_every_ten_minutes(self):
        self.config.update({'private_active_enabled': True, 'private_enabled': True})
        rt = FakeRuntime(self.store, self.svc, self.config)
        calls = []
        original = self.svc.sweep_event_starts
        self.svc.sweep_event_starts = lambda *a: calls.append(a) or original(*a)
        service = PrivateActiveService(rt, self.config)
        for minutes in (0, 3, 9, 10, 25):
            service.tick(now=self.at(0, minutes))
        self.assertEqual(3, len(calls))                                       # 0、10、25 分钟时各一次


if __name__ == '__main__':
    unittest.main()
