# -*- encoding: utf-8 -*-
"""好感度状态机：**纯代码，不碰数据库、不碰模型**。

所有"难度"都在这里，评审（LLM）只能给建议，最终加多少、能不能升级由这里说了算：

- 单条加减分夹紧；每日加分上限；同类行为当日递减；高阶段边际收益更低；
- 升级需要同时满足：分数达标 + 有效天数达标 + （4/5 阶段）羁绊事件完成；每天最多升一级；
  天数或事件没到时，分数最多停在下一档门槛，不能"存分"；
- 降级很难：分数有下限，且只有持续的恶劣行为（bad_streak）才会让阶段掉一级；
- 连续 pushy / 超前 / 刷屏会进入冷却（locked_until），冷却期内不加分。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field

from .stages import ALLOWED_ADVANCE, MAX_STAGE, THUNDER_EVENT

# 视为"恶劣"的标签：连续出现会触发冷却/降级
BAD_TAGS = frozenset({'rude', 'pushy', 'flirt_early', 'spam', 'lie'})
ALL_TAGS = frozenset({'care', 'share', 'humor', 'curious_lore', 'respect', 'neutral',
                      'presence', 'event', 'judge_fail', 'overstep'} | BAD_TAGS)
_DEFAULT_TAG_DAILY_LIMIT = 4


@dataclass
class Params:
    thresholds: tuple = (0, 15, 50, 110, 170, 280)
    # 与 config.py 的线上默认保持一致；配置文件仍可按部署覆盖。
    min_days: tuple = (0, 1, 2, 5, 10, 15)
    daily_cap: tuple = (14, 14, 14, 12, 11, 10)
    stage_factor: tuple = (1.0, 1.0, 0.95, 0.9, 0.85, 0.8)
    delta_min: int = -3
    # 2026-11-06：单次上限从 2 提到 3。评审给 1~3 分（1=日常有来有往，2=明显用心，
    # 3=真的走进心里、一天最多一两次），这里只做保险夹紧。
    delta_max: int = 3
    # 默认同标签前四次按常规计分，第五、六次仅 +2 或 +3 的互动额外乘 0.5。
    tag_daily_limit: int = _DEFAULT_TAG_DAILY_LIMIT
    max_affection: float = 300.0
    presence_bonus: int = 1
    lock_hours: float = 4.0
    bad_streak_lock: int = 3
    demote_margin: float = 25.0
    # 每一档"能不能升级"都要先演完一件小事件（2026-11 起改为 C~G，五档各一件；
    # A/B 是旧版关卡，保留在 stages.EVENTS 里兼容旧存档，但不再挂到任何一档上）。
    # 2026-11-17：「特别的人」这一档改回 B（说出心意）——最高阶段本就必须先把心意说出口，
    # 否则用户能和歌伊升到最亲密，却从没听她说过一次喜欢。
    event_stages: dict = field(default_factory=lambda: {1: 'C', 2: 'D', 3: 'E', 4: THUNDER_EVENT, 5: 'B'})
    event_timeout_turns: int = 6
    event_bonus: float = 4.0
    # 边际递减：当天已经记过 `diminish_after` 次有效互动之后，
    # 后续加分的增量乘以 `diminish_factor`。当前默认前 6 次足额、之后按 0.75 倍，
    # 给长聊留下更多正反馈，同时仍受每日上限约束。
    # presence 不计入次数、也不打折（每天第一次来的 +1 固定）。
    diminish_after: int = 6
    diminish_factor: float = 0.75


def params_from_config(cfg: dict | None) -> Params:
    """从配置读取可调项；缺省/非法一律回退默认值（改坏配置不能让系统失控）。"""
    p = Params()
    cfg = cfg or {}

    def seq(key, current, cast):
        raw = cfg.get(key)
        if isinstance(raw, (list, tuple)) and len(raw) == len(current):
            try:
                return tuple(cast(x) for x in raw)
            except (TypeError, ValueError):
                return current
        return current

    p.thresholds = seq('galgame_thresholds', p.thresholds, float)
    p.min_days = seq('galgame_min_days', p.min_days, int)
    p.daily_cap = seq('galgame_daily_cap', p.daily_cap, float)
    # 同一个标签每天记几次分：只接受 1~10 的正常整数，脏值一律回默认
    try:
        limit = int(cfg.get('galgame_tag_daily_limit', p.tag_daily_limit))
    except (TypeError, ValueError):
        limit = p.tag_daily_limit
    p.tag_daily_limit = limit if 1 <= limit <= 10 else Params().tag_daily_limit
    # 边际递减：次数 0~20，倍率 0~1（0 会把后续加分全归零，配置里允许但默认 0.75）
    try:
        after = int(cfg.get('galgame_diminish_after', p.diminish_after))
    except (TypeError, ValueError):
        after = p.diminish_after
    if not 0 <= after <= 20:
        after = Params().diminish_after
    p.diminish_after = after
    try:
        factor = float(cfg.get('galgame_diminish_factor', p.diminish_factor))
    except (TypeError, ValueError):
        factor = p.diminish_factor
    p.diminish_factor = factor if 0.0 <= factor <= 1.0 else Params().diminish_factor
    # 演完一件羁绊事件的额外好感（0~20）：走配置是为了线上不重启也能调
    try:
        bonus = float(cfg.get('galgame_event_bonus', p.event_bonus))
    except (TypeError, ValueError):
        bonus = p.event_bonus
    p.event_bonus = bonus if 0.0 <= bonus <= 20.0 else Params().event_bonus
    # 阈值必须单调不减，否则升级逻辑会乱
    if any(b < a for a, b in zip(p.thresholds, p.thresholds[1:])):
        p.thresholds = Params().thresholds
    return p


@dataclass
class Relation:
    user_id: str
    affection: float = 0.0
    stage: int = 0
    stage_since: float = 0.0
    days_active: int = 0
    last_day: str = ''
    gain_today: float = 0.0
    tag_counts: dict = field(default_factory=dict)
    bad_streak: int = 0
    locked_until: float = 0.0
    last_advance_day: str = ''
    mood: str = ''
    mood_until: float = 0.0
    flags: dict = field(default_factory=dict)
    updated_at: float = 0.0

    @property
    def thunder_pending(self) -> bool:
        return self.stage == 3 and self.flags.get('pending_event') == THUNDER_EVENT

    def to_row(self) -> dict:
        data = {
            'affection': round(float(self.affection), 3), 'stage': int(self.stage),
            'stage_since': float(self.stage_since), 'days_active': int(self.days_active),
            'last_day': self.last_day, 'gain_today': round(float(self.gain_today), 3),
            'bad_streak': int(self.bad_streak), 'locked_until': float(self.locked_until),
            'last_advance_day': self.last_advance_day, 'mood': self.mood,
            'mood_until': float(self.mood_until), 'updated_at': float(self.updated_at),
            'tag_counts': json.dumps(self.tag_counts, ensure_ascii=False),
            'flags': json.dumps(self.flags, ensure_ascii=False),
        }
        return data

    @classmethod
    def from_row(cls, user_id: str, row: dict) -> 'Relation':
        def load(raw):
            try:
                value = json.loads(raw or '{}')
                return value if isinstance(value, dict) else {}
            except (TypeError, ValueError):
                return {}
        return cls(
            user_id=str(user_id),
            affection=float(row.get('affection') or 0.0),
            stage=max(0, min(MAX_STAGE, int(row.get('stage') or 0))),
            stage_since=float(row.get('stage_since') or 0.0),
            days_active=int(row.get('days_active') or 0),
            last_day=str(row.get('last_day') or ''),
            gain_today=float(row.get('gain_today') or 0.0),
            tag_counts=load(row.get('tag_counts')),
            bad_streak=int(row.get('bad_streak') or 0),
            locked_until=float(row.get('locked_until') or 0.0),
            last_advance_day=str(row.get('last_advance_day') or ''),
            mood=str(row.get('mood') or ''),
            mood_until=float(row.get('mood_until') or 0.0),
            flags=load(row.get('flags')),
            updated_at=float(row.get('updated_at') or 0.0),
        )


@dataclass
class Outcome:
    applied: float = 0.0
    note: str = ''
    stage_before: int = 0
    stage_after: int = 0
    event_started: str = ''
    new_day: bool = False

    @property
    def stage_changed(self) -> bool:
        return self.stage_after != self.stage_before


def day_key(now: float) -> str:
    return time.strftime('%Y-%m-%d', time.localtime(now))


def touch_day(rel: Relation, now: float) -> bool:
    """进入新的一天：有效日 +1，当日计数清零。返回是否是新的一天。"""
    key = day_key(now)
    if rel.last_day == key:
        return False
    rel.last_day = key
    rel.days_active += 1
    rel.gain_today = 0.0
    rel.tag_counts = {}
    return True


def _gate_cap(rel: Relation, p: Params) -> float:
    """分数封顶：天数或事件没到时，最多停在下一档门槛（不能存分）。"""
    if rel.stage >= MAX_STAGE:
        return p.max_affection
    nxt = rel.stage + 1
    blocked = rel.days_active < p.min_days[nxt]
    event = p.event_stages.get(nxt)
    if event and not rel.flags.get(f'event_{event}_done'):
        blocked = True
    return p.thresholds[nxt] if blocked else p.max_affection


def _clear_thunder_progress(rel: Relation) -> None:
    rel.flags.pop('event_F_disclosure', None)
    rel.flags.pop('event_F_disclosed_at', None)
    rel.flags.pop('event_F_response_turns', None)


def _try_advance(rel: Relation, now: float, p: Params, out: Outcome) -> None:
    if rel.flags.get('pending_event') == THUNDER_EVENT and not rel.thunder_pending:
        _clear_thunder_progress(rel)
        rel.flags['pending_event'] = ''
        rel.flags['event_turns'] = 0
    if rel.stage >= MAX_STAGE:
        return
    today = day_key(now)
    if rel.last_advance_day == today:
        return                                    # 每天最多升一级
    nxt = rel.stage + 1
    if rel.affection < p.thresholds[nxt] or rel.days_active < p.min_days[nxt]:
        return
    event = p.event_stages.get(nxt)
    if event and not rel.flags.get(f'event_{event}_done'):
        if not rel.flags.get('pending_event'):
            if event == THUNDER_EVENT:
                _clear_thunder_progress(rel)
            rel.flags['pending_event'] = event
            rel.flags['event_turns'] = 0
            # 「第一次触及门槛」的时刻：私聊主动搭话据此在半小时后发起第一次升段剧情尝试
            # （见 routing/private_active.py）；重置尝试计数，免得沿用上一次事件的。
            rel.flags['event_started_at'] = float(now)
            rel.flags['pa_event_attempts'] = 0
            rel.flags.pop('pa_event_last_at', None)
            out.event_started = event
        return
    rel.stage = nxt
    rel.stage_since = now
    rel.last_advance_day = today
    rel.flags['impression_dirty'] = True
    out.stage_after = nxt


def _try_demote(rel: Relation, now: float, p: Params, out: Outcome) -> None:
    if rel.stage <= 0:
        return
    floor = max(0.0, p.thresholds[rel.stage] - p.demote_margin)
    if rel.affection <= floor and rel.bad_streak >= p.bad_streak_lock:
        if rel.flags.get('pending_event') == THUNDER_EVENT:
            _clear_thunder_progress(rel)
            rel.flags['pending_event'] = ''
            rel.flags['event_turns'] = 0
        rel.stage -= 1
        rel.stage_since = now
        rel.affection = p.thresholds[rel.stage] + 5.0
        rel.bad_streak = 0
        rel.flags['impression_dirty'] = True
        out.stage_after = rel.stage
        out.note = (out.note + ' demoted').strip()


def apply_delta(rel: Relation, delta: int, tag: str, now: float, p: Params,
                scale: float = 1.0) -> Outcome:
    """应用一次加减分。所有夹紧、递减、门槛都在这里。

    `scale` 只缩放**加分**（沉浸篇章按系数折算，其余夹紧/递减/日上限照旧）；扣分不缩放。
    """
    out = Outcome(stage_before=rel.stage, stage_after=rel.stage)
    out.new_day = touch_day(rel, now)
    tag = tag if tag in ALL_TAGS else 'neutral'
    try:
        delta = int(delta)
    except (TypeError, ValueError):
        delta = 0
    delta = max(p.delta_min, min(p.delta_max, delta))

    if delta > 0:
        if rel.locked_until > now:
            out.note = 'locked'
        else:
            seen = int(rel.tag_counts.get(tag, 0))
            limit = max(1, int(p.tag_daily_limit))
            discounted_repeat = (
                limit == _DEFAULT_TAG_DAILY_LIMIT and limit <= seen < limit + 2
                and delta >= 2 and tag != 'presence'
            )
            if seen >= limit and not discounted_repeat:
                out.note = 'diminished'
            else:
                eff = delta * p.stage_factor[rel.stage] * max(0.0, float(scale))
                if discounted_repeat:
                    eff *= 0.5
                # 边际递减：当天前 `diminish_after` 次有效互动足额，之后每句打折。
                # presence 不参与（它本身就是"每天来一次"的固定小奖励）。
                if tag != 'presence' and p.diminish_after > 0:
                    scored = sum(int(v) for k, v in rel.tag_counts.items() if k != 'presence')
                    if scored >= p.diminish_after:
                        eff *= p.diminish_factor
                eff = max(0.0, min(eff, p.daily_cap[rel.stage] - rel.gain_today))
                rel.tag_counts[tag] = seen + 1
                rel.gain_today += eff
                out.applied = eff
                if eff > 0:
                    rel.bad_streak = 0
                elif rel.gain_today >= p.daily_cap[rel.stage]:
                    out.note = 'daily_cap'
    elif delta < 0:
        out.applied = float(delta)
        # 扣分从「今日已赚」里扣回去：日上限因此约束的是**净收益**，
        # 不会出现"满额后所有互动都 0 分、只有扣分生效"（2026-11-10 抽查发现）。
        # 刻意不限制单次扣分：恶劣行为该照常扣历史分（持续恶劣会掉级的测试依赖它）。
        rel.gain_today = max(0.0, float(rel.gain_today) + out.applied)
        if tag in BAD_TAGS:
            rel.bad_streak += 1
            if rel.bad_streak >= p.bad_streak_lock:
                rel.locked_until = max(rel.locked_until, now + p.lock_hours * 3600)
                out.note = 'lock_started'

    floor = max(0.0, p.thresholds[rel.stage] - p.demote_margin) if rel.stage > 0 else 0.0
    new_value = rel.affection + out.applied
    if out.applied < 0:
        new_value = max(floor, new_value)
    new_value = min(new_value, max(rel.affection, _gate_cap(rel, p)))
    new_value = max(0.0, min(new_value, p.max_affection))
    out.applied = new_value - rel.affection
    rel.affection = new_value
    rel.updated_at = now

    _try_advance(rel, now, p, out)
    _try_demote(rel, now, p, out)
    return out


def apply_presence(rel: Relation, now: float, p: Params) -> Outcome:
    """每天第一次有效互动的小奖励：养成"每天来"的习惯，同时推进有效日。"""
    return apply_delta(rel, p.presence_bonus, 'presence', now, p)


def complete_event(rel: Relation, event: str, now: float, p: Params) -> Outcome:
    """羁绊事件演完：置位 + 小额加分 + 尝试升级。"""
    out = Outcome(stage_before=rel.stage, stage_after=rel.stage)
    if event == THUNDER_EVENT:
        _clear_thunder_progress(rel)
    out.new_day = touch_day(rel, now)
    rel.flags[f'event_{event}_done'] = True
    rel.flags['pending_event'] = ''
    rel.flags['event_turns'] = 0
    rel.flags.setdefault('milestones', []).append({'event': event, 'at': now})
    rel.affection = min(p.max_affection, rel.affection + p.event_bonus)
    out.applied = p.event_bonus
    out.note = f'event_{event}_done'
    rel.updated_at = now
    _try_advance(rel, now, p, out)
    return out


def set_stage(rel: Relation, stage: int, now: float, p: Params) -> None:
    """骰主手动设阶段（调试/补偿用）：同时把分数和天数对齐到该阶段，事件视为已完成。"""
    stage = max(0, min(MAX_STAGE, int(stage)))
    rel.stage = stage
    rel.stage_since = now
    rel.affection = float(p.thresholds[stage])
    rel.days_active = max(rel.days_active, p.min_days[stage])
    rel.bad_streak = 0
    rel.locked_until = 0.0
    for nxt, event in p.event_stages.items():
        if nxt <= stage:
            rel.flags[f'event_{event}_done'] = True
    _clear_thunder_progress(rel)
    if rel.flags.get('pending_event') == THUNDER_EVENT:
        rel.flags['event_turns'] = 0
    rel.flags['pending_event'] = ''
    rel.flags['impression_dirty'] = True
    rel.updated_at = now


def allowed_advance(stage: int) -> int:
    return ALLOWED_ADVANCE[max(0, min(MAX_STAGE, int(stage)))]


# ---------------- 规则层（无需 LLM） ----------------
_PUNCT = re.compile(r'[\s\W_]+', re.UNICODE)
_NARRATION = re.compile(r'[（(][^）)]{2,}[）)]|\*[^*]{2,}\*')


def is_trivial(text: str, min_chars: int = 4) -> bool:
    """"嗯""哦""?""哈哈"这种没有信息量的话，不值得评审。"""
    return len(_PUNCT.sub('', str(text or ''))) < max(1, int(min_chars))


def is_narration_hijack(text: str) -> bool:
    """用户用（动作/旁白）替她做决定：括号内容占大头且在写"你"。"""
    raw = str(text or '')
    spans = _NARRATION.findall(raw)
    if not spans:
        return False
    inside = sum(len(s) for s in spans)
    wrote_you = any('你' in s for s in spans)
    return wrote_you and inside >= 12 and inside * 2 >= len(raw)


def is_repeat(text: str, recent, similarity, window_seconds: float = 1800.0,
              now: float | None = None) -> bool:
    """和**最近一段时间内**自己说过的话高度相似（复读/刷屏）。

    2026-11-10 抽查修掉三个误判源（7 天 30 条 spam 里约 1/4 是冤枉的）：

    1. **没有时间窗**：以前只看"最近 4 条用户消息"，而低频私聊的 8 轮历史能横跨
       好几天——三天后说同一句口头禅被判刷屏（实测间隔 4088 分钟）。
    2. **引用前缀**：`【引用消息】` 四个字每条引用回复都带，短句被它抬到 0.85 以上。
    3. **短句寒暄**：`晚安歌伊`/`歌伊晚上好` 这种 4~6 字问候，字符集相似度天然高。

    因此：先剥前缀 → 去标点 → 不足 6 字不算 → 只比 window 内的 → 长度差太多不比 →
    阈值提到 0.95（长句仍可命中换说法的复读）。
    """
    cur = _PUNCT.sub('', strip_chat_prefix(text))
    if len(cur) < 6:
        return False
    now = time.time() if now is None else float(now)
    for old in list(recent)[-4:]:
        old_text, old_ts = (old[0], float(old[1] or 0)) if isinstance(old, (tuple, list)) and len(old) >= 2 \
            else (old, 0.0)
        if window_seconds > 0 and old_ts > 0 and (now - old_ts) > window_seconds:
            continue
        old_norm = _PUNCT.sub('', strip_chat_prefix(old_text))
        if not old_norm:
            continue
        if old_norm == cur:
            return True
        # 长度差一倍以上的，不可能是"复读同一句"（防"歌伊好的" vs "歌伊因为想你了"）
        if min(len(cur), len(old_norm)) / max(len(cur), len(old_norm)) < 0.6:
            continue
        if similarity(cur, old_norm) >= 0.95:
            return True
    return False


_RE_CQ = re.compile(r'\[(?:CQ|OP):[^\]]*\]')


def strip_chat_prefix(text: str) -> str:
    """剥掉 QQ 引用/表情码/@ 前缀，只留用户真正说的话。

    这些前缀与内容无关，却会显著抬高字符集相似度（`【引用消息】` 每条都一样）。
    """
    s = str(text or '')
    s = _RE_CQ.sub('', s)
    s = s.replace('【引用消息】', '')
    s = re.sub(r'@[^\s@]{1,24}', '', s)
    return s.strip()
