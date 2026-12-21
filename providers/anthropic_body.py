# -*- encoding: utf-8 -*-
"""anthropic 请求体的消息转换（从 `LLMGateway._build_request_body` 抽出来）。

抽出来的理由：那段转换（system 拆分、图片块降级、连续同角色合并）有 60 行，
夹在请求体拼装里既读不清也测不到；文件本身已经被质量棘轮锁着不许再长，
将协议消息转换集中在独立模块。

行为与搬出前逐字等价：system 抽出、`image_url` 转 base64 / 降级成文字、
连续同角色合并、首条 assistant 前补 user 占位。
"""

from __future__ import annotations


def _image_block(url: str) -> dict:
    """一张图：能转 base64 就转，转不了/不是 data URL 就退回文字占位。"""
    if not url.startswith('data:'):
        return {'type': 'text', 'text': f'[图片: {url}]'}
    try:
        header, b64_data = url.split('base64,', 1)
    except ValueError:
        return {'type': 'text', 'text': '[图片]'}
    media_type = header.split(';')[0].replace('data:', '').strip()
    return {
        'type': 'image',
        'source': {'type': 'base64', 'media_type': media_type or 'image/jpeg',
                   'data': b64_data.strip()},
    }


def _blocks(content: list) -> list[dict]:
    converted: list[dict] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get('type') == 'text':
            converted.append({'type': 'text', 'text': block.get('text', '')})
        elif block.get('type') == 'image_url':
            converted.append(_image_block(block.get('image_url', {}).get('url', '')))
    return converted


def merge_roles(messages: list[dict]) -> list[dict]:
    """Anthropic 要求角色严格交替：合并连续同角色，否则 400 roles must alternate。"""
    merged: list[dict] = []
    for message in messages:
        if not merged or merged[-1]['role'] != message['role']:
            merged.append(message)
            continue
        prev = merged[-1]
        prev_c, curr_c = prev['content'], message['content']
        if isinstance(prev_c, str) and isinstance(curr_c, str):
            prev['content'] = (prev_c + '\n\n' + curr_c).strip()
        elif isinstance(prev_c, list) and isinstance(curr_c, list):
            prev['content'].extend(curr_c)
        elif isinstance(prev_c, list) and isinstance(curr_c, str):
            prev['content'].append({'type': 'text', 'text': curr_c})
        elif isinstance(prev_c, str) and isinstance(curr_c, list):
            prev['content'] = [{'type': 'text', 'text': prev_c}] + curr_c
    return merged


def convert_messages(messages: list[dict]) -> tuple[list[str], list[dict]]:
    """返回 `(system_parts, anthropic_messages)`。"""
    system_parts: list[str] = []
    converted: list[dict] = []
    for message in messages:
        role = message.get('role')
        content = message.get('content')
        if role == 'system':
            if isinstance(content, str) and content.strip():
                system_parts.append(content.strip())
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get('text'):
                        system_parts.append(part['text'].strip())
            continue
        if isinstance(content, list):
            converted.append({'role': role, 'content': _blocks(content)})
        else:
            converted.append({'role': role, 'content': content or ''})
    merged = merge_roles(converted)
    if merged and merged[0]['role'] == 'assistant':
        merged.insert(0, {'role': 'user', 'content': '...'})
    return system_parts, merged
