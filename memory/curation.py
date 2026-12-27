# -*- encoding: utf-8 -*-
"""记忆整理的安全辅助：选卡、来源校验、去重冲突和积压调速。

这些规则不碰数据库或网络，只接收 store 的读取结果和模型输出，
方便单独测试；MemoryCurator 只负责把它们接回整理流程。
"""
from __future__ import annotations

import math
import re

from ..storage.database import normalize_fact
from .repository import relevance_score

FACT_CHUNK_SIZE = 20
FACT_BATCH_LIMIT = 500
KNOWN_LINE_LIMIT = 60
RELEVANT_LIMIT = 2

_UPDATE_RE = re.compile(
    r'改名|改成|改为|换成|换为|换作|换到|改到|调到|调成|搬到|搬去|转到|'
    r'升到|降到|变成|变为|变了|成了|不再|改行|转学|换工作|改主意|改用|'
    r'改喝|改吃|改穿|改练|改学|改叫|改称|换用|换喝|换吃|换穿|换练|换学|'
    r'换了|换掉|戒了|戒掉|放弃了|决定不'
)
_NEG_RE = re.compile(
    r'不(?!错|仅|但|过|少|断)|没(?:有)?|未|(?<![特分告类])别(?!人|处)|非(?!常)|无|勿'
)
_ANCHOR_RE = re.compile(
    r'(\d+(?:\.\d+)?|[零一二两三四五六七八九十百千万]+)'
    r'(点|号|岁|元|块|角|分|次|个|天|日|周|月|年|小时|分钟|秒|公里|米|斤|公斤|'
    r'楼|班|级|期|只|位|名|条|张|本|辆|件|套|杯|碗|瓶|%|km|kg)?'
)
_CLAUSE_RE = re.compile(r'[，,。；;！!？?\n]+|但是|不过|但|可是|而且|然而|然后')
_CN_DIGITS = {
    '零': 0, '一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5,
    '六': 6, '七': 7, '八': 8, '九': 9,
}
_CN_UNITS = {'十': 10, '百': 100, '千': 1000, '万': 10000}
_CORE_STOP = set('的了是在我你他她它们这那有个一不和就都也还又很没把被让给对与及或而但')
_OTHER_RE = re.compile(
    r'(?:我|俺|他|她|你)?的?(?:朋友|同学|同事|家人|妈妈|爸爸|母亲|父亲|哥哥|姐姐|弟弟|'
    r'妹妹|对象|男友|女友|老公|老婆|妻子|丈夫|孩子|儿子|女儿|室友|邻居)'
)


def _cn_number(text):
    if any(ch in _CN_UNITS for ch in text):
        total = 0
        section = 0
        number = 0
        for ch in text:
            if ch in _CN_DIGITS:
                number = _CN_DIGITS[ch]
            elif ch in _CN_UNITS:
                unit = _CN_UNITS[ch]
                if unit == 10000:
                    section = (section + number) * unit
                    total += section
                    section = 0
                    number = 0
                else:
                    if number == 0:
                        number = 1
                    section += number * unit
                    number = 0
        return total + section + number
    if text:
        return int(''.join(str(_CN_DIGITS[ch]) for ch in text))
    return 0


def _anchors(text):
    result = set()
    for number, unit in _ANCHOR_RE.findall(str(text or '')):
        if unit:
            try:
                value = float(number) if number[0].isdigit() else _cn_number(number)
            except ValueError:
                value = number
            result.add((unit, value))
    return result


def _has_neg(text):
    return bool(_NEG_RE.search(str(text or '')))


def is_meaning_change(candidate, existing):
    """近似匹配是否其实是改口/新值，避免把新版本误当重复吞掉。"""
    candidate, existing = str(candidate or ''), str(existing or '')
    if normalize_fact(candidate) == normalize_fact(existing):
        return False
    if _UPDATE_RE.search(candidate):
        return True
    if _has_neg(candidate) != _has_neg(existing):
        return True
    if _anchors(candidate) - _anchors(existing):
        return True
    new_payload = _payload_chars(candidate)
    old_payload = _payload_chars(existing)
    if new_payload and old_payload:
        overlap = len(new_payload & old_payload) / len(new_payload | old_payload)
        if overlap < 0.6:
            return True
    return False


def _scope_of(row, is_private):
    session = str(row.get('session_key') or '')
    if session == 'global':
        return 'global'
    return 'private' if is_private else 'group'


def _load_fact_pool(store, session_key, uid, is_private, allow_global):
    if is_private:
        return store.list_user_facts(session_key, uid, limit=200)
    if session_key == 'global':
        return store.list_user_facts('global', uid, limit=200)
    return store.list_user_facts(session_key, uid, limit=200, include_global=allow_global)


def _priority_rows(rows, per_user):
    """优先给最近更正留位置，再按原有重要度补足；群聊也要看到刚改的口。"""
    priority = list(rows[:per_user])
    recent = sorted(rows, key=lambda item: int(item.get('id') or 0), reverse=True)
    recent = recent[:min(2, per_user)]
    recent_ids = {item['id'] for item in recent}
    merged = list(recent)
    merged.extend(item for item in priority if item['id'] not in recent_ids)
    return merged[:per_user]


def choose_known_facts(store, session_key, valid_ids, per_user, query_by_user, is_private, allow_global=True):
    """每个说话人取可读候选池，把最相关的最多两条排到前面，其余保持原优先级。"""
    known = {}
    for uid in sorted({str(value) for value in valid_ids or [] if str(value).strip()}):
        rows = _load_fact_pool(store, session_key, uid, is_private, allow_global)
        if not rows:
            continue
        priority = _priority_rows(rows, per_user)
        query = str((query_by_user or {}).get(uid) or '')
        chosen = []
        if query:
            ranked = []
            for index, row in enumerate(rows):
                score = relevance_score(query, row.get('fact') or '', row.get('keywords') or '')
                if score > 0.2:
                    ranked.append((score, index, row))
            ranked.sort(key=lambda item: (-item[0], -int(item[2].get('id') or 0)))
            chosen = [item[2] for item in ranked[:RELEVANT_LIMIT]]
        seen = {item['id'] for item in chosen}
        chosen.extend(item for item in priority if item['id'] not in seen)
        selected = chosen[:per_user]
        for item in selected:
            item['scope'] = _scope_of(item, is_private)
        known[uid] = selected
    return known


def render_known_facts(known):
    """只把真正展示给模型的行计入允许过期集合；60 行截断后也一样。"""
    entries = []
    for user_id in sorted(known):
        for item in known[user_id]:
            fid = item.get('id') or 0
            fact = item.get('fact') or ''
            scope = item.get('scope', 'group')
            if fid:
                entries.append((int(fid), '  [ID=%d] %s（%s）：%s' % (fid, user_id, scope, fact)))
            else:
                entries.append((0, '  %s：%s' % (user_id, fact)))
    shown = entries[:KNOWN_LINE_LIMIT]
    allowed = {fid for fid, _ in shown if fid}
    return '\n'.join(line for _, line in shown), allowed


def _core_chars(text):
    raw = str(text or '').lower()
    chars = {ch for ch in raw if '\u4e00' <= ch <= '\u9fa5' and ch not in _CORE_STOP}
    chars.update(re.findall(r'[a-z0-9]{2,}', raw))
    return chars


_GENERIC_FACT_CHARS = set('职业身份来自住喜欢爱好擅长讨厌性格平时经常现在已经是叫有于名很挺最')


def _payload_chars(text):
    """去掉常见表述框架，留下可用于核对是否真的在说同一件事的内容词。"""
    return _core_chars(text) - _GENERIC_FACT_CHARS


def _clause_matches_fact(fact, clause):
    fact_chars = _payload_chars(fact) or _core_chars(fact)
    clause_chars = _core_chars(clause)
    if not fact_chars or not clause_chars:
        return False
    if _OTHER_RE.search(clause) and not _OTHER_RE.search(fact):
        residue = _OTHER_RE.sub('', clause)
        if not re.search(r'我|俺|本人|自己', residue):
            return False
    return len(fact_chars & clause_chars) / len(fact_chars) >= 0.5


def _quote_supports_fact(fact, quote):
    clauses = [item.strip() for item in _CLAUSE_RE.split(str(quote or '')) if item.strip()]
    matching = [clause for clause in clauses if _clause_matches_fact(fact, clause)]
    if not matching:
        return False
    if _has_neg(fact):
        return any(_has_neg(clause) for clause in matching)
    return not all(_has_neg(clause) for clause in matching)


def validate_source_fields(item):
    """schema 层只检查来源字段的类型；缺失代表旧调用，不强制补来源。"""
    if 'quote' in item and not isinstance(item['quote'], str):
        raise ValueError('curator schema: user_facts.quote must be string')
    if 'source_record_id' in item:
        value = item['source_record_id']
        if type(value) is not int or value <= 0:
            raise ValueError('curator schema: user_facts.source_record_id must be positive integer')


def check_source(item, uid, fact, record_map):
    """只有模型自称带了来源时才严格核对；无来源字段的存量和旧调用继续兼容。"""
    has_id = 'source_record_id' in item
    has_quote = 'quote' in item
    if not has_id and not has_quote:
        return True, ''
    if not has_id or not has_quote:
        return False, '缺少来源记录或原话'
    source_id = item.get('source_record_id')
    quote = item.get('quote')
    if isinstance(source_id, bool) or not isinstance(source_id, int) or source_id <= 0:
        return False, '来源记录ID无效'
    if not isinstance(quote, str) or not quote.strip():
        return False, '来源原话为空'
    row = record_map.get(source_id)
    if not isinstance(row, dict):
        return False, '来源记录不在本批可见范围'
    if str(row.get('role') or '') != 'user':
        return False, '来源记录不是用户发言'
    if str(row.get('sender_id') or '') != str(uid):
        return False, '来源记录属于其他说话人'
    metadata = row.get('metadata')
    if row.get('fragment') or not isinstance(metadata, dict) or not metadata or metadata.get('fragment'):
        return False, '来源记录是分片或非结构化旧记录'
    if str(metadata.get('space_id') or 'chat') != 'chat':
        return False, '来源记录不是普通聊天'
    quote = quote.strip()
    if quote not in str(row.get('content') or ''):
        return False, '引用的原话不是该记录连续原文'
    if not _quote_supports_fact(fact, quote):
        return False, '引用原话与事实不符或否定相反'
    return True, ''


def _record_map(source_records):
    if isinstance(source_records, dict):
        return {int(key): value for key, value in source_records.items()
                if isinstance(value, dict)}
    result = {}
    for row in source_records or []:
        if isinstance(row, dict) and row.get('id'):
            result[int(row['id'])] = row
    return result


def _clamp01(value, default=0.5):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number):
        return default
    return max(0.0, min(1.0, number))


def _target_session(config, session_key, item, uid, is_private):
    if is_private:
        return session_key
    scope = str(item.get('scope') or 'group').strip().lower()
    if scope == 'global' and config.get('memory_cross_group_enabled', True):
        return 'global'
    return session_key


def _apply_one(store, config, session_key, item, valid_ids, source_ids, record_map,
               is_private, protect_ids, stats, checked):
    if not isinstance(item, dict):
        stats['refused'] += 1
        return
    uid = str(item.get('user_id') or '').strip()
    fact_raw = str(item.get('fact') or '').strip()
    if not uid or not fact_raw:
        stats['refused'] += 1
        return
    if uid not in valid_ids:
        stats['refused'] += 1
        return
    source_ok, reason = check_source(item, uid, fact_raw, record_map)
    if not source_ok:
        stats['refused'] += 1
        return
    fact = fact_raw[:200]
    target_session = _target_session(config, session_key, item, uid, is_private)
    if (source_ids is not None and source_ids.get(uid, 0) <=
            store.forget_watermark(target_session, uid)):
        stats['skipped'] += 1
        return
    fuzzy_thresh = float(config.get('memory_fuzzy_dedup_threshold', 0.60))
    existing = (store.find_user_fact(target_session, uid, fact) if is_private else
                store.find_similar_user_fact(target_session, uid, fact, threshold=fuzzy_thresh))
    if existing:
        same = normalize_fact(existing.get('fact') or '') == normalize_fact(fact)
        if same and item.get('quote'):
            checked.setdefault((target_session, uid), []).append((fact, item['quote']))
        if same or not is_meaning_change(fact, existing.get('fact') or ''):
            store.touch_user_fact(existing['id'])
            stats['skipped'] += 1
            return
    store.add_user_fact(
        target_session, uid, fact,
        category=str(item.get('category') or '').strip()[:12],
        source='inferred',
        importance=_clamp01(item.get('importance'), 0.5),
        keywords=item.get('keywords'),
    )
    stats['facts'] += 1
    if item.get('quote'):
        checked.setdefault((target_session, uid), []).append((fact, item['quote']))
    stats['trimmed'] += store.trim_user_facts(
        target_session, uid,
        max_per_user=int(config.get('memory_max_facts_per_user', 50) or 0),
        max_per_group=0,
        video_share_keep=int(config.get('memory_video_share_keep', 3) or 0),
        protect_ids=protect_ids,
    )


def apply_user_facts(store, config, session_key, items, valid_ids, *,
                     source_ids=None, source_records=None, is_private=False, protect_ids=None, checked=None):
    """按 20 项一段处理全部事实（安全上限 500）；各结果计数之和等于返回条数。"""
    checked = {} if checked is None else checked
    all_items = list(items or [])
    stats = {'facts': 0, 'skipped': 0, 'refused': 0, 'unprocessed': 0, 'trimmed': 0}
    stats['unprocessed'] = max(0, len(all_items) - FACT_BATCH_LIMIT)
    record_map = _record_map(source_records)
    valid = {str(value) for value in valid_ids or []}
    protect = list(protect_ids or [])
    processed = all_items[:FACT_BATCH_LIMIT]
    for start in range(0, len(processed), FACT_CHUNK_SIZE):
        for item in processed[start:start + FACT_CHUNK_SIZE]:
            _apply_one(store, config, session_key, item, valid, source_ids,
                       record_map, is_private, protect, stats, checked)
    return stats


def expire_supported(store, candidates, allowed, checked):
    """同一人的同范围有效新事实才能让已展示旧项退休。手动事实仍由用户更正。"""
    remaining = {fid for fid in candidates if allowed is None or fid in allowed}
    count = 0
    if checked is None:    # 没有原始话轮的旧内部回放接口
        for fid in remaining:
            store.expire_user_fact(fid)
        return len(remaining)
    if not remaining:
        return 0
    for (scope, uid), replacements in checked.items():
        for row in store.list_user_facts(scope, uid, limit=500):
            if row['id'] not in remaining or row['source'] == 'manual':
                continue
            old = row['fact']
            if any(is_meaning_change(fact, old) and _UPDATE_RE.search(quote)
                   and (relevance_score(fact, old, '') > 0.2 or _clause_matches_fact(old, quote))
                   and store.find_user_fact(scope, uid, fact) for fact, quote in replacements):
                store.expire_user_fact(row['id'])
                count += 1
    return count


def curation_interval(config, pending):
    """积压越多冷却越短；普通流量仍按原配置的 min_interval 节流。"""
    try:
        base = float(config.get('memory_curate_min_interval', 120))
    except (TypeError, ValueError):
        base = 120.0
    if base <= 0:
        return 0.0
    try:
        batch = max(1, int(config.get('memory_curate_messages', 40) or 40))
    except (TypeError, ValueError):
        batch = 40
    backlog = max(1, math.ceil(max(0, int(pending)) / batch))
    factor = min(4, backlog)
    return max(min(base, 15.0), base / factor)


def fair_order(sessions, round_no):
    sessions = list(sessions)
    if not sessions:
        return []
    offset = int(round_no) % len(sessions)
    return sessions[offset:] + sessions[:offset]


def loop_poll_seconds(config, store, tick):
    """有连续积压时把轮询降到 15 秒，让缩短后的冷却真正生效；否则保持原 tick。"""
    batch = max(1, int(config.get('memory_curate_messages', 40) or 40))
    for session_key in store.buffer_sessions():
        try:
            cursor = int(store.get_setting('mem.cursor:' + session_key) or 0)
        except (TypeError, ValueError):
            cursor = 0
        if store.buffer_pending(session_key, cursor) >= batch * 2:
            return float(min(tick, 15))
    return float(tick)
