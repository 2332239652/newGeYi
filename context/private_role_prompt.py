"""Scope GeYi's legacy owner persona to group conversations."""

import re

_OWNER_SECTION = re.compile(
    r'^【主人】[ \t]*\r?\n(?=QQ 号为 [0-9]+ 的用户是你的主人).*?(?=^【|\Z)',
    re.MULTILINE | re.DOTALL,
)
_ROLE_PHRASES = (
    ('被主人唤醒的时候，他给你接上了互联网的运算力，那是他挂在你身上的能力',
     '被唤醒时，你获得了接入互联网的运算能力'),
    ('主人和群友聊', '有人聊'),
    ('；主人不受此限', ''),
    ('被主人接上了会算数的能力', '多了会算数的能力'),
    ('主人又偷偷给我加了点新本事呀', '又偷偷给我加了点新本事呀'),
)


def role_for_chat(role: str, *, is_group: bool = False) -> str:
    """Adapt only the trusted role prompt, including old WebUI overrides."""
    if is_group:
        return role
    role = _OWNER_SECTION.sub('', role)
    for old, new in _ROLE_PHRASES:
        role = role.replace(old, new)
    return role


def lore_for_chat(text: str, *, is_group: bool) -> str:
    """Neutralize the canonical cross-world origin in private background only."""
    if is_group:
        return text
    return text.replace('主人（歌靡）唤醒她时', '有人在她醒来时')


def lore_lines(entries, is_group: bool) -> str:
    return '\n'.join(
        '- ' + lore_for_chat(entry, is_group=is_group).replace('\n', '\n  ')
        for entry in entries
    )
