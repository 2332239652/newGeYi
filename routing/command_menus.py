# -*- encoding: utf-8 -*-
"""菜单与帮助：全部从指令登记表生成，不手写。

三张菜单对应登记表里的 `menu` 字段：main（歌伊菜单）、private（歌伊私聊菜单）、admin（歌伊管理菜单）。
指令要不要上菜单、在哪个分区、怎么写，只改 command_table*.py 里那一条登记，菜单、帮助、文档自动跟着变。
这样「菜单里有但没有对应处理」「处理有了但菜单没写」「权限名单漏了」这类问题在结构上就不会出现。
"""

from __future__ import annotations

from .command_registry import GROUP, GROUP_ADMIN, MASTER, PRIVATE, Command, Registry, squash

# 各菜单里分区的显示顺序；登记表里新增的分区如果没写在这里，会排在最后，不会丢
SECTIONS = {
    'main': ('状态', '对话', '称呼', '个人记忆', '共同记忆', '世界书', '生图'),
    'private': ('关系', '陪聊', '记忆', '篇章', '沉浸', '旁白'),
    'admin': ('本群', '私聊', '记忆', '称呼', '世界书', '渠道', '全局', '关系', '维护', '表情包', '语音', '作息',
              '赞助'),
}
# 分区名后面的一句补充（只在紧凑菜单里用）
SECTION_HINTS = {
    ('main', '共同记忆'): '我们一起做过的事、答应过的事',
    ('main', '世界书'): '调整背景丰富度，开故事请用私聊菜单',
    ('main', '生图'): '群聊私聊都能用',
    ('admin', '本群'): '群管就能用',
}
PRIVATE_TIP = '想知道某个玩法是做什么的：发「歌伊帮助 名字」，比如「歌伊帮助 陪聊模式」「歌伊帮助 沉浸模式开」。'


def sections_of(registry: Registry, menu: str) -> list[tuple[str, list[Command]]]:
    grouped: dict[str, list[Command]] = {}
    for cmd in registry.commands:
        if cmd.menu == menu:
            grouped.setdefault(cmd.section, []).append(cmd)
    order = [name for name in SECTIONS[menu] if name in grouped]
    order += [name for name in grouped if name not in order]
    return [(name, grouped[name]) for name in order]


def compact_lines(registry: Registry, menu: str) -> list[str]:
    """紧凑菜单：每个分区一行 `[分区] 用法 | 用法`，群里发一次不会刷屏。"""
    lines = []
    for name, cmds in sections_of(registry, menu):
        hint = SECTION_HINTS.get((menu, name))
        lines.append('[%s] %s%s' % (name, ' | '.join(cmd.display() for cmd in cmds), '（%s）' % hint if hint else ''))
    return lines


def rich_lines(registry: Registry, menu: str) -> list[str]:
    """详细菜单：每条指令一行「用法 —— 简介」，给私聊里的玩法用（用户需要知道每种模式是干什么的）。"""
    lines = []
    for name, cmds in sections_of(registry, menu):
        lines.append('【%s】' % name)
        for cmd in cmds:
            lines.append('· %s —— %s' % (cmd.display(), cmd.summary) if cmd.summary else '· ' + cmd.display())
        lines.append('')
    return lines[:-1] if lines else lines


# ---------------------------------------------------------------- 帮助

def _restriction(cmd: Command) -> str:
    parts = []
    if cmd.where == PRIVATE:
        parts.append('仅私聊')
    elif cmd.where == GROUP:
        parts.append('仅群聊')
    if cmd.who == MASTER:
        parts.append('仅骰主')
    elif cmd.who == GROUP_ADMIN:
        parts.append('群管或骰主')
    elif cmd.group_who == GROUP_ADMIN:
        parts.append('群里需群管或骰主')
    return '、'.join(parts)


def describe(cmd: Command) -> str:
    lines = ['【%s】%s' % (cmd.display(), '（已废除）' if cmd.legacy else '')]
    body = cmd.detail or cmd.summary          # 详细说明是自包含的，有的话就只显示它，免得和简介重复
    if body:
        lines.append(body)
    aliases = list(cmd.names[1:6])
    if aliases:
        lines.append('也可以说：' + '、'.join(aliases))
    restriction = _restriction(cmd)
    if restriction:
        lines.append('适用：' + restriction)
    if cmd.card:
        lines.append('这条的回复是图片；想要文字版（方便复制），在指令后面加「文字」。')
    return '\n'.join(lines)


def help_text(registry: Registry, query: str, visible) -> str:
    """`歌伊帮助 xxx`：`visible(cmd)` 决定当前用户能不能看到这条指令的说明（骰主指令不对普通用户展示）。"""
    commands = [cmd for cmd in registry.commands if visible(cmd)]
    asked = squash(query)
    if not asked:
        return ('想知道某条指令或某个玩法是做什么的，发「歌伊帮助 名字」，例如「歌伊帮助 忘了我」「歌伊帮助 陪聊模式」'
                '「歌伊帮助 旁白」。\n看有哪些指令：「歌伊菜单」（大家都能用的）、「歌伊私聊菜单」（私聊里的玩法）。')

    # 1. 指令名完全匹配（或用户顺带写了参数，如「歌伊帮助 陪聊模式 热情」）：取叫法最长的
    scored = []
    for cmd in commands:
        best = max((len(squash(name)) for name in cmd.names if asked == squash(name) or asked.startswith(squash(name))),
                   default=0)
        if best >= 2:
            scored.append((best, cmd))
    if scored:
        top = max(score for score, _ in scored)
        picked = [cmd for score, cmd in scored if score == top]
        # 孪生指令（开/关）合并展示一条：以带菜单信息的那条为准
        picked.sort(key=lambda cmd: (not cmd.menu, cmd.id))
        return describe(picked[0])

    # 2. 分区名（如「陪聊」「旁白」「沉浸」「篇章」）：列出这个分区里的指令
    for menu in ('main', 'private', 'admin'):
        for name, cmds in sections_of(registry, menu):
            cmds = [cmd for cmd in cmds if visible(cmd)]
            if cmds and asked == squash(name):
                body = '\n'.join('· %s —— %s' % (cmd.display(), cmd.summary) for cmd in cmds)
                return '【%s】\n%s\n想看某一条的详细说明：「歌伊帮助 指令名」。' % (name, body)

    # 3. 模糊：叫法里包含这个词
    hits = []
    for cmd in commands:
        if not cmd.legacy and any(asked in squash(name) for name in cmd.names):
            hits.append(cmd)
    if hits:
        shown = '\n'.join('· %s' % cmd.display() for cmd in hits[:6])
        return '你是想问这些吗？\n%s\n发「歌伊帮助 指令名」看详细说明。' % shown
    return '没找到叫「%s」的指令或玩法。发「歌伊菜单」看看有哪些。' % query.strip()

