"""一张图的画风选择与用户默认偏好。"""

from __future__ import annotations

import re
import unicodedata

from .styles import STYLE_PRESETS

STYLE_NAMES = {
    '1': '高饱和', '2': '图鉴 09', '3': '社区 A',
    '4': 'ask1', '5': 'anmi1', '6': '强光影', '7': '动画画风',
}
STYLE_ERROR = '画风编号请选择 1–7。'

_EXPLICIT = re.compile(r'画风\s*[:：]?\s*(\d+)(?:\s+(.*))?')
# 裸编号兼容旧指令，但常见数字＋量词优先作为画面（如「2 只猫」）。
# 这些同时可作副词的「只……」不当量词，保留旧写法的自然句子。
_QUANTITY = re.compile(
    r'^(?:只(?!身|有|要|想|是|需|能|会|见)|[个位条张朵棵颗盏匹本辆艘座间束名头株杯双根块枚件瓶])'
    r'\s*[\u3400-\u9fff]'
)


def style_number(value: str) -> str:
    """只用编号本身做兼容归一化，不改变原画面。"""
    return unicodedata.normalize('NFKC', value.strip())


def split_request(raw: str) -> tuple[str, str]:
    """返回（临时画风编号或空串，画面）。非法编号在占用额度前拒绝。"""
    request = ' '.join(str(raw or '').split())
    if match := _EXPLICIT.fullmatch(request):
        style, scene = style_number(match[1]), match[2] or ''
    else:
        head, _, scene = request.partition(' ')
        if not (head.isdecimal() and (not scene or (len(head) == 1 and not _QUANTITY.match(scene)))):
            return '', request
        style = style_number(head)
    if style not in STYLE_PRESETS:
        raise ValueError(STYLE_ERROR)
    return style, scene


def user_style(store, uid: str) -> str:
    style = store.get_setting(f'imagegen.style:{uid}', '')
    return style if style in STYLE_PRESETS else ''


def preference_text(store, uid: str, mode: str, value: str = '') -> str:
    key = f'imagegen.style:{uid}'
    if mode == 'reset':
        store.set_setting(key, '')
        return '已恢复全局默认画风。'
    if value:
        style = style_number(value)
        if style not in STYLE_PRESETS:
            return STYLE_ERROR
        store.set_setting(key, style)
        return f'你的默认画风已设为：{style} · {STYLE_NAMES[style]}。'
    style = user_style(store, uid)
    if style:
        return f'你的默认画风：{style} · {STYLE_NAMES[style]}。'
    return '你的默认画风：跟随全局默认。'
