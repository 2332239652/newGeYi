"""Scope GeYi's legacy owner persona to group conversations."""

import logging
import re
import sqlite3

logger = logging.getLogger('newGeYi.private_role_prompt')

_OWNER_SECTION = re.compile(
    r'^【主人】[ \t]*\r?\n(?=QQ 号为 [0-9]+ 的用户是你的主人).*?(?=^【|\Z)',
    re.MULTILINE | re.DOTALL,
)
_AUTO_REST_SECTION = re.compile(
    r'^【自我保护】[ \t]*\r?\n.*?(?=^【|\Z)', re.MULTILINE | re.DOTALL,
)
_ROLE_PHRASES = (
    ('被主人唤醒的时候，他给你接上了互联网的运算力，那是他挂在你身上的能力',
     '被唤醒时，你获得了接入互联网的运算能力'),
    ('主人和群友聊', '有人聊'),
    ('；主人不受此限', ''),
    ('被主人接上了会算数的能力', '多了会算数的能力'),
    ('主人又偷偷给我加了点新本事呀', '又偷偷给我加了点新本事呀'),
)


def omit_auto_rest(relationship, msg) -> bool:
    """只看私聊发起人的真实好感阶段，不把其他身份自动当作好感 5 级。"""
    if msg.is_group or relationship is None:
        return False
    try:
        return relationship.load(str(msg.sender_id)).stage == 5
    except (AttributeError, OSError, sqlite3.Error, TypeError, ValueError):
        logger.warning('读取自动静默的好感阶段失败，沿用默认规则', exc_info=True)
        return False


def role_for_chat(role: str, *, is_group: bool = False, skip_auto_rest: bool = False) -> str:
    """Adapt only the trusted role prompt, including old WebUI overrides."""
    role = role.replace('【可用立绘】', '【可用表情包】')
    if is_group:
        return role
    role = _OWNER_SECTION.sub('', role)
    for old, new in _ROLE_PHRASES:
        role = role.replace(old, new)
    if skip_auto_rest:
        role = _AUTO_REST_SECTION.sub('', role)
        role = role.replace('、[REST:原因] 这三种', ' 两种')
    return role


def lore_for_chat(text: str, *, is_group: bool) -> str:
    """Neutralize the canonical cross-world origin in private background only."""
    if is_group:
        return text
    return text.replace('主人（示例昵称）唤醒她时', '有人在她醒来时')


def lore_lines(entries, is_group: bool) -> str:
    return '\n'.join(
        '- ' + lore_for_chat(entry, is_group=is_group).replace('\n', '\n  ')
        for entry in entries
    )
