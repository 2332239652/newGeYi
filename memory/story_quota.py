# -*- encoding: utf-8 -*-
"""旁白每日额度的原子预留/退回。

额度在**调用模型前**预留，只有消息被平台接受后才算消费；生成失败、并发作废、
平台拒收都会退回。预留与退回都在短事务内完成，避免并发请求同时看到「还剩一次」。
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from .story_ledger import COUNT_PREFIX


@dataclass
class QuotaLease:
    key: str
    committed: bool = False
    refunded: bool = False


def _day(now: float | None = None) -> str:
    return time.strftime('%Y%m%d', time.localtime(time.time() if now is None else now))


def _count_key(user_id: str, now: float | None = None) -> str:
    return f'{COUNT_PREFIX}{user_id}:{_day(now)}'


def _read(store, key: str) -> int:
    try:
        return max(0, int(store.get_setting(key, '0') or 0))
    except (TypeError, ValueError):
        return 0


def reserve(store, user_id: str, limit: int, now: float | None = None) -> QuotaLease | None:
    """原子地把今天的用量 +1；额度用完返回 None。limit<=0 视为不限。"""
    key = _count_key(user_id, now)
    with store.transaction():
        used = _read(store, key)
        if int(limit) > 0 and used >= int(limit):
            return None
        store.set_setting(key, str(used + 1))
        return QuotaLease(key=key)


def refund(store, lease: QuotaLease | None) -> bool:
    """退回一次尚未消费的预留；已确认消费或已退过的不再动。"""
    if lease is None or lease.committed or lease.refunded:
        return False
    with store.transaction():
        key = lease.key
        used = _read(store, key)
        if used <= 0:
            lease.refunded = True
            return False
        store.set_setting(key, str(used - 1))
        lease.refunded = True
        return True
