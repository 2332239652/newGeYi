# -*- encoding: utf-8 -*-
"""「歌伊状态」「今日用量」的文字输出（从 commands.py 拆出，逻辑原样；commands.py 已经太大，不再往里加东西）。

`_status_lines` / `_usage_lines` 生成文字行，文字版把它们拼起来，图片卡片（commands_cards.py）从同一份行解析，
所以两种输出的信息必然一致。
"""

from __future__ import annotations

import logging

from .. import config as plugin_config
from ..models import IncomingMessage

logger = logging.getLogger('newGeYi.commands')

# 用量拆账用的中文标签（kind 是网关口径，别在别处再写一遍字面量）
KIND_LABELS = {
    'gate': '搭话判断',
    'active': '主动回复',
    'passive': '被动回复',
    'memory_curate': '记忆提炼',
    'affection': '好感评审',
    'narrator': '旁白',
    'chat': '聊天',
}


# 按会话维度拆账的标签
SCOPE_LABELS = {'group': '群聊', 'private': '私聊', 'other': '其它'}


def fmt_tokens(value) -> str:
    """token 数带上千分位。状态行里数字动辄六位，不加分隔符看着像瞎写。"""
    try:
        return format(int(value or 0), ',')
    except (TypeError, ValueError):
        return str(value)


def cache_rate_text(cached: int, prompt_total: int) -> str:
    """缓存命中率的展示文字。

    以前是 `cached * 100 // prompt_total` 的**整数地板除法**：真实 0.28% 显示成 0%、
    1.2% 显示成 1%。于是「命中几乎总是 0」这个印象有一半是显示纪律造成的，不是渠道。
    现在：低于 10% 保一位小数，低于 0.1% 说「<0.1%」，10% 以上取整（向下，
    免得 99.9% 显示成 100%），并且上限锁 100%——命中 token 不可能超过总输入。
    """
    if prompt_total <= 0:
        return '0%'
    rate = min(100.0, max(0.0, float(cached) * 100.0 / float(prompt_total)))
    if rate <= 0:
        return '0%'
    if rate < 0.1:
        return '<0.1%'
    if rate < 10:
        return '%.1f%%' % rate
    return '%d%%' % int(rate)


def cache_report_hint(today: dict) -> str:
    """「缓存命中 0」到底是没命中，还是渠道没上报。空串 = 不需要解释。"""
    inp = int(today.get('input_tokens') or 0)
    cached = int(today.get('cached_tokens') or 0)
    if not inp or cached:
        return ''
    if int(today.get('cache_reported_calls') or 0) > 0:
        return ''            # 有调用报了缓存字段，只是没命中——那是真 0，不用解释
    return '｜该渠道未上报缓存字段'


class StatusCommands:
    """混入类：依赖 CommandRouter 的 self.r。"""

    def _cmd_status(self, msg: IncomingMessage) -> str:
        return '\n'.join(self._status_lines(msg))

    def _status_lines(self, msg: IncomingMessage) -> list[str]:
        """状态的文字行：第一行是标题，其余是「标签: 值」。文字版和图片卡片共用，所以两者信息必然一致。"""
        cfg = self.r.config
        today = self.r.store.today_stats()
        budget = int(cfg.get('daily_call_budget', 999999))
        state = {
            'private': '开' if cfg.get('private_enabled') else '关',
            'passive': '开' if cfg.get('passive_enabled') else '关',
            'active': '开' if cfg.get('active_enabled') else '关',
            'active_shadow': '影子' if cfg.get('active_shadow', True) else '真发',
            'memory': '开' if cfg.get('memory_enabled') else '关',
            'worldbook': '开' if cfg.get('worldbook_enabled') else '关',
            'emote': '开' if cfg.get('emote_enabled', True) else '关',
            'image': '开' if cfg.get('image_enabled', True) else '关',
        }
        gateway = getattr(self.r, 'gateway', None)
        channel = gateway.current_summary() if gateway is not None else '未配置'
        return [
            f'--- 歌伊状态 v{plugin_config.PLUGIN_VERSION} ---',
            self._status_key_line(gateway),
            f'当前渠道: {channel}',
            f'私聊: {state["private"]} | 被动: {state["passive"]} | 主动: {state["active"]}',
            f'主动模式: {state["active_shadow"]}（影子=只记录不真发，发「主动观察」看决策）',
            f'记忆: {state["memory"]} | 世界书: {state["worldbook"]} | 表情包: {state["emote"]}',
            f'图片理解: {state["image"]}（群里发图时她能不能看懂）',
            self._status_memory_line(msg),
            self._status_quota_line(msg),
            self._status_rest_line(msg),
            self._status_queue_line(),
            self._token_line(today),
            f'今日调用: {today["calls"]}/{budget} | 主动搭话: {today["active_calls"]} 次',
            f'触发词: {", ".join(cfg.get("triggers", [])) or "歌伊"}',
        ]

    @staticmethod
    def _status_key_line(gateway) -> str:
        # Key 状态要看**渠道**：多渠道路由下每个渠道有自己的 Key，
        # 只看顶层 api_key 会显示「未配置」而其实跑得好好的。
        names = gateway.provider_names() if gateway is not None else []
        missing = gateway.missing_keys() if gateway is not None else []
        if not names:
            return 'API Key: 未配置（用「设置key」或 config.json 的 providers）'
        if missing:
            return 'API Key: %d/%d 个渠道已配置，缺 %s' % (len(names) - len(missing), len(names), '、'.join(missing))
        return 'API Key: 已配置（%d 个渠道）' % len(names)

    def _status_memory_line(self, msg: IncomingMessage) -> str:
        # 记忆库概况（读失败也不能让状态命令炸掉）
        try:
            curator = getattr(self.r, 'curator', None)
            session_key = msg.session.as_text()
            facts = self.r.store.count_user_facts(session_key)
            pending = self.r.store.buffer_pending(session_key, curator.cursor(session_key)) if curator else 0
            return f'记忆库: 用户事实 {facts} 条 | 待提炼 {pending} 条'
        except Exception:  # noqa: BLE001
            return '记忆库: 读取失败'

    def _status_quota_line(self, msg: IncomingMessage) -> str:
        # 本群额度（按群人数算）——被限流时最想知道的就是这一行
        try:
            profile = getattr(self.r, 'group_profile', None)
            return profile.status_text(msg.session.as_text()) if profile else '本群额度: 未启用'
        except Exception:  # noqa: BLE001
            return '本群额度: 读取失败'

    def _status_rest_line(self, msg: IncomingMessage) -> str:
        # 自我保护静默：她自己在群里退场时最容易被误判成「插件坏了」
        try:
            rest = getattr(self.r, 'rest', None)
            left = rest.remaining(msg.session.as_text()) if rest else 0
            if left < 0:
                reason = rest.reason(msg.session.as_text()) or '未说明'
                return f'自我保护静默: 本会话无限期（{reason}），发「解除静默」恢复'
            if left:
                reason = rest.reason(msg.session.as_text()) or '未说明'
                return f'自我保护静默: 本会话还剩 {left // 60} 分 {left % 60} 秒（{reason}）'
            return '自我保护静默: 未触发'
        except Exception:  # noqa: BLE001
            return '自我保护静默: 读取失败'

    def _status_queue_line(self) -> str:
        # 调度队列：回答「她是不是卡在队列里了」——2026-11-01 那次故障就卡在这里，
        # 而当时没有任何一行能看出这一点。
        try:
            scheduler = getattr(self.r, 'scheduler', None)
            snap = scheduler.pending_snapshot() if scheduler is not None else {}
            if snap.get('executor_down'):
                return '队列: 线程池已关闭（异常，重载插件可恢复）'
            if snap.get('total'):
                return '队列: 待处理 %d 条（%d 个会话在排队）' % (snap['total'], len(snap.get('sessions') or {}))
            return '队列: 空闲'
        except Exception:  # noqa: BLE001
            return '队列: 读取失败'

    def _token_line(self, today: dict) -> str:
        """状态里那一行总 token。

        骰主要的是「今天一共消耗多少 token」这一个数，所以**合计放最前面**，
        输入/输出/缓存命中作为解释跟在后面。缓存命中率是省钱改造的尺子，但要看懂它得
        先分清两件事：渠道**没上报**缓存字段，和渠道报了但**没命中**。两者在旧版里
        都显示 0%，于是「几乎总是 0」既可能是真没命中、也可能是白白怀疑自己。
        """
        total = int(today.get('total_tokens') or 0)
        inp = int(today.get('input_tokens') or 0)
        out = int(today.get('output_tokens') or 0)
        cached = int(today.get('cached_tokens') or 0)
        return ('今日 token: %s（输入 %s + 输出 %s｜缓存命中 %s，%s%s）'
                % (fmt_tokens(total), fmt_tokens(inp), fmt_tokens(out),
                   fmt_tokens(cached), cache_rate_text(cached, inp),
                   cache_report_hint(today)))

    def _cmd_usage(self, msg: IncomingMessage) -> str:
        return '\n'.join(self._usage_lines(msg))

    def _usage_lines(self, msg: IncomingMessage) -> list[str]:
        today = self.r.store.today_stats()
        budget = int(self.r.config.get('daily_call_budget', 999999))
        out_budget = int(self.r.config.get('daily_output_token_budget', 99999999))
        input_tokens = int(today.get('input_tokens') or 0)
        output_tokens = int(today.get('output_tokens') or 0)
        total_tokens = int(today.get('total_tokens') or 0)
        cached = int(today.get('cached_tokens') or 0)
        lines = [
            '今日合计 %s tokens（输入 %s + 输出 %s）' % (
                fmt_tokens(total_tokens), fmt_tokens(input_tokens), fmt_tokens(output_tokens)),
            '调用 %s/%s 次（成功 %s / 失败 %s），输出 %s/%s tokens' % (
                fmt_tokens(today['calls']), fmt_tokens(budget),
                fmt_tokens(today.get('ok_calls')), fmt_tokens(today.get('failed_calls')),
                fmt_tokens(output_tokens), fmt_tokens(out_budget)),
            # 缓存命中率是省钱改造的尺子。分母是**含缓存的全部输入**（网关已归一），
            # 0% 时补一句"未上报"，否则分不清是渠道没透传还是真没命中。
            '输入里缓存命中 %s（%s）%s' % (
                fmt_tokens(cached), cache_rate_text(cached, input_tokens),
                cache_report_hint(today)),
            '其中主动搭话触发 %s 次' % fmt_tokens(today['active_calls']),
        ]
        # 按会话拆账：同样一个「被动回复」，群里接话和私聊长聊的成本差着几倍，
        # 只按 kind 拆是看不出来的（两类共用 passive 这个 kind）。
        try:
            scope_parts = []
            for row in self.r.store.today_stats_by_scope():
                label = SCOPE_LABELS.get(row['scope'], row['scope'] or '未知')
                scope_parts.append('%s %s 次 / %s' % (
                    label, fmt_tokens(row['calls']), fmt_tokens(row['total_tokens'])))
            if scope_parts:
                lines.append('按场景: ' + ' · '.join(scope_parts))
        except Exception:  # noqa: BLE001 - 拆账失败不该让用量命令报错
            logger.debug('用量拆账失败', exc_info=True)
        # 拆账：判断/主动/被动/提炼的单价差一个量级，混在一起看不出钱花在哪
        try:
            parts = []
            for row in self.r.store.today_stats_by_kind()[:5]:
                label = KIND_LABELS.get(row['kind'], row['kind'] or '未知')
                parts.append('%s %s次/%s' % (
                    label, fmt_tokens(row['calls']), fmt_tokens(row.get('total_tokens'))))
            if parts:
                lines.append('按用途: ' + ' · '.join(parts))
        except Exception:  # noqa: BLE001 - 拆账失败不该让用量命令报错
            logger.debug('用量拆账失败', exc_info=True)
        return lines
