# -*- encoding: utf-8 -*-
"""错误码分类：哪些失败算「渠道自己有问题」。

从网关分离，以便独立测试渠道故障分类。
"""

from __future__ import annotations

RETRYABLE_STATUS = {429, 500, 502, 503, 504}
# 认证类错误：key 无效/欠费不会自己好，重试与等待都没意义
AUTH_STATUS = {401, 403}
# 请求本身有问题的状态码（请求体坏了 / 图太大 / 参数不合法）。
# 这类错误**换渠道也没用**，更不能记成「渠道不健康」——否则一个坏请求就能把
# 所有渠道判死、切到兜底渠道并锁定，还要给骰主发一条「全挂」（2026-11-03 审查发现）。
CLIENT_ERROR_STATUS = {400, 404, 405, 409, 413, 414, 415, 422, 431, 501}

# 这些错误码明确**不是**渠道故障：
# - 空回复（思考链吃光 max_tokens）是请求/模型输出问题；
# - 429 是限流，可以换渠道重试，但不记健康失败、不触发全挂；
# - 上游安全拦截是**请求内容**被拒：记成渠道失败会把整条渠道判死并切走，
#   而换个渠道问同样的内容照样被拒。
_NOT_FAULT = frozenset({'empty_content', 'budget_exhausted', 'superseded', 'http_429',
                        'upstream_safety_block'})


def is_provider_fault(error_code: str) -> bool:
    """这个错误码算不算「渠道自己有问题」。

    `chat()` 只有在最后一轮失败**是渠道问题**时才升级到兜底渠道并锁定。
    """
    code = str(error_code or '')
    if not code:
        return True
    if code in _NOT_FAULT:
        return False
    if code in ('no_api_key', 'no_provider'):
        return True
    if code.startswith('http_'):
        try:
            status = int(code[5:])
        except ValueError:
            return True
        return status not in CLIENT_ERROR_STATUS
    return True
