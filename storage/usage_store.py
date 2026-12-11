# -*- encoding: utf-8 -*-
"""`api_calls` 的用量观测列：建列、补列、按 provider/kind/scope 汇总。

为什么单独一个模块而不是塞进 `storage/database.py`：那张表是历史最久的表，
database.py 已经顶到棘轮的文件行数上限（1759 行），任何新增都会让棘轮失败。
把「加列 + 汇总 SQL」放在这里，database.py 只留两行调用点。

**这一层的存在意义是把「没命中」和「没上报」分开。**
没有这几列时，界面上两者都是 `0%`；有了它们才能回答：
- 这个渠道到底报不报缓存字段（`cache_state` 覆盖了多少次调用）？
- 报了的情况下真实命中率多少（只算 `cache_reported_calls` 的分母）？
- 同一个 model 名挂在两个渠道上时，是哪个渠道没报（`provider` + `model` 一起看）？

写库方式：本模块只提供**同一条 INSERT 用到的值元组**（`row_values`），不做「先 INSERT
再 UPDATE 补字段」——`SQLiteStore` 的连接是 `isolation_level=None`（自动提交），
先插入后更新会变成两次提交，中间崩掉就永久丢掉这一次的观测。
"""

from __future__ import annotations

import datetime

# 加在 api_calls 上的观测列。全部带默认值，老库 ALTER 之后老行为空
# ——空必须读成「未知」，绝不能读成 0（那会把历史数据洗成"没命中"）。
_COLUMNS = (
    ('provider', "TEXT DEFAULT ''"),
    ('protocol', "TEXT DEFAULT ''"),
    ('request_id', "TEXT DEFAULT ''"),
    ('usage_envelope', "TEXT DEFAULT ''"),
    ('usage_keys', "TEXT DEFAULT ''"),
    ('usage_in_reported', 'INTEGER DEFAULT -1'),
    ('usage_out_reported', 'INTEGER DEFAULT -1'),
    ('cache_state', "TEXT DEFAULT ''"),
    ('cache_field', "TEXT DEFAULT ''"),
    ('cache_write_tokens', 'INTEGER DEFAULT -1'),
    ('observations', "TEXT DEFAULT ''"),
)

_COLUMN_ORDER = tuple(name for name, _decl in _COLUMNS)
_TEXT_FIELDS = ('provider', 'protocol', 'request_id', 'usage_envelope', 'usage_keys', 'cache_state',
                'cache_field', 'observations')
_INT_FIELDS = ('usage_in_reported', 'usage_out_reported', 'cache_write_tokens')
_TEXT_LIMIT = 200
# observations 已经由 providers/usage_probe.safe_observations 校验过（白名单键 + ≤800 字符），
# 这里必须按它自己的上限放行：压到 200 会静默截成半截 JSON，那一刻数据就没法解读了。
_TEXT_LIMITS = {'observations': 800}

# 判定「这份 usage 确实报了缓存」的状态。`invalid` 不算：值不可用既不是命中也不是未上报。
_REPORTED_STATES = ('zero', 'positive')


def migrate(conn) -> None:
    """给 `api_calls` 补齐观测列（只加列，不动数据）。

    先查 `PRAGMA table_info` 再逐条 ALTER，而不是「ALTER 失败就算了」——
    后者是 `storage/database.py` 里现存的老毛病（静默吞错），新代码不重复它。
    """
    cols = {row[1] for row in conn.execute('PRAGMA table_info(api_calls)')}
    if not cols:
        return              # 表还没建（首次启动时 _migrate 早于建表），建表后的那一轮再补
    for name, decl in _COLUMNS:
        if name in cols:
            continue
        conn.execute('ALTER TABLE api_calls ADD COLUMN %s %s' % (name, decl))


def _clean(name: str, value):
    """把观测值收成列类型；超出该列长度上限截断，类型不对退回列默认值。"""
    if name in _INT_FIELDS:
        try:
            return int(value)
        except (TypeError, ValueError):
            return -1
    text = '' if value is None else str(value)
    return text[:_TEXT_LIMITS.get(name, _TEXT_LIMIT)]


def row_values(metrics) -> tuple:
    """按 `_COLUMNS` 顺序把观测字典摊成 INSERT 用的值元组（缺失给列默认值）。

    `metrics` 来自 `providers/usage_probe.describe()` 加调用方补的 `request_id` /
    `observations`；不认识的键一律忽略（列是固定白名单，不给动态键开口子）。
    """
    data = metrics if isinstance(metrics, dict) else {}
    return tuple(_clean(name, data.get(name)) for name in _COLUMN_ORDER)


def stats_by_provider(conn, days: int = 1) -> list[dict]:
    """按（实际 provider, kind, scope）汇总用量，并区分覆盖率与"仅已报告"命中率。

    返回每行：calls / input_tokens / output_tokens / cached_tokens /
    cache_reported_calls / reported_input_tokens / reported_cached_tokens /
    cache_invalid_calls / cache_coverage / cache_rate / cache_rate_reported。

    两个比率必须分开看：
    - `cache_rate` = 全部调用口径（分母含没报缓存的调用），是**偏低的那个**，
      渠道不报字段时它永远是 0 —— 这不是"没命中"，是"不知道"。
    - `cache_rate_reported` = 只算真的报了缓存、且总输入也有效的调用，才是可优化的真实命中率。
      分子分母都要求 `usage_in_reported = 1` 且 `cache_state` 为 `zero` / `positive`；
      只报缓存、没报总输入的行不进这个比率（否则分母残缺，报表会给出假 100%），
      但这类行仍计入 `cache_coverage`。
    """
    since = (datetime.date.today() - datetime.timedelta(days=max(1, int(days)) - 1)).isoformat()
    reported = '(%s)' % ', '.join("'%s'" % state for state in _REPORTED_STATES)
    sql = """
        SELECT
            COALESCE(NULLIF(provider, ''), '?') AS provider,
            kind,
            CASE
                WHEN instr(session_key, ':private:') > 0 THEN 'private'
                WHEN instr(session_key, ':group:') > 0 THEN 'group'
                ELSE 'other'
            END AS scope,
            COUNT(*) AS calls,
            COALESCE(SUM(in_tokens), 0) AS input_tokens,
            COALESCE(SUM(out_tokens), 0) AS output_tokens,
            COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
            COALESCE(SUM(CASE WHEN cache_state IN %s THEN 1 ELSE 0 END), 0) AS cache_reported_calls,
            COALESCE(SUM(CASE WHEN cache_state IN %s AND usage_in_reported = 1
                              THEN in_tokens ELSE 0 END), 0) AS reported_input_tokens,
            COALESCE(SUM(CASE WHEN cache_state = 'positive' AND usage_in_reported = 1
                              THEN cached_tokens ELSE 0 END), 0) AS reported_cached_tokens,
            COALESCE(SUM(CASE WHEN cache_state = 'invalid' THEN 1 ELSE 0 END), 0) AS cache_invalid_calls
        FROM api_calls
        WHERE day >= ?
        GROUP BY provider, kind, scope
        ORDER BY calls DESC
    """ % (reported, reported)
    rows = []
    for row in conn.execute(sql, (since,)):
        item = {
            'provider': row[0],
            'kind': row[1],
            'scope': row[2],
            'calls': int(row[3] or 0),
            'input_tokens': int(row[4] or 0),
            'output_tokens': int(row[5] or 0),
            'cached_tokens': int(row[6] or 0),
            'cache_reported_calls': int(row[7] or 0),
            'reported_input_tokens': int(row[8] or 0),
            'reported_cached_tokens': int(row[9] or 0),
            'cache_invalid_calls': int(row[10] or 0),
        }
        item['cache_coverage'] = _ratio(item['cache_reported_calls'], item['calls'])
        item['cache_rate'] = _ratio(item['reported_cached_tokens'], item['input_tokens'])
        item['cache_rate_reported'] = _ratio(item['reported_cached_tokens'], item['reported_input_tokens'])
        rows.append(item)
    return rows


def _ratio(part: int, total: int) -> float:
    return round(part / total, 4) if total > 0 else -1.0
