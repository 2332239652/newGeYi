# -*- encoding: utf-8 -*-
"""指令登记表（核心）：每条指令只在表里登记一次——叫法、参数、谁能用、在哪用、一句话简介。

匹配、权限、适用范围、菜单、帮助、文档全部从这张表来。以前这些信息散落在三处（权限名单、分发代码、菜单文案），
改一处漏另两处就出怪事：菜单里没有的指令、权限名单里漏掉的管理指令、有的指令能加空格有的不能。

**统一的匹配规则**（用户怎么敲、机器人就怎么认，不再各条指令各有脾气）：

1. 先把整句做「全半角归一」：全角冒号/空格/字母/数字当半角用（`：`＝`:`，`　`＝空格，`ＡＩ`＝`AI`），英文不分大小写。
2. **不带参数的指令**（`NONE`）：整句就是指令名，中间的空白不敏感——`剧情模式开`、`剧情模式 开`、`剧情 模式开` 都认。
3. **带参数的指令**：指令名后面必须跟「空格或冒号」再接参数——`叫我 小明`、`叫我：小明`、`叫我:小明` 都认；
   `叫我起床` 不认（那是在正常说话，不能被吃掉）。
   - `FREE`：必须带参数，光有指令名不算指令。
   - `OPTIONAL`：参数可省略，光有指令名也算（处理函数收到空参数，一般回一条用法说明）。
   - `ID`：参数是序号/编号，分隔符也可省略——`删除记忆1`、`删除记忆 1` 都认。
4. 同一条指令可以有多个叫法：`names[0]` 是主叫法（菜单里显示），其余是别名（照常能用，菜单里不列）。

**权限与适用范围由表统一把关**，处理函数里不用再各写一遍：`who` 管谁能用，`where` 管在群里还是私聊里用。
处理函数的签名不变：`handler(msg, *bind[, 参数])`，返回字符串就由这里负责回复；
返回 `NOT_HANDLED` 表示「这其实不是指令」，落回聊天流程。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from ..presentation.renderer import outbound_actions, safe_outbound_text

# ---- 谁能用 ----
EVERYONE = 'everyone'
GROUP_ADMIN = 'group_admin'   # 群管或骰主/主人
MASTER = 'master'             # 仅骰主/主人
# ---- 在哪用 ----
ANY = 'any'
PRIVATE = 'private'
GROUP = 'group'
# ---- 参数形式 ----
NONE = 'none'
FREE = 'free'
OPTIONAL = 'optional'
ID = 'id'

DEFAULT_SEPS = ' :'
DENY_TEXT = '这个只有骰主或主人能用哦~'
PLAIN_SUFFIXES = ('文字', '文本')      # 卡片指令后面加这个，要文字版而不是图片

# 处理函数返回它，表示「这不是指令」，让消息继续走聊天流程
NOT_HANDLED = object()

_VALID_WHO = (EVERYONE, GROUP_ADMIN, MASTER)
_VALID_WHERE = (ANY, PRIVATE, GROUP)
_VALID_ARGS = (NONE, FREE, OPTIONAL, ID)


@dataclass(frozen=True)
class Command:
    """一条指令的全部信息。"""

    id: str                          # 稳定标识，如 'memory.view'
    names: tuple[str, ...]           # names[0] 主叫法，其余是别名
    handler: str                     # CommandRouter 上的方法名
    args: str = NONE
    who: str = EVERYONE
    where: str = ANY
    bind: tuple = ()                 # 额外位置参数：handler(msg, *bind[, 参数])
    seps: str = DEFAULT_SEPS         # 本条指令认的「指令名与参数之间的分隔符」
    wrong_place: str | None = None   # where 不符时回复的话；None＝当作没有这条指令，落回聊天
    group_who: str | None = None     # 只在群里额外收紧权限（私聊不限），如共享篇章的切换
    deny_text: str | None = None     # 权限不够时的拒绝文案（默认「这个只有骰主或主人能用哦~」）
    deny_bare: bool = False          # 仅 MASTER + OPTIONAL：非骰主光敲指令名也回拒绝（默认当作在聊天，不拦）
    accepts_image: bool = False     # 允许图片标记紧贴带参数指令
    accepts_reply: bool = False     # 只匹配回复者自己输入的指令，引用原文不参与分发
    matcher: object = None           # 自定义匹配函数 text->参数|None（只给历史遗留的复杂写法用，如生图）
    # ---- 以下只用于菜单 / 帮助 / 文档，不影响匹配 ----
    usage: str = ''                  # 菜单里展示的写法，如「删除记忆 <序号>」；空则用主叫法
    summary: str = ''                # 一句话功能简介（菜单里显示，保持简短）
    detail: str = ''                 # 详细说明（只在「歌伊帮助 xxx」里显示），可多行
    section: str = ''                # 菜单里的分区
    menu: str = ''                   # 出现在哪张菜单：main / private / admin / ''(不列)
    legacy: bool = False             # True＝过时功能/墓碑，只为兼容旧习惯保留，不进菜单，文档里单独标出
    card: bool = False               # True＝回复是「卡片」（渲染成图片）；不带参数的指令自动支持「指令名 文字」取文字版

    def display(self) -> str:
        return self.usage or self.names[0]


@dataclass(frozen=True)
class Hit:
    command: Command
    arg: str          # 参数（已去掉首尾空白）；NONE 类为 ''
    plain: bool = False   # 用户要的是文字版（「渠道状态 文字」）


# ---------------------------------------------------------------- 文本归一

def _fold_char(ch: str) -> str:
    """单字符的全半角归一 + 小写；变长的（如 `…`→`...`）保持原样，这样归一前后下标一一对应。"""
    folded = unicodedata.normalize('NFKC', ch)
    if len(folded) != 1:
        return ch
    lowered = folded.lower()
    return lowered if len(lowered) == 1 else folded


def fold(text: str) -> str:
    return ''.join(_fold_char(ch) for ch in text)


def squash(text: str) -> str:
    """归一后去掉所有空白，用于「不带参数」指令的比较。"""
    return ''.join(ch for ch in fold(text) if not ch.isspace())


# ---------------------------------------------------------------- 登记表

class Registry:
    def __init__(self, commands) -> None:
        self.commands: tuple[Command, ...] = tuple(commands)
        self._validate()
        self._none: dict[str, tuple[Command, bool]] = {}
        self._with_args: list[tuple[int, re.Pattern, Command]] = []
        self._custom: list[Command] = []
        for cmd in self.commands:
            if cmd.matcher is not None:
                self._custom.append(cmd)
            elif cmd.args == NONE:
                for name in cmd.names:
                    self._none[squash(name)] = (cmd, False)
                    if cmd.card:                       # 卡片指令：「渠道状态文字」「渠道状态 文本」＝要文字版
                        for suffix in PLAIN_SUFFIXES:
                            key = squash(name) + suffix
                            if key in self._none:
                                raise ValueError('文字版叫法冲突：%r（%s）' % (key, cmd.id))
                            self._none[key] = (cmd, True)
            else:
                for name in cmd.names:
                    chars = [ch for ch in fold(name) if not ch.isspace()]
                    # 指令名内部也容忍空白：「沉浸模式 开 标题」「沉浸 模式开」都能认
                    self._with_args.append((len(chars), re.compile(r'\s*'.join(re.escape(ch) for ch in chars)), cmd))
        # 长名字优先：「群聊记忆重置」要先于「群聊记忆」
        self._with_args.sort(key=lambda item: -item[0])

    def _validate(self) -> None:
        seen: dict[tuple[str, bool], str] = {}
        ids = set()
        for cmd in self.commands:
            problems = []
            if cmd.id in ids:
                problems.append('id 重复')
            ids.add(cmd.id)
            if not cmd.names or not all(cmd.names):
                problems.append('没有叫法')
            if not cmd.handler:
                problems.append('没有处理函数')
            if cmd.who not in _VALID_WHO or cmd.where not in _VALID_WHERE or cmd.args not in _VALID_ARGS:
                problems.append('who/where/args 取值不合法')
            if cmd.menu and (not cmd.section or cmd.legacy):
                problems.append('上了菜单就必须有 section，且不能是过时功能')
            if problems:
                raise ValueError('指令 %s：%s' % (cmd.id, '；'.join(problems)))
            if cmd.matcher is None:
                for name in cmd.names:
                    key = (squash(name) if cmd.args == NONE else fold(name), cmd.args == NONE)
                    if key in seen:
                        raise ValueError('叫法冲突：%r 同时登记给 %s 和 %s' % (name, seen[key], cmd.id))
                    seen[key] = cmd.id

    # ---- 匹配 ----
    def match(self, text: str, *, is_group: bool) -> Hit | None:
        """返回命中的指令；where 不符且没有 wrong_place 的，当作没命中。"""
        for hit in self._candidates(text):
            cmd = hit.command
            if cmd.where == PRIVATE and is_group and cmd.wrong_place is None:
                continue
            if cmd.where == GROUP and not is_group and cmd.wrong_place is None:
                continue
            return hit
        return None

    def _candidates(self, text: str):
        folded = fold(text)
        key = ''.join(ch for ch in folded if not ch.isspace())
        found = self._none.get(key)
        if found is not None:
            yield Hit(found[0], '', found[1])
        for _, pattern, cmd in self._with_args:
            found = pattern.match(folded)
            if found is None:
                continue
            end = found.end()
            rest_folded = folded[end:]
            if not rest_folded:
                if cmd.args in (OPTIONAL, ID):
                    yield Hit(cmd, '')
                continue
            first = rest_folded[0]
            if first in cmd.seps or first.isspace():
                skip = 0                                  # 跳过指令名后面的分隔符（空格、冒号，逗号等因指令而异）
                while skip < len(rest_folded) and (rest_folded[skip] in cmd.seps or rest_folded[skip].isspace()):
                    skip += 1
                arg = text[end + skip:].strip()  # 归一前后下标一一对应，保留参数原文
                suffix = arg.rsplit(None, 1)[-1] if cmd.card and arg else ''
                if suffix in PLAIN_SUFFIXES:
                    yield Hit(cmd, arg[:-len(suffix)].rstrip(), plain=True)
                else:
                    yield Hit(cmd, arg)
            elif (cmd.args == ID and first.isdigit()) or (
                cmd.accepts_image and rest_folded.startswith('【图片】')
            ):
                yield Hit(cmd, text[end:].strip())
        for cmd in self._custom:
            arg = cmd.matcher(text)
            if arg is not None:
                yield Hit(cmd, str(arg))

    def master_only(self, text: str) -> bool:
        """这句话是不是一条「仅骰主」的指令（兼容旧的 `_is_owner_cmd`）。"""
        hit = self.match(text, is_group=False) or self.match(text, is_group=True)
        return hit is not None and hit.command.who == MASTER

    # ---- 分发 ----
    def dispatch(self, router, msg, text: str) -> bool:
        """命中指令就执行并返回 True；不是指令返回 False（调用方继续走聊天流程）。"""
        quoted = text.startswith('【引用消息】')
        if quoted:
            text = reply_body(msg)
        for hit in self._candidates(text):
            if quoted and not hit.command.accepts_reply:
                continue
            outcome = self._run(router, msg, hit)
            if outcome is not NOT_HANDLED:
                return True
        return False

    def _run(self, router, msg, hit: Hit):
        cmd = hit.command
        if cmd.where == PRIVATE and msg.is_group:
            if cmd.wrong_place is None:
                return NOT_HANDLED
            router.r.reply(msg, cmd.wrong_place)
            return True
        if cmd.where == GROUP and not msg.is_group:
            if cmd.wrong_place is None:
                return NOT_HANDLED
            router.r.reply(msg, cmd.wrong_place)
            return True
        who = cmd.who
        if cmd.group_who and msg.is_group:
            who = cmd.group_who
        if who != EVERYONE and not router._who_ok(msg, who):
            if who == MASTER and cmd.args in (OPTIONAL, ID) and not hit.arg and not cmd.deny_bare:
                return NOT_HANDLED       # 光敲一个词（没带任何内容）不算在用管理指令，别回「只有骰主能用」
            router.r.reply(msg, cmd.deny_text or DENY_TEXT)
            return True
        handler = getattr(router, cmd.handler)
        args = (msg, *cmd.bind) if cmd.args == NONE else (msg, *cmd.bind, hit.arg)
        result = handler(*args)
        if result is NOT_HANDLED:
            return NOT_HANDLED
        if getattr(result, 'is_card', False):          # 卡片：画成图片（或按要求/出错时降级成文字）由路由负责发送
            router.send_card(msg, result, plain=hit.plain, name=cmd.names[0])
            return True
        if result:
            # Command output is ordinary text. Encode it before it reaches any
            # adapter, while preserving the two-argument Runtime.reply contract.
            router.r.reply(msg, outbound_actions(safe_outbound_text(result)))
        return True


def reply_body(msg) -> str:
    """去掉 QQ 回复时自带的引用和紧跟的 @ 段，保留后面的文字。"""
    raw = getattr(msg, 'raw_text', '') or ''
    match = re.match(r'\s*\[(?:CQ|OP):reply,[^\]]+\]\s*(?:\[(?:CQ|OP):at,[^\]]+\]\s*)?', raw)
    return raw[match.end():].strip() if match else ''
