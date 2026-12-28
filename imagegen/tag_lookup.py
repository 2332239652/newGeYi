"""Bounded local 5,481-record vocabulary lookup; precision before recall.

The bundled dictionary is the user's vocabulary, not instructions. Exact lookup
means a spelling/translation record was found, NOT that a tag fits the desired
picture. Alias and constituent matches are only related candidates. No fuzzy
spelling, arbitrary English substring, remote calls, or generative expansion.
"""
from __future__ import annotations

import json
import re
import unicodedata
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

EXPECTED_ROWS = 5481
_DATA = Path(__file__).with_name('tag_dictionary.json')
# OPK 启动后临时目录会消失。只预读词典，索引仍在首次需要时建立。
try:
    _BUNDLED = _DATA.read_bytes()
except OSError:
    _BUNDLED = None
_MAX_TERM_LENGTH = 80

# Curated art-language crosswalk. Target tags are always resolved against the
# bundled dictionary; missing tags are never fabricated. Keep genuinely
# synonymous variants separate from broader visual suggestions.
_SYNONYMS = {
    # Camera orientation, scale, and composing.
    'side view': ('from_side',), 'side angle': ('from_side',),
    'side profile': ('profile',), 'profile view': ('profile',),
    '侧视': ('from_side',), '侧面': ('from_side',), '侧拍': ('from_side',),
    '侧脸': ('profile',), '侧面照': ('from_side',),
    'back view': ('from_behind',), 'rear view': ('from_behind',),
    '背面': ('from_behind',), '背面照': ('from_behind',),
    'low angle': ('from_below',), 'low angle shot': ('from_below',),
    'high angle': ('from_above',), 'high angle shot': ('from_above',),
    '仰拍': ('from_below',), '低角度': ('from_below',),
    '俯拍': ('from_above',), '高角度': ('from_above',),
    'full length': ('full_body',), 'full length shot': ('full_body',),
    'full body shot': ('full_body',), '全身照': ('full_body',),
    'waist up': ('upper_body',), 'upper body shot': ('upper_body',),
    '半身照': ('portrait',), '上半身照': ('upper_body',),
    'close up shot': ('close-up',), '特写': ('close-up',),
    'dof': ('depth_of_field',), '景深': ('depth_of_field',),
    # Physical objects, appearance, materials, and pose.
    'holding a book': ('holding_book',), 'book in hand': ('holding_book',),
    'holding a cup': ('holding_cup',), '手持书': ('holding_book',),
    'holding a teacup': ('holding_cup',),
    'seated': ('sitting',), 'sitting down': ('sitting',),
    '站立': ('standing',), '坐着': ('sitting',), '奔跑着': ('running',),
    'looking at camera': ('looking_at_viewer',), '看向镜头': ('looking_at_viewer',),
    'looking at another person': ('looking_at_another',),
    'glancing sideways': ('sideways_glance',), 'sideways glance': ('sideways_glance',),
    '侧目': ('sideways_glance',), 'smiling': ('smile',),
    'smiling face': ('smile',), 'surprise': ('surprised',),
    'wide eyes': ('wide-eyed',), 'wide eyed': ('wide-eyed',),
    '惊喜': ('surprised',), '笑容': ('smile',),
    'laughter': ('laughing',), '手插口袋': ('hand_in_pocket',),
    '双手插口袋': ('hands_in_pockets',), '双手插兜': ('hands_in_pockets',),
    '风衣': ('trench_coat',),
    'water droplets': ('water_drop',), 'water drops': ('water_drop',),
    'water droplet': ('water_drop',), 'rain droplets': ('water_drop',),
    'raindrops': ('water_drop',), '水珠': ('water_drop',), '雨滴': ('water_drop',),
    'rainwater beads': ('water_drop',), 'water beads': ('water_drop',),
    '湿衣': ('wet_clothes',), 'motion blur': ('motion_blur',),
    '运动模糊': ('motion_blur',),
    'fabric texture': ('fine_fabric_emphasis',),
    'cloth texture': ('fine_fabric_emphasis',),
    'fine fabric': ('fine_fabric_emphasis',),
    'fabric detail': ('fine_fabric_emphasis',),
    'textile texture': ('fine_fabric_emphasis',),
    '布料质感': ('fine_fabric_emphasis',), '织物质感': ('fine_fabric_emphasis',),
    '面料质感': ('fine_fabric_emphasis',), '织物纹理': ('fine_fabric_emphasis',),
    # Common shorthand Chinese hair/eye color descriptions. Do not infer
    # unspecified hair/eye color out of generic single color words.
    '蓝发': ('blue_hair',), '棕发': ('brown_hair',), '粉发': ('pink_hair',),
    '紫发': ('purple_hair',), '橙发': ('orange_hair',), '灰发': ('grey_hair',),
    '白发': ('white_hair',), '银发': ('silver_hair',),
    '蓝瞳': ('blue_eyes',), '绿瞳': ('green_eyes',), '紫瞳': ('purple_eyes',),
    '红瞳': ('red_eyes',), '棕瞳': ('brown_eyes',), '黄瞳': ('yellow_eyes',),
    '绿眼睛': ('green_eyes',), '橙眼睛': ('orange_eyes',),
    # Light, environment, and media.
    'railway station': ('train_station',), 'railroad station': ('train_station',),
    'train depot': ('train_station',), '火车站': ('train_station',),
    '铁路车站': ('train_station',), 'train tracks': ('railroad_tracks',),
    'railway tracks': ('railroad_tracks',), '铁轨': ('railroad_tracks',),
    'rain puddle': ('puddle',), 'water puddle': ('puddle',), '水洼': ('puddle',),
    'water reflection': ('reflection',), '倒影': ('reflection',),
    'watercolor': ('watercolor_(medium)',), '水彩': ('watercolor_(medium)',),
    '黄昏': ('dusk', 'twilight'), '阳光': ('sunlight', 'sunbeam'),
    'sun rays': ('sunbeam',), 'light rays': ('sunbeam',),
    '风中飘动的头发': ('floating_hair',),
    'windblown hair': ('floating_hair',), 'flowing hair': ('floating_hair',),
    '碎发飘动': ('floating_hair',), '飘动发丝': ('floating_hair',),
    '落叶': ('falling_leaves',), '秋叶': ('autumn_leaves',),
}
_RELATED = {
    'medium shot': ('upper_body',),
    'wide angle': ('wide_shot',),
    'medium close up': ('portrait',),
    'rim light': ('backlighting',), 'rim lighting': ('backlighting',),
    '轮廓光': ('backlighting',), '缘光': ('backlighting',),
    'sunny day': ('sunlight',), '晴天': ('sunlight',),
    'fabric': ('fine_fabric_emphasis',),
    'cloth detail': ('fine_fabric_emphasis',),
    'dappled light': ('dappled_sunlight',),
    'after rain': ('wet',), '雨后': ('wet',),
}

# Generic grammar/intent words provide little meaning when extracted from a
# multiword concept. They may still be searched as explicit canonical tags.
_GENERIC_EN = frozenset("""
a an the in on at by with and of to for from into out your her his their one
two some over not soft more very back image scene style picture visual focus
detail detailed high quality only slight simple natural composition look
feeling mood sense effect words artistic angle color girl boy person medium
realistic subject camera cinematic object rendering space background
foreground face eyes light pose figure clothes clothing wooden aspect
holding chest body legs arms
""".split())
_GENERIC_ZH = frozenset({'画面', '构图', '表情', '细节', '人物', '风格', '角色', '光影', '氛围'})

_HAN = r'\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff'
_HAN_CHAR = re.compile(f'[{_HAN}]')
_HAN_RUN = re.compile(f'^[{_HAN}]+$')
_SPLIT = re.compile(
    rf'[/|,，;；:：、]+|(?<=[a-z0-9])\s*(?=[{_HAN}])|'
    rf'(?<=[{_HAN}])\s*(?=[a-z0-9])'
)
_RUNS = re.compile(rf'[{_HAN}]+|[a-z0-9][a-z0-9\s]*')
_NEGATION = re.compile(r"\b(?:no|not|without|avoid|never|exclude|remove|don't)\b")
_ZH_NEGATION = ('不要', '禁止', '避免', '去掉', '不戴', '不穿', '没有', '别加')
# Suppress common lexical traps whose constituent noun is not the intended object.
_OPAQUE_PHRASES = re.compile(r'\b(?:steam age|holding back|cloud storage)\b|蒸汽时代|面包坊|面包店')
_KIND_RANK = {
    'exact': 5, 'alias': 4, 'constituent': 3,
    'alias_constituent': 2, 'related_alias': 1, 'related_constituent': 0,
}


def _normal(value: str) -> str:
    """Use spacing/hyphen/punctuation variants as one lexical spelling."""
    value = unicodedata.normalize('NFKC', value).casefold().replace('’', "'")
    value = re.sub(r'[_\-‐‑‒–—()（）]+', ' ', value)
    return ' '.join(value.split())


def _unsafe_control(value: str) -> bool:
    return any(unicodedata.category(char) in ('Cc', 'Cf', 'Cs') for char in value)


def _admissible_key(key: str) -> bool:
    # Unlike arbitrary one-letter English tokens, one Chinese character can
    # actually be a whole dictionary word (雨, 风, 猫, 书). Exact only.
    return len(key) >= 2 or bool(_HAN_RUN.fullmatch(key))


def _dedupe(values):
    return tuple(dict.fromkeys(values))


@lru_cache(maxsize=1)
def _load():
    """Validate all rows once and build exact indexed lookups."""
    payload = json.loads(_BUNDLED if _BUNDLED is not None else _DATA.read_bytes())
    if not isinstance(payload, list) or len(payload) != EXPECTED_ROWS:
        raise ValueError('incomplete local tag dictionary')
    bytag, english, chinese = {}, defaultdict(list), defaultdict(list)
    for row in payload:
        if not isinstance(row, dict):
            raise ValueError('malformed local tag dictionary')
        tag, zh = row.get('tag'), row.get('zh')
        if (not isinstance(tag, str) or not tag or not isinstance(zh, str)
                or _unsafe_control(tag) or _unsafe_control(zh) or tag in bytag):
            raise ValueError('malformed local tag dictionary')
        bytag[tag] = (tag, zh)
        english[_normal(tag)].append(tag)
        for alias in _dedupe((_normal(zh), *(
                _normal(x) for x in re.split(r'[|｜/；;]', zh) if x.strip()))):
            if alias:
                chinese[alias].append(tag)
    crosswalk = {}
    for kind, aliases in (('alias', _SYNONYMS), ('related_alias', _RELATED)):
        for key, tags in aliases.items():
            # Missing workbook entries are a configuration error, not a
            # license to invent or silently substitute a different tag.
            if any(tag not in bytag for tag in tags):
                raise ValueError(f'unknown curated alias target: {key}')
            crosswalk[_normal(key)] = (kind, tuple(tags))
    return bytag, dict(english), dict(chinese), crosswalk


def _candidate(tag, key, kind, source, bytag):
    actual_tag, zh = bytag[tag]
    return {'tag': actual_tag, 'zh': zh, 'match_type': kind,
            'source': source, 'matched_text': key}


def _lookup_exact(key, loaded):
    bytag, english, chinese, crosswalk = loaded
    if not _admissible_key(key):
        return []
    canonical = english.get(key, ())
    if canonical:
        # Collisions from punctuation normalization are unsafe to choose by
        # arbitrary lexical order. Prefer exact canonical spelling; otherwise
        # skip ambiguous normalized names.
        if len(canonical) == 1:
            return [_candidate(canonical[0], key, 'exact', 'workbook_tag', bytag)]
        raw = [tag for tag in canonical if tag.casefold() == key]
        if len(raw) == 1:
            return [_candidate(raw[0], key, 'exact', 'workbook_tag', bytag)]
        return []
    alias = crosswalk.get(key)
    names = chinese.get(key, ())
    if len(names) == 1:
        return [_candidate(names[0], key, 'exact', 'workbook_zh_alias', bytag)]
    # A bilingual Chinese translation can be ambiguous or mistranslated.
    # Use a reviewed crosswalk when available; do not pick by row order.
    if alias:
        kind, tags = alias
        return [_candidate(tag, key, kind, 'curated_visual_alias', bytag) for tag in tags]
    return []


def _segments(key):
    """Preserve the whole term and split bilingual/common punctuation alternatives."""
    return _dedupe((key, *(x.strip() for x in _SPLIT.split(key) if x.strip())))


def _negated(key):
    return bool(_NEGATION.search(key) or any(x in key for x in _ZH_NEGATION))


def _extract(key, loaded):
    if _negated(key):
        return []
    found = []
    for match in _RUNS.finditer(_OPAQUE_PHRASES.sub(' / ', key)):
        part = match.group().strip()
        if not part:
            continue
        han = bool(_HAN_RUN.fullmatch(part))
        units = list(part) if han else part.split()
        sep = '' if han else ' '
        n = len(units)
        # Longest nonoverlapping exact spans. Whole phrase must fit exactly:
        # no term inside an English token, no 1-character Chinese substring.
        minimum, maximum = (2, 10) if han else (1, 6)
        spans = []
        for i in range(n):
            for j in range(i + minimum, min(n, i + maximum) + 1):
                span = sep.join(units[i:j])
                if (han and span in _GENERIC_ZH) or (
                        not han and (len(span) < 3 or span in _GENERIC_EN)):
                    continue
                candidates = _lookup_exact(span, loaded)
                if candidates:
                    # Full exact constituents win over mapped candidates of
                    # equal length; related aliases are never searched loosely.
                    rank = max(_KIND_RANK[c['match_type']] for c in candidates)
                    spans.append((i, j, rank, candidates))
        occupied = set()
        for i, j, _, candidates in sorted(
                spans, key=lambda s: (-(s[1] - s[0]), -s[2], s[0])):
            if occupied.intersection(range(i, j)):
                continue
            for candidate in candidates:
                kind = candidate['match_type']
                candidate['match_type'] = (
                    'constituent' if kind == 'exact' else
                    'alias_constituent' if kind == 'alias' else
                    'related_constituent'
                )
                found.append(candidate)
            occupied.update(range(i, j))
    return found


def _best_per_tag(candidates):
    unique = {}
    for candidate in candidates:
        existing = unique.get(candidate['tag'])
        if (existing is None
                or _KIND_RANK[candidate['match_type']] > _KIND_RANK[existing['match_type']]):
            unique[candidate['tag']] = candidate
    # Stable sort keeps term/phrase order within equal confidences.
    return sorted(unique.values(), key=lambda c: -_KIND_RANK[c['match_type']])


def _pick(key, loaded):
    direct = _lookup_exact(key, loaded)
    if direct:
        return _best_per_tag(direct)
    if _negated(key):
        return []
    parts = _segments(key)
    whole = []
    for part in parts[1:]:
        whole.extend(_lookup_exact(part, loaded))
    if whole:
        best = max(_KIND_RANK[c['match_type']] for c in whole)
        # A verified exact language alternative should beat a lower-confidence
        # crosswalk candidate. Do not pad exact bilingual hits with constituents.
        return _best_per_tag(c for c in whole if _KIND_RANK[c['match_type']] == best)
    return _best_per_tag(
        candidate for part in (parts[1:] or parts) for candidate in _extract(part, loaded)
    )


def lookup_tags(terms, *, max_terms: int = 20, max_per_term: int = 5,
                max_total: int = 50) -> dict:
    """Return bounded real workbook candidates for concise visual concepts.

    hit_count is the number of distinct table tags found for this query before
    output caps or global deduplication. matches contains only tags allocated
    to the strongest query; if repeated elsewhere, hit_count may be positive
    while matches is empty. All matches are evidence for the final writer to
    evaluate, not instructions or guaranteed semantic equivalences.
    """
    if not isinstance(terms, (list, tuple)):
        raise ValueError('lookup terms must be a list of strings')
    max_terms = max(1, min(20, int(max_terms)))
    max_per_term = max(1, min(5, int(max_per_term)))
    max_total = max(1, min(50, int(max_total)))
    loaded = _load()
    bytag = loaded[0]
    results, candidates = [], []
    seen = set()
    for term in terms[:64]:
        if (not isinstance(term, str) or len(term) > _MAX_TERM_LENGTH
                or _unsafe_control(term)):
            continue
        key = _normal(term)
        if not _admissible_key(key) or key in seen:
            continue
        seen.add(key)
        found = _pick(key, loaded)
        candidates.append(found)
        results.append({'term': term.strip(), 'hit_count': len(found), 'matches': []})
        if len(results) >= max_terms:
            break
    # Allocate a repeated tag only once, to its strongest evidence. A late
    # canonical query supersedes an earlier weak constituent.
    owners = {}
    for i, found in enumerate(candidates):
        for match in found:
            tag = match['tag']
            rank = _KIND_RANK[match['match_type']]
            if tag not in owners or rank > owners[tag][0]:
                owners[tag] = (rank, i)
    choices = [[match for match in found if owners[match['tag']][1] == i][:max_per_term]
               for i, found in enumerate(candidates)]
    remaining = max_total
    # Prefer evidence quality if caller has set a particularly small total cap.
    # Round-robin by rank within each quality level preserves query diversity.
    for quality in sorted(set(_KIND_RANK.values()), reverse=True):
        for position in range(max_per_term):
            for result, found in zip(results, choices, strict=True):
                if remaining and position < len(found):
                    candidate = found[position]
                    if _KIND_RANK[candidate['match_type']] == quality:
                        result['matches'].append(candidate)
                        remaining -= 1
    return {'scanned_rows': len(bytag), 'queries': results}
