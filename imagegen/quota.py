# -*- encoding: utf-8 -*-
"""生图额度（骰主 2026-11-22 定）：

- 用户主动调用：**赞助者**才能用；二档每天 5 张、一档每天 3 张（`image_daily_quota_tier2/tier1`），骰主不限；
  赞助到期后档位为 0（经 `sponsors.tier_of`），额度随之失效；
- 歌伊**主动**触发（挂在主动私聊后面）：不占用户额度，但每人每天最多 1 张（`image_proactive_daily_per_user`）；
- 按**本地日期**、按**人**（QQ 号）计，群聊和私聊共用同一份。

计数存 settings：`imagegen.user:<uid>` / `imagegen.proactive:<uid>` = `YYYYMMDD:n`。读-改-写由调用方持锁；
`reserve` 先占位再生图，失败/婉拒 `release` 退回——生图要二十多秒，不先占位的话连发几条能突破额度。
"""

from __future__ import annotations

import time

from ..runtime import sponsors

KEY_USER = 'imagegen.user:'
KEY_PROACTIVE = 'imagegen.proactive:'

QUOTA_KEYS = {1: ('image_daily_quota_tier1', 3), 2: ('image_daily_quota_tier2', 5)}


def _today(now: float) -> str:
    return time.strftime('%Y%m%d', time.localtime(now))


def _int(value, default=0) -> int:
    try:
        return max(0, int(float(value)))
    except (TypeError, ValueError):
        return default


def daily_limit(config: dict, uid, is_master: bool = False, now: float | None = None):
    """今天最多能主动要几张：None = 不限（骰主），0 = 没有资格（非赞助者/已到期）。"""
    if is_master:
        return None
    tier = sponsors.tier_of(config, uid, now)
    if tier <= 0:
        return 0
    key, default = QUOTA_KEYS.get(min(tier, 2), QUOTA_KEYS[1])
    return _int(config.get(key, default), default)


def _used(store, key: str, now: float) -> int:
    raw = str(store.get_setting(key) or '')
    day, _, count = raw.partition(':')
    return _int(count) if day == _today(now) else 0


def _bump(store, key: str, delta: int, now: float) -> int:
    used = max(0, _used(store, key, now) + delta)
    store.set_setting(key, f'{_today(now)}:{used}')
    return used


def used_today(store, uid, now: float | None = None) -> int:
    return _used(store, KEY_USER + str(uid), time.time() if now is None else now)


def reserve(store, uid, limit, now: float | None = None) -> bool:
    """占一个名额；`limit=None` 不限（仍然记数，方便看用量）。额度用完返回 False。"""
    now = time.time() if now is None else now
    key = KEY_USER + str(uid)
    if limit is not None and _used(store, key, now) >= int(limit):
        return False
    _bump(store, key, 1, now)
    return True


def release(store, uid, now: float | None = None) -> None:
    _bump(store, KEY_USER + str(uid), -1, time.time() if now is None else now)


def proactive_used(store, uid, now: float | None = None) -> int:
    return _used(store, KEY_PROACTIVE + str(uid), time.time() if now is None else now)


def reserve_proactive(store, uid, limit: int, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    key = KEY_PROACTIVE + str(uid)
    if _used(store, key, now) >= int(limit):
        return False
    _bump(store, key, 1, now)
    return True


def release_proactive(store, uid, now: float | None = None) -> None:
    _bump(store, KEY_PROACTIVE + str(uid), -1, time.time() if now is None else now)
