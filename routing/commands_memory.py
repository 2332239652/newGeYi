# -*- encoding: utf-8 -*-
"""「我的记忆」的序号列表与「删除记忆」（支持一次删多条）。

「我的记忆」展示的序号和「删除记忆」认的序号必须是同一份列表，所以两边都走 `_memory_fact_items`；
删除时先把序号换成事实 id（只取一次快照），再逐条删——这样 `删除记忆 1 2 14` 删掉第 1 条后，
原来的第 2、14 条不会因为重新编号而删错。
"""

from __future__ import annotations

import re
import unicodedata

from ..models import IncomingMessage

_SPLIT = re.compile(r'[\s,;、]+')
_RANGE = re.compile(r'^(\d+)(?:-|~|到|至)(\d+)$')
_MAX_SPAN = 100                       # 「1-99999999」这种不展开成亿个序号


def parse_index_list(arg: str) -> tuple[list[int], list[str]]:
    """把「1 2 14」「1,2,14」「1、2」「3-5」解析成去重后保持顺序的序号；认不出的片段放进第二个返回值。

    全角数字/逗号先归一（「１，２」同「1,2」）；每个序号前的 `#` 和 `：` 忽略（兼容旧的「删除记忆：#1」写法）。
    """
    text = unicodedata.normalize('NFKC', str(arg or '')).strip()
    text = text.lstrip(':').strip()
    picks: list[int] = []
    bad: list[str] = []
    for token in _SPLIT.split(text):
        token = token.lstrip('#').strip()
        if not token:
            continue
        span = _RANGE.match(token)
        if span:
            low, high = int(span.group(1)), int(span.group(2))
            if low > high:
                low, high = high, low
            if high - low >= _MAX_SPAN:
                bad.append(token)
                continue
            found = list(range(low, high + 1))
        elif token.isdigit():
            found = [int(token)]
        else:
            bad.append(token)
            continue
        picks.extend(n for n in found if n not in picks)
    return picks, bad


def _join_numbers(numbers: list[int]) -> str:
    return '、'.join(str(n) for n in numbers)


class MemoryCommands:
    """混入类：依赖 CommandRouter 的 self.r。"""

    DELETE_HINT = ('提示：请发送「删除记忆 <序号>」，例如「删除记忆 1」；'
                   '一次删多条用空格隔开，例如「删除记忆 1 2 14」。（序号可在「我的记忆」中查看）')

    def _memory_cross_enabled(self, msg: IncomingMessage) -> bool:
        """当前会话里，对方向的另一边（群↔私聊）的记忆是否互通。"""
        from ..memory.repository import cross_scope_enabled  # noqa: PLC0415
        is_group = bool(getattr(msg, 'is_group', True))
        override = None
        if not is_group:
            # 和记忆注入用同一个覆盖：否则「我的记忆」显示的跟实际注入的不一致
            try:
                override = self.r.memory.share_override(msg.session.as_text())
            except Exception:  # noqa: BLE001 - 记忆模块异常不该挡住这条命令
                override = None
        return cross_scope_enabled(self.r.config, is_group, override=override)

    def _memory_fact_items(self, msg: IncomingMessage, cross_enabled: bool) -> list[tuple[int, str]]:
        """「我的记忆」里带序号的那份列表：[(事实 id, 文本)]，下标 + 1 就是用户看到的序号。"""
        items: list[tuple[int, str]] = []
        try:
            include_global = self.r.config.get('memory_cross_group_enabled', True)
            rows = self.r.store.list_user_facts(
                msg.session.as_text(), str(msg.sender_id), limit=20, include_global=include_global,
                cross_scope=cross_enabled)
            seen = set()
            for row in rows:
                fact = str(row.get('fact') or '').strip()
                if fact and fact not in seen:
                    seen.add(fact)
                    items.append((int(row['id']), fact))
        except Exception:  # noqa: BLE001 - 读不出来就当没有，命令照常回复
            return []
        return items

    def _cmd_delete_memory(self, msg: IncomingMessage, arg: str) -> str:
        picks, bad = parse_index_list(arg)
        if bad or not picks:
            return self.DELETE_HINT
        items = self._memory_fact_items(msg, self._memory_cross_enabled(msg))
        if not items:
            return '歌伊的小本本上现在没有关于你的记忆哦～'
        total = len(items)
        missing = [n for n in picks if n < 1 or n > total]
        valid = [n for n in picks if n not in missing]
        if not valid:
            return ('找不到序号为 %s 的记忆呢。请发送「我的记忆」确认序号（目前共有 1~%d 条）～'
                    % (_join_numbers(missing), total))

        session_key, uid = msg.session.as_text(), str(msg.sender_id)
        done: list[tuple[int, str]] = []
        failed: list[int] = []
        for n in valid:
            fact_id, text = items[n - 1]
            if self.r.store.delete_user_fact_by_id(fact_id, uid, source_session=session_key):
                done.append((n, text))
            else:
                failed.append(n)

        if len(picks) == 1:                       # 单条：保持一直以来的回复
            if done:
                return '✅ 已为你删除第 %d 条记忆：「%s」' % done[0]
            return '删除失败，该条记忆可能已被删除。请发送「我的记忆」刷新查看～'
        lines = []
        if done:
            lines.append('✅ 已为你删除 %d 条记忆：' % len(done))
            lines.extend('  %d. 「%s」' % pair for pair in done)
        else:
            lines.append('删除失败，这些记忆可能已被删除。')
        if failed:
            lines.append('⚠️ 第 %s 条删除失败，可能已被删除。' % _join_numbers(failed))
        if missing:
            lines.append('⚠️ 找不到序号 %s（目前共有 1~%d 条），这几个没有处理。' % (_join_numbers(missing), total))
        lines.append('💡 删除后序号会重新编号，请再发「我的记忆」确认～')
        return '\n'.join(lines)
