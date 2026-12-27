# -*- encoding: utf-8 -*-
"""按「会话 + 空间」记录记忆热度，避免私聊或别的群的使用次数抬高本场合排名。

曝光（e）、回答中实际使用（u）、用户再次确认（c）分开计数；检索层当前只记曝光，
另外两项留给使用反馈的调用方。条目只在该场合读取，外场合读取只拿到自己的表。
"""

from __future__ import annotations

import json
import sqlite3
import time

_MAX_ENTRIES = 240
_PREFIX = 'memory.occ_heat:'
_COUNTERS = ('e', 'u', 'c')
_KINDS = ('facts', 'self')


def occasion_key(session_key: str, space_id: str) -> str:
    return f'{_PREFIX}{space_id}:{session_key}'


def _empty() -> dict:
    return {'facts': {}, 'self': {}}


def _normalize(raw) -> dict:
    out = _empty()
    if not isinstance(raw, dict):
        return out
    for kind in _KINDS:
        bucket = raw.get(kind)
        if not isinstance(bucket, dict):
            continue
        clean = {}
        for row_id, entry in bucket.items():
            if not isinstance(entry, dict):
                continue
            try:
                values = {name: max(0, min(9999, int(entry.get(name) or 0))) for name in _COUNTERS}
                stamp = int(entry.get('at') or 0)
            except (TypeError, ValueError):
                continue
            if values['e'] or values['u'] or values['c']:
                clean[str(row_id)] = dict(values, at=stamp)
        out[kind] = clean
    return out


def _read(store, session_key: str, space_id: str) -> dict:
    try:
        raw = json.loads(store.get_setting(occasion_key(session_key, space_id)) or '{}')
    except (sqlite3.Error, TypeError, ValueError, AttributeError):
        return _empty()
    return _normalize(raw)


def load_heat(store, session_key: str, space_id: str) -> dict:
    """读当前场合的热度表；坏数据或读失败当作空表。"""
    if not str(session_key or ''):
        return _empty()
    return _read(store, str(session_key), str(space_id or 'chat'))


def _prune(data: dict) -> None:
    flat = [(entry.get('at') or 0, kind, row_id)
            for kind in _KINDS for row_id, entry in data.get(kind, {}).items()]
    if len(flat) <= _MAX_ENTRIES:
        return
    keep = {kind: set() for kind in _KINDS}
    for _, kind, row_id in sorted(flat, reverse=True)[:_MAX_ENTRIES]:
        keep[kind].add(row_id)
    for kind in _KINDS:
        data[kind] = {row_id: entry for row_id, entry in data.get(kind, {}).items()
                      if row_id in keep[kind]}


def record_heat(store, session_key: str, space_id: str, kind: str, row_ids,
                counter: str = 'e', now: float | None = None) -> bool:
    """给一个场合的若干条目加一次计数；counter 为 e/u/c，绝不改别的场合。"""
    if kind not in _KINDS or counter not in _COUNTERS or not str(session_key or ''):
        return False
    ids = [str(row_id) for row_id in (row_ids or []) if str(row_id or '').strip()]
    if not ids:
        return False
    data = _read(store, str(session_key), str(space_id or 'chat'))
    stamp = int(now if now is not None else time.time())
    for row_id in ids:
        entry = data[kind].get(row_id)
        if entry is None:
            entry = {'e': 0, 'u': 0, 'c': 0, 'at': 0}
            data[kind][row_id] = entry
        entry[counter] = min(9999, int(entry.get(counter) or 0) + 1)
        entry['at'] = stamp
    _prune(data)
    try:
        store.set_setting(occasion_key(str(session_key), str(space_id or 'chat')),
                          json.dumps(data, ensure_ascii=False, separators=(',', ':')))
    except (sqlite3.Error, TypeError, ValueError, AttributeError):
        return False
    return True


def annotate(rows: list[dict], kind: str, session_key: str, heat: dict) -> list[dict]:
    """给候选打上「本场合是否自己的行」和本场合热度，不改原字典。"""
    bucket = (heat or {}).get(kind) or {}
    session = str(session_key or '')
    decorated = []
    for row in rows:
        own = str(row.get('session_key') or session) == session
        entry = bucket.get(str(row.get('id'))) or {}
        exposure = int(entry.get('e') or 0)
        used = int(entry.get('u') or 0)
        confirmed = int(entry.get('c') or 0)
        decorated.append(dict(row,
                              _occ_own=own,
                              _occ_hits=exposure + 3 * used + 5 * confirmed,
                              _occ_last=int(entry.get('at') or 0)))
    return decorated
