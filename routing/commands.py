# -*- encoding: utf-8 -*-
"""命令路由：权限在命令表里声明，不散落在每个 if 分支。"""

from __future__ import annotations

import copy
import logging
import re
import threading
import time

from .. import config as plugin_config
from ..context import aliases, scene
from ..memory import chapter_files, story_recap
from ..memory import immersion as immersion_mod
from ..memory.exporter import export_memory
from ..memory.repository import SHARE_OVERRIDE_PREFIX
from ..memory.spaces import (
    EXPLORATION_PREFIX,
    SPACE_PREFIX,
    current_space,
    exploration_enabled,
    list_stories,
    new_story,
    pause_story,
    resume_story,
    set_exploration,
)
from ..memory.worldbook import list_story_mode_users, set_story_mode
from ..models import IncomingMessage
from ..presentation.renderer import (
    load_emote_table,  # noqa: F401  （保留导出）
)
from ..runtime import sponsors
from . import command_menus, group_other_ai
from .command_registry import Registry
from .command_table import COMMANDS
from .commands_cards import CardCommands
from .commands_extra import ExtraCommands
from .commands_memory import MemoryCommands
from .commands_play import PlayCommands, Sketches
from .commands_status import (  # noqa: F401  （常量与小函数从这里重新导出，旧的导入路径继续可用）
    KIND_LABELS,
    SCOPE_LABELS,
    StatusCommands,
    cache_rate_text,
    cache_report_hint,
    fmt_tokens,
)
from .private_active import KEY_CONSENT

logger = logging.getLogger('newGeYi.commands')

# 指令登记表：全部指令的叫法、权限、适用范围、菜单信息都在 command_table*.py 里声明一次
REGISTRY = Registry(COMMANDS)

# B站漫游专属指令由附属插件处理，本体看到就让出
WANDER_TRIGGERS = ('.bili wander', '歌伊刷个视频', '歌伊看个视频', '歌伊看视频', '歌伊随机看个视频', '歌伊去刷b站', '歌伊去刷会儿b站', '歌伊看b站', '歌伊去摸鱼', '歌伊摸鱼')


def _mask_key(key: str) -> str:
    """回显时只显示掩码，明文不落聊天记录。"""
    key = key.strip()
    if len(key) <= 8:
        return '****'
    return key[:4] + '****' + key[-4:]


# 群聊「其他 AI」名单的指令名（群管工具，名单与断词见 routing/group_other_ai.py）
OTHER_AI_CMD = '本群其他AI'

# 群聊「其他 AI」过滤档位：高=全拦、低=限流、关=只保留名单
AI_FILTER_CMD = 'ai过滤'
AI_FILTER_USAGE = f'用法：{AI_FILTER_CMD} 高/低/关'
AI_FILTER_DESC = {
    group_other_ai.MODE_HIGH: '名单里的 QQ 发言一律不进入插件，回复里它们的昵称全部断词。',
    group_other_ai.MODE_LOW: '每个登记 QQ 30 分钟放行 1 条发言；每个昵称 30 分钟保留 1 次原样提及，其余断词。',
    group_other_ai.MODE_OFF: '名单仍保留，但发言照常处理、昵称不再断词。',
}


class CommandRouter(ExtraCommands, MemoryCommands, CardCommands, StatusCommands, PlayCommands):
    FORGET_CONFIRM_WINDOW = 60.0
    _mask = staticmethod(_mask_key)
    registry = REGISTRY

    def __init__(self, runtime):
        self.r = runtime
        self.sketches = Sketches()
        self._pending_forget: dict[str, float] = {}

    # ------------- 公共 -------------
    @plugin_config.config_locked
    def _save_and_reload(self, changes: dict | None = None) -> None:
        candidate = copy.deepcopy(self.r.config)
        candidate.update(changes or {})
        commit = getattr(self.r, 'commit_config', None)
        if callable(commit):
            commit(candidate)
            return
        # Lightweight runtimes used by integrations retain the same writer order.
        plugin_config.save_config(candidate)
        self.r.config.update(candidate)
        reload_fn = getattr(self.r, 'reload_config', None)
        if callable(reload_fn):
            error = reload_fn()
            if error:
                logger.warning('配置热更新有问题：%s', error)

    def _cmd_menu(self, msg: IncomingMessage) -> str:
        """公开菜单：**只放普通用户用得上的指令**，内容由登记表（menu='main'）生成。

        2026-11-12 拆分：管理指令整体挪到「歌伊管理菜单」；2026-11-21 再拆：私聊专用的玩法挪到「歌伊私聊菜单」。
        这里只留一句指路，免得普通用户在群里发一次菜单就刷掉半屏。
        """
        lines = [
            f'--- 歌伊菜单 v{plugin_config.PLUGIN_VERSION} ---',
            '',
            *command_menus.compact_lines(REGISTRY, 'main'),
            '',
            '私聊里还有更多玩法（好感关系、剧情篇章、沉浸模式、旁白、陪聊、主动私聊……）：私聊发「歌伊私聊菜单」',
            '群管和骰主的指令：发「歌伊管理菜单」',
        ]
        # 2026-11-11 骰主反转了 11-08 的「菜单里不放赞助内容」：
        # 爱发电页面上已经公开承诺「一档的歌伊菜单末尾鸣谢里有你的名字」，
        # 承诺写在用户看得到的地方，就不能只在后台生效。
        # 收敛在两条线以内：**只出现名字，不出现档位、人数、额度**——
        # 「凭什么他有 100 我只有 60」这个副作用依然要挡住。
        thanks = self._sponsor_thanks_line()
        if thanks:
            lines.extend(['', thanks])
        return '\n'.join(lines)

    def _cmd_private_menu(self, msg: IncomingMessage) -> str:
        """二级菜单：私聊专用的玩法（menu='private'）。每条带一句简介——这里的玩法多，用户需要知道它们各是干什么的。"""
        lines = [
            f'--- 歌伊私聊菜单 v{plugin_config.PLUGIN_VERSION}（私聊里用）---',
            command_menus.PRIVATE_TIP,
            '',
            *command_menus.rich_lines(REGISTRY, 'private'),
            '',
            '回到主菜单：发「歌伊菜单」',
        ]
        return '\n'.join(lines)

    def _cmd_admin_menu(self, msg: IncomingMessage) -> str:
        """管理菜单：群管能用「本群」那几条，其余需要骰主/主人（menu='admin'）。"""
        lines = [
            f'--- 歌伊管理菜单 v{plugin_config.PLUGIN_VERSION} ---',
            '（「本群」几条群管就能用，其余需要骰主/主人；想看某条指令的说明：「歌伊帮助 指令名」）',
            '',
            *command_menus.compact_lines(REGISTRY, 'admin'),
            '',
            *self._admin_status_lines(),
        ]
        return '\n'.join(lines)

    def _admin_status_lines(self) -> list[str]:
        """管理菜单底部的当前状态（文字版和图片卡片共用）。"""
        cfg = self.r.config
        wb_state = '开' if cfg.get('worldbook_enabled') else '关'
        active_state = '开' if cfg.get('active_enabled') else '关'
        if cfg.get('active_enabled') and cfg.get('active_shadow', True):
            active_state = '开(影子)'          # 只记录不真发，别让人以为已经上线了
        memory_state = '开' if cfg.get('memory_curator_enabled', True) else '关'
        gateway = getattr(self.r, 'gateway', None)
        channel = gateway.current_summary() if gateway is not None else '未配置'
        return [
            f'当前渠道: {channel}',
            f'世界书: {wb_state} | 主动搭话: {active_state} | 自动记忆: {memory_state}',
            f'图片理解: {"开" if cfg.get("image_enabled", True) else "关"} | 伴生语音: {"开" if cfg.get("voice_enabled", True) else "关"}',
        ]

    # 菜单里最多列几个名字：再多人就折成「等 N 位支持者」，
    # 否则赞助者一多，菜单末尾会变成一个比正文还长的名单。
    THANKS_MENU_LIMIT = 8

    def _sponsor_thanks_line(self) -> str:
        """菜单末尾那行鸣谢：有「叫我」称呼用称呼，没有就用脱敏号码。"""
        ids = sponsors.thanks_ids(self.r.config)
        if not ids:
            return ''
        store = getattr(self.r, 'store', None)
        names = []
        for uid in ids:
            name = aliases.get(store, uid) if store is not None else ''
            names.append(name or sponsors.mask_id(uid))
        text = '鸣谢：' + '、'.join(names[:self.THANKS_MENU_LIMIT])
        if len(names) > self.THANKS_MENU_LIMIT:
            text += ' 等 %d 位支持者' % len(names)
        return text

    def _cmd_test_notify(self, msg: IncomingMessage) -> str:
        """骰主自查：私聊通道到底通不通（退场通知、渠道全挂通知都走这条路）。"""
        notify = getattr(self.r, '_notify_owner', None)
        if not callable(notify):
            return '通知模块未初始化'
        owners = sorted(self.r.permissions._owner_set())
        ok = notify(
            '🔔 这是一条测试通知\n'
            '如果你看到这句话，说明歌伊的骰主私聊通道是通的——'
            '「自我保护静默」「所有模型渠道都挂了」都会用这条通道通知你。'
        )
        who = '、'.join(owners) if owners else '（未配置任何骰主）'
        if ok:
            return f'✅ 已尝试私聊 {who}，去私聊窗口看看有没有收到'
        return (f'❌ 没发出去（收件人：{who}）\n'
                f'原因看 OlivOS 日志里「通知发不出去」那条；最常见是 config.json 的 '
                f'owner_ids 是空的，填上你的 QQ 号再「重载设定」')

    @staticmethod
    def _rest_target_parts(session_key: str) -> tuple:
        """解析会话键 → (种类, 号码)。

        `models.SessionKey.as_text()` 用的是**冒号**：`h:qq:onebot:private:-:9333111`。
        从右边切三段，前面就算带冒号也不影响（类名/机器人哈希里偶尔会有怪字符）。
        """
        parts = str(session_key or '').rsplit(':', 3)
        kind = parts[1] if len(parts) == 4 else ''
        target = parts[-1] if parts else str(session_key)
        return kind, target

    @classmethod
    def _rest_target_label(cls, session_key: str) -> str:
        kind, target = cls._rest_target_parts(session_key)
        return f'私聊 {target}' if kind == 'private' else f'群 {target}'

    def _cmd_rest_list(self, msg: IncomingMessage) -> str:
        """骰主可查：现在都有谁被静默着（私聊的无限期静默只能这样发现）。"""
        rest = getattr(self.r, 'rest', None)
        if rest is None:
            return '静默模块未初始化'
        rows = rest.resting_sessions()
        if not rows:
            return '当前没有任何会话处于静默中'
        lines = [f'🛑 正在静默的会话 {len(rows)} 个：']
        for key, left, reason, forever in rows[:20]:
            span = '无限期（等手动解除）' if forever else f'{left // 60} 分 {left % 60} 秒'
            lines.append(f'• {self._rest_target_label(key)}｜{span}'
                         f'{"｜" + reason if reason else ""}')
        if len(rows) > 20:
            lines.append(f'…另有 {len(rows) - 20} 个')
        lines.append('解除：解除静默 <QQ号/群号>；或在该会话里直接发「解除静默」')
        return '\n'.join(lines)

    def _cmd_clear_rest_any(self, msg: IncomingMessage, target: str) -> str:
        """骰主按号码解除静默。

        必须存在的原因：私聊退场是无限期的，而「解除静默」只作用于**发命令的那个
        会话**。陌生人私聊骚扰她之后，那个会话只有对方能"在那里发命令"——骰主的
        窗口碰不到它，等于永久封口且无法恢复。
        """
        rest = getattr(self.r, 'rest', None)
        if rest is None:
            return '静默模块未初始化'
        tid = str(target or '').strip()
        if not tid.isdigit():
            return '格式: 解除静默 <QQ号 或 群号>（不带号码就解除当前会话）'
        cleared = []
        for key, _left, _reason, _forever in rest.resting_sessions():
            _kind, target = self._rest_target_parts(key)
            if target == tid and rest.clear(key):
                cleared.append(self._rest_target_label(key))
        if not cleared:
            return f'没找到 {tid} 的静默记录（发「静默列表」看现在都有谁）'
        return f'✅ 已解除：{"、".join(cleared)}\n她现在会正常回话了'

    def _cmd_panel_url(self, msg: IncomingMessage) -> str:
        """骰主自查：本地面板地址（核心没有 OlivOS WebUI 时唯一的入口）。"""
        server = getattr(self.r, 'panel_server', None)
        if server is None:
            if getattr(self.r, 'native_webui', False):
                return '当前 OlivOS 已提供原生插件页面：进入「插件页面 → 歌伊调试台」即可使用。'
            return ('本地面板没有在跑：要么 `panel_local_enabled` 被关掉了，'
                    '要么端口被占用（看日志「本地面板启动失败」）。')
        url = getattr(server, 'url', '')
        if not url:
            return '本地面板未启动（端口可能被占用，改 config.json 的 panel_local_port 或设 0）'
        return (f'🖥 歌伊调试台（只监听本机）\n{url}\n'
                f'直接粘到本机浏览器打开；换端口改 panel_local_port，关掉改 panel_local_enabled=false。\n'
                f'如果核心是 OlivOS 1.0.x，优先用原生「插件页面 → 歌伊调试台」。')

    def _cmd_clear_rest(self, msg: IncomingMessage) -> str:
        """提前解除本会话的自我保护静默（骰主专用）。

        私聊的静默是**无限期**的，所以这条命令就是唯一的恢复开关。
        """
        rest = getattr(self.r, 'rest', None)
        if rest is None:
            return '静默模块未初始化'
        session_key = msg.session.as_text()
        left = rest.remaining(session_key)
        reason = rest.reason(session_key)
        had = rest.clear(session_key)
        if not had:
            return '本会话当前不在静默中'
        tail = f'{"，" + reason if reason else ""}'
        if left < 0:
            return (f'✅ 已解除本会话的无限期静默{tail}\n她现在会正常回话了')
        return (f'✅ 已解除本会话的自我保护静默（原本还剩 {left // 60} 分 {left % 60} 秒'
                f'{tail}）\n她现在会正常回话了')

    def _cmd_channels(self, msg: IncomingMessage) -> str:
        gateway = getattr(self.r, 'gateway', None)
        if gateway is None:
            return '网关未初始化'
        # The facade keeps user-facing channel switching on the foreground lane;
        # background jobs have their own independent route and status.
        foreground = getattr(gateway, 'foreground', None)
        background = getattr(gateway, 'background', None)
        if foreground is None or background is None:
            return gateway.status_text()
        front_text = foreground.status_text()
        back_text = background.status_text()
        return ('【前台对话渠道】\n' + front_text + '\n\n'
                '【后台任务渠道】\n' + back_text)

    def _cmd_memory_status(self, msg: IncomingMessage) -> str:
        """骰主可查：她到底记住了什么（含别人的事实，所以限主人）。"""
        curator = getattr(self.r, 'curator', None)
        if curator is None:
            return '记忆系统未初始化'
        return curator.status_text(msg.session.as_text())

    def _cmd_active_observe(self, msg: IncomingMessage) -> str:
        """看主动搭话的决策分布——判断该不该结束影子模式就看这个。"""
        attention = getattr(self.r, 'attention', None)
        if attention is None:
            return '主动搭话模块未初始化'
        return attention.stats_text(msg.session.as_text())

    def _cmd_active_shadow(self, msg: IncomingMessage, on: bool) -> str:
        self._save_and_reload({'active_shadow': on})
        if getattr(self.r, 'attention', None):
            self.r.attention.config = self.r.config
        if on:
            return '🔍 已进入影子模式：决策照记，消息不真发（发「主动观察」看结果）'
        return '✅ 已关闭影子模式，之后主动搭话会真的发出去'

    def _cmd_switch_channel(self, msg: IncomingMessage, arg: str) -> str:
        gateway = getattr(self.r, 'gateway', None)
        if gateway is None:
            return '网关未初始化'
        arg = arg.strip()
        if not arg:
            return ('格式: 切换渠道 <渠道名或序号>\n'
                    '手动切换会把它设为「锚点」：故障时只在它以下的渠道里找备份，'
                    '恢复也只回到这里。发「切换渠道 自动」取消锚点。')
        return gateway.switch_to(arg)

    # ==================== 赞助名单 ====================
    # 为什么做成命令而不是只改 config.json：加人这件事是**手工、偶发、要核对**的，
    # 而 config.json 有两个问题——手改容易碰坏别的东西（整份文件重写），
    # 而且改完还得重载。做成命令，一步到位，还有回执。
    #
    # 档位写法的取舍：`赞助加 123 1` 太隐晦，`赞助加 123 一档` 要处理各种别名。
    # 折中——不写档位默认一档，写「2」「二档」都认，其余明确报错。
    _TIER_ALIAS = {
        '': 1, '1': 1, '一': 1, '1档': 1, '一档': 1, '一天饭': 1,
        '2': 2, '二': 2, '2档': 2, '二档': 2, '半个月': 2, '房子': 2,
    }

    def _sponsor_key(self, tier: int) -> str:
        return 'sponsor_tier%d_ids' % (2 if int(tier) >= 2 else 1)

    def _cmd_sponsor_list(self, msg: IncomingMessage) -> str:
        cfg = self.r.config
        lines = ['--- 赞助档位 ---']
        rows = sponsors.describe(cfg)
        store = getattr(self.r, 'store', None)
        try:
            names = store.latest_sender_names([r['user_id'] for r in rows]) if store is not None else {}
        except Exception:  # noqa: BLE001
            names = {}
        for tier in (1, 2):
            members = [r for r in rows if r['tier'] == tier]
            active = [r for r in members if r['status'] != 'expired']
            quota = int(sponsors.quota_for(cfg, active[0]['user_id'])) if active else 0
            lines.append('%s：有效 %d 人%s%s' % (
                sponsors.TIER_NAMES[tier], len(active),
                ('（额度 %d）' % quota) if active else '',
                ('，已到期 %d 人' % (len(members) - len(active))) if len(members) > len(active) else ''))
            for row in members[:30]:
                nick = names.get(row['user_id'])
                lines.append('  · %s%s  %s' % (
                    row['user_id'], ('（%s）' % self._plain_command_text(nick)) if nick else '',
                    self._sponsor_state_text(row)))
            if len(members) > 30:
                lines.append('  …另有 %d 人' % (len(members) - 30))
        beta = sorted(sponsors.id_set(cfg, 'beta_ids'))
        if beta:
            lines.append('内测额外名单：%d 人' % len(beta))
        lines.append('')
        lines.append('加/续：赞助加 <QQ> [1/2] [月数]（默认 1 个月）   续/减：赞助续 <QQ> <±月数>   删：赞助删 <QQ>')
        lines.append('到期不删名单，只是权益失效；续上即恢复。面板「赞助」页也能操作。')
        lines.append('两档都免拥挤期收紧；额度 %d / %d 条'
                     % (int(cfg.get('private_daily_quota_sponsor_tier1', 100) or 0),
                        int(cfg.get('private_daily_quota_sponsor_tier2', 120) or 0)))
        lines.append('二档额外：记忆不裁剪 + 记忆召回下限 %d 条 + 内测优先'
                     % int(cfg.get('sponsor_fact_floor', 8) or 0))
        lines.append('')
        # 鸣谢文案只在这里露面。公开命令里一个字都不提赞助（骰主 2026-11-08 定），
        # 所以这段文字要给人看的时候，是贴到爱发电页面或群里，不是靠菜单自动显示。
        thanks = str(cfg.get('sponsor_thanks_text') or '').strip()
        lines.append('鸣谢文案: ' + (thanks if thanks else '（未设置）'))
        lines.append('改法：面板改 sponsor_thanks_text，或手改 config.json 后「重载设定」')
        return '\n'.join(lines)

    @staticmethod
    def _sponsor_state_text(row: dict) -> str:
        """名单里一行的状态：有效到几号 / 已到期 / 长期。"""
        if row['status'] == 'permanent':
            return '长期有效'
        if row['status'] == 'expired':
            return '已到期（%s）' % row['expires']
        return '到 %s（还剩 %d 天）' % (row['expires'], row['days_left'])

    @staticmethod
    def _parse_months(token: str):
        """`3` / `+3` / `-1` / `3月` / `3个月` → int；不是月数返回 None。"""
        text = str(token or '').strip()
        for suffix in ('个月', '月'):
            if text.endswith(suffix):
                text = text[:-len(suffix)]
        sign = -1 if text.startswith('-') else 1
        digits = text.lstrip('+-')
        if not digits.isdigit():
            return None
        return sign * int(digits)

    @staticmethod
    def _parse_sponsor_arg(arg: str) -> tuple:
        """`<QQ> [档位] [月数]` → (uid, tier, months)。

        两个参数时第二个按**档位**读（沿用旧写法 `赞助加 123 2`）；要写月数必须三个参数：
        `赞助加 123 2 3` = 二档、3 个月。解析失败 uid 为空；档位非法 tier 为 0；月数非法 months 为 None 且 tier=-1。
        """
        parts = str(arg or '').split()
        if not parts or not parts[0].strip().isdigit():
            return '', 0, None
        uid = parts[0].strip()
        tier = CommandRouter._TIER_ALIAS.get(parts[1].strip(), 0) if len(parts) > 1 else 1
        months = None
        if len(parts) > 2:
            months = CommandRouter._parse_months(parts[2])
            if months is None:
                return uid, -1, None
        return uid, tier, months

    @plugin_config.config_locked
    def _cmd_sponsor_add(self, msg: IncomingMessage, arg: str) -> str:
        uid, tier, months = self._parse_sponsor_arg(arg)
        if not uid:
            return '格式: 赞助加 <QQ号> [1 或 2] [月数]（不写档位按一档、不写月数按 1 个月）'
        if tier == -1 or (months is not None and not 1 <= months <= sponsors.MAX_MONTHS):
            return '月数要写 1~%d 的整数，例如「赞助加 %s 2 3」= 二档 3 个月。' % (sponsors.MAX_MONTHS, uid)
        if not tier:
            return '档位只认 1 / 2（或「一档」「二档」）。1 = 6 元档，2 = 20 元档。'
        # 同一人只该出现在一个档位里（档位是累计的，二档已经包含一档的权益）；
        # 已在名单里的人再「加」= 续费（月数从当前到期日顺延）。规则统一在 sponsors.plan_member。
        changes = sponsors.plan_member(self.r.config, uid, tier=tier, months=months if months else 1)
        self._save_and_reload(changes)
        quota = int(sponsors.quota_for(self.r.config, uid))
        extra = ''
        if tier >= 2:
            extra = '，记忆不裁剪 + 记忆召回下限 %d 条 + 内测优先' % int(
                self.r.config.get('sponsor_fact_floor', 8) or 0)
        row = next(r for r in sponsors.describe(self.r.config) if r['user_id'] == uid)
        return ('✅ 已加入「%s」，%s\n'
                '私聊额度 %d，拥挤期不收紧%s\n'
                '（爱发电那边确认收到钱再加人，别提前加）'
                % (sponsors.TIER_NAMES[tier], self._sponsor_state_text(row), quota, extra))

    @plugin_config.config_locked
    def _cmd_sponsor_renew(self, msg: IncomingMessage, arg: str) -> str:
        parts = str(arg or '').split()
        months = self._parse_months(parts[1]) if len(parts) == 2 else None
        if len(parts) != 2 or not parts[0].isdigit() or not months:
            return '格式: 赞助续 <QQ号> <月数>（正数续费、负数减月，例如「赞助续 123 1」「赞助续 123 -1」）'
        uid = parts[0]
        if abs(months) > sponsors.MAX_MONTHS:
            return '月数要在 ±%d 以内。' % sponsors.MAX_MONTHS
        if not sponsors.raw_tier_of(self.r.config, uid):
            return '这个号不在赞助名单里，先用「赞助加 %s [1/2] [月数]」加入。' % uid
        self._save_and_reload(sponsors.plan_member(self.r.config, uid, months=months))
        row = next(r for r in sponsors.describe(self.r.config) if r['user_id'] == uid)
        return '✅ %s %s%d 个月：%s' % (uid, '续费 ' if months > 0 else '减 ', abs(months),
                                    self._sponsor_state_text(row))

    @plugin_config.config_locked
    def _cmd_sponsor_remove(self, msg: IncomingMessage, arg: str) -> str:
        uid = str(arg or '').strip().split()[0] if str(arg or '').strip() else ''
        if not uid.isdigit():
            return '格式: 赞助删 <QQ号>'
        changes = sponsors.plan_remove(self.r.config, uid)
        if changes is None:
            return '这个号不在任何赞助名单里（赞助名单 可看当前成员）'
        self._save_and_reload(changes)
        return '✅ 已把 %s 从赞助名单移除，额度恢复为普通用户' % uid

    def _cmd_remember(self, msg: IncomingMessage, arg: str) -> str:
        # 墓碑：显式「记住 xxx」已被废除，避免提示词注入与越狱投毒风险。
        return '现在不用专门喊「记住」啦，平时正常和我聊天我就会自然记住你的习惯和爱好哦～（发送「我的记忆」可查看）'

    def _cmd_view_my_memory(self, msg: IncomingMessage) -> str:
        """查看歌伊对当前用户的记忆与印象。"""
        uid = str(getattr(msg, 'sender_id', '') or '').strip()
        if not uid:
            return '唔……未能获取到你的账号信息哦。'
        session_key = msg.session.as_text()

        # 1. 查找高维印象（按 scope 隔离；互相能看到时双向呈现）
        impression_text = ''
        is_group = bool(getattr(msg, 'is_group', True))
        # 和记忆注入用同一套方向判断：单向共享时，群聊里不该翻出私聊的印象
        from ..memory.repository import cross_scope_enabled, relative_time
        override = None
        if not is_group:
            # 和记忆注入用同一个覆盖：否则「我的记忆」显示的跟实际注入的不一致
            try:
                override = self.r.memory.share_override(session_key)
            except Exception:  # noqa: BLE001 - 记忆模块异常不该挡住这条命令
                override = None
        cross_enabled = cross_scope_enabled(self.r.config, is_group, override=override)
        primary_scope = 'group' if is_group else 'private'

        if self.r.config.get('memory_impression_enabled', True):
            try:
                from ..memory.repository import relative_time
                imp_parts = []
                p_imp = self.r.store.get_user_impression(uid, scope=primary_scope)
                if p_imp and p_imp.get('summary'):
                    text = str(p_imp['summary']).strip()
                    stamp = int(p_imp.get('updated_at') or 0)
                    versions = len(self.r.store.impression_history(uid, scope=primary_scope, limit=200))
                    meta = f'（{relative_time(stamp)}更新' + (f'，共 {versions} 版）' if versions > 1 else '）') if stamp else ''
                    tag = '群聊印象' if is_group else '私聊印象'
                    imp_parts.append(f'🌟 歌伊对你的{tag}{meta}：\n  {text}')

                if cross_enabled:
                    cross_scope = 'private' if is_group else 'group'
                    c_imp = self.r.store.get_user_impression(uid, scope=cross_scope)
                    if c_imp and c_imp.get('summary'):
                        c_text = str(c_imp['summary']).strip()
                        c_stamp = int(c_imp.get('updated_at') or 0)
                        c_versions = len(self.r.store.impression_history(uid, scope=cross_scope, limit=200))
                        c_meta = f'（{relative_time(c_stamp)}更新' + (f'，共 {c_versions} 版）' if c_versions > 1 else '）') if c_stamp else ''
                        c_tag = '私聊印象（互通）' if is_group else '群聊印象（互通）'
                        imp_parts.append(f'🌟 歌伊对你的{c_tag}{c_meta}：\n  {c_text}')

                if imp_parts:
                    impression_text = '\n'.join(imp_parts)
            except Exception:
                pass

        # 2. 查找事实（包含当前会话事实与跨群全局偏好，按互通开关召回；序号与「删除记忆」共用同一份列表）
        fact_items = self._memory_fact_items(msg, cross_enabled)

        if not impression_text and not fact_items:
            return '唔……歌伊的小本本上关于你还是一片空白呢～\n平时多和我聊聊天，我就会自然记住你的习惯和爱好啦！（眨眼）'

        lines = ['【歌伊的小本本 · 记忆档案】']
        if impression_text:
            lines.append(impression_text)
        if fact_items:
            lines.append(f'📝 记住的事（共 {len(fact_items)} 条）：')
            for idx, (_, f) in enumerate(fact_items, 1):
                lines.append(f'  {idx}. {f}')
        lines.append('💡 提示：发送「删除记忆 <序号>」可删除，多条用空格隔开（如「删除记忆 1 2 14」）；'
                     '发送「忘了我」清空全部～')
        return '\n'.join(lines)

    @staticmethod
    def _plain_command_text(value) -> str:
        """命令回执交给 Runtime.reply 统一编码，避免各命令使用不同规则。"""
        return str(value or '')

    def _episode_memory(self):
        # 延迟导入，模块关闭时不影响既有命令加载。
        from ..memory.episodes import EpisodeMemory
        return EpisodeMemory(self.r.store, self.r.config)

    PROPOSAL_SHOW = 5          # 「我的约定」里待确认的提议最多展示几条（其余折叠成计数）

    @staticmethod
    def _episode_display(text) -> str:
        """整句只是括号里的动作描写时标成「动作：…」，免得读起来像一句没头没尾的话。"""
        clean = str(text or '').strip()
        if re.fullmatch(r'[（(【*][^）)】*]*[）)】*]', clean):
            return '动作：' + clean[1:-1].strip()
        return clean

    def _cmd_episode_list(self, msg: IncomingMessage, kind: str) -> str:
        session_key = msg.session.as_text()
        # 只读命令：只读当前空间，绝不因为查一眼就在新会话里建出篇章
        space_id = current_space(self.r.store, session_key)
        uid = str(msg.sender_id or '').strip()
        if not uid:
            return '未获取到你的账号信息。'
        rows = self._episode_memory().list_for_user(
            session_key, uid, space_id=space_id, kind=kind, limit=10 if kind == 'event' else 60)
        items = rows['events' if kind == 'event' else 'commitments']
        label = '共同经历' if kind == 'event' else '我的约定'
        if not items:
            return f'【{label}】当前会话和篇章暂无记录。'
        lines = [f'【{label} · 当前会话/篇章 · 仅本人】']
        states = {'proposed': '待确认', 'open': '已确认未完成', 'fulfilled': '已完成',
                  'cancelled': '已取消', 'superseded': '已替代'}

        def show(row, with_state=True):
            content = self._episode_display(row.get('summary' if kind == 'event' else 'content', ''))
            state = '（%s）' % states.get(row.get('status'), '待确认') if kind != 'event' and with_state else ''
            state = '（旧阶段）' if kind == 'event' and row.get('superseded_by') else state
            return '%s%s：%s' % (row['id'], state, self._plain_command_text(content[:240]))

        if kind == 'event':
            lines.extend(show(row) for row in items)
        else:
            from ..memory.episodes import EXPIRED_RESULT_PREFIX
            expired = [r for r in items if r.get('status') == 'cancelled'
                       and str(r.get('result') or '').startswith(EXPIRED_RESULT_PREFIX)]
            live = [r for r in items if r not in expired]
            proposed = [r for r in live if r.get('status') == 'proposed']
            others = [r for r in live if r.get('status') != 'proposed']
            lines.extend(show(row) for row in others[:10])
            if not others:
                lines.append('（现在没有进行中的约定）')
            if proposed:
                lines.append(f'—— 待确认的提议（共 {len(proposed)} 条，只显示最近 {self.PROPOSAL_SHOW} 条）——')
                lines.extend(show(row, with_state=False) for row in proposed[:self.PROPOSAL_SHOW])
                lines.append('提议还不算数：对方或我明确说一句「我答应你…」才会成立；不想留的发「取消约定 ID」。')
            if expired:
                days = int(self.r.config.get('memory_proposal_expire_days', 14) or 0)
                lines.append(f'（另有 {len(expired)} 条超过 {days} 天未确认的提议已自动过期）')
        noun = '经历' if kind == 'event' else '约定'
        lines.append(f'管理：删除{noun} ID / 纠正{noun} ID 内容'
                     + (' / 完成约定 ID / 取消约定 ID' if kind == 'commitment' else ''))
        return '\n'.join(lines)

    def _cmd_episode_change(self, msg: IncomingMessage, action: str, kind: str, arg: str) -> str:
        """只接显式命令；归属/空间/version 在核心事务中校验，失败统一回执。"""
        parts = str(arg or '').strip().split(maxsplit=1)
        noun = '经历' if kind == 'event' else '约定'
        usage = f'格式：{action}{noun} ID' + (' 内容' if action == '纠正' else '')
        if (not parts or not parts[0].isdecimal() or len(parts[0]) > 18
                or int(parts[0]) < 1 or (action == '纠正' and len(parts) != 2)
                or (action != '纠正' and len(parts) != 1)):
            return usage
        session_key = msg.session.as_text()
        uid = str(msg.sender_id or '').strip()
        # 只读命令：同上，只读当前空间，不建篇章
        space_id = current_space(self.r.store, session_key)
        if not uid:
            return '未获取到你的账号信息。'
        memory = self._episode_memory()
        entity_id = int(parts[0])
        try:
            if action == '删除':
                ok = memory.delete_for_user(session_key, uid, kind, entity_id, space_id=space_id)
            elif action == '纠正':
                text = parts[1].strip()
                if not text or len(text) > 400:
                    return usage + '（内容限 1～400 字）'
                ok = memory.correct_for_user(session_key, uid, kind, entity_id, text, space_id=space_id)
            else:
                status = 'fulfilled' if action == '完成' else 'cancelled'
                ok = memory.set_status_for_user(session_key, uid, kind, entity_id, status, space_id=space_id)
        except ValueError:
            ok = False
        if not ok:
            return '当前会话和篇章中没有可操作的本人记录，或记录状态已改变。'
        return f'✅ 已{action}该{noun}。'

    def _cmd_forget_me(self, msg: IncomingMessage, force_confirm: bool = False) -> str:
        uid = str(msg.sender_id)
        session_key = msg.session.as_text()
        now = time.time()
        confirm_key = f'{session_key}:{uid}'
        last_req = self._pending_forget.get(confirm_key, 0.0)

        # 处于二次确认状态：发了“确认忘了我”或 60s 内连发两次“忘了我”
        if (last_req and 0 <= now - last_req <= self.FORGET_CONFIRM_WINDOW) or (
                force_confirm and (msg.is_group or not self.r.store.get_setting('memory.stories:' + session_key))):
            self._pending_forget.pop(confirm_key, None)
            return self._execute_forget_me(msg)

        # 首次触发：记录待确认状态，返回警告与确认指导
        self._pending_forget[confirm_key] = now
        return (
            '⚠️ 【重要确认】确定要让我彻底忘记你吗？\n'
            '当前会话的相关原话、临时上下文及个人资料将清除。私聊还会删除本会话全部剧情存档。\n'
            '其他会话的独立记录及平台已送达消息仍会保留。\n'
            '  · 记住的全部爱好与习惯（含跨群偏好）\n'
            '  · 自定义称呼（改回 QQ 昵称）\n'
            '  · 私聊好感度与关系阶段（全部重置为陌生）\n\n'
            '👉 若确认彻底清空，请在 60 秒内发送：确认忘了我（或再发一次 忘了我）\n'
            '💡 如果只想删除某条具体的习惯，可以发送「我的记忆」，然后发送「删除记忆 <序号>」哦～'
        )

    def _execute_forget_me(self, msg: IncomingMessage) -> str:
        count = self.r.memory.clear_user(msg)
        self._discard_context(msg.session.as_text())
        relationship = getattr(self.r, 'relationship', None)
        if relationship is not None:
            relationship.forget(msg.sender_id)        # 关系数据和流水一起清
        had_alias = aliases.get(self.r.store, msg.sender_id)
        aliases.set_alias(self.r.store, msg.sender_id, None)   # 称呼也是个人数据，一起清
        text = (f'✅ 本会话已彻底重置关于你的全部档案及共享偏好：\n'
                f'  · 忘记了关于你的 {count} 条记忆（含跨群偏好）\n'
                f'  · 私聊好感度与关系阶段已重置为「陌生」')
        if had_alias:
            text += '\n  · 自定义称呼已重置（改回 QQ 昵称）'
        # 私聊里说「忘了我」只清得掉这个私聊（+ 跨群偏好）；群里那一份仍会被召回。
        # 既然这个私聊可能还开着「群聊记忆」，就把它说清楚，别让人以为没生效。
        if not msg.is_group:
            try:
                info = self.r.memory.share_status(msg.session.as_text())
            except Exception:  # noqa: BLE001 - 状态读不到就不多这句
                info = None
            if info and info['enabled']:
                text += ('\n（这个私聊还开着「群聊记忆」，群里说过的事我仍会想起来；'
                         '发「群聊记忆关」可以关掉）')
        return text

    # ------------- 自定义称呼（歌伊怎么叫你）-------------
    def _cmd_alias_show(self, msg: IncomingMessage) -> str:
        alias = aliases.get(self.r.store, msg.sender_id)
        if alias:
            return ('我现在叫你「%s」。\n换一个：发「叫我 新名字」（中间空一格）；'
                    '想改回 QQ 昵称：发「称呼重置」。' % alias)
        return ('我现在按 QQ 昵称叫你「%s」。\n想让我换个叫法：发「叫我 小明」（中间空一格）。'
                % (msg.sender_name or '你'))

    def _cmd_alias_set(self, msg: IncomingMessage, raw: str) -> str:
        alias, error = aliases.sanitize(raw)
        if error:
            return '唔……' + error
        aliases.set_alias(self.r.store, msg.sender_id, alias)
        return '✅ 好呀，以后就叫你「%s」啦。\n（想改回 QQ 昵称：发「称呼重置」）' % alias

    def _cmd_alias_reset(self, msg: IncomingMessage) -> str:
        current = aliases.get(self.r.store, msg.sender_id)
        if not current:
            return '你现在就是按 QQ 昵称叫的呀，不用重置。'
        aliases.set_alias(self.r.store, msg.sender_id, None)
        return '✅ 已经改回按 QQ 昵称叫你啦（下一条消息起生效）。'

    def _cmd_alias_list(self, msg: IncomingMessage) -> str:
        items = aliases.listing(self.r.store)
        if not items:
            return '还没有人设过自定义称呼（大家都按 QQ 昵称叫）。'
        lines = ['【自定义称呼 · 共 %d 个】' % len(items)]
        for uid, alias in items[:40]:
            lines.append(f'  · {uid} → {alias}')
        if len(items) > 40:
            lines.append(f'  ……还有 {len(items) - 40} 个')
        return '\n'.join(lines)

    def _cmd_alias_admin_reset(self, msg: IncomingMessage, arg: str) -> str:
        target = str(arg or '').strip()
        if not target.isdigit():
            return '格式：称呼重置 <QQ号>'
        current = aliases.get(self.r.store, target)
        if not current:
            return f'QQ {target} 本来就没有自定义称呼。'
        aliases.set_alias(self.r.store, target, None)
        return f'✅ 已清除 QQ {target} 的称呼「{current}」（回到 QQ 昵称）'

    # ------------- 私聊：群聊记忆共享（会话级）-------------
    _SHARE_GROUP_HINT = '这个要私聊里单独设置哦～（在群里说，会把大家的事混在一起）'

    def _cmd_share_status(self, msg: IncomingMessage) -> str:
        """「群聊记忆」：这个私聊到底会不会把群里的事带进来。"""
        if msg.is_group:
            return self._SHARE_GROUP_HINT
        relation = None
        try:
            relation = self.r.relationship.memory_policy(msg)
        except Exception:  # noqa: BLE001 - 关系模块没开/没初始化都不该挡住这条命令
            relation = None
        info = self.r.memory.share_status(msg.session.as_text(), relation)
        where = '你设的' if info['source'] == 'user' else '默认'
        if info['enabled']:
            head = '【群聊记忆】开启（%s）' % where
            body = '私聊里我会记得你在群里说过的事，也接得上群里的话题。'
        else:
            head = '【群聊记忆】关闭（%s）' % where
            body = '私聊里我只记得我们俩聊过的事，群里的记忆不会带进来。'
        lines = [head, body]
        if info['stage_blocked']:
            lines.append('（不过我们还不算熟，群里的事我只隐约记得一点；多聊聊就会放开。）')
        lines.append('发「群聊记忆开」/「群聊记忆关」切换；「群聊记忆默认」恢复默认设置。')
        return '\n'.join(lines)

    def _cmd_share_toggle(self, msg: IncomingMessage, enabled: bool) -> str:
        if msg.is_group:
            return self._SHARE_GROUP_HINT
        self.r.memory.set_share_override(msg.session.as_text(), enabled)
        if enabled:
            return ('✅ 已开启「群聊记忆」：私聊里我会接着群里的话题。\n'
                    '（群聊和私聊的记忆仍然分开保存，只是我私聊时会想起来。）')
        return ('✅ 已关闭「群聊记忆」：私聊里我只记得我们俩聊过的事，'
                '群里的事不会带进来。\n想恢复默认：发「群聊记忆默认」。')

    def _cmd_share_default(self, msg: IncomingMessage) -> str:
        if msg.is_group:
            return self._SHARE_GROUP_HINT
        self.r.memory.set_share_override(msg.session.as_text(), None)
        default = bool(self.r.config.get('memory_private_enabled', False))
        return '✅ 已清除本私聊的单独设置（重新跟随默认：%s）' % ('开启' if default else '关闭')

    def _share_overrides(self) -> list[tuple[str, str]]:
        """[(session_key, '开'/'关')]；清除过的键会留一行空串，这里跳过。"""
        items: list[tuple[str, str]] = []
        for key, value in self.r.store.settings_with_prefix(SHARE_OVERRIDE_PREFIX):
            session = key[len(SHARE_OVERRIDE_PREFIX):]
            text = str(value or '').strip()
            if not session or not text:
                continue
            items.append((session, '开' if text in ('1', 'on', 'true', 'True') else '关'))
        return items

    def _cmd_share_list(self, msg: IncomingMessage) -> str:
        default = '开启' if self.r.config.get('memory_private_enabled', False) else '关闭'
        items = self._share_overrides()
        if not items:
            return '还没有谁单独设置过「群聊记忆」（全部跟随默认：%s）' % default
        lines = ['【群聊记忆 · 已单独设置的私聊】']
        for session, label in items[:40]:
            _, target = self._rest_target_parts(session)
            lines.append(f'  · 私聊 {target}：{label}')
        if len(items) > 40:
            lines.append(f'  ……还有 {len(items) - 40} 个')
        lines.append('（没列出的跟随默认：%s）' % default)
        return '\n'.join(lines)

    def _cmd_share_reset(self, msg: IncomingMessage, arg: str) -> str:
        target = str(arg or '').strip()
        items = self._share_overrides()
        if target in ('', '全部', 'all', 'ALL'):
            for session, _ in items:
                self.r.memory.set_share_override(session, None)
            return '✅ 已清除全部 %d 个私聊的单独设置（都回到默认）' % len(items)
        if not target.isdigit():
            return '格式：群聊记忆重置 <QQ号>，或「群聊记忆重置 全部」'
        hit = [session for session, _ in items if session.rsplit(':', 1)[-1] == target]
        for session in hit:
            self.r.memory.set_share_override(session, None)
        if not hit:
            return f'没找到 QQ {target} 的单独设置（本来就在跟随默认）。'
        return f'✅ 已清除 QQ {target} 的单独设置（重新跟随默认）'

    def _cmd_worldbook_status(self, msg: IncomingMessage) -> str:
        on = self.r.config.get('worldbook_enabled', False)
        count = len(self.r.worldbook.entries)
        normal_n = int(self.r.config.get('worldbook_max_entries', 3))
        story_n = int(self.r.config.get('worldbook_story_max_entries', 6))
        story_on = exploration_enabled(self.r.store, msg.session.as_text())
        mode_str = f'剧情模式（单轮最多 {story_n} 条）' if story_on else f'日常模式（单轮最多 {normal_n} 条）'
        return (f'世界书: {"开" if on else "关"} | 已加载条目: {count} | 当前会话模式: {mode_str}\n'
                '（发「剧情模式开」可多带几条相关设定）')

    def _cmd_story_mode_status(self, msg: IncomingMessage) -> str:
        session_key = msg.session.as_text()
        # 只读：不建篇章、不切空间，问一句不会把会话带进剧情
        on = exploration_enabled(self.r.store, session_key)
        normal_n = int(self.r.config.get('worldbook_max_entries', 3))
        story_n = int(self.r.config.get('worldbook_story_max_entries', 6))
        chapter = '日常聊天'
        space = current_space(self.r.store, session_key)
        if space.startswith('story:'):
            chapter = next((row['title'] for row in list_stories(self.r.store, session_key)
                            if row['space_id'] == space), '一段篇章')
            if immersion_mod.get_card(self.r.store, session_key, space) is None:
                chapter += '（早先的普通篇章，发「续接剧情 编号」可按沉浸模式继续）'
        lines = [
            '· 当前记忆空间：' + self._plain_command_text(chapter),
            '· 剧情篇章归沉浸管理：沉浸模式开 / 续接剧情 编号 / 剧情篇章。',
            f'【剧情模式】当前状态：{"开启" if on else "关闭"}',
            f'· 效果：世界书注入上限由 {normal_n} 条提升至 {story_n} 条；私聊每轮按 1.2 倍扣额度。',
            '· 它只管设定注入，不建篇章、不动你正在演的剧情。',
            '· 可试着聊起的话题线索：',
            '  1. 清泉镇风物：清泉镇、教会日常、麦穗面包坊、圣职学院、丰收祭典',
            '  2. 身边的人：好朋友月白、老猎人格伦、同屋修女米娅、莱妮院长、橘猫「面包屑」',
            '  3. 异世界与本职：治愈粒子与净化术、猎人公会与等级、冒险家协会、外派小队任务',
            '  4. 历史与传说：天灾、拟灾、渊海、玄门之战（崇）、公会历史、化人与主和派',
            '  （私聊里随着关系一步步变亲近，还能慢慢解锁她不轻易对外人提起的身世与心愿）',
            '· 指令：发「剧情模式开」开启，「剧情模式关」关闭；想演故事用「沉浸模式开」。',
        ]
        return '\n'.join(lines)

    def _cmd_story_mode_toggle(self, msg: IncomingMessage, enabled: bool) -> str:
        """剧情模式只是一个开关：多注入几条世界书，不建篇章、不暂停、不碰设定卡。"""
        set_exploration(self.r.store, msg.session.as_text(), enabled)
        if not enabled:
            playing = current_space(self.r.store, msg.session.as_text()) != 'chat'
            tip = '仍在共演中，发「回日常」暂停。' if playing else ''
            return '剧情模式已关闭，世界书恢复日常注入上限。' + tip
        text = '剧情模式已开启，世界书可载入更多相关条目。'
        if not msg.is_group:
            text += '\n每轮私聊扣 1.2 份额度。'
        return text

    def _cmd_story_chapters(self, msg: IncomingMessage) -> str:
        session_key = msg.session.as_text()
        rows = list_stories(self.r.store, session_key)
        if not rows:
            return '当前会话暂无篇章。发「沉浸模式开 名称」开始一段故事。'
        active = immersion_mod.active_chapter(self.r.store, session_key)
        lines = ['【当前会话的剧情篇章】']
        for idx, row in enumerate(rows, 1):
            suffix = '（当前）' if row['space_id'] == active else ''
            carded = immersion_mod.get_card(self.r.store, session_key, row['space_id']) is not None
            kind = '【沉浸】' if carded else '【归档·待续接】'
            lines.append(f'{idx}. {kind}{self._plain_command_text(row.get("title"))}{suffix}')
        lines.append('续接剧情 编号 / 沉浸模式开 名称 / 重开剧情 名称 / 沉浸模式关')
        return '\n'.join(lines)

    def _cmd_story_open(self, msg: IncomingMessage, selector: str = '', resume: bool = False) -> str:
        """新建 / 重开 / 续接篇章：一律进沉浸，并保证篇章挂着设定卡。"""
        session_key = msg.session.as_text()
        upgraded = False
        try:
            with self.r.store.transaction():
                if resume:
                    space_id = resume_story(self.r.store, session_key, selector)
                    upgraded = immersion_mod.get_card(self.r.store, session_key, space_id) is None
                else:
                    space_id = new_story(self.r.store, session_key, selector)
                immersion_mod.create_card(self.r.store, session_key, space_id)
        except ValueError:
            return '请选择当前会话的篇章编号。\n' + self._cmd_story_chapters(msg)
        title = next((row['title'] for row in list_stories(self.r.store, session_key)
                      if row['space_id'] == space_id), '剧情')
        verb = '续接' if resume else '新开'
        text = f'🎭 已{verb}「{self._plain_command_text(title)}」，这一篇现在归沉浸管理。'
        if upgraded:
            text += '\n这一篇是早先的普通篇章，历史都留着；补一条「设定角色 内容」就能开演。'
        else:
            text += '设定卡还在，发「沉浸状态」看看。'
        return text

    # ------------- 沉浸篇章 -------------
    def _cmd_story_recap(self, msg: IncomingMessage, arg: str, delete: bool = False) -> str:
        """「剧情回顾」：看歌伊在离开剧情时记下的小结；「删除回顾 编号」删掉不想被记住的。"""
        if msg.is_group:
            return '剧情回顾只在私聊里提供哦～'
        session_key = msg.session.as_text()
        store = self.r.store
        rows = story_recap.list_recaps(store, session_key)
        arg = str(arg or '').strip()
        if delete:
            if not arg.isdigit() or not 1 <= int(arg) <= len(rows):
                return '格式：删除回顾 编号（编号见「剧情回顾」；现在共 %d 份）' % len(rows) if rows \
                    else '现在没有可以删除的小结。'
            title = rows[int(arg) - 1].get('title') or '剧情'
            story_recap.delete_recap(store, session_key, int(arg))
            return '✅ 已删除「%s」的小结，之后聊天不会再提到它。（原来的剧情对话仍保留在篇章里）' % self._plain_command_text(title)
        if not rows:
            return '还没有篇章小结。发「沉浸模式关」暂停一段沉浸剧情时，我会整理已经演过的内容。'
        if not arg:
            return self._plain_command_text(story_recap.format_list(rows))
        if not arg.isdigit() or not 1 <= int(arg) <= len(rows):
            return '编号不对，现在共 %d 份，发「剧情回顾」看列表。' % len(rows)
        row = rows[int(arg) - 1]
        lines = ['【「%s」的小结】' % (row.get('title') or '剧情'), str(row.get('summary') or '')]
        pending = story_recap.open_commitments(store, session_key, row['space_id'])
        if pending:
            lines.append('剧情里已确认、还没完成的约定：' + '；'.join(pending))
        proposed = story_recap.proposed_commitments(store, session_key, row['space_id'])
        if proposed:
            lines.append('还没被答应的提议（不算约定）：' + '；'.join(proposed))
        if row.get('status') != 'ready':
            lines.append('（这是简略版，后台还在整理，过一会儿再看会更完整。）')
        return self._plain_command_text('\n'.join(lines))

    # ------------- 旁白（沉浸篇章里的 GM，见 runtime/narrator.py）-------------
    def _cmd_immersion_on(self, msg: IncomingMessage, title: str) -> str:
        session_key = msg.session.as_text()
        store = self.r.store
        with store.transaction():
            space = current_space(store, session_key)
            already = immersion_mod.get_card(store, session_key, space) is not None
            if not already:
                space = new_story(store, session_key, title[:80] or '沉浸剧情')
                immersion_mod.create_card(store, session_key, space)
        if already:
            return '你已经在沉浸剧情里啦。发「沉浸状态」看看现在的设定。'
        return ('🎭 已进入沉浸模式。这是一段只属于我们的故事，经历和约定单独保存，不会混进日常聊天。\n'
                '先告诉我你在故事里是谁、我们在哪吧：\n'
                '「设定角色 内容」「设定场景 内容」「设定关系 内容」「设定约定 内容」（都可以不写，边演边补充也行）。\n'
                '你可以自由描写你的角色做了什么、周围的环境；我只决定我自己的言行。\n'
                '「沉浸模式关」暂停，「续接剧情」回到这段故事。')

    def _cmd_immersion_off(self, msg: IncomingMessage) -> str:
        session_key = msg.session.as_text()
        store = self.r.store
        with store.transaction():
            if current_space(store, session_key) == 'chat':
                return '现在不在沉浸剧情里。'
            pause_story(store, session_key)
            rich = exploration_enabled(store, session_key)
            lore = '背景丰富，每轮 1.2 份。发「背景标准」切换。' if rich else '背景标准。'
        return ('✅ 已回到日常聊天，这段沉浸剧情先放着，发「续接剧情」可以接着演。\n'
                '这段故事我会记在心里，之后聊天也能想起来（发「剧情回顾」可以看我记下了什么）。' + lore)

    def _cmd_immersion_status(self, msg: IncomingMessage) -> str:
        session_key = msg.session.as_text()
        store = self.r.store
        space = current_space(store, session_key)
        card = immersion_mod.get_card(store, session_key, space)
        if card is None:
            return ('现在是日常聊天。发「沉浸模式开」可以扮演自己设定的角色，和我一起演一段故事。\n'
                    '想回到之前的沉浸剧情，发「剧情篇章」看编号，再发「续接剧情 编号」。')
        fields = immersion_mod.fields_of(card)
        lines = ['【沉浸剧情】']
        for key in immersion_mod.FIELD_ORDER:
            name = immersion_mod.FIELDS[key][0]
            lines.append(f'· {name}：{self._plain_command_text(fields[key]) if key in fields else "（未设定）"}')
        cfg = self.r.config
        if cfg.get('immersion_affection_enabled', False):
            scale = float(cfg.get('immersion_affection_scale', 0.5) or 0)
            lines.append(f'· 好感：剧情里的互动也会累积好感（折算为日常的 {scale:g} 倍）；亲昵程度仍按你们现在的关系来。')
        else:
            lines.append('· 好感：剧情里的互动不累积好感；亲昵程度仍按你们现在的关系来。')
        lines.append('指令：设定角色/场景/关系/约定 内容 | 沉浸模式关 | 续接剧情')
        return '\n'.join(lines)

    def _active_story_sessions(self) -> list[str]:
        """当前开着剧情模式的会话（含还没迁移的老开关、停在篇章里的），给「剧情模式列表」用。"""
        return sorted(self._exploration_sessions())

    def _cmd_story_mode_list(self, msg: IncomingMessage) -> str:
        active_sessions = self._active_story_sessions()
        if not active_sessions:
            return '目前没有会话开启「剧情探索模式」（全部处于默认日常模式）。'
        lines = [f'【剧情探索模式 · 已开启会话（共 {len(active_sessions)} 个）】']
        for skey in active_sessions[:40]:
            if ':private:' in skey:
                uid = skey.rsplit(':', 1)[-1]
                alias = aliases.get(self.r.store, uid)
                suffix = f'（{self._plain_command_text(alias)}）' if alias else ''
                lines.append(f'  · 私聊 {uid}{suffix} [{skey}]')
            else:
                gid = skey.rsplit(':', 1)[-1]
                lines.append(f'  · 群聊 {gid} [{skey}]')
        if len(active_sessions) > 40:
            lines.append(f'  ……还有 {len(active_sessions) - 40} 个会话')
        return '\n'.join(lines)

    def _reset_exploration_for(self, skey: str) -> bool:
        """清一个会话的探索开关（新键写死空值防止推导又开、旧键一并清）；无卡旧篇章顺手归位并返回 True。"""
        self.r.store.set_setting('story_mode:' + skey, '')
        self.r.store.set_setting(EXPLORATION_PREFIX + skey, '')
        chapter_files.reset_lore(self.r.store, skey)
        space = current_space(self.r.store, skey)
        if space.startswith('story:') and immersion_mod.get_card(self.r.store, skey, space) is None:
            pause_story(self.r.store, skey)
            return True
        return False

    def _exploration_sessions(self, only_uid: str = '') -> set[str]:
        """开着剧情模式、或还停在篇章里的会话（新旧开关表都算，明确关掉的不算）。"""
        truthy = ('1', 'on', 'true', 'True')
        sessions = {key[len(p):] for p in ('story_mode:', EXPLORATION_PREFIX)
                    for key, val in self.r.store.settings_with_prefix(p) if str(val or '') in truthy}
        sessions |= {key[len(SPACE_PREFIX):] for key, val in
                     self.r.store.settings_with_prefix(SPACE_PREFIX) if str(val or '').startswith('story:')}
        sessions.update(chapter_files.rich_sessions(self.r.store))
        if not only_uid:
            return sessions
        return {s for s in sessions if ':private:' in s and s.rsplit(':', 1)[-1] == only_uid}

    def _cmd_story_mode_reset(self, msg: IncomingMessage, arg: str) -> str:
        target = str(arg or '').strip()
        everything = target in ('', '全部', 'all', 'ALL')
        if not everything and not target.isdigit():
            return '格式：剧情模式重置 <QQ号>，或「剧情模式重置 全部」'
        users = list_story_mode_users(self.r.store) if everything else []
        with self.r.store.transaction():
            for uid in (users or [target]):                  # 旧版本按人全局生效的遗留键，一并清掉
                set_story_mode(self.r.store, '', uid, None)
            sessions = sorted(self._exploration_sessions('' if everything else target))
            moved = sum(1 for skey in sessions if self._reset_exploration_for(skey))
        if everything:
            return (f'✅ 已重置全部 {len(sessions)} 个会话的剧情模式（探索开关全关），'
                    f'并清理了 {len(users)} 条旧用户开关记录。\n'
                    f'{moved} 个早先的普通篇章已退回日常；沉浸篇章和设定卡原样保留。')
        return (f'✅ 已重置 QQ {target} 的私聊剧情模式（{len(sessions)} 个私聊会话，'
                f'{moved} 个旧普通篇章退回日常；沉浸篇章原样保留）')

    # ------------- 私聊关系（galgame）-------------
    def _cmd_relation(self, msg: IncomingMessage) -> str:
        """"关系"：只给阶段名和她的一句感受，不给数字（避免变成刷分攻略）。"""
        rel = getattr(self.r, 'relationship', None)
        if msg.is_group:
            return '这个要私聊我才能说哦……在大家面前，我会害羞的。'
        if rel is None or not rel.enabled():
            return '嗯？你想问什么呀？'
        if rel.is_exempt(msg.sender_id):
            return '你是我的主人呀，这还用问嘛。'
        return rel.feeling(msg.sender_id)

    def _cmd_relation_admin(self, msg: IncomingMessage, text: str) -> str:
        rel = self.r.relationship
        if text in ('好感度开', '好感度关'):
            on = text.endswith('开')
            self._save_and_reload({'galgame_enabled': on})
            return '✅ 私聊好感度系统已' + ('开启' if on else '关闭')
        if text in ('好感度影子开', '好感度影子关'):
            on = text.endswith('开')
            self._save_and_reload({'galgame_shadow': on})
            return ('✅ 影子模式开：评审只记账不生效' if on
                    else '✅ 影子模式关：评审结果开始真实生效')
        parts = text.split()
        if parts[0] == '关系详情' and len(parts) == 2:
            return rel.describe(parts[1])
        if parts[0] == '关系重置' and len(parts) == 2:
            rel.reset(parts[1])
            return f'✅ 已重置 {parts[1]} 的关系（流水保留）'
        if parts[0] == '关系设置' and len(parts) == 3 and parts[2].isdigit():
            return '✅ ' + rel.force_stage(parts[1], int(parts[2]))
        return '用法：关系详情 <QQ> | 关系设置 <QQ> <0-5> | 关系重置 <QQ>'

    # ------------- 主人 -------------
    # 「切换模型」已删除：早期「智慧歌伊模式」的快速/推理双模型早就名存实亡，
    # 现在模型由渠道决定（掉线时在渠道间按稳定性切换），模型池与它对不上了。

    def _cmd_global_passive(self, msg: IncomingMessage, on: bool) -> str:
        self._save_and_reload({'passive_enabled': on})
        return '✅ 已开启全局被动回复' if on else '🔕 已关闭全局被动回复'

    def _cmd_global_active(self, msg: IncomingMessage, on: bool) -> str:
        self._save_and_reload({'active_enabled': on})
        return '✅ 已开启全局主动搭话' if on else '🔕 已关闭全局主动搭话'

    def _cmd_private(self, msg: IncomingMessage, on: bool) -> str:
        self._save_and_reload({'private_enabled': on})
        return '✅ 已开启私聊' if on else '🔕 已关闭私聊'

    def _cmd_reset_context(self, msg: IncomingMessage) -> str:
        key = msg.session.as_text()
        scene.clear_context(self.r.store, key)
        self._discard_context(key)
        return '✅ 已清空当前会话上下文（不影响已保存的长期记忆）'

    @plugin_config.config_locked
    def _cmd_reload(self, msg: IncomingMessage) -> str:
        """重新读盘并热更新：配置 / 角色设定 / 世界书 / 语音 / 静默 / 记忆。

        以前漏了记忆、静默、语音三个组件，而且解析失败时照样回「✅ 已重载」——
        用户以为配好了，实际是最容易踩的坑（2026-11-03 审查发现）。
        """
        error = ''
        reload_fn = getattr(self.r, 'reload_config', None)
        if callable(reload_fn):
            error = reload_fn() or ''
        self.r.prompt_builder.set_role_prompt(self.r.load_role_prompt())
        self.r.worldbook.load()
        if self.r.gateway:
            self.r.gateway.reload(self.r.config)
        if error:
            return error + '\n（其它组件已按内存里现有的配置重新读过；磁盘文件没有被覆盖）'
        return '✅ 已重载 配置/角色设定/世界书/权限/群额度/记忆/静默/语音'

    @plugin_config.config_locked
    def _cmd_trigger_add(self, msg: IncomingMessage, arg: str) -> str:
        arg = arg.strip()
        if not arg:
            return '格式: 添加触发词 <词>'
        triggers = list(self.r.config.get('triggers', []))
        if arg not in triggers:
            triggers.append(arg)
            self._save_and_reload({'triggers': triggers})
        return f'✅ 触发词: {", ".join(self.r.config.get("triggers", []))}'

    @plugin_config.config_locked
    def _cmd_trigger_del(self, msg: IncomingMessage, arg: str) -> str:
        arg = arg.strip()
        if not arg:
            return '格式: 删除触发词 <词>'
        triggers = [t for t in self.r.config.get('triggers', []) if t != arg]
        self._save_and_reload({'triggers': triggers})
        return f'✅ 触发词: {", ".join(triggers) or "（仅剩默认「歌伊」）"}'

    def _cmd_worldbook_toggle(self, msg: IncomingMessage, on: bool) -> str:
        self._save_and_reload({'worldbook_enabled': on})
        return '✅ 世界书已开启（命中关键词才读取设定）' if on else '🔕 世界书已关闭'

    def _cmd_worldbook_reload(self, msg: IncomingMessage) -> str:
        self.r.worldbook.load()
        return f'✅ 世界书已重载，共 {len(self.r.worldbook.entries)} 条'

    def _cmd_emote_toggle(self, msg: IncomingMessage, on: bool) -> str:
        self._save_and_reload({'emote_enabled': on})
        self.r.renderer.config = self.r.config
        return '✅ 表情包已开启' if on else '🔕 表情包已关闭'

    def _cmd_image_toggle(self, msg: IncomingMessage, on: bool) -> str:
        self._save_and_reload({'image_enabled': on})
        images = getattr(self.r, 'images', None)
        if images is not None:
            images.config = self.r.config
        return '✅ 已开启图片理解（群里发图她会看）' if on else '🔕 已关闭图片理解（图片只留占位符，省 token）'

    def _cmd_export_memory(self, msg: IncomingMessage) -> str:
        """导出四层记忆：一份人可读的文本 + 一个自洽的数据库快照。

        产物落在 **state 目录**的「导出」子文件夹。服务器上就是：

            <OlivOS根>/plugin/data/newGeYi/导出/

        拷走那个文件夹即可。注意**没有** `data/` 这一层——
        `get_state_dir()` 只在 `GEYI_DATA_DIR` override 时才走 `state/data`，
        正常部署就是 `plugin/data/newGeYi/`。

        快照走 SQLite 的在线备份 API（`store.snapshot_to`），
        所以**自动包含 WAL 里还没落盘的最新写入**——比手工拷 .sqlite3 安全。
        """
        gateway = getattr(self.r, 'gateway', None)
        channel = gateway.current_summary() if gateway is not None else ''
        try:
            result = export_memory(
                self.r.store, self.r.config,
                worldbook=getattr(self.r, 'worldbook', None),
                channel=channel,
            )
        except Exception as exc:  # noqa: BLE001 - 导出失败不该把插件带崩
            return f'❌ 导出失败：{exc}'
        return result['summary'] + '\n（库里含群聊原文和真实 QQ 号，外发前先脱敏）'

    def _cmd_load_emotes(self, msg: IncomingMessage, arg: str) -> str:
        arg = arg.strip()
        if not arg:
            return '格式: 加载表情包 <文件夹路径>'
        copied = self.r.renderer.setup_emotes(arg)
        total = len(self.r.renderer.emote_table)
        tip = ''
        if copied < total:
            tip = ('\n（整合包里的文件名如果和立绘名称对不上，就在 '
                   'data/emotes.json 里给对应条目写上 file，再跑一次）')
        return f'已加载 {copied}/{total} 张表情包\n来源: {arg}{tip}'

    def _cmd_emote_reload(self, msg: IncomingMessage) -> str:
        count = self.r.renderer.reload_emotes()
        loaded, _lines = self.r.renderer.emote_status()
        return f'✅ 表情包表已重载：{count} 条，其中 {loaded} 张图已就位'

    def _cmd_emote_status(self, msg: IncomingMessage) -> str:
        loaded, lines = self.r.renderer.emote_status()
        total = len(self.r.renderer.emote_table)
        on = '开' if self.r.config.get('emote_enabled', True) else '关'
        dirs = '\n'.join(f'  {path}' for path in self.r.renderer.emote_locations())
        # 装好的不逐条列（21 行太吵），只报缺的
        missing = [line.strip() for line in lines if line.strip().startswith('[--]')]
        parts = [
            '--- 表情包状态 ---',
            f'表情包开关: {on} | 已加载 {loaded}/{total}',
            self.r.renderer.emote_budget(msg.session.as_text()),
            f'查找目录:\n{dirs}',
        ]
        if missing:
            parts.append('缺图:\n  ' + '\n  '.join(missing))
        return '\n'.join(parts)

    # ------------- 群管理员 -------------
    def _cmd_group_passive(self, msg: IncomingMessage, on: bool) -> str:
        key = f'group_passive:{msg.session.as_text()}'
        self.r.store.set_setting(key, '1' if on else '0')
        return '✅ 本群被动回复已开启' if on else '🔕 本群被动回复已关闭'

    def _cmd_group_active(self, msg: IncomingMessage, on: bool) -> str:
        key = f'group_active:{msg.session.as_text()}'
        self.r.store.set_setting(key, '1' if on else '0')
        if on and getattr(self.r, 'attention', None) is not None:
            # 重新打开本群主动 = 手工清零「连续没人接话」的连击与退避，
            # 否则被停止过的群（连击到上限）永远开不回来
            self.r.attention.reset_group(msg.session.as_text())
        return '✅ 本群主动搭话已开启' if on else '🔕 本群主动搭话已关闭'

    def _cmd_group_background_set(self, msg: IncomingMessage, arg: str) -> str:
        arg = arg.strip()
        if not arg:
            return '格式: 设置群背景 <文本>'
        self.r.store.set_background(msg.session.as_text(), arg)
        return '✅ 已设置本群背景'

    def _cmd_group_background_view(self, msg: IncomingMessage) -> str:
        bg = self.r.store.get_background(msg.session.as_text())
        return f'本群背景:\n{bg}' if bg else '本群尚未设置背景'

    def _other_ai_receipt(self, session_key: str, text: str) -> str:
        masked = group_other_ai.mask_other_ai_names(
            text, self.r.store, session_key, protected_re=None)
        return masked

    def _cmd_private_active_consent(self, msg: IncomingMessage, command: str) -> None:
        session_key = msg.session.as_text()
        key = KEY_CONSENT + session_key
        try:
            if command == '主动私聊状态':
                value = self.r.store.get_setting(key, '')
            else:
                allowed = command == '允许主动私聊'
                service = getattr(self.r, 'private_active', None)
                value = '1' if allowed else '0'
                if service is None:
                    self.r.store.set_setting(key, value)
                else:
                    service.set_consent(session_key, allowed)
        except Exception:
            logger.exception('保存或读取主动私聊设置失败')
            self.r.reply(msg, '暂时无法读取或更新主动私聊设置，请稍后重试。')
            return
        label = {'1': '已允许', '0': '已关闭'}.get(
            value, '默认（好感到了心动及以上，她偶尔会主动来找你；不想被打扰就发「主动私聊关」）')
        suffix = '。当前机器人没有启用主动私聊。' if not self.r.config.get('private_active_enabled') else '。'
        self.r.reply(msg, '本私聊的主动搭话偏好：' + label + suffix)

    def _cmd_group_other_ai(self, msg: IncomingMessage, arg: str) -> str:
        """本群「其他 AI」名单维护：添加 <QQ> <昵称> | 删除 <QQ> | 列表 | 清空。

        添加即启用、清空/删空即停用；名单只存 QQ+昵称，按会话隔离。
        权限（群管/骰主）和私聊指路在 _dispatch 里判，这里只管格式与读写。
        """
        session_key = msg.session.as_text()
        action, _, rest = arg.partition(' ')
        action = action.strip()
        rest = rest.strip()
        if not action or action == '列表':
            entries = group_other_ai.load_entries(self.r.store, session_key)
            if not entries:
                return (f'本群{OTHER_AI_CMD}名单是空的。\n'
                        f'添加：{OTHER_AI_CMD} 添加 <QQ> <昵称>')
            lines = [f'本群{OTHER_AI_CMD}名单（{len(entries)} 个）：']
            lines.extend(f'{index}. {entry["nickname"]}（{entry["qq"]}）'
                         for index, entry in enumerate(entries, 1))
            return self._other_ai_receipt(session_key, '\n'.join(lines))
        if action == '清空':
            if rest:
                return f'格式：{OTHER_AI_CMD} 清空'
            removed = group_other_ai.clear_entries(self.r.store, session_key)
            if removed is None:
                return '⚠️ 名单清空失败，稍后再试试。'
            if not removed:
                return f'本群{OTHER_AI_CMD}名单本来就是空的。'
            return f'✅ 已清空本群其他AI名单（{removed} 个）。'
        if action == '添加':
            parts = rest.split(maxsplit=1)
            if len(parts) != 2:
                return f'格式：{OTHER_AI_CMD} 添加 <QQ> <昵称>'
            qq = group_other_ai.normalize_qq(parts[0])
            if not qq:
                return (f'QQ 号要填 {group_other_ai.QQ_MIN_LEN}-{group_other_ai.QQ_MAX_LEN} 位数字哦，'
                        f'例如：{OTHER_AI_CMD} 添加 123456789 小星')
            nickname = group_other_ai.normalize_nickname(parts[1])
            if not nickname:
                return (f'昵称要 {group_other_ai.NAME_MIN_LEN}-{group_other_ai.NAME_MAX_LEN} 个字符，'
                        '且不能带换行或控制字符哦～')
            status = group_other_ai.add_entry(self.r.store, session_key, qq, nickname)
            if status is None:
                return '⚠️ 名单保存失败，稍后再试试。'
            action_label = '更新其他AI昵称' if status == 'updated' else '登记其他AI'
            return self._other_ai_receipt(session_key, f'✅ 已{action_label}：{nickname}（{qq}）')
        if action == '删除':
            qq = group_other_ai.normalize_qq(rest)
            if not qq:
                return f'格式：{OTHER_AI_CMD} 删除 <QQ>'
            status = group_other_ai.remove_entry(self.r.store, session_key, qq)
            if status is None:
                return '⚠️ 名单保存失败，稍后再试试。'
            if status == 'missing':
                return f'未登记 {qq} 哦。'
            return f'✅ 已删除其他AI登记：{qq}'
        return (f'「{OTHER_AI_CMD}」用法：\n'
                f'添加 <QQ> <昵称> | 删除 <QQ> | 列表 | 清空\n'
                '登记过的机器人发言不会再触发我，我回复里的名字也会被断开。')

    def _cmd_ai_filter(self, msg: IncomingMessage, arg: str) -> str:
        """本群「其他 AI」过滤档位：高/低/关（默认高，兼容升级前行为）。"""
        session_key = msg.session.as_text()
        mode = group_other_ai.normalize_mode(arg)
        if not arg:
            current = group_other_ai.get_mode(self.r.store, session_key)
            label = group_other_ai.MODE_LABELS.get(current, current)
            return (f'本群其他AI过滤模式：{label}\n'
                    f'{AI_FILTER_DESC.get(current, "")}\n'
                    f'切换：{AI_FILTER_CMD} 高/低/关')
        if not mode:
            return AI_FILTER_USAGE
        if not group_other_ai.set_mode(self.r.store, session_key, mode):
            return '⚠️ 过滤模式保存失败，稍后再试试。'
        label = group_other_ai.MODE_LABELS.get(mode, mode)
        return f'✅ 本群其他AI过滤模式已设为：{label}\n{AI_FILTER_DESC.get(mode, "")}'

    # ------------- 伴生原声语音 -------------
    def _cmd_voice_status(self, msg: IncomingMessage) -> str:
        vm = getattr(self.r, 'voice_manager', None)
        if vm is None:
            return '语音子系统未加载'
        return vm.get_status_report()

    def _cmd_voice_test(self, msg: IncomingMessage, arg: str = '') -> str:
        vm = getattr(self.r, 'voice_manager', None)
        if vm is None:
            return '语音子系统未加载'

        from ..voice.presets import get_random_preset, normalize_emotion
        parts = arg.strip().split(maxsplit=1)
        if len(parts) == 0:
            emotion = "日常"
            japanese_text = get_random_preset(emotion)
        elif len(parts) == 1:
            emotion = normalize_emotion(parts[0])
            japanese_text = get_random_preset(emotion)
        else:
            emotion = normalize_emotion(parts[0])
            japanese_text = parts[1].strip()

        self.r.reply(msg, f"正在向本地主机请求合成测试语音 [{emotion}|{japanese_text}]…")

        def _worker():
            group_id = str(msg.session.target_id) if msg.is_group else ""
            sender_name = msg.sender_name
            cq, info = vm.client.synthesize(
                japanese_text,
                emotion,
                group_id=group_id,
                sender_name=sender_name,
                # 运维手动测试：无视熔断窗口硬试，否则网关刚挂时会直接回「离线保护期」
                force=True,
            )
            b64 = info.get("base64")
            if not b64 and cq:
                m = re.search(r'base64://([A-Za-z0-9+/=]+)', cq)
                if m:
                    b64 = m.group(1)

            if b64:
                vm.note_probe_result(True)
                sess_type = 'group' if msg.is_group else 'private'
                sent = vm.send_voice_message(sess_type, msg.session.target_id, b64, event=msg.event)
                if not sent:
                    self.r.reply(msg, "❌ 语音发送失败（底层驱动未响应）")
            else:
                # 只有网关真的不可用才把状态翻成离线（业务类错误不该触发降级通知）
                if not vm.client.health_cached()[0]:
                    vm.note_probe_result(False, str(info.get('error') or '测试合成失败'))
                err = info.get('error', '未知错误')
                self.r.reply(msg, f"❌ 测试语音合成失败: {err}")

        threading.Thread(target=_worker, daemon=True).start()
        return ""

    def _cmd_voice_toggle(self, msg: IncomingMessage, enable: bool) -> str:
        self._save_and_reload({'voice_enabled': enable})
        if hasattr(self.r, 'voice_manager'):
            self.r.voice_manager.reload(self.r.config)
        return f"✅ 已{'开启' if enable else '关闭'}伴生语音输出"

    @plugin_config.config_locked
    def _cmd_voice_reload(self, msg: IncomingMessage) -> str:
        reload_fn = getattr(self.r, 'reload_config', None)
        if callable(reload_fn):
            error = reload_fn()
            if error:
                return str(error)
        if hasattr(self.r, 'voice_manager'):
            self.r.voice_manager.reload(self.r.config)
        return "✅ 已重新加载语音配置与预设词库"

    def _story_switch_allowed(self, msg: IncomingMessage) -> bool:
        """群聊切换共享篇章的权限：骰主或本群管理员。私聊永远是本人自己的空间。"""
        if not msg.is_group:
            return True
        perm = getattr(self.r, 'permissions', None)
        if perm is None:
            return False
        try:
            if perm.is_master(msg):
                return True
        except Exception:  # noqa: BLE001
            pass
        try:
            return bool(perm.is_group_admin(msg))
        except Exception:  # noqa: BLE001
            return False

    # ------------- 分发 -------------
    def _is_owner_cmd(self, text: str) -> bool:
        """这句话是不是一条「仅骰主」的指令（名单现在由登记表派生，不再另写一份）。"""
        return REGISTRY.master_only(text)

    def try_handle(self, msg: IncomingMessage) -> bool:
        """命令入口：任何异常都不能把用户的消息吞掉（既不回复也不报错）。"""
        try:
            return self._dispatch(msg) or self._handle_image_followup(msg) or self.sketches.attempt(self, msg)
        except plugin_config.ConfigWriteBlocked as exc:
            logger.warning('配置写盘被拒绝：%s', exc)
            self.r.reply(msg, '⚠ 没有写盘：%s' % exc)
            return True
        except Exception:  # noqa: BLE001 - 命令出错退回聊天流程，别整条消息消失
            logger.exception('命令处理失败：%r', (getattr(msg, 'text', '') or '')[:60])
            return False

    def _dispatch(self, msg: IncomingMessage) -> bool:
        text = msg.text.strip()
        # 其余全部交给登记表：匹配、权限、适用范围都在 routing/command_table*.py 里声明
        return bool(text) and (self._video_wander_intercept(text) or REGISTRY.dispatch(self, msg, text))

    def _video_wander_intercept(self, text: str) -> bool:
        """B站漫游专属指令互斥拦截：交由附属插件处理，本体直接让出不回复。"""
        # 核心防误判：如果含有视频链接、卡片或BV号，说明是视频分享，必须由本体正常处理
        if re.search(r'(?:BV[0-9A-Za-z]{10}|b23\.tv|bilibili\.com)', text, re.I):
            return False
        v_ctx = getattr(self.r, 'video_context', None)
        if v_ctx is not None and hasattr(v_ctx, 'is_wander_command') and v_ctx.is_wander_command(text):
            return True
        triggers = WANDER_TRIGGERS
        return any(cmd in text.lower() for cmd in triggers)
