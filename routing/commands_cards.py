# -*- encoding: utf-8 -*-
"""信息量大的指令回复的卡片版本（图片回复）：渠道状态、歌伊状态、今日用量、三张菜单。

每个 `_card_xxx` 返回 `presentation.cards.Card`，由登记表交给 `send_card` 画成图（失败/要求时退回文字）。
**文字版就是指令原来的输出**（`_cmd_xxx`，测试和「直接要文本」的调用都靠它），卡片带着它作为降级文本；
卡片的内容则从同一份数据排版而来：状态类从文字行解析（所以图片与文字信息必然一致），渠道状态用网关的结构化数据。
"""

from __future__ import annotations

import re
import time

from .. import config as plugin_config
from ..models import IncomingMessage
from ..presentation.cards import Card, Entry, Row, Section
from . import command_menus
from .gateway_status import status_data

_FACT_LINE = re.compile(r'^\s+(\d+)\. (.*)$')                        # 「  1. 内容」
_EPISODE_LINE = re.compile(r'^(\d+)(?:（(.+?)）)?：(.*)$')              # 「12（未完成）：内容」
_TIER_LINE = re.compile(r'^(.+?)：(有效 .*)$')                          # 「一档：有效 3 人……」

BAD_WORDS = ('读取失败', '异常', '未初始化', '已关闭')
WARN_WORDS = ('缺 ', '未配置', '无限期', '还剩')
OK_PREFIXES = ('空闲', '未触发', '已配置')


def _tone(value: str) -> str:
    if any(word in value for word in BAD_WORDS):
        return 'bad'
    if any(word in value for word in WARN_WORDS):
        return 'warn'
    return 'ok' if value.startswith(OK_PREFIXES) else ''


def row_from_line(line: str) -> Row:
    """「标签: 值」的文字行 -> 一行键值；「A: 1 | B: 2」这种并排的合成「A / B」→「1 / 2」。"""
    parts = line.split(' | ')
    if len(parts) > 1 and all(': ' in part for part in parts):
        labels = [part.partition(': ')[0] for part in parts]
        values = [part.partition(': ')[2] for part in parts]
        return Row(' / '.join(labels), ' / '.join(values), _tone(' '.join(values)))
    label, sep, value = line.partition(': ')
    if not sep:
        return Row('', line)
    return Row(label, value, _tone(value))


def _stamp() -> str:
    return time.strftime('%Y-%m-%d %H:%M')


class CardCommands:
    """混入类：依赖 CommandRouter 的 self.r / self.registry / 各 `_cmd_xxx` 文字版。"""

    # ------------- 状态 / 用量 -------------
    def _card_status(self, msg: IncomingMessage) -> Card:
        lines = self._status_lines(msg)
        rows = [row_from_line(line) for line in lines[1:]]
        return Card('歌伊状态', 'v%s · %s' % (plugin_config.PLUGIN_VERSION, _stamp()), [Section(rows=rows)],
                    footer='看渠道详情：「渠道状态」；想要文字版：在指令后面加「文字」', text='\n'.join(lines))

    def _card_usage(self, msg: IncomingMessage) -> Card:
        lines = self._usage_lines(msg)
        labelled = {'今日合计 ': '今日合计', '调用 ': '调用次数', '输入里缓存命中 ': '缓存命中',
                    '其中主动搭话触发 ': '主动搭话'}
        rows = []
        for line in lines:
            label, sep, value = line.partition(': ')
            if sep and label in ('按场景', '按用途'):
                rows.append(Row(label, value))
                continue
            for prefix, name in labelled.items():
                if line.startswith(prefix):
                    rows.append(Row(name, line[len(prefix):]))
                    break
            else:
                rows.append(Row('', line))
        return Card('今日用量', _stamp(), [Section(rows=rows)], footer='想要文字版：在指令后面加「文字」',
                    text='\n'.join(lines))

    # ------------- 渠道状态 -------------
    def _card_channels(self, msg: IncomingMessage):
        gateway = getattr(self.r, 'gateway', None)
        foreground = getattr(gateway, 'foreground', None)
        background = getattr(gateway, 'background', None)
        lanes = [('前台对话渠道', foreground), ('后台任务渠道', background)] if foreground and background \
            else [('模型渠道', gateway)]
        if gateway is None or not hasattr(lanes[0][1], '_pairs'):
            return self._cmd_channels(msg)                       # 不是真实网关（轻量网关/未初始化）：直接发文字
        sections, total, bad, current = [], 0, 0, []
        for title, lane in lanes:
            data = status_data(lane)
            if not data['configured']:
                sections.append(Section(title=title, note=data['error'] or '尚未配置任何模型渠道'))
                continue
            sections.append(self._lane_section(title, data))
            total += len(data['rows'])
            bad += sum(1 for row in data['rows'] if not row['healthy'])
            current += [row['name'] for row in data['rows'] if row['current']]
            if data['history']:
                sections.append(Section(title=title + ' · 最近切换', lines=[
                    '%s   %s → %s   [%s]%s' % (
                        time.strftime('%m-%d %H:%M', time.localtime(item['ts'])), item['from'], item['to'],
                        item['reason'], ' (%s)' % item['detail'] if item['detail'] else '')
                    for item in data['history']]))
        subtitle = '共 %d 个渠道 · %s' % (total, '%d 个不可用' % bad if bad else '全部正常')
        return Card('模型渠道状态', subtitle, sections,
                    footer='固定用某个渠道：「切换渠道 <名称/序号>」；恢复自动：「切换渠道 自动」',
                    text=self._cmd_channels(msg))

    @staticmethod
    def _lane_section(title: str, data: dict) -> Section:
        if data['hold']:
            note = '已锁定兜底渠道：%s（「切换渠道 自动」解除）' % data['hold']
        elif data['anchor']:
            note = '手动锚点：%s（%s）· 「切换渠道 自动」取消' % (data['anchor'], data['anchor_model'])
        else:
            note = '手动锚点：无（按优先级自动恢复，会一路爬回最上面）'
        entries = []
        for row in data['rows']:
            badges = [('正常', 'ok') if row['healthy'] else ('不可用', 'bad')]
            if row['current']:
                badges.append(('当前', ''))
            if row['anchor']:
                badges.append(('锚点', 'warn'))
            if row['hold']:
                badges.append(('锁定', 'bad'))
            aside = ''
            if not row['healthy']:
                aside = '%s · 连败%d%s' % (row['error'], row['fails'],
                                          ' · 冷却%ds' % row['cooldown'] if row['cooldown'] else '')
            entries.append(Entry(title=row['name'], left=str(row['index']), subtitle=row['model'], meta=row['tag'],
                                 badges=badges, aside=aside, aside_tone='bad'))
        lines = ['全挂冷却中：%d 秒后从锚点重试' % data['pending_left']] if data['pending_left'] else []
        return Section(title=title, note=note, entries=entries, lines=lines)

    # ------------- 菜单 -------------
    def _menu_entries(self, menu: str, with_body: bool) -> list[Section]:
        sections = []
        for name, cmds in command_menus.sections_of(self.registry, menu):
            hint = command_menus.SECTION_HINTS.get((menu, name), '')
            entries = [Entry(title=cmd.display(), body=cmd.summary if with_body else '') for cmd in cmds]
            sections.append(Section(title=name, note=hint, entries=entries))
        return sections

    def _card_menu(self, msg: IncomingMessage) -> Card:
        # 公开菜单在群里发，要短：只列指令（一页），简介靠「歌伊帮助」；私聊菜单才带简介（用户要看懂各种玩法）
        sections = self._menu_entries('main', with_body=False)
        thanks = self._sponsor_thanks_line()
        if thanks:
            sections.append(Section(title='鸣谢', paragraph=thanks))
        return Card('歌伊菜单', 'v%s · 发「歌伊帮助 名字」看详细说明' % plugin_config.PLUGIN_VERSION, sections,
                    footer='私聊里还有更多玩法：「歌伊私聊菜单」 · 群管和骰主：「歌伊管理菜单」',
                    text=self._cmd_menu(msg))

    def _card_private_menu(self, msg: IncomingMessage) -> Card:
        sections = self._menu_entries('private', with_body=True)
        return Card('歌伊私聊菜单', '发「歌伊帮助 名字」看某个玩法的详细说明', sections,
                    footer='回到主菜单：发「歌伊菜单」', text=self._cmd_private_menu(msg))

    def _card_admin_menu(self, msg: IncomingMessage) -> Card:
        status = Section(title='当前状态', rows=[row_from_line(line) for line in self._admin_status_lines()])
        sections = [status, *self._menu_entries('admin', with_body=False)]
        return Card('歌伊管理菜单', '「本群」几条群管就能用，其余需要骰主/主人', sections,
                    footer='想看某条指令的说明：「歌伊帮助 指令名」', text=self._cmd_admin_menu(msg))

    # ------------- 我的记忆 / 共同经历 / 我的约定 / 赞助名单 -------------
    # 这几条的文字版结构规整，卡片直接从文字解析：图片与文字的信息必然一致，也不必改动原有的取数逻辑。
    def _card_memory(self, msg: IncomingMessage):
        text = self._cmd_view_my_memory(msg)
        lines = text.split('\n')
        if not lines[0].startswith('【歌伊的小本本'):
            return text                                          # 「一片空白」之类的短回复保持文字
        sections, footer = [], ''
        index = 1
        while index < len(lines):
            line = lines[index]
            if line.startswith('🌟 '):                            # 印象：标题行 + 缩进的正文
                body = lines[index + 1].strip() if index + 1 < len(lines) else ''
                sections.append(Section(title=line[2:].rstrip('：'), paragraph=body))
                index += 2
            elif line.startswith('📝 '):                          # 记住的事：「  1. 内容」
                entries = []
                index += 1
                while index < len(lines) and _FACT_LINE.match(lines[index]):
                    num, fact = _FACT_LINE.match(lines[index]).groups()
                    entries.append(Entry(title='', left=num + '.', body=fact))
                    index += 1
                sections.append(Section(title=line[2:].rstrip('：'), entries=entries))
            elif line.startswith('💡 '):
                footer = line[2:].strip()
                index += 1
            else:
                index += 1
        return Card('我的记忆', '歌伊的小本本 · 记忆档案', sections, footer=footer, text=text)

    def _card_episodes(self, msg: IncomingMessage, kind: str):
        text = self._cmd_episode_list(msg, kind)
        lines = text.split('\n')
        if len(lines) < 2 or not lines[0].startswith('【'):
            return text                                          # 「暂无记录」等短回复保持文字
        head = lines[0].strip('【】').split(' · ')
        sections = [Section(title='进行中' if kind == 'commitment' else '最近经历')]
        footer = ''
        for line in lines[1:]:
            item = _EPISODE_LINE.match(line)
            if item:
                num, state, content = item.groups()
                sections[-1].entries.append(Entry(title='ID %s%s' % (num, '（%s）' % state if state else ''),
                                                  body=content))
            elif line.startswith('——'):                          # 「—— 待确认的提议（共 N 条……）——」另起一个分区
                sections.append(Section(title=line.strip('— ').strip()))
            elif line.startswith('管理：'):
                footer = line
            elif line.strip():
                sections[-1].lines.append(line.strip())
        sections = [s for s in sections if s.title or s.entries or s.lines]
        return Card(head[0], ' · '.join(head[1:]), sections, footer=footer, text=text)

    def _card_sponsors(self, msg: IncomingMessage):
        text = self._cmd_sponsor_list(msg)
        lines = text.split('\n')
        sections, rest = [], []
        for line in lines[1:]:
            tier = _TIER_LINE.match(line)
            if tier:
                sections.append(Section(title=tier.group(1), note=tier.group(2)))
            elif line.startswith('  · ') and sections:
                body = line[4:].strip()
                ident, _, state = body.partition('  ')
                sections[-1].entries.append(Entry(title=ident, aside=state.strip()))
            elif line.startswith('  …') and sections:
                sections[-1].lines.append(line.strip())
            elif line.strip():
                rest.append(line.strip())
        if rest:
            sections.append(Section(title='说明', paragraph='\n'.join(rest)))
        return Card('赞助名单', _stamp(), sections, footer='想要文字版：在指令后面加「文字」', text=text)
