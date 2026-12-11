# -*- encoding: utf-8 -*-
"""篇章提醒：一段沉浸故事演得太长、或拖得太久时，劝玩家歇一歇。

只管一件事：在**已经发出回复之后**判断要不要发一条固定的小提醒。不参与生成、
不进上下文、不进回顾，也不消耗额度——提醒本身不是「歌伊又聊了一句」。

触发条件（任一满足即算到点）：
  - 这一段里歌伊已经回了 `REPLY_LIMIT` 条真实回复（旁白/提示不算）；
  - 从进入这一段起已经过了 `HOURS_LIMIT` 小时。

计数为什么要单独存
------------------
`turns` 表每个会话只保留最近 `KEEP_TURNS_PER_SESSION`（200）条。玩家一轮里连发好几句话时，
窗口里能剩的助手轮次会被挤掉，光数窗口永远到不了 40（实测就是这么漏的）。
所以计数落在 `settings` 里（`state['replies']`），每次钩子只把**新增的**那几条加上去：
一条 SQL 数出 `seq > max(篇章边界, 已计 last_seq)` 的真实回复条数与其中最新的 seq，
`replies += 条数`，`last_seq = 最新 seq`。`turns.seq` 单调递增，所以：
  - 第一次进来 `last_seq=0`，窗口里现存的真实回复被一次性回填；
  - 之后每成功回一条只加一，窗口怎么淘汰都不影响；
  - 同一条回复被钩子碰两次（第二次数到 0 条）也不会重复计。

去重按「这一次进入」算：状态里记 `space_id + space_generation + 边界`。
暂停后续接、续接另一篇、新开一篇都会换 generation，于是自然重新计数；
同一秒内暂停再续接也区分得开。重载、重启都不影响——状态在 settings 里。

状态字段：`replies`（这一段累计的真实回复数）、`last_seq`（已计入的最大助手轮次）、
`sent_at`（已发出的一次）、`attempts`（发过几次）、`inflight`（正在发）。
名额在事务里先占下，回复在事务外做：既不会并发发两条，也不会因为一次失败就永远不再提醒。

清理：`storage/database.py::purge_user_facts`（「忘了我」）按 `chapter.reminder:` 前缀一起删，
所以这里不再单独提供清理函数，免得两处逻辑漂移。
"""

from __future__ import annotations

import json
import logging
import time

from .spaces import current_space, snapshot_space, space_boundary

logger = logging.getLogger(__name__)

STATE_PREFIX = 'chapter.reminder:'
REPLY_LIMIT = 40
HOURS_LIMIT = 48
# 发送失败的重试上限：提醒是锦上添花，绝不因为发不出去而反复轰炸或拖住主流程。
MAX_ATTEMPTS = 2

REMINDER_TEXT = (
    '不知不觉，我们已经在这段故事里走了很长一段路呢。'
    '想歇一歇的话，发「沉浸模式关」就好。'
    '等你想继续时，发「续接剧情」，我再陪你接着走。'
)

_REPLY_SQL = (
    "SELECT COUNT(*), MAX(seq) FROM turns WHERE session_key=? AND role='assistant' AND seq>? "
    "AND json_extract(metadata,'$.space_id')=? "
    "AND json_extract(metadata,'$.outer_role')='assistant'"
)


def state_key(session_key: str, space_id: str) -> str:
    return f'{STATE_PREFIX}{session_key}:{space_id}'


def _load(store, session_key: str, space_id: str) -> dict:
    try:
        raw = store.get_setting(state_key(session_key, space_id))
        data = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(store, session_key: str, space_id: str, state: dict) -> None:
    store.set_setting(state_key(session_key, space_id), json.dumps(state, ensure_ascii=False))


def marker_of(store, session_key: str, space_id: str) -> str:
    """这一次进入的指纹：篇章代际 + 冻结边界。任何一次重新进入都会换指纹。"""
    snap = snapshot_space(store, session_key)
    boundary = space_boundary(store, session_key, space_id)
    generation = int(snap.get('generation') or 0) if snap.get('space_id') == space_id else 0
    return f"{generation}:{int(boundary.get('source_seq') or 0)}:{int(boundary.get('ts') or 0)}"


def frozen_space(msg) -> str:
    """消息冻结时记下的空间；老消息没有这个字段就返回 ''（不做判断）。"""
    return str(getattr(msg, 'memory_space_id', '') or '')


def frozen_generation(msg) -> int | None:
    """消息冻结时记下的 scene 代际；没有就当不知道。"""
    value = getattr(msg, 'space_generation', None)
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _window_counts(store, session_key: str, space_id: str, after_seq: int) -> tuple[int, int]:
    """一次查出「还有几条没算过的真实回复」和「其中最新的 seq」。

    只数 `seq > after_seq` 的行，所以调用方把 `after_seq` 取成
    `max(篇章边界, 已计的 last_seq)` 时就得到**本次新增**的条数：
    第一次 `last_seq=0`，自然把窗口里现存的真实回复全部回填。
    """
    row = store._conn().execute(
        _REPLY_SQL, (session_key, int(after_seq), space_id)).fetchone()
    if not row:
        return 0, 0
    return int(row[0] or 0), int(row[1]) if row[1] is not None else 0


def due(store, session_key: str, space_id: str, now: float | None = None) -> bool:
    """到点了吗（只看条件，不看是否已经提醒过）。给测试和「提醒状态」用。

    「多少条回复」只认持久计数：turns 窗口会被 200 条挤掉，拿窗口数当条件会永远差一点。
    """
    boundary = space_boundary(store, session_key, space_id)
    if not boundary.get('ts'):
        return False
    elapsed = (time.time() if now is None else float(now)) - int(boundary.get('ts') or 0)
    if elapsed >= HOURS_LIMIT * 3600:
        return True
    return int(_load(store, session_key, space_id).get('replies') or 0) >= REPLY_LIMIT


def already_sent(store, session_key: str, space_id: str) -> bool:
    """这一段（同一次进入）是否已经真的提醒过；失败的不算已提醒。"""
    state = _load(store, session_key, space_id)
    if str(state.get('marker') or '') != marker_of(store, session_key, space_id):
        return False
    return bool(state.get('sent_at'))


def _due_state(state: dict, boundary: dict, now: float | None) -> bool:
    if not boundary.get('ts'):
        return False
    elapsed = (time.time() if now is None else float(now)) - int(boundary.get('ts') or 0)
    if elapsed >= HOURS_LIMIT * 3600:
        return True
    return int(state.get('replies') or 0) >= REPLY_LIMIT


def _prepare(store, session_key: str, space_id: str, generation: int | None = None,
             now: float | None = None) -> tuple[dict | None, str]:
    """同一个事务里：校验代际 → 把这条真实回复记上 → 到点就占下发送名额。

    返回 `(state, verdict)`，verdict 取 `send` / `wait`（还没到点）/ `skip`（已发过、
    正在发、重试用尽、或已经换了篇）。计数与预留同事务，避免并发钩子各加一次。
    """
    with store.transaction():
        if generation is not None:
            snap = snapshot_space(store, session_key)
            if snap.get('space_id') != space_id or int(snap.get('generation') or 0) != generation:
                return None, 'skip'
        marker = marker_of(store, session_key, space_id)
        state = _load(store, session_key, space_id)
        if str(state.get('marker') or '') != marker:
            # 新的一次进入：从头数，last_seq=0 让下面这条 SQL 顺带回填窗口里现存的真实回复
            state = {'marker': marker, 'attempts': 0, 'replies': 0, 'last_seq': 0}
        boundary = space_boundary(store, session_key, space_id)
        floor = max(int(boundary.get('source_seq') or 0), int(state.get('last_seq') or 0))
        added, newest = _window_counts(store, session_key, space_id, floor)
        state['replies'] = int(state.get('replies') or 0) + added
        if newest:
            state['last_seq'] = newest
        verdict = 'wait'
        if _due_state(state, boundary, now):
            if state.get('sent_at') or state.get('inflight') or int(state.get('attempts') or 0) >= MAX_ATTEMPTS:
                verdict = 'skip'
            else:
                state['attempts'] = int(state.get('attempts') or 0) + 1
                state['inflight'] = True
                verdict = 'send'
        _save(store, session_key, space_id, state)
        return state, verdict


def _finish(store, session_key: str, space_id: str, marker: str, sent: bool) -> None:
    with store.transaction():
        state = _load(store, session_key, space_id)
        if str(state.get('marker') or '') != marker:
            return
        state['inflight'] = False
        if sent:
            state['sent_at'] = int(time.time())
        _save(store, session_key, space_id, state)


def _still_here(runtime, session_key: str, space_id: str, marker: str) -> bool:
    """回复前最后一道闸：还在同一段、同一代际，且沉浸没有被全局关掉。"""
    if not bool(runtime.config.get('immersion_enabled', True)):
        return False
    if current_space(runtime.store, session_key) != space_id:
        return False
    return marker_of(runtime.store, session_key, space_id) == marker


def maybe_send(runtime, msg, now: float | None = None) -> bool:
    """在一条私聊回复已经落库之后调用；真发出提醒才返回 True。

    任何异常都吞掉：提醒失败不能影响已经发出去的那句回复，也不能让调用方（回复流程）报错。
    占下的名额一定有收尾：发送端抛异常也会清掉 inflight，只留下一次尝试计数。
    """
    try:
        if getattr(msg, 'is_group', False):
            return False
        session_key = msg.session.as_text()
        space_id = current_space(runtime.store, session_key)
        if not space_id.startswith('story:'):
            return False
        frozen = frozen_space(msg)
        if frozen and frozen != space_id:
            # 这条回复属于另一篇：原回复落库后用户已经切走了，别在新篇里发旧提醒
            return False
        from . import immersion as immersion_mod
        if immersion_mod.get_card(runtime.store, session_key, space_id) is None:
            return False
        state, verdict = _prepare(runtime.store, session_key, space_id, frozen_generation(msg), now)
        if verdict != 'send' or state is None:
            return False
        marker = str(state.get('marker') or '')
        sent = False
        try:
            if _still_here(runtime, session_key, space_id, marker):
                sent = bool(runtime.reply(msg, REMINDER_TEXT).accepted)
        finally:
            try:
                _finish(runtime.store, session_key, space_id, marker, sent)
            except Exception:  # noqa: BLE001
                logger.debug('篇章提醒状态收尾失败（不影响已经发出的回复）', exc_info=True)
        return sent
    except Exception:  # noqa: BLE001
        return False
