"""配置文件读写共用的 JSON 类型及数值检查。"""

import copy
import json
import math


class ConfigWriteBlocked(RuntimeError):
    """配置文件不可写（磁盘上那份解析不了 / 之前解析失败过）。

    为什么要有这个：`load_config` 以前遇到 JSON 语法错误会**静默返回默认值**，
    用户发「重载设定」还会看到「✅ 已重载」，接着任何开关命令都把默认配置写回磁盘——
    渠道和 API Key 一次全丢。现在宁可报错，也绝不覆盖一份看不懂的文件。
    """


def _finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError('数值必须有限')
    return value


def parse_config(raw: str) -> dict:
    """parse_constant 处理 NaN 和 Infinity，parse_float 还要检查 1e999 这类溢出值。"""
    loaded = json.loads(raw, parse_constant=_finite_float, parse_float=_finite_float)
    if not isinstance(loaded, dict):
        raise ValueError('顶层不是 JSON 对象')
    return loaded


def encode_config(value: dict) -> str:
    if not isinstance(value, dict):
        raise ConfigWriteBlocked('配置顶层必须是 JSON 对象。')
    try:
        return json.dumps(copy.deepcopy(value), ensure_ascii=False, indent=2, allow_nan=False)
    except (ValueError, TypeError, RecursionError) as exc:
        raise ConfigWriteBlocked('配置中有无法写为 JSON 的值，保留原文件。') from exc
