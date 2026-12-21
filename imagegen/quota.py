# -*- encoding: utf-8 -*-
"""生图额度（骰主 2026-11-22 定）：

- 用户主动调用：**赞助者**才能用；**每周**额度（骰主 2026-11-30 由日额度改为周额度，二档/一档默认都是 40 张，
  `image_weekly_quota_tier2/tier1`），骰主不限；赞助到期后档位为 0（经 `sponsors.tier_of`），额度随之失效；
- 歌伊**主动**触发（挂在主动私聊后面）：不占用户额度，但每人每天最多 1 张（`image_proactive_daily_per_user`）；
- 用户额度按**本地周**（周一 00:00 起算）、主动配图按**本地日期**，都按**人**（QQ 号）计，群聊和私聊共用同一份。

计数存 settings：`imagegen.user:<uid>` = `<本周周一YYYYMMDD>:n`，
`imagegen.proactive:<uid>` = `YYYYMMDD:n`。两类额度均使用 SQLite 写事务；
`reserve` 先占位再生图，失败/婉拒 `release` 退回——生图要二十多秒，不先占位的话连发几条能突破额度。
"""

from __future__ import annotations

import datetime
import time

from ..runtime import sponsors

KEY_USER = 'imagegen.user:'
KEY_PROACTIVE = 'imagegen.proactive:'

QUOTA_KEYS = {1: ('image_weekly_quota_tier1', 40), 2: ('image_weekly_quota_tier2', 40)}


def _today(now: float) -> str:
    return time.strftime('%Y%m%d', time.localtime(now))


def _this_week(now: float) -> str:
    """本周周一的日期（本地时间）：同一周内不变，周一零点换成新的一周。"""
    t = time.localtime(now)
    monday = datetime.date(t.tm_year, t.tm_mon, t.tm_mday) - datetime.timedelta(days=t.tm_wday)
    return monday.strftime('%Y%m%d')


def _int(value, default=0) -> int:
    try:
        return max(0, int(float(value)))
    except (TypeError, ValueError):
        return default


def weekly_limit(config: dict, uid, is_master: bool = False, now: float | None = None):
    """本周最多能主动要几张：None = 不限（骰主），0 = 没有资格（非赞助者/已到期）。"""
    if is_master:
        return None
    tier = sponsors.tier_of(config, uid, now)
    if tier <= 0:
        return 0
    key, default = QUOTA_KEYS.get(min(tier, 2), QUOTA_KEYS[1])
    return _int(config.get(key, default), default)


def _used(store, key: str, now: float, period=_today) -> int:
    raw = str(store.get_setting(key) or '')
    stamp, _, count = raw.partition(':')
    return _int(count) if stamp == period(now) else 0


def used_this_week(store, uid, now: float | None = None) -> int:
    return _used(store, KEY_USER + str(uid), time.time() if now is None else now, _this_week)


def reserve(store, uid, limit, now: float | None = None, *, units: int = 1) -> bool:
    """一次事务占用指定次数；None 不限，但仍记账。"""
    if units not in (1, 2):
        raise ValueError('invalid image quota units')
    return _reserve(store, KEY_USER + str(uid), limit, now, units, _this_week)


def _reserve(store, key, limit, now, units, period):
    stamp = period(time.time() if now is None else now)
    with store.transaction():
        current, _, count = str(store.get_setting(key) or '').partition(':')
        if current > stamp:
            return False  # 旧请求不能覆盖新周期的用量。
        used = _int(count) if current == stamp else 0
        if limit is not None and used + units > int(limit):
            return False
        store.set_setting(key, f'{stamp}:{used + units}')
    return True


def release(store, uid, now: float | None = None, *, units: int = 1) -> None:
    if units not in (1, 2):
        raise ValueError('invalid image quota units')
    _release(store, KEY_USER + str(uid), now, units, _this_week)


def _release(store, key, now, units, period):
    stamp = period(time.time() if now is None else now)
    with store.transaction():
        current, _, count = str(store.get_setting(key) or '').partition(':')
        if current == stamp:
            store.set_setting(key, f'{stamp}:{max(0, _int(count) - units)}')


def proactive_used(store, uid, now: float | None = None) -> int:
    return _used(store, KEY_PROACTIVE + str(uid), time.time() if now is None else now)


def reserve_proactive(store, uid, limit: int, now: float | None = None) -> bool:
    return _reserve(store, KEY_PROACTIVE + str(uid), limit, now, 1, _today)


def release_proactive(store, uid, now: float | None = None) -> None:
    _release(store, KEY_PROACTIVE + str(uid), now, 1, _today)
