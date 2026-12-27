# -*- encoding: utf-8 -*-
"""剧情状态的版本指纹：迟到的后台/前台结果只允许写回它读到的那个版本。

只把真正影响语义的字段算进去，`updated_at` 这类写入时戳除外；旁白账本另有一个
不含摘要进度字段的版本，用来允许后台摘要并行更新、同时仍拦住撤回或新旁白。
"""

from __future__ import annotations

import json

NARRATION_FIELDS = ('seq', 'narrations', 'history', 'scene', 'plan', 'threads')
LEDGER_FIELDS = ('summary', 'plan', 'threads', 'scene', 'narrations', 'covered_seq',
                 'sum_nid', 'seq', 'history')
RECAP_FIELDS = ('title', 'summary', 'status', 'covered_seq', 'cursor_seq', 'cursor_offset',
                'ended_at', 'ended_ts', 'ended_seq', 'turns', 'immersion')


def state_token(data: dict | None, fields: tuple[str, ...]) -> str:
    source = data if isinstance(data, dict) else {}
    picked = {name: source.get(name) for name in fields}
    return json.dumps(picked, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str)


def narration_token(ledger: dict | None) -> str:
    return state_token(ledger, NARRATION_FIELDS)


def ledger_token(ledger: dict | None) -> str:
    return state_token(ledger, LEDGER_FIELDS)


def recap_token(recap: dict | None) -> str:
    return state_token(recap, RECAP_FIELDS)
