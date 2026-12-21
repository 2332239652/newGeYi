# -*- encoding: utf-8 -*-
"""卡片：把一条「信息量大」的指令回复描述成结构化内容，既能渲染成图片，也能降级成文字。

为什么要有这一层：QQ 的纯文本回复遇到「渠道状态」这类 30~40 行的宽文本会折行、刷屏、对不齐。
指令把回复描述成 `Card`（标题 + 若干分区），由 `card_renderer` 画成图；任何一步出问题（没装 Pillow、
字体缺失、画图报错、骰主关了开关、用户要文字版）都**退回文字**，所以指令永远不会因为画图而失灵。

本模块**只有数据，不依赖 Pillow**（登记表、测试、文档工具都要能导入它）。

文字版怎么来：每张卡片带一份 `text`——指令原来就会生成的那段文字。这是有意的：
既有的文字输出、测试和「给骰主发菜单」这类直接要文本的调用都不动；图片版从**同一份数据**另外排版，
信息保持一致（测试里有「图片版的内容不少于文字版」的核对）。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

# 语气：决定颜色。ok 正常/绿，bad 异常/红，warn 提醒/金，muted 次要/灰，空串＝正文色
TONES = ('', 'ok', 'bad', 'warn', 'muted')


@dataclass
class Row:
    """一行「标签 → 值」。"""
    label: str
    value: str
    tone: str = ''


@dataclass
class Entry:
    """一条条目：渠道、菜单项、记忆、名单里的一个人……

    `left` 是序号/标记；`title` 是主文字；`subtitle` 是紧跟的次要文字（如模型名）；`meta` 是更靠右的小字；
    `badges` 是状态小标签 [(文字, 语气)]；`aside` 是行尾的补充说明；`body` 是下面一段自动换行的说明。
    """
    title: str
    left: str = ''
    subtitle: str = ''
    meta: str = ''
    badges: list[tuple[str, str]] = field(default_factory=list)
    aside: str = ''
    aside_tone: str = 'muted'
    body: str = ''


@dataclass
class Section:
    title: str = ''
    note: str = ''                                   # 标题下的一行小字
    rows: list[Row] = field(default_factory=list)      # 键值行
    entries: list[Entry] = field(default_factory=list)  # 条目
    lines: list[str] = field(default_factory=list)     # 纯文字行（如切换记录）
    paragraph: str = ''                              # 一段自动换行的正文


@dataclass
class Card:
    title: str
    subtitle: str = ''
    sections: list[Section] = field(default_factory=list)
    footer: str = ''                                 # 末尾一行小字（用法提示等）
    text: str = ''                                   # 降级用的文字版（指令原有的输出）
    # 互动卡片延迟到确认需要发图时才绘制。送达结果只用于本轮交互，不写记忆。
    picture: Callable[[], bytes] | None = None
    on_delivery: Callable[[bool], None] | None = None
    is_card = True                                   # 登记表按这个标记识别「这是卡片」（不 import 本类，避免循环依赖）

    def to_text(self) -> str:
        """文字版。优先用指令自带的原文；没有则由结构生成一份可读的文字。"""
        if self.text:
            return self.text
        lines = [self.title + (' · ' + self.subtitle if self.subtitle else '')]
        for sec in self.sections:
            lines.append('')
            if sec.title:
                lines.append('【%s】' % sec.title)
            if sec.note:
                lines.append(sec.note)
            lines.extend('%s: %s' % (row.label, row.value) for row in sec.rows)
            for item in sec.entries:
                head = ' '.join(x for x in (item.left, item.title, item.subtitle, item.meta) if x)
                badge = ' '.join('[%s]' % text for text, _ in item.badges)
                lines.append(' '.join(x for x in (head, badge, item.aside) if x))
                if item.body:
                    lines.append('  ' + item.body)
            lines.extend(sec.lines)
            if sec.paragraph:
                lines.append(sec.paragraph)
        if self.footer:
            lines.extend(['', self.footer])
        return '\n'.join(lines)

    def line_count(self) -> int:
        """粗估行数（用来判断要不要分页、测试里核对内容量）。"""
        total = 2
        for sec in self.sections:
            total += 1 + bool(sec.note) + len(sec.rows) + len(sec.entries) + len(sec.lines) + bool(sec.paragraph)
        return total + bool(self.footer)
