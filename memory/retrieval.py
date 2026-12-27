# -*- encoding: utf-8 -*-
"""本地词项重排与追问承接（只重排已有候选，不增加条数、字符预算或模型调用）。

词项权重按中文连续单字、二字、三字片段与 ASCII 词统计，用候选池内的 idf 和文档长度
归一化做 BM25 式加和。短问题靠这些片段匹配，换说法则依赖事实里已有的同义关键词。
追问只在同一发言人、紧邻上一个问题且本轮明确出现承接词时，把上一个问题作为额外
查询词（按间隔、插话衰减权重），不跨发言人、不跨空间、不跨天硬接。
"""

from __future__ import annotations

import math
import re
from collections import Counter

# 明确的承接说法；不把「继续讲解数据库索引」这类无关续说算作承接。
_CUE_RE = re.compile(r'刚刚|刚才|那个呢|那个|接着|这件事|那件事|刚说|它呢|还有吗|然后呢|上面说|前面说|后来呢')
_QUESTION_RE = re.compile(
    r'[?？]|(?:吗|呢|么)\s*$|什么|怎么|为什么|哪里|哪个|哪|谁|几[点号个天次]|多少|是不是|能不能|有没有|要不要|还是'
)
_CUE_FILLER_RE = re.compile(
    r'刚刚|刚才|那个|这个|那件|这件|上面|前面|然后|后来|还有|接着|继续|它|呢|吗|啊|呀|吧|么|的|说|讲|过|'
    r'你|我|记得|还|那|这|是|在|之前|上回|上次|句|话|事情|事'
)
_NOISE_RE = re.compile(r'[\s，。,.!！?？、:~～…]')
_CJK_RUN_RE = re.compile(r'[\u4e00-\u9fff]+')
_ASCII_RUN_RE = re.compile(r'[a-z0-9_]+')
_WEIGHTS = {1: 0.20, 2: 1.0, 3: 1.25}


def _term_counts(text: str) -> Counter:
    counts: Counter = Counter()
    raw = str(text or '').lower()
    for run in _CJK_RUN_RE.findall(raw):
        for width in (1, 2, 3):
            for index in range(len(run) - width + 1):
                counts[run[index:index + width]] += 1
    for word in _ASCII_RUN_RE.findall(raw):
        counts[word] += 1
    return counts


def _term_weight(term: str) -> float:
    if term.isascii():
        return _WEIGHTS.get(len(term), 1.25 if len(term) > 3 else 1.0)
    return _WEIGHTS.get(len(term), 1.25)


def lexical_scores(rows: list[dict], query_text: str = '', carry_text: str = '',
                   carry_weight: float = 0.0) -> list[float]:
    """对现有候选逐条打分（仅排序用，0 = 没有词项命中）。"""
    total = len(rows)
    if not total:
        return []
    current = set(_term_counts(query_text))
    carried = set(_term_counts(carry_text)) if carry_text and carry_weight > 0 else set()
    terms = current | carried
    if not terms:
        return [0.0] * total
    docs = [_term_counts(f'{row.get("fact") or row.get("content") or ""} {row.get("keywords") or ""}')
            for row in rows]
    lengths = [sum(term_counts.values()) for term_counts in docs]
    mean = (sum(lengths) / total) or 1.0
    norms = [1.2 * (0.30 + 0.70 * length / mean) for length in lengths]
    scores = [0.0] * total
    for term in terms:
        hits = [index for index, term_counts in enumerate(docs) if term in term_counts]
        if not hits:
            continue
        idf = math.log((1.0 + total) / (len(hits) + 0.5))
        source_weight = max(1.0 if term in current else 0.0,
                           float(carry_weight) if term in carried else 0.0)
        weight = idf * _term_weight(term) * source_weight
        if weight <= 0:
            continue
        for index in hits:
            tf = docs[index][term]
            scores[index] += weight * 2.2 * tf / (tf + norms[index])
    return scores


def _is_question(text: str) -> bool:
    return bool(_QUESTION_RE.search(str(text or '').strip()))


def _is_cue_only(text: str) -> bool:
    rest = _CUE_FILLER_RE.sub('', str(text or ''))
    return not _NOISE_RE.sub('', rest)


def is_followup_cue(text: str) -> bool:
    return bool(_CUE_RE.search(str(text or '')))


def history_space(row: dict) -> str:
    metadata = row.get('metadata')
    if isinstance(metadata, dict):
        return str(metadata.get('space_id') or 'chat')
    return 'chat'


def _gap_weight(seconds: float) -> float:
    if seconds <= 600:
        return 1.0
    if seconds <= 7200:
        return 0.9
    if seconds <= 43200:
        return 0.65
    if seconds <= 172800:
        return 0.4
    if seconds <= 604800:
        return 0.2
    return 0.0


def followup_prior(rows: list[dict], sender_id: str, current_text: str, now: float,
                   exclude_id: int = 0, private: bool = False) -> tuple[str, float]:
    """在同发言人的紧邻历史上找上一个问题，返回 (原问题, 承接权重)。"""
    if not is_followup_cue(current_text) or not rows:
        return '', 0.0
    current = str(current_text or '').strip()
    sender = str(sender_id or '')
    ordered = [row for row in rows
               if not (exclude_id and row.get('id') is not None and int(row.get('id')) == int(exclude_id))]
    if not ordered:
        return '', 0.0

    # 去掉本轮刚写入的那条（如果调用方已经先存了消息）。
    for index in range(len(ordered) - 1, max(-1, len(ordered) - 3), -1):
        row = ordered[index]
        if (row.get('role') == 'user' and str(row.get('content') or '').strip() == current
                and str(row.get('sender_id') or '') == sender):
            ordered = ordered[:index] + ordered[index + 1:]
            break

    interjections = 0
    for row in reversed(ordered):
        if row.get('role') != 'user':
            continue
        content = str(row.get('content') or '').strip()
        if not content:
            continue
        who = str(row.get('sender_id') or '')
        same_speaker = who == sender or (private and not who)
        if not same_speaker:
            interjections += 1
            continue
        if not _is_question(content):
            return '', 0.0
        if _is_cue_only(content):
            continue
        try:
            stamp = float(row.get('created_at') or 0)
        except (TypeError, ValueError):
            stamp = 0.0
        weight = _gap_weight(max(0.0, float(now) - stamp) if stamp else 0.0)
        if interjections:
            weight *= 0.55 if interjections == 1 else 0.35
        if weight <= 0:
            return '', 0.0
        return content, weight
    return '', 0.0
