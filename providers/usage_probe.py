# -*- encoding: utf-8 -*-
"""usage 观测：解析各家 usage 的缓存字段，并把「这一次到底报了什么」摊成可入库的小字段。

和 `models.ModelResult` 的 `cached_tokens` / `cache_reported` 是**互补**关系：那两个字段是
归一后的业务结果（给显示和命中率用），这里回答的是**采集层**的问题——值是「真的是 0」，
还是「渠道压根没报这个字段」，还是「报了但值不是个数」。三者弄反，优化就会做反方向
（见 `docs/CACHE_METRICS_20261109.md`）。

约定（写库前一律由本模块决定，调用方不需要再判断）：
- `cache_state`：`absent` 没有缓存字段 / `zero` 报了且有效值为 0 / `positive` 报了且 >0 /
  `invalid` 有字段但值不是可用的非负整数（**不能当显式零**，否则会把"渠道乱报"洗成"没命中"）。
- `cache_field`：指**实际采用**的那条路径——先找正数路径，前面的显式 0 不许遮住后面的正数；
  没有正数时退回第一条存在的路径，用来回答「这个渠道的缓存口径是哪一套」。
- `usage_envelope`：主信封名；两个信封同时有时写成 `usage+usageMetadata`，保留来源。
  主信封没认出来的指标从另一个信封补齐，避免把「格式没认出来」记成「未上报」。
- `usage_in_reported` / `usage_out_reported`：`1` 报了 / `0` 有 usage 但这些字段缺失 /
  `-1` 无法判断（usage 整块缺失或老行）。
- 只保存**白名单键名**（`usage_keys`），键名之外一律不入库；值一个都不存。
- `observations` 只收**固定指标名**（见 `_OBS_METRICS`），值只收数值/布尔/None/
  受控枚举词；正文、密钥、URL 一律整份丢弃。
- `cache_write_tokens`：Anthropic 的 `cache_creation_input_tokens`，其余协议为 `-1`（不可知）。
"""

from __future__ import annotations

import json
import math

# 各家 usage 里「命中前缀缓存的输入 token」可能出现的位置，按优先级排列。
# 为什么列这么长：缓存命中率是「省钱改造」唯一的尺子，而厂商连同中转站字段名完全不统一，
# 漏一个就永远是 0% —— 而 0% 既可能是"没命中"，也可能只是"没读到"，两者该做的是相反的事。
_CACHE_TOKEN_PATHS = (
    ('prompt_tokens_details', 'cached_tokens'),      # OpenAI / 智谱 / 多数中转
    ('input_tokens_details', 'cached_tokens'),       # 新版 OpenAI Responses
    ('cached_tokens',),                              # 部分中转拍平
    ('cached_input_tokens',),                        # 另一批中转的写法
    ('prompt_cache_hit_tokens',),                    # DeepSeek 官方
    ('cache_read_input_tokens',),                    # Anthropic（读缓存）
    ('cachedContentTokenCount',),                    # Gemini 原生（驼峰）
    ('cached_content_token_count',),                 # Gemini 原生（下划线）
    ('usageMetadata', 'cachedContentTokenCount'),    # Gemini 原生整块透传
    ('usageMetadata', 'cached_content_token_count'),
)

# 入库的键名白名单。只认这些名字；厂商新塞的动态键**不入库**（只记个数），
# 免得某天上游把整段正文或内部 trace 塞进 usage 时被顺手抄进数据库。
_USAGE_KEYS = frozenset({
    'prompt_tokens', 'completion_tokens', 'total_tokens',
    'input_tokens', 'output_tokens',
    'prompt_tokens_details', 'input_tokens_details',
    'cached_tokens', 'cached_input_tokens',
    'prompt_cache_hit_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens',
    'cachedContentTokenCount', 'cached_content_token_count',
    'promptTokenCount', 'candidatesTokenCount', 'usageMetadata',
})
# 视为「输入侧上报过」的字段名；输出侧同理。全部缺失 → 说明这次没有 token 账。
_IN_KEYS = ('prompt_tokens', 'input_tokens', 'promptTokenCount')
_OUT_KEYS = ('completion_tokens', 'output_tokens', 'candidatesTokenCount')

# observations 允许的**固定指标名**。要加新指标就在这里加一条（有意的改动），
# 因为「任意键名随意入库」等于给正文开了一个后门。
#
# 键名必须与产出方逐字一致（`context/prompt_observability.describe_request` /
# `turn_observations`）：这里少一个键、或者多一个未登记的键，丢掉的是**整份** observations，
# 采集会静默变空。所以 `tests/test_gateway_observability` 有一条契约用例，
# 直接拿产出方的真实字典过一遍本校验——改那边的键会立刻红。
_OBS_METRICS = frozenset({
    # 路由与调用类型
    'kind', 'lane', 'mode', 'scope', 'is_group', 'is_active', 'active_level', 'attempt', 'retry',
    'rel_stage',
    # system 分块（prompt_observability 按类别求和，sum(各块) = system 字符数）
    'system_chars', 'prefix_chars', 'emote_chars', 'stable_prefix_chars',
    'worldbook_chars', 'worldbook_entries', 'memory_chars', 'scene_chars', 'recap_chars',
    'immersion_chars', 'relation_chars', 'clause_chars', 'other_chars',
    # 历史与当前消息
    'context_chars', 'history_chars', 'history_turns', 'history_user_turns', 'history_user_chars',
    'history_assistant_turns', 'history_assistant_chars', 'current_chars', 'image_count',
    'dropped_turns', 'truncated', 'truncated_turns', 'max_context_chars',
    # 回复排版（私聊 turn 观测：模型给了多少 / 实际发出多少）
    'visible_chars', 'visible_paragraphs', 'raw_chars', 'raw_delta', 'model_chars', 'rendered_chars',
    # 用量与预算
    'input_tokens', 'output_tokens', 'total_tokens', 'cached_tokens', 'cache_read_tokens',
    'cache_write_tokens', 'cache_state', 'latency_ms', 'budget_ms', 'elapsed_ms',
    'deadline_hit', 'max_tokens', 'temperature',
})
# 受控枚举词：observations 里唯一允许出现的文本值。
# `chat` / `story` / `immersion` / `group` / `unknown` 是生成路径 mode 的取值。
_OBS_ENUMS = frozenset({
    'hit', 'miss', 'absent', 'zero', 'positive', 'invalid', 'unknown',
    'ok', 'fail', 'skip', 'retry', 'timeout', 'truncated', 'dropped',
    'private', 'group', 'other', 'foreground', 'background', 'warm', 'cold',
    'chat', 'story', 'immersion',
})
_MAX_KEYS_TEXT = 200
_MAX_OBS_JSON = 800
_MAX_OBS_ITEMS = 32


def _raw_at(usage: dict, path: tuple):
    """按路径取值；路径不存在返回 `(_ABSENT, None)`，存在则返回 `(True, 原值)`。"""
    node = usage
    for part in path:
        if not isinstance(node, dict) or part not in node:
            return False, None
        node = node.get(part)
    if node is None:
        return False, None
    return True, node


def _as_count(value):
    """把值收成非负整数；不是个数（布尔、负数、非数字、None）返回 None。

    这是「显式零」和「乱报」的分界线：`0` 是有效的显式零，`"n/a"`、`-1`、`True`
    都不能算零，否则渠道一乱报，命中率就会被洗成"确实没命中"。
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return int(value) if math.isfinite(value) and value >= 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
    return None


def _int_at(usage: dict, path: tuple) -> int:
    """按路径取一个整数；缺失或值不可用时当 0（usage 是厂商自由发挥的重灾区）。"""
    present, value = _raw_at(usage, path)
    if not present:
        return 0
    count = _as_count(value)
    return count if count is not None else 0


def _has_at(usage: dict, path: tuple) -> bool:
    """这条路径是否**存在字段**（值是 0 也算存在，和"没这个字段"是两件事）。"""
    present, _value = _raw_at(usage, path)
    return present


def cached_tokens_from_usage(usage: dict) -> int:
    """从各家 response.usage 里挖出「命中前缀缓存的输入 token 数」。

    支持 OpenAI/智谱的 details、DeepSeek 的 prompt_cache_hit_tokens、Anthropic 的
    cache_read_input_tokens，以及 Gemini 原生的 cachedContentTokenCount（见路径表）。
    按路径优先级取**第一个大于 0** 的值，拿不到就当 0。这个数字只用来算命中率与观测。
    """
    if not isinstance(usage, dict):
        return 0
    for path in _CACHE_TOKEN_PATHS:
        value = _int_at(usage, path)
        if value > 0:
            return value
    return 0


def usage_reports_cache(usage: dict) -> bool:
    """这份 usage 里是否**出现**了缓存字段（哪怕是显式的 0，或一个乱报的值）。

    用来把「真的没命中」和「渠道压根没透传」分开：界面上两者都是 0，
    但前者该去调提示词/前缀，后者该去换渠道——不做这个区分，
    「缓存命中 0%」就永远是一句没有信息量的话。
    """
    if not isinstance(usage, dict):
        return False
    return any(_has_at(usage, path) for path in _CACHE_TOKEN_PATHS)


def cache_field_path(usage: dict) -> str:
    """**实际采用**的缓存字段路径：先找正数路径，没有正数再退回第一条存在的路径。

    为什么不能"第一条存在的"：某个中转可能先给一个 `cached_tokens: 0` 的拍平字段，
    再把真值写在 `prompt_tokens_details.cached_tokens` 里；按"第一条存在"记，
    就会把命中数记成 0，并且把口径也记错。只存路径名，不存值。
    """
    if not isinstance(usage, dict):
        return ''
    first_present = ''
    for path in _CACHE_TOKEN_PATHS:
        present, value = _raw_at(usage, path)
        if not present:
            continue
        if not first_present:
            first_present = '.'.join(path)
        count = _as_count(value)
        if count is not None and count > 0:
            return '.'.join(path)
    return first_present


def cache_state(usage: dict) -> str:
    """把缓存上报情况归一成四态：`absent` / `zero` / `positive` / `invalid`。

    `zero` 只给**有效值为 0** 的情况——那是最有用的一种：渠道确实实现了缓存，
    只是这次没命中，该动的是提示词前缀而不是换渠道。值不可用（拿不到数字、负数、
    布尔）记 `invalid`，绝不并入 `zero`。
    """
    if not isinstance(usage, dict):
        return 'absent'
    saw_present = False
    saw_valid_zero = False
    for path in _CACHE_TOKEN_PATHS:
        present, value = _raw_at(usage, path)
        if not present:
            continue
        saw_present = True
        count = _as_count(value)
        if count is None:
            continue
        if count > 0:
            return 'positive'
        saw_valid_zero = True
    if saw_valid_zero:
        return 'zero'
    return 'invalid' if saw_present else 'absent'


def cache_write_tokens(usage: dict, protocol: str = 'openai') -> int:
    """Anthropic 的缓存**写入**量；其它协议不可知，返回 -1。

    `-1` 而不是 `0`：写入和读取是两笔账，`0` 会被误读成「这次没写缓存」。
    """
    if str(protocol or '').strip().lower() != 'anthropic':
        return -1
    if not isinstance(usage, dict) or 'cache_creation_input_tokens' not in usage:
        return -1
    count = _as_count(usage.get('cache_creation_input_tokens'))
    return count if count is not None else -1


def _reported(usage: dict, keys: tuple) -> int:
    """-1 无法判断（usage 整块缺失）/ 0 有 usage 但没有可解析的总量 / 1 有可解析的非负整数。

    只看「键存在」不行：`prompt_tokens_details` 是缓存明细，不是总输入；把它当成已报告总输入，
    会让「缓存有数、总量没有」的行也进「已报告命中率」的分子分母，报表于是给出假 100%。
    """
    if not isinstance(usage, dict) or not usage:
        return -1
    for key in keys:
        if _as_count(usage.get(key)) is not None:
            return 1
    return 0


def reported_input(usage: dict) -> int:
    return _reported(usage, _IN_KEYS)


def reported_output(usage: dict) -> int:
    return _reported(usage, _OUT_KEYS)


def _envelope_of(data: dict, key: str) -> dict:
    value = data.get(key) if isinstance(data, dict) else None
    return value if isinstance(value, dict) and value else {}


def response_envelope(data: dict) -> str:
    """主信封名：`usage`（OpenAI/Anthropic 系）或 `usageMetadata`（Gemini 原生）。

    Gemini 原生渠道会把 usage 整块放进 `usageMetadata`，而旧解析只认其中一个
    ——「命中率 0」有时只是格式没认出来，这个字段就是用来定位那类问题的。
    """
    return response_envelopes(data).split('+')[0] if response_envelopes(data) else ''


def response_envelopes(data: dict) -> str:
    """这次出现的**全部** usage 信封，主信封在前，如 `usage+usageMetadata`。

    同一份响应同时带两个信封是真实存在的（中转把原生字段原样透传又补了一套 OpenAI 兼容
    字段）。只记主信封会让「另一个信封里明明有数」看起来像未上报，所以两个都记下来。
    """
    if not isinstance(data, dict):
        return ''
    names = [name for name in ('usage', 'usageMetadata') if _envelope_of(data, name)]
    return '+'.join(names)


def response_usage(data: dict) -> dict:
    """取 usage：主信封优先，**主信封没认出来的键**用另一个信封补齐。

    为什么补齐：双信封响应里缓存数常常只出现在 `usageMetadata`，而输入/输出在 `usage`；
    只看主信封就会把「报了缓存」记成「未上报」。补齐只补**缺失**的键，
    主信封已有的值一律不动——归一后的输入数口径保持原优先级。
    """
    if not isinstance(data, dict):
        return {}
    primary = _envelope_of(data, 'usage')
    secondary = _envelope_of(data, 'usageMetadata')
    if not primary:
        return dict(secondary)
    if not secondary:
        return dict(primary)
    merged = dict(secondary)
    merged.update(primary)
    return merged


def usage_key_names(usage: dict) -> str:
    """白名单键名（逗号分隔，最多 12 个）；白名单外的动态键只记个数。

    「白名单外的动态键只记个数」是为了保留线索（比如上游多塞了 3 个未知字段），
    同时保证任何正文/内部标识都不会被抄进数据库。
    """
    if not isinstance(usage, dict) or not usage:
        return ''
    known = sorted(k for k in usage if str(k) in _USAGE_KEYS)
    extra = len(usage) - len(known)
    text = ','.join(known[:12])
    if extra > 0:
        text = (text + '+%dother' % extra) if text else '+%dother' % extra
    return text[:_MAX_KEYS_TEXT]


def usage_tokens(usage: dict, protocol: str = 'openai') -> tuple[int, int, int]:
    """把各家 usage 归一成（**总输入** token, 输出 token, 命中缓存 token）。

    归一的关键是「总输入」：命中率的分子是 cached，分母必须是**含缓存的全部输入**，
    否则这个百分比会撒谎。三套口径线上都真的出现过：

    - Anthropic：`input_tokens` **不含** `cache_read_input_tokens` /
      `cache_creation_input_tokens`。命中时会出现「输入 43、缓存 5376」这种
      12500% 的荒谬比例（历史库里有 2 行）。
    - OpenAI 兼容：`prompt_tokens` 通常**已含**缓存（子集），直接当总量。
    - 个别中转（实测某个 gemini 反代）：把两者报成**互斥**，`prompt_tokens` 只给未命中的
      部分，于是 cached > prompt（历史库里有 4 行），既少算 token 又会算出 >100%。
      判据就是 `cached > prompt`：只有互斥口径才可能这样。
    """
    usage = usage if isinstance(usage, dict) else {}
    cached = cached_tokens_from_usage(usage)
    if str(protocol or '').strip().lower() == 'anthropic':
        prompt = _int_at(usage, ('input_tokens',))
        cache_write = _int_at(usage, ('cache_creation_input_tokens',))
        output = _int_at(usage, ('output_tokens',))
        total = prompt + cached + cache_write
    else:
        prompt = (_int_at(usage, ('prompt_tokens',))
                  or _int_at(usage, ('input_tokens',))
                  or _int_at(usage, ('promptTokenCount',)))
        output = (_int_at(usage, ('completion_tokens',))
                  or _int_at(usage, ('output_tokens',))
                  or _int_at(usage, ('candidatesTokenCount',)))
        total = prompt + cached if cached > prompt else prompt
    if total < cached:      # 兜底：命中数不可能超过总输入
        total = cached
    return total, output, cached


def _safe_scalar(value):
    """把 observations 的一个值收成小体积类型；不合规返回 `(False, None)`。

    只收 数值 / 布尔 / None / **受控枚举词**。自由文本一律不收：observations 是给统计用的
    旁路信封，不是第二个日志通道——放行 64 字符的字符串就等于放行半句提示词和半个 key。
    """
    if value is None or isinstance(value, bool):
        return True, value
    if isinstance(value, int):
        return True, int(value)
    if isinstance(value, float):
        return (True, value) if math.isfinite(value) else (False, None)
    if isinstance(value, str):
        return (True, value) if value in _OBS_ENUMS else (False, None)
    return False, None


def safe_observations(observations) -> str:
    """把调用方给的 observations 收成可入库的 JSON 文本；不合格就返回空串。

    规定：扁平字典、最多 32 项、键必须是**固定指标名**（`_OBS_METRICS`）、
    值只能是数值/布尔/None/受控枚举词。嵌套结构与列表一律整份拒收
    ——收不下就整份丢掉而不是「尽量存一点」：半截 JSON 事后没法解读。
    """
    if not isinstance(observations, dict) or not observations:
        return ''
    if len(observations) > _MAX_OBS_ITEMS:
        return ''
    clean = {}
    for key, value in observations.items():
        if key not in _OBS_METRICS:
            return ''
        ok, kept = _safe_scalar(value)
        if not ok:
            return ''
        clean[key] = kept
    text = json.dumps(clean, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(',', ':'))
    return text if len(text) <= _MAX_OBS_JSON else ''


def describe(provider, protocol: str, data: dict) -> dict:
    """把一次成功响应摊成入库用的观测字段（不含 request_id，由调用方补）。"""
    usage = response_usage(data)
    norm = str(protocol or '').strip().lower()
    return {
        'provider': str(getattr(provider, 'name', '') or ''),
        'protocol': norm,
        'usage_envelope': response_envelopes(data),
        'usage_keys': usage_key_names(usage),
        'usage_in_reported': reported_input(usage),
        'usage_out_reported': reported_output(usage),
        'cache_state': cache_state(usage),
        'cache_field': cache_field_path(usage),
        'cache_write_tokens': cache_write_tokens(usage, norm),
    }
