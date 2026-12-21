# -*- encoding: utf-8 -*-
"""私聊主动搭话的记忆选取、发送闸门和后台巡检。

2026-11-21 起的口径（骰主定）：
- 只有**心动（阶段 4）和特别的人（阶段 5）**偶尔主动找人：心动约 3 天一次、特别的人约 2 天一次
  （`private_active_min_stage` / `private_active_interval_hours_stage4/5`）；
- **升段剧情**：好感第一次触及下一档门槛（升段事件挂起）的 30 分钟后，她主动私聊发起第一次升段剧情尝试
  （目标阶段 ≥ `private_active_event_min_target_stage`，默认 4，即进心动和进特别的人这两档）；
  之后每 24 小时最多再尝试一次、共最多 3 次；
- 默认允许、可用「关闭主动私聊」退出（以前心动及以上要先发「允许主动私聊」才会收到，没人会发）；
- 候选人从关系表里发现，不再依赖「插件启动后说过话的人」的缓存（重载就清空，3 天一次的人永远不在里面）。
"""

import dataclasses
import logging
import threading
import time
from contextlib import nullcontext

from ..models import IncomingMessage, SessionKey
from ..presentation.renderer import escape_message_text
from ..relationship.stages import EVENT_OPENERS
from ..runtime.private_gate import PrivateGate
from .private_active_compose import ProactiveComposer

logger = logging.getLogger('newGeYi.private_active')

# settings 表键名（按会话维度）
KEY_SEEN = 'privactive.seen:'      # 最后一次对方说话的本地秒时间戳
KEY_SEND = 'privactive.send:'      # 最后一次主动搭话的本地秒时间戳
KEY_COLD = 'privactive.cold:'      # 连续未回复次数
KEY_DAY = 'privactive.day:'        # 'YYYYMMDD:n' 当日已发条数
KEY_HOOK = 'privactive.hook:'      # 'hook_id|YYYYMMDD' 最近一次被主动搭话引用的记忆
KEY_BUSY = 'privactive.busy:'      # 对方说「去忙了/先睡了/晚安」的秒时间戳
KEY_CONSENT = 'privactive.consent:'  # '1' 允许，'0' 拒绝
KEY_HISTORY = 'privactive.history:'  # 近七天已发送时间戳（逗号分隔）

HIGH_STAGE = 4
HIGH_STAGE_INTERVAL = 72 * 3600      # 兜底：配置读不到时心动的间隔
ROLLING_WINDOW = 7 * 86400
ROLLING_LIMIT = 2                    # 旧规则「七天最多 2 次」已被按阶段的间隔取代，常量保留只为兼容导入
HOOK_MAX_AGE = 30 * 86400
EVENT_QUIET_SECONDS = 10 * 60        # 对方 10 分钟内刚说过话：升段事件交给正常对话，不主动插一句

# 没有记忆可挂钩（共同经历/约定）时的通用开场白，按阶段分档轮换。心动用户经历往往很少，
# 以前这种情况直接放弃（no_memory），结果心动用户一条也收不到。2026-11-21 起草的占位文案；
# tests/test_private_active_events.py 检查它们不越阶段（亲昵上限随阶段）。
GENERIC_TEMPLATES = {
    4: (
        '外头起风了，不知怎么就想起你。今天过得怎么样？',
        '刚做完晚祷，茶还热着……你在忙吗？',
        '面包屑今天蹲在窗台上等了好久，不知道为什么，就想跟你说一声。',
        '整理药草的时候，莫名其妙想起你了。就、就是想说一声。',
    ),
    5: (
        '好几天没听你说话了……有点想你。你最近还好吗？',
        '刚擦完窗台，想到你，就想问问：今天有没有好好吃饭？',
        '晚风有点凉……要是你在的话，大概又要嫌我穿得少了。你现在在做什么呀？',
        '我把你上次说过的话又想了一遍。你今天……有没有想我一点点？',
    ),
}

# 第 5 节的 5 条开场模板，槽位 {commitment} / {episode} / {topic}
TEMPLATES = {
    1: '刚泡好一壶热茶，忽然想起「{commitment}」这件事。',
    2: '傍晚教堂的钟刚响过，莫名又想起「{episode}」那天了。',
    3: '刚听见镇上有人说起{topic}，不知怎么又想起了「{episode}」。',
    4: '晚祷刚结束，外头风有点凉，「{commitment}」的事我一直记着。',
    5: '擦窗台时看见小木雕，忽然想起「{episode}」，顺便想和你聊聊{topic}。',
}

# 对方明确表示「去忙了 / 先睡了 / 晚安」时，24 小时内不主动开口
_BUSY_WORDS = ('去忙了', '先睡了', '晚安', '我先走', '下了', '拜拜', '睡了')
# 上一轮收尾偏负向时不开口
_COLD_WORDS = ('别烦', '闭嘴', '滚', '烦死', '不想说', '没空理', '讨厌你')
# 巡检线程最多记多少个私聊会话（避免长期存活把 adapter 事件全钉在内存里）
MAX_SESSIONS = 64


def _today(now: float) -> str:
    return time.strftime('%Y%m%d', time.localtime(now))


def _ts(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _num(config, key, default):
    """读数值配置；缺省、空串、非法值都退回 default（None 不能变成 0）。"""
    raw = config.get(key, default)
    if raw is None or raw == '':
        return float(default)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return float(default)


def _clip(text: str, limit: int = 24) -> str:
    """槽位内容截短：模板是一句话，塞不进整段记忆原文。"""
    clean = ' '.join(str(text or '').split())
    return clean[:max(1, limit)].rstrip('，。、；：,. ')


def _as_hook(value):
    """记忆 id 在库里是整数，落到 settings 里是字符串；比较前统一成能比的形态。"""
    text = str(value or '').strip()
    return int(text) if text.isdigit() else text


class PrivateActivePlanner:
    """读出 settings/关系/记忆，回答「现在能不能发、发哪一条」。"""

    def __init__(self, store, config, episodes=None):
        self.store = store
        self.config = config or {}
        self._episodes = episodes

    # ---------------- 配置 ----------------
    def enabled(self) -> bool:
        return bool(self.config.get('private_active_enabled', False))

    def min_silence_hours(self) -> float:
        return _num(self.config, 'private_active_min_silence_hours', 6.0)

    def daily_limit(self) -> int:
        try:
            return max(0, int(_num(self.config, 'private_active_daily_limit', 1)))
        except (TypeError, ValueError):
            return 1

    def min_stage(self) -> int:
        """主动找人的最低阶段（默认 4 = 心动）。"""
        try:
            return max(1, int(_num(self.config, 'private_active_min_stage', 4)))
        except (TypeError, ValueError):
            return 4

    def interval_seconds(self, stage: int) -> float:
        """同一个人两次主动搭话之间的最短间隔：特别的人 2 天，心动 3 天（可配）；低阶段不设间隔。"""
        if int(stage) >= 5:
            return _num(self.config, 'private_active_interval_hours_stage5', 48) * 3600
        if int(stage) >= HIGH_STAGE:
            return _num(self.config, 'private_active_interval_hours_stage4', 72) * 3600
        return 0.0

    def event_min_target(self) -> int:
        try:
            return int(_num(self.config, 'private_active_event_min_target_stage', 4))
        except (TypeError, ValueError):
            return 4

    def event_delay_seconds(self) -> float:
        return _num(self.config, 'private_active_event_delay_minutes', 30) * 60

    def event_retry_seconds(self) -> float:
        return _num(self.config, 'private_active_event_retry_hours', 24) * 3600

    def event_max_attempts(self) -> int:
        try:
            return max(1, int(_num(self.config, 'private_active_event_max_attempts', 3)))
        except (TypeError, ValueError):
            return 3

    def quiet_start(self) -> int:
        try:
            return int(_num(self.config, 'private_active_quiet_start', 23))
        except (TypeError, ValueError):
            return 23

    def quiet_end(self) -> int:
        try:
            return int(_num(self.config, 'private_active_quiet_end', 8))
        except (TypeError, ValueError):
            return 8

    # ---------------- settings 读写 ----------------
    def _get(self, key):
        try:
            return self.store.get_setting(key)
        except TypeError:  # 老 fake 只接受一个参数
            try:
                return self.store.get_setting(key, None)
            except Exception:  # noqa: BLE001
                return None
        except Exception:  # noqa: BLE001
            return None

    def _set(self, key, value) -> None:
        try:
            self.store.set_setting(key, value)
        except Exception:  # noqa: BLE001 - 状态写失败不该打断路由
            logger.exception('私聊主动状态写入失败 %s', key)

    def last_seen(self, session_key) -> float:
        return _ts(self._get(KEY_SEEN + session_key))

    def last_send(self, session_key) -> float:
        return _ts(self._get(KEY_SEND + session_key))

    def cold_count(self, session_key) -> int:
        try:
            return int(_ts(self._get(KEY_COLD + session_key)))
        except (TypeError, ValueError):
            return 0

    def used_today(self, session_key, now: float) -> int:
        raw = str(self._get(KEY_DAY + session_key) or '')
        day, _, count = raw.partition(':')
        if day != _today(now):
            return 0
        try:
            return int(count)
        except (TypeError, ValueError):
            return 0

    def busy_until(self, session_key) -> float:
        return _ts(self._get(KEY_BUSY + session_key))

    def has_consent(self, session_key, stage) -> bool:
        """默认允许，只有本人发过「关闭主动私聊」（存 '0'）才不发。

        以前心动及以上要先发「允许主动私聊」（'1'）才会收到，而没人会知道要发这条，
        结果最该收到的人永远收不到；现在改成默认允许、可退出。
        """
        return self.store.get_setting(KEY_CONSENT + session_key) != '0'

    def recent_sends(self, session_key, now):
        stamps = [_ts(value) for value in str(self._get(KEY_HISTORY + session_key) or '').split(',')]
        last_send = self.last_send(session_key)
        if last_send not in stamps:
            stamps.append(last_send)
        return [stamp for stamp in stamps if stamp > max(0, now - ROLLING_WINDOW)]

    def hook_reference(self, session_key, now: float):
        """返回 (hook_id, 是否近 3 天内被主动搭话引用过)。"""
        raw = str(self._get(KEY_HOOK + session_key) or '')
        hook_id, _, day = raw.partition('|')
        if not hook_id or not day:
            return '', False
        try:
            stamp = time.mktime(time.strptime(day, '%Y%m%d'))
        except (TypeError, ValueError, OverflowError, OSError):
            stamp = 0.0
        return _as_hook(hook_id), (now - stamp) < 3 * 86400

    # ---------------- 事件记录 ----------------
    def note_user_message(self, session_key, text, now=None) -> None:
        """对方说话了：刷新活跃时间，并解除连续冷场熔断。"""
        now = time.time() if now is None else now
        self._set(KEY_SEEN + session_key, int(now))
        if self.cold_count(session_key):
            self._set(KEY_COLD + session_key, 0)
        lowered = str(text or '')
        if any(word in lowered for word in _BUSY_WORDS):
            self._set(KEY_BUSY + session_key, int(now))

    def note_send(self, session_key, hook_id, now=None) -> None:
        """真的发出去了：记时间、累计当日条数、累加未回复次数、记被引用的记忆。"""
        now = time.time() if now is None else now
        transaction = getattr(self.store, 'transaction', None)
        try:
            with transaction() if callable(transaction) else nullcontext():
                sends = self.recent_sends(session_key, now)
                sends.append(now)
                write = self.store.set_setting
                write(KEY_HISTORY + session_key, ','.join(str(int(stamp)) for stamp in sends))
                write(KEY_SEND + session_key, int(now))
                write(KEY_DAY + session_key, '%s:%d' % (_today(now), self.used_today(session_key, now) + 1))
                write(KEY_COLD + session_key, self.cold_count(session_key) + 1)
                if hook_id:
                    write(KEY_HOOK + session_key, '%s|%s' % (hook_id, _today(now)))
        except Exception:  # noqa: BLE001
            logger.exception('私聊主动：记录已发送消息失败')

    # ---------------- 判定 ----------------
    def _in_quiet(self, now: float) -> bool:
        hour = int(time.localtime(now).tm_hour)
        start, end = self.quiet_start(), self.quiet_end()
        if start == end:
            return False
        if start < end:
            return start <= hour < end
        return hour >= start or hour < end  # 跨零点，例如 23 → 8

    def _memory_hooks(self, session_key, uid, space_id, recent_since=None):
        if self._episodes is None:
            return [], []
        try:
            known = self._episodes.list_for_user(session_key, uid, space_id, limit=60)
        except Exception:  # noqa: BLE001
            logger.exception('私聊主动：读取记忆失败')
            return [], []
        commitments = [r for r in known.get('commitments') or [] if r.get('status') in ('open', 'proposed')]
        current = [r for r in known.get('events') or [] if not r.get('superseded_by')]
        events = [r for r in current if r.get('evidence_type') == 'co_enacted']
        if recent_since is not None:
            commitments = [r for r in commitments if r.get('status') == 'open' and not r.get('condition')
                           and _clip(r.get('content'))]
            events = [r for r in current if r.get('evidence_type') in ('co_enacted', 'confirmed')
                      and _clip(r.get('summary'))]
        def evidence_at(row):
            return _ts(row.get('last_evidence_at') or row.get('updated_at'))

        if recent_since is not None:
            commitments = [r for r in commitments if evidence_at(r) >= recent_since]
            events = [r for r in events if evidence_at(r) >= recent_since]
        commitments.sort(key=lambda r: (evidence_at(r), r['id']), reverse=True)
        events.sort(key=lambda r: (evidence_at(r), r['id']), reverse=True)
        return commitments, events

    def decide(self, session_key, uid, space_id, stage, now=None, silence=None, last_user_text='',
               topic='', pending_event='', event_turns=0, material=None):
        """返回 `(模板序号, 文案, 记忆 id)` 或 `(None, 否决原因, '')`。原因一律写日志。

        `silence` 是「距上一次对话」的秒数，由调用方在记录本条消息之前算好传进来；
        不传则退回 `_watch_point()` 自己算。
        传入 `material`（dict）时，会把这次选中的记忆原文填进去（`commitment` / `episode` / `silence`），
        供「模型发挥」引用；固定模板的返回值不受影响。
        """
        now = time.time() if now is None else now
        if not self.enabled():
            return None, 'disabled', ''
        if stage is None or int(stage) <= 0:
            return None, 'stage0', ''
        stage = int(stage)
        if stage < self.min_stage():
            return None, 'stage_low', ''
        high_stage = stage >= HIGH_STAGE
        if not self.has_consent(session_key, stage):
            return None, 'consent', ''
        if high_stage and space_id != 'chat':
            return None, 'story_space', ''
        if self.cold_count(session_key) >= 2:
            return None, 'circuit', ''
        if pending_event and (high_stage or int(event_turns or 0) > 0):
            return None, 'pending_event', ''
        if self._in_quiet(now):
            return None, 'quiet', ''
        if self.used_today(session_key, now) >= self.daily_limit():
            return None, 'daily_limit', ''
        sends = self.recent_sends(session_key, now)
        interval = self.interval_seconds(stage)
        if interval and sends and now - max(sends) < interval:
            return None, 'active_interval', ''
        if silence is None:
            silence = now - self._watch_point(session_key)
        silence = max(0.0, float(silence))
        if silence < self.min_silence_hours() * 3600:
            return None, 'silence', ''
        if self.busy_until(session_key) and now - self.busy_until(session_key) < 86400:
            return None, 'busy', ''
        closing = str(last_user_text or '')
        if any(word in closing for word in _COLD_WORDS):
            return None, 'negative', ''
        commitments, events = self._memory_hooks(
            session_key, uid, space_id, recent_since=now - HOOK_MAX_AGE if high_stage else None)
        if material is not None:
            material['silence'] = silence
        if not commitments and not events:
            if not high_stage:
                return None, 'no_memory', ''
            # 心动及以上没有可挂钩的记忆：用通用开场白（按发送次数轮换，不连着说同一句）
            pool = GENERIC_TEMPLATES[5 if stage >= 5 else 4]
            return 6, pool[(len(sends) + int(now // 86400)) % len(pool)], ''
        plan = self._pick_template(silence, stage, commitments, events, topic)
        if plan is None:
            return None, 'no_memory', ''
        number, text, hook_id = plan
        last_hook, reused = self.hook_reference(session_key, now)
        if reused and last_hook != '' and last_hook == _as_hook(hook_id):
            return None, 'reused', ''
        if material is not None:
            self._fill_material(material, number, hook_id, commitments, events)
        return number, text, hook_id

    @staticmethod
    def _fill_material(material, number, hook_id, commitments, events) -> None:
        """模板挂的是哪条记忆，就把那条的原文交给「模型发挥」（约定→commitment，经历→episode）。"""
        if number in (1, 4):
            rows = [r for r in commitments if _as_hook(r.get('id')) == _as_hook(hook_id)]
            if rows:
                material['commitment'] = _clip(rows[0].get('content'), 40)
        else:
            rows = [r for r in events if _as_hook(r.get('id')) == _as_hook(hook_id)]
            if rows:
                material['episode'] = _clip(rows[0].get('summary'), 40)

    def _immersive(self, session_key, space_id) -> bool:
        try:
            from ..memory.immersion import is_immersion  # noqa: PLC0415
            return bool(is_immersion(self.store, session_key, space_id))
        except Exception:  # noqa: BLE001 - 判不出来按沉浸处理：宁可晚发，也别把开场白塞进玩家自设的剧情
            logger.exception('私聊主动：判断沉浸篇章失败')
            return True

    def decide_event(self, session_key, uid, space_id, stage, state, now=None, last_user_text=''):
        """升段剧情尝试：返回 `(事件键, 开场白)` 或 `(None, 否决原因)`。

        时间线（骰主 2026-11-21 定）：好感第一次触及下一档门槛 → 升段事件挂起（`event_started_at`）→
        **30 分钟后**她主动私聊发起第一次尝试。之后每 `event_retry` 小时最多再试一次、总共不超过 `event_max_attempts` 次。
        用户已经在正常对话里演过几轮（event_turns > 0）的，不抢第一次的 30 分钟，
        而是用户沉默满 retry 小时后再轻轻提一次。夜里（安静时段）、她在休息/睡着、对方说过「去忙了/睡了」、
        两次主动没回应（熔断）、对方 10 分钟内刚说过话，都顺延或放弃。
        """
        now = time.time() if now is None else now
        if not self.enabled():
            return None, 'disabled'
        event = str((state or {}).get('pending_event') or '')
        if not event or event not in EVENT_OPENERS:
            return None, 'no_event'
        stage = int(stage or 0)
        if stage + 1 < self.event_min_target():
            return None, 'event_stage_low'
        if state.get('exempt') or state.get('locked'):
            return None, 'exempt_or_locked'
        # 只有沉浸篇章（挂了设定卡）里升段事件才暂停；普通「剧情模式」只是换了记忆空间和世界书条目，
        # 事件照常推进（relationship.immersion_for 同口径），所以不该拦住升段开场白。
        if space_id != 'chat' and self._immersive(session_key, space_id):
            return None, 'story_space'
        if not self.has_consent(session_key, stage):
            return None, 'consent'
        if self.cold_count(session_key) >= 2:
            return None, 'circuit'
        if self._in_quiet(now):
            return None, 'quiet'
        if self.used_today(session_key, now) >= self.daily_limit():
            return None, 'daily_limit'
        if self.busy_until(session_key) and now - self.busy_until(session_key) < 86400:
            return None, 'busy'
        if any(word in str(last_user_text or '') for word in _COLD_WORDS):
            return None, 'negative'
        started = float(state.get('event_started_at') or 0)
        if started <= 0:
            return None, 'event_clock_unset'
        attempts = int(state.get('event_attempts') or 0)
        if attempts >= self.event_max_attempts():
            return None, 'event_attempts_exhausted'
        seen = self.last_seen(session_key)
        if attempts == 0 and int(state.get('event_turns') or 0) == 0:
            due = started + self.event_delay_seconds()           # 第一次：触及门槛后 30 分钟
        else:
            # 已经演过几轮、或已主动试过：用户沉默满 retry 小时才再提
            base = max(float(state.get('event_last_at') or 0), seen, started)
            due = base + self.event_retry_seconds()
        if now < due:
            return None, 'event_not_due'
        if seen and now - seen < EVENT_QUIET_SECONDS:
            return None, 'recently_active'
        return event, EVENT_OPENERS[event]

    def _watch_point(self, session_key) -> float:
        """静默起点取「对方最后说话」与「最后一次主动搭话」里更晚的那个。"""
        return max(self.last_seen(session_key), self.last_send(session_key))

    def _pick_template(self, silence, stage, commitments, events, topic):
        top_commit = commitments[0] if commitments else None
        top_event = events[0] if events else None
        hours = silence / 3600.0
        # 模板 4：高好感阶段 + 挂着重承诺，用留白表达惦记
        if stage >= HIGH_STAGE and top_commit is not None:
            return 4, TEMPLATES[4].format(commitment=_clip(top_commit['content'])), top_commit['id']
        if stage >= HIGH_STAGE and top_event is not None:
            return 2, TEMPLATES[2].format(episode=_clip(top_event['summary'])), top_event['id']
        # 模板 5：久未联系（>48h）+ 旧经历 + 当日谈资
        if stage >= 3 and hours > 48 and top_event is not None and topic:
            return 5, TEMPLATES[5].format(episode=_clip(top_event['summary']), topic=_clip(topic, 12)), top_event['id']
        # 模板 3：2~4 阶段，有谈资且能串起一条经历
        if 2 <= stage <= 4 and topic and top_event is not None:
            return 3, TEMPLATES[3].format(topic=_clip(topic, 12), episode=_clip(top_event['summary'])), top_event['id']
        # 模板 1：1~3 阶段、6~24 小时、有未完成约定
        if 1 <= stage <= 3 and 6 <= hours <= 24 and top_commit is not None:
            return 1, TEMPLATES[1].format(commitment=_clip(top_commit['content'])), top_commit['id']
        # 模板 2：其余情况退回「共同经历唤起」
        if top_event is not None:
            return 2, TEMPLATES[2].format(episode=_clip(top_event['summary'])), top_event['id']
        # 只剩约定时用模板 1 兜底，仍要挂得上记忆
        if top_commit is not None:
            return 1, TEMPLATES[1].format(commitment=_clip(top_commit['content'])), top_commit['id']
        return None


def log_veto(session_key: str, reason: str) -> None:
    """每个否决原因一条日志，方便线上复盘「她今天为什么没说话」。

    `silence` 是每轮巡检都会撞上的正常状态，压到 debug，否则一分钟一条刷屏。
    """
    if reason in ('silence', 'consent', 'active_interval', 'rolling_limit'):
        logger.debug('私聊主动不发送 | 原因=%s | %s', reason, str(session_key)[-16:])
        return
    logger.info('私聊主动不发送 | 原因=%s | %s', reason, str(session_key)[-16:])


class PrivateActiveService:
    """把 `PrivateActivePlanner` 接到运行时上：记住会话、定时巡检、真的发出去。

    为什么需要定时器：主动搭话的定义就是「对方安静了 6 小时以上」，
    而 `route()` 只会在收到消息时被调用 —— 消息来的时候静默已经结束了。
    所以这里起一个守护线程（与 `geyi-curator` / `geyi-scene` 同类），
    `private_active_enabled` 为假时线程根本不会创建，行为与改动前完全一致。
    """

    def __init__(self, runtime, config=None, episodes=None):
        self.r = runtime
        self.store = getattr(runtime, 'store', None)
        self.config = config if config is not None else getattr(runtime, 'config', {})
        if episodes is None:
            try:
                from ..memory.episodes import EpisodeMemory  # noqa: PLC0415 - 避免循环导入
                episodes = EpisodeMemory(self.store, self.config)
            except Exception:  # noqa: BLE001 - 记忆读不出来时退化为「没有可挂钩记忆」
                episodes = None
        self.planner = PrivateActivePlanner(self.store, self.config, episodes)
        self.composer = ProactiveComposer(runtime, self.config)
        self._private_gate = getattr(runtime, 'private_gate', None) or PrivateGate(self.store, self.config)
        self._messages = {}
        self._lock = threading.Lock()
        self._tick_lock = threading.Lock()
        self._thread = None
        self._stop = threading.Event()
        self._last_sweep = 0.0

    # ---------------- 生命周期 ----------------
    def enabled(self) -> bool:
        return self.planner.enabled()

    def tick_seconds(self) -> int:
        return max(30, int(_num(self.config, 'private_active_tick_seconds', 60)))

    def start(self) -> None:
        """幂等启动巡检线程；开关关着时什么都不做。"""
        if not self.enabled() or self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name='geyi-private-active', daemon=True)
        self._thread.start()
        logger.info('私聊主动搭话巡检已启动（每 %d 秒；心动≥%d 级；升段事件延迟 %d 分钟）', self.tick_seconds(),
                    self.planner.min_stage(), int(self.planner.event_delay_seconds() // 60))

    def stop(self) -> None:
        self._stop.set()
        self._thread = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - 巡检线程不许把插件带崩
                logger.exception('私聊主动巡检异常')
            self._stop.wait(self.tick_seconds())

    # ---------------- 会话记忆 ----------------
    def set_consent(self, session_key, allowed: bool) -> None:
        with self._lock:
            self.store.set_setting(KEY_CONSENT + session_key, '1' if allowed else '0')

    def remember(self, msg) -> None:
        """对方发来私聊时登记：刷新静默计时、解除熔断、留下可复用的 event。

        只留最近 `MAX_SESSIONS` 个私聊会话的 event 引用：这是一个长期存活的守护线程，
        不设上限的话私聊用户一多就把 `IncomingMessage`（连带 adapter 事件）全钉在内存里。
        """
        if not self.enabled() or not self._human_private(msg):
            return
        session_key = msg.session.as_text()
        with self._lock:
            self.planner.note_user_message(session_key, msg.text)
            self._messages.pop(session_key, None)
            if len(self._messages) >= MAX_SESSIONS:
                self._messages.pop(next(iter(self._messages)), None)
            self._messages[session_key] = msg

    def _sessions(self):
        with self._lock:
            return list(self._messages.items())

    # ---------------- 巡检 ----------------
    def _human_private(self, msg) -> bool:
        uid = str(msg.sender_id or '').strip()
        if (msg.is_group or msg.session.session_type != 'private' or not uid or uid == '-'
                or uid != str(msg.session.target_id) or getattr(msg, 'sender_is_bot', False)):
            return False
        is_bot_sender = getattr(self.r, '_is_bot_sender', None)
        sender = getattr(getattr(msg.event, 'data', None), 'sender', None) or {}
        return not (callable(is_bot_sender) and is_bot_sender(uid, sender))

    def _relationship_of(self, msg):
        relationship = getattr(self.r, 'relationship', None)
        if relationship is None:
            return {}
        active_for = getattr(relationship, 'active_for', None)
        if callable(active_for) and not active_for(msg):
            return {}
        snap = relationship.snapshot(str(msg.sender_id))
        if snap.get('exempt') or snap.get('locked_until'):
            return {}
        return snap

    def _space_of(self, session_key) -> str:
        try:
            from ..memory.spaces import current_space  # noqa: PLC0415
            return current_space(self.store, session_key)
        except Exception:  # noqa: BLE001
            logger.exception('私聊主动：读取剧情空间失败')
            return ''

    def _topic_of(self, session_key, snapshot=None) -> str:
        """当日谈资：优先关系表里今天已记下的话题，退回 settings 里的旧键。"""
        uid = str(session_key or '').rsplit(':', 1)[-1]
        relationship = getattr(self.r, 'relationship', None)
        if snapshot is None and relationship is not None and uid and uid != '-':
            try:
                snapshot = relationship.snapshot(uid)
            except Exception:  # noqa: BLE001 - 关系快照读不出来就走旧键
                snapshot = {}
        topic = str((snapshot or {}).get('topic') or '')
        if topic:
            return topic
        try:
            return str(self.store.get_setting('topic:' + session_key) or '')
        except Exception:  # noqa: BLE001
            return ''

    # ---------------- 候选人发现（不依赖缓存的消息事件）----------------
    def _session_of(self, uid) -> str:
        """这个 QQ 号最近一次的私聊会话键。首次从 turns 里查，之后存进 settings 复用。"""
        key = 'privactive.sess:' + uid
        try:
            cached = str(self.store.get_setting(key) or '')
        except Exception:  # noqa: BLE001
            cached = ''
        if cached.endswith(':' + uid) and ':private:' in cached:
            return cached
        try:
            row = self.store._conn().execute(
                'SELECT session_key FROM turns WHERE session_key LIKE ? ORDER BY id DESC LIMIT 1',
                ('%:private:%:' + uid,)).fetchone()
        except Exception:  # noqa: BLE001 - 假 store/没有 turns 就当找不到
            return ''
        if row and str(row[0]).endswith(':' + uid):
            try:
                self.store.set_setting(key, row[0])
            except Exception:  # noqa: BLE001
                pass
            return str(row[0])
        return ''

    def _synthetic_msg(self, session_key, uid):
        """用会话键拼一条「占位消息」：只带会话/发送者，**没有事件**，真要发时才造事件（见 `_deliver`）。"""
        parts = str(session_key).split(':')
        if len(parts) != 6 or parts[3] != 'private' or parts[5] != str(uid):
            return None
        return IncomingMessage(
            session=SessionKey(*parts), message_id='', sender_id=str(uid), sender_name='', text='', raw_text='',
            is_group=False, mentioned_bot=False, event=None, proc=getattr(self.r, 'proc', None),
            arrival_seq=0, sender_is_bot=False)

    def _bootstrap(self, session_key) -> str:
        """发现来的会话没有「对方最后说话时间」（缓存里才有）：从 turns 补一次；返回对方最后一句话。"""
        try:
            row = self.store._conn().execute(
                "SELECT content, created_at FROM turns WHERE session_key=? AND role='user' "
                'ORDER BY id DESC LIMIT 1', (session_key,)).fetchone()
        except Exception:  # noqa: BLE001
            return ''
        if row and not self.planner.last_seen(session_key):
            self.planner._set(KEY_SEEN + session_key, int(row[1] or 0))
        return str(row[0] or '') if row else ''

    def _targets(self):
        """缓存里的会话 + 从关系表里发现的候选人。

        后者是 2026-11-21 补的：缓存每次重载就清空，而心动用户 3 天才发一次、特别的人 2 天一次，
        几乎一定不在缓存里——以前这个功能对他们实际上永远不会触发。
        """
        cached = self._sessions()
        have = {str(session_key).rsplit(':', 1)[-1] for session_key, _ in cached}
        relationship = getattr(self.r, 'relationship', None)
        finder = getattr(relationship, 'proactive_candidates', None)
        found = []
        if callable(finder):
            try:
                candidates = finder(self.planner.min_stage(), self.planner.event_min_target())
            except Exception:  # noqa: BLE001
                logger.exception('私聊主动：读取候选人失败')
                candidates = []
            for uid, _stage, _pending in candidates:
                if uid in have:
                    continue
                session_key = self._session_of(uid)
                msg = self._synthetic_msg(session_key, uid) if session_key else None
                if msg is not None:
                    found.append((session_key, msg))
        return cached + found

    SWEEP_SECONDS = 600

    def _sweep_events(self, now) -> None:
        """每 10 分钟最多一次：给已经越过门槛却从没触发过升段事件的人补挂事件（见 sweep_event_starts）。"""
        if not self.config.get('private_active_event_sweep', True):
            return
        stamp = time.time() if now is None else now
        if stamp - self._last_sweep < self.SWEEP_SECONDS:
            return
        self._last_sweep = stamp
        sweeper = getattr(getattr(self.r, 'relationship', None), 'sweep_event_starts', None)
        if not callable(sweeper):
            return
        try:
            for uid, event in sweeper(self.planner.event_min_target(), stamp):
                logger.info('升段事件补触发 | 事件=%s | …%s（从现在起 %d 分钟后主动发起第一次尝试）', event, str(uid)[-4:],
                            int(self.planner.event_delay_seconds() // 60))
        except Exception:  # noqa: BLE001
            logger.exception('私聊主动：升段事件补触发失败')

    def tick(self, now=None):
        """巡检一圈，返回真的发出去的 `[(session_key, 文案)]`。"""
        if not self.enabled() or not self._tick_lock.acquire(blocking=False):
            return []
        try:
            self._sweep_events(now)
            sent = []
            for session_key, msg in self._targets():
                try:
                    result = self._tick_one(session_key, msg, now)
                except Exception:  # noqa: BLE001 - 单个会话异常不影响其他人
                    logger.exception('私聊主动：会话巡检失败')
                    continue
                if result:
                    sent.append((session_key, result))
            return sent
        finally:
            self._tick_lock.release()

    def _available(self, session_key, msg) -> bool:
        return (self.enabled() and self.config.get('private_enabled', False) and self._human_private(msg)
                and self.store.get_setting('private_companion:quiet:' + session_key) != '1')

    def _try_event_opener(self, session_key, msg, uid, snap, space, last_text, now):
        """升段剧情尝试。返回 None = 没有待演事件（继续走平时的主动搭话）；'' = 有事件但这轮没发；否则是发出的文案。"""
        relationship = getattr(self.r, 'relationship', None)
        state_of = getattr(relationship, 'proactive_state', None)
        if not callable(state_of) or not snap:
            return None
        try:
            state = state_of(uid)
        except Exception:  # noqa: BLE001
            logger.exception('私聊主动：读取事件状态失败')
            return None
        if not state.get('pending_event'):
            return None
        stamp = time.time() if now is None else now
        if float(state.get('event_started_at') or 0) <= 0:
            # 本功能上线前就挂起的事件没有开始时间：从现在起算 30 分钟
            ensure = getattr(relationship, 'ensure_event_started_at', None)
            if callable(ensure):
                ensure(uid, stamp)
            return ''
        event, text = self.planner.decide_event(
            session_key, uid, space, state.get('stage'), state, now=now, last_user_text=last_text)
        if event is None:
            log_veto(session_key, text)
            return ''
        with self._lock:
            if session_key in self._messages and self._messages.get(session_key) is not msg:
                return ''                                       # 规划期间对方来了新消息：交给正常对话
            if not self._available(session_key, msg) or self.planner._in_quiet(stamp):
                return ''
            if not self.planner.has_consent(session_key, int(state.get('stage') or 0)):
                return ''
            cost10 = self._private_gate.cost10_by_key(session_key)
            allowed, why = self._private_gate.allow(msg, check_trigger=False, cost10=cost10)
            if not allowed:
                log_veto(session_key, why)
                return ''
            if not self._deliver(msg, text, space):
                return ''
            mark = getattr(relationship, 'mark_event_attempt', None)
            if callable(mark):
                mark(uid, stamp)
            self.planner.note_send(session_key, '', now=now)
            self._private_gate.commit(session_key, cost10)
        logger.info('私聊主动·升段剧情尝试 | 事件=%s | %s', event, session_key[-16:])
        return text

    def _tick_one(self, session_key, msg, now):
        if not self._available(session_key, msg):
            return ''
        cached = session_key in self._messages
        last_text = msg.text if cached else self._bootstrap(session_key)
        snap = self._relationship_of(msg)
        stage = snap.get('stage')
        space = self._space_of(session_key)
        if not space:
            return ''
        opened = self._try_event_opener(session_key, msg, str(msg.sender_id), snap, space, last_text, now)
        if opened is not None:
            return opened
        material = {}
        topic = self._topic_of(session_key, snap)
        number, text, hook_id = self.planner.decide(
            session_key,
            str(msg.sender_id),
            space,
            stage,
            now=now,
            last_user_text=last_text,
            topic=topic,
            pending_event=snap.get('pending_event'),
            event_turns=snap.get('event_turns'),
            material=material,
        )
        if number is None:
            log_veto(session_key, text)
            return ''
        # 心动及以上：模型发挥（失败用固定模板）；放持锁段之前，生成几秒里状态变了会被复核丢掉。
        seed_id = ''
        source = '模板'
        if int(stage) >= HIGH_STAGE and self.composer.enabled():
            composed, seed_id = self.composer.compose(
                session_key, int(stage), material, topic, material.get('silence') or 0, now=now)
            if composed:
                text, source = composed, '模型'
            else:
                seed_id = ''
        with self._lock:
            # 生成计划期间收到新消息、玩家退出、剧情切换或挂起时，丢掉旧计划。
            if ((session_key in self._messages and self._messages.get(session_key) is not msg)
                    or not self._available(session_key, msg)):
                return ''
            current = self._relationship_of(msg)
            if (current.get('stage') != stage or self._space_of(session_key) != space
                    or not self.planner.has_consent(session_key, int(stage))):
                return ''
            if current.get('pending_event') and (int(stage) >= HIGH_STAGE or current.get('event_turns')):
                return ''
            if self.planner._in_quiet(time.time() if now is None else now):
                return ''
            cost10 = self._private_gate.cost10_by_key(session_key)
            allowed, why = self._private_gate.allow(msg, check_trigger=False, cost10=cost10)
            if not allowed:
                log_veto(session_key, why)
                return ''
            if not self._deliver(msg, text, space):
                return ''
            self.planner.note_send(session_key, hook_id, now=now)
            self._private_gate.commit(session_key, cost10)
            if source == '模型':
                self.composer.note_sent(session_key, seed_id, text)
        logger.info('私聊主动搭话 | 来源=%s | 模板=%s | 种子=%s | %s', source, number, seed_id or '-', session_key[-16:])
        self._maybe_picture(msg, text, int(stage), seed_id)
        return text

    def _maybe_picture(self, msg, text: str, stage: int, seed_id: str) -> None:
        """周期性主动私聊发出后，按概率再带一张图（不占用户额度，每人每天最多一张；默认关，见 image_proactive_enabled）。"""
        service = getattr(self.r, 'image_service', None)
        if service is None:
            return
        try:
            from .private_active_compose import SEEDS  # noqa: PLC0415
            seed_text = next((item[1] for item in SEEDS if item[0] == seed_id), '')
            service.maybe_proactive(msg, text, stage, seed_text)
        except Exception:  # noqa: BLE001 - 配图只是锦上添花
            logger.exception('私聊主动：安排配图失败')

    def _deliver(self, msg, text, space) -> bool:
        # 静默/睡着时不该有任何外发——主动搭话是唯一「不请自来」的消息，也是作息开关唯一漏掉的出口。
        session_key = msg.session.as_text()
        gate = getattr(self.r, 'is_resting', None)
        if callable(gate):
            try:
                if gate(session_key):
                    log_veto(session_key, 'resting')
                    return False
            except Exception:  # noqa: BLE001 - 判不出来就按可以发处理，别把功能卡死
                logger.exception('私聊主动：休息状态检查失败')
        sleep = getattr(self.r, 'sleep', None)
        phase = getattr(sleep, 'phase', None)
        if callable(phase):
            try:
                if str(phase() or '') == 'asleep':
                    log_veto(session_key, 'asleep')
                    return False
            except Exception:  # noqa: BLE001
                logger.exception('私聊主动：作息状态检查失败')
        reply = getattr(self.r, 'reply', None)
        if not callable(reply):
            return False
        if getattr(msg, 'event', None) is None:
            # 发现来的会话：手里没有对方的消息事件，造一个能发私聊的事件（找不到对应账号就不发）
            maker = getattr(self.r, 'make_proactive_event', None)
            if callable(maker):
                event = maker(msg.session.bot_hash)
                if event is None:
                    log_veto(session_key, 'no_event')
                    return False
                msg = dataclasses.replace(msg, event=event)
        try:
            result = reply(msg, escape_message_text(text))
        except Exception:  # noqa: BLE001
            logger.exception('私聊主动：发送失败')
            return False
        if result is None:
            return False
        accepted = bool(getattr(result, 'accepted', result))
        if not accepted:
            logger.info('私聊主动发送被拒 | %s', str(getattr(result, 'error', ''))[:40])
            return False
        track = getattr(self.r, '_track_self_sent', None)
        if callable(track):
            try:
                track(msg.session, text, False, space_id=space)
            except Exception:  # noqa: BLE001
                logger.exception('私聊主动：记录自发消息失败')
        return True
