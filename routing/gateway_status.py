# -*- encoding: utf-8 -*-
"""网关状态的结构化读取（给「渠道状态」图片卡片用）。

放在 routing 包而不是 providers：只靠鸭子类型读网关字段、不 import providers，避免新增 routing→providers 的依赖边。
与 `LLMGateway.status_text` 是同一份状态的两种写法：渠道数、当前/锚点/锁定、健康度、最近切换必须一致
（tests/test_cards.py 有一致性核对）。单独放一个文件，是因为 llm_gateway.py 已经很大，不再往里加内容。
这里读取 LLMGateway 的内部字段，紧密耦合：改网关状态字段（_pairs/_anchor_name 等）时要同步看这里。
"""

from __future__ import annotations

import time


def status_data(gateway) -> dict:
    """返回 {'configured', 'error', 'hold', 'anchor', 'anchor_model', 'pending_left', 'rows', 'history'}。

    rows 每项：index/name/model/tag/healthy/error/cooldown/fails/current/anchor/hold；history 新的在前，最多 8 条。
    """
    with gateway._lock:
        pairs = list(gateway._pairs)
        current, anchor, hold = gateway._current_name, gateway._anchor_name, gateway._hold_name
        history = list(gateway._history)
    now = time.time()
    anchor_provider = next((p for p, _ in pairs if p.name == anchor), None)
    pending = gateway._pending_hold_at
    rows = []
    for index, (provider, state) in enumerate(pairs, 1):
        cooling = not state.healthy and state.cooldown_until > now
        rows.append({
            'index': index, 'name': provider.name, 'model': provider.model,
            'tag': '可选·手动' if provider.manual_only else f'优先级{provider.priority}',
            'healthy': bool(state.healthy), 'error': '' if state.healthy else (state.last_error or '未知'),
            'cooldown': max(0, int(state.cooldown_until - now)) if cooling else 0, 'fails': int(state.fail_count),
            'current': provider.name == current, 'anchor': provider.name == anchor, 'hold': provider.name == hold,
        })
    return {
        'configured': bool(pairs), 'error': str(getattr(gateway, 'route_config_error', '') or ''),
        'hold': hold, 'anchor': anchor, 'anchor_model': anchor_provider.model if anchor_provider else '?',
        'pending_left': max(0, int(pending - now)) if pending else 0, 'rows': rows,
        'history': [{'ts': float(item.get('ts') or 0), 'from': item.get('from') or '-', 'to': item.get('to') or '-',
                     'reason': item.get('reason') or '-', 'detail': item.get('detail') or ''}
                    for item in reversed(history[-8:])],
    }
