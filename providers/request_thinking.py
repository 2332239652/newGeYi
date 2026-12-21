"""按单次任务给已知 DeepSeek OpenAI 兼容渠道设置思考档。"""

_DEEPSEEK_FLASH = frozenset({'deepseek-flash', 'deepseek-v4.1-flash', 'deepseek-v4-flash'})
_EFFORTS = frozenset({'low', 'high', 'max'})


def openai_body(body: dict, effort: str) -> dict:
    """未显式要求或档位未验证的模型，保留渠道原始设置。"""
    if effort not in _EFFORTS or str(body.get('model') or '').strip().lower() not in _DEEPSEEK_FLASH:
        return body
    current = body.get('thinking')
    thinking = dict(current) if isinstance(current, dict) else {}
    thinking['type'] = 'enabled'
    return {**body, 'thinking': thinking, 'reasoning_effort': effort}
