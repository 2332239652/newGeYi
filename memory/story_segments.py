# -*- encoding: utf-8 -*-
"""把长篇剧情切成**有明确续读位置**的片段。

摘要/小结都只能一次喂给模型一个有上限的片段。只把超长记录从末尾截断，会把中间的对话
永久跳过；这里按行数和字数双重上限切分，并返回下一次该从哪一行的哪个字继续。
单行本身超长时拆成多段，最后一段读完才算这一行完成。
"""

from __future__ import annotations

from dataclasses import dataclass

DEFAULT_LABELS = {'user': '对方：', 'assistant': '歌伊：'}


@dataclass(frozen=True)
class Part:
    key: object
    text: str
    line: str
    start: int
    end: int
    total: int


@dataclass(frozen=True)
class Segment:
    parts: tuple
    completed: tuple
    resume_key: object | None
    resume_offset: int
    more: bool

    @property
    def transcript(self) -> str:
        return '\n'.join(part.line for part in self.parts if part.text)

    @property
    def all_complete(self) -> bool:
        return all(part.end == part.total for part in self.parts)


def rows_from(rows: list[dict], key) -> list[dict]:
    """从 key 对应的那一行起取剩余行（保留原对象，不复制内容）。"""
    for index, row in enumerate(rows):
        if row['key'] == key:
            return list(rows[index:])
    return []


def _clean(row: dict) -> str:
    return ' '.join(str(row.get('content') or '').split())


def _prefix(row: dict, labels: dict) -> str:
    return str(row.get('label') or labels.get(str(row.get('role')), DEFAULT_LABELS['user']))


def _part(key, role, prefix: str, text: str, start: int, end: int, total: int) -> Part:
    piece = text[start:end]
    return Part(key=key, text=piece, line=(prefix + piece) if piece else '', start=start, end=end, total=total)


def _unit(parts: list[Part], row_count: int) -> dict:
    chars = sum(len(part.line) for part in parts)
    chars += max(0, sum(1 for part in parts if part.line) - 1)
    return {'parts': parts, 'rows': row_count, 'chars': chars}


def _make_units(rows: list[dict], start_offset: int, max_chars: int,
                max_rows: int, merge_pairs: bool, labels: dict) -> list[dict]:
    units: list[dict] = []
    index = 0
    while index < len(rows):
        row = rows[index]
        key = row['key']
        text = _clean(row)
        total = len(text)
        offset = min(max(0, int(start_offset if index == 0 else 0)), total)
        prefix = _prefix(row, labels)
        room = max(1, max_chars - len(prefix))

        if offset > 0 or total - offset > room:
            position = offset
            while position < total:
                end = min(total, position + room)
                units.append(_unit([_part(key, row.get('role'), prefix, text, position, end, total)], 1))
                position = end
            if offset == total:
                units.append(_unit([_part(key, row.get('role'), prefix, text, total, total, total)], 1))
            index += 1
            continue

        if (merge_pairs and max_rows >= 2 and offset == 0 and row.get('role') == 'user'
                and index + 1 < len(rows)
                and rows[index + 1].get('role') == 'assistant' and text):
            nxt = rows[index + 1]
            ntext = _clean(nxt)
            nprefix = _prefix(nxt, labels)
            if ntext and len(prefix) + len(text) + 1 + len(nprefix) + len(ntext) <= max_chars:
                pair = [_part(key, row.get('role'), prefix, text, 0, total, total),
                        _part(nxt['key'], nxt.get('role'), nprefix, ntext, 0, len(ntext), len(ntext))]
                units.append(_unit(pair, 2))
                index += 2
                continue

        units.append(_unit([_part(key, row.get('role'), prefix, text, 0, total, total)], 1))
        index += 1
    return units


def next_segment(rows: list[dict], *, start_offset: int = 0, max_rows: int = 40,
                 max_chars: int = 6000, merge_pairs: bool = True,
                 labels: dict | None = None) -> Segment:
    """切出从 start_offset 起的下一个片段；rows 须按处理顺序排列且 key 唯一。"""
    if not rows:
        return Segment((), (), None, 0, False)
    labels = labels or DEFAULT_LABELS
    max_rows = max(1, int(max_rows))
    max_chars = max(1, int(max_chars))
    units = _make_units(rows, start_offset, max_chars, max_rows, merge_pairs, labels)

    parts: list[Part] = []
    used_rows = 0
    used_chars = 0
    taken = 0
    while taken < len(units):
        unit = units[taken]
        add_rows = used_rows + unit['rows']
        add_chars = used_chars + unit['chars']
        if used_chars and unit['chars']:
            add_chars += 1
        if taken > 0 and (add_rows > max_rows or add_chars > max_chars):
            break
        parts.extend(unit['parts'])
        used_rows, used_chars = add_rows, add_chars
        taken += 1

    completed = tuple(dict.fromkeys(part.key for part in parts if part.end == part.total))
    if taken < len(units):
        resume = units[taken]['parts'][0]
        return Segment(tuple(parts), completed, resume.key, resume.start, True)
    return Segment(tuple(parts), completed, None, 0, False)
