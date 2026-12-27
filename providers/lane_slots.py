"""每条模型通道独立排队。任务超时后只由真正完成的请求归还槽。"""
from __future__ import annotations

import threading
import time

_PRIORITY = {'chat': 0, 'passive': 0, 'narrator': 0, 'gate': 0, 'affection': 0,
             'image_prompt': 1, 'scene': 1, 'active': 2, 'memory_curate': 2}


class LaneSlots:
    def __init__(self, capacity, clock=time.monotonic):
        self.capacity = max(1, capacity)
        self._used = 0
        self._clock = clock
        self._condition = threading.Condition()
        self._pending = []
        self._order = 0

    def _next(self, now):
        # 超过两分钟按最初到达顺序优先，低优先级不永久饥饿。
        def rank(row):
            return (-1 if now - row[0] >= 120 else row[1], row[2])
        return min(self._pending, key=rank)

    def acquire(self, timeout=None, *, kind='chat'):
        start = self._clock()
        with self._condition:
            self._order += 1
            item = (start, _PRIORITY.get(kind, 1), self._order)
            self._pending.append(item)
            try:
                while True:
                    now = self._clock()
                    if self._used < self.capacity and self._next(now) == item:
                        self._used += 1
                        return True
                    remaining = None if timeout is None else timeout - (now - start)
                    if remaining is not None and remaining <= 0:
                        return False
                    self._condition.wait(remaining)
            finally:
                self._pending.remove(item)
                self._condition.notify_all()

    def release(self):
        with self._condition:
            if not self._used:
                raise ValueError('no active model request')
            self._used -= 1
            self._condition.notify_all()

    def snapshot(self):
        with self._condition:
            return {'active': self._used, 'waiting': len(self._pending),
                        'oldest_seconds': self._clock() - self._pending[0][0] if self._pending else 0}


def acquire(slots, kind, remaining):
    kwargs = {'kind': kind} if isinstance(slots, LaneSlots) else {}
    if remaining is not None:
        kwargs['timeout'] = max(0.0, remaining)
    return slots.acquire(**kwargs)
