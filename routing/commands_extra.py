# -*- encoding: utf-8 -*-
"""从 `_dispatch` 里拆出来的指令处理函数（以前是直接写在 if 分支里的内联逻辑）。

拆出来的原因：指令的匹配、权限、适用范围现在统一由登记表（command_table*.py + command_registry.py）负责，
`_dispatch` 里不能再夹带业务；每条指令的业务落在一个有名字的方法里，才能单独测试、单独阅读。
这些方法作为混入类并进 `CommandRouter`，调用约定与 `_cmd_*` 一致：返回字符串由登记表负责回复，
返回 `NOT_HANDLED` 表示「这其实不是指令」。**逻辑与拆分前逐字等价**，只有标了「2026-11」的几处是有意的表述改进。
"""

from __future__ import annotations

import copy
import re

from .. import config as plugin_config
from ..memory import chapter_files, story_ledger
from ..memory import immersion as immersion_mod
from ..memory.spaces import current_space, exploration_enabled, list_stories
from ..models import IncomingMessage
from ..presentation.renderer import escape_message_text
from ..runtime import sponsor_models
from .command_registry import NOT_HANDLED
from .command_table import COMPANION_INTRO, COMPANION_LABEL, COMPANION_MODES, IMMERSION_GROUP_DENY

SLEEP_NOT_READY = '作息模块还没初始化（重载一次试试）。'


class ExtraCommands:
    """混入类：依赖 CommandRouter 的 self.r / self._save_and_reload / self._plain_command_text 等。"""

    NARRATOR_MAX_DIRECTION = 200

    # ------------- 权限 -------------
    def _who_ok(self, msg: IncomingMessage, who: str) -> bool:
        """`who` 是 group_admin / master；权限查询自己出错一律按「没权限」处理，不放行。"""
        perm = getattr(self.r, 'permissions', None)
        if perm is None:
            return False
        try:
            if perm.is_master(msg):
                return True
            return who != 'master' and bool(perm.is_group_admin(msg))
        except Exception:  # noqa: BLE001 - 权限判断失败宁可拒绝，也不能放行
            return False

    # ------------- 私聊：陪聊 -------------
    def _cmd_companion(self, msg: IncomingMessage, which: str) -> str:
        key = msg.session.as_text()
        quiet_key = 'private_companion:quiet:' + key
        if which == 'pause':
            self.r.store.set_setting(quiet_key, '1')
            return '好，我先安静陪着你。发「恢复陪聊」我再接话。'
        if which == 'resume':
            self.r.store.set_setting(quiet_key, '')
            return '好，我回来啦。'
        quiet = str(self.r.store.get_setting(quiet_key) or '') == '1'
        mode = self._companion_mode(key)
        # 2026-11：以前直接显示英文 natural/warm/focused，对用户不友好
        return f'当前状态：{"安静" if quiet else "陪聊中"}；模式：{COMPANION_LABEL.get(mode, mode)}。'

    def _companion_mode(self, session_key: str) -> str:
        return str(self.r.store.get_setting('private_companion:mode:' + session_key)
                   or self.r.config.get('private_companion_mode', 'natural'))

    def _cmd_companion_mode(self, msg: IncomingMessage, arg: str) -> str:
        mode = COMPANION_MODES.get(arg.strip(), '')
        if not mode:
            # 2026-11：以前只回一句「可选模式」，用户看不出三种有什么区别；现在顺带讲清楚，并告诉他当前是哪种
            current = self._companion_mode(msg.session.as_text())
            label = COMPANION_LABEL.get(current, current)
            return ('陪聊模式决定我在私聊里什么时候接话，发「陪聊模式 热情/自然/专注」切换：\n'
                    + '\n'.join(COMPANION_INTRO[m] for m in ('warm', 'natural', 'focused'))
                    + f'\n（你叫我名字、请我帮忙时，任何模式我都会回。现在是「{label}」）')
        self.r.store.set_setting('private_companion:mode:' + msg.session.as_text(), mode)
        return f'陪聊模式已设为「{COMPANION_LABEL[mode]}」。\n{COMPANION_INTRO[mode]}'

    def _cmd_private_active_set(self, msg: IncomingMessage, word: str) -> str:
        # 只有「这个私聊的对方本人」能改自己的主动私聊设置；机器人或旁人敲了静默忽略
        if not msg.sender_is_bot and msg.sender_id and msg.sender_id == msg.session.target_id:
            self._cmd_private_active_consent(msg, word)
        return ''

    def _cmd_clear_context_user(self, msg: IncomingMessage) -> str:
        p = self.r.permissions
        if msg.is_group and not (p.is_master(msg) or p.is_group_admin(msg)):
            return '群聊里只有群管或骰主才能清空上下文哦～'
        return self._cmd_reset_context(msg)

    def _cmd_my_quota(self, msg: IncomingMessage) -> str:
        # 今日私聊额度：以前只有骰主的「私聊用量」能看，用户被限额挡住时完全不知情
        gate = getattr(self.r, 'private_gate', None)
        if gate is None:
            return '额度信息暂时读不到，等一会儿再试试～'
        if msg.is_group:
            return '私聊里才能看今日额度哦～想聊的话直接私信我吧。'
        return gate.user_usage_text(msg.session.as_text())

    # ------------- 小工具类 -------------
    def _cmd_trigger_list(self, msg: IncomingMessage) -> str:
        return '触发词: ' + '、'.join(self.r.config.get('triggers', []))

    def _cmd_story_recap_delete(self, msg: IncomingMessage, arg: str) -> str:
        return self._cmd_story_recap(msg, arg, delete=True)

    def _discard_context(self, key):
        live = getattr(self.r, 'live_context', None)
        if live is not None and hasattr(live, 'clear_session'):
            live.clear_session(key)
        images = getattr(self.r, 'images', None)
        if images is not None and hasattr(images, 'clear_session'):
            images.clear_session(key)
        turns = getattr(self.r, 'private_turns', None)
        if turns is not None and hasattr(turns, 'clear_session'):
            turns.clear_session(key)

    def _cmd_play_branch(self, msg, arg):
        if self._immersion_closed():
            return '沉浸模式暂时没有开放哦。'
        try:
            source, dest = chapter_files.fork_here(self.r.store, msg.session.as_text(), arg)
        except ValueError as exc:
            return self._plain_command_text(str(exc))
        return f'已从存档 {source} 分支到 {dest}。继承设定、进度和剧情片段，原篇的约定仍在原篇。'

    def _cmd_play_progress(self, msg, arg):
        return self._plain_command_text(chapter_files.set_progress(self.r.store, msg.session.as_text(), arg))

    def _cmd_play_status(self, msg: IncomingMessage) -> str:
        db, key = self.r.store, msg.session.as_text()
        with db.transaction():
            space = current_space(db, key)
            title = '日常私聊'
            if space != 'chat':
                title = '旧篇章 · 可回日常'
                for i, row in enumerate(list_stories(db, key), 1):
                    if row['space_id'] == space:
                        title = f"存档 {i} · {self._plain_command_text(row['title'])}"
                        break
            lore = '背景丰富 · 每轮 1.2 份' if exploration_enabled(db, key) else '背景标准 · 每轮 1 份'
            active = db.get_setting('privactive.consent:' + key) != '0'
            if space != 'chat' or db.get_setting('private_companion:quiet:' + key) == '1':
                invite = '日常主动联系暂停'
            elif not active or not self.r.config.get('private_active_enabled', False):
                invite = '主动联系已关闭'
            else:
                invite = '允许日常主动联系'
            hint = '发「回日常」暂停并保留进度' if space != 'chat' else '发「开始共演 名称」或「看存档」'
            if space != 'chat':
                scope = '只读本篇剧情资料'
            else:
                memory = getattr(self.r, 'memory', None)
                scope = ('群聊记忆' + ('开' if memory.share_status(key)['enabled'] else '关')) if memory else '日常'
            return '\n'.join((title, lore, scope, self._cmd_companion(msg, 'status'), invite, hint))

    def _cmd_story_open_by(self, msg: IncomingMessage, resume: bool, arg: str) -> str:
        if msg.is_group:
            return IMMERSION_GROUP_DENY
        if self._immersion_closed():
            return '沉浸模式暂时没有开放哦。'
        if not chapter_files.valid_directory(self.r.store, msg.session.as_text()):
            return '存档目录异常，已保留原记录。'
        return self._cmd_story_open(msg, arg.strip(), resume=resume)

    def _cmd_relation_admin_cmd(self, msg: IncomingMessage, verb: str, arg: str = '') -> str:
        return self._cmd_relation_admin(msg, (verb + ' ' + arg).strip())

    def _cmd_personal_model(self, msg: IncomingMessage, arg: str = '') -> str:
        return sponsor_models.command(self.r, msg, arg)

    def _cmd_switch_model_tombstone(self, msg: IncomingMessage, arg: str) -> str:
        # 墓碑：这指令删了，但主人多半会照着旧习惯敲一次——
        # 落到聊天流程里她会用角色口吻答一句莫名其妙的话，不如直接说清楚
        return ('「切换模型」已经删掉啦（早期智慧歌伊模式的残留）。\n'
                '现在模型由渠道决定：发「渠道状态」看列表、「切换渠道 <名称/序号>」手动切。')

    # ------------- 骰主：私聊闸门 / 作息 / key -------------
    def _cmd_private_usage(self, msg: IncomingMessage) -> str:
        gate = getattr(self.r, 'private_gate', None)
        if gate is None:
            return '私聊闸门还没初始化（重载一次试试）。'
        key = msg.session.as_text() if not msg.is_group else ''
        return '【私聊并发保护】\n' + gate.usage_text(key)

    def _cmd_private_trigger_only(self, msg: IncomingMessage, on: bool) -> str:
        self._save_and_reload({'private_trigger_only': on})
        gate = getattr(self.r, 'private_gate', None)
        tip = ('现在私聊只在命中触发词时才回（%s）' % '、'.join(gate.trigger_words())
               if on and gate else '现在私聊每句都回')
        return '✅ ' + tip

    def _cmd_sleep_status(self, msg: IncomingMessage) -> str:
        sleep = getattr(self.r, 'sleep', None)
        if sleep is None:
            return SLEEP_NOT_READY
        return '【作息】\n' + sleep.status_text()

    def _cmd_sleep_toggle(self, msg: IncomingMessage, on: bool) -> str:
        self._save_and_reload({'sleep_enabled': on})
        sleep = getattr(self.r, 'sleep', None)
        head = '✅ 休眠已开启' if on else '✅ 休眠已关闭（24 小时都在）'
        return head if sleep is None else head + '\n' + sleep.status_text()

    def _cmd_sleep_window(self, msg: IncomingMessage, arg: str) -> str:
        raw = arg.strip()
        if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d-(?:[01]\d|2[0-3]):[0-5]\d', raw):
            return ('格式：休眠时间 <HH:MM-HH:MM>，例如「休眠时间 23:30-07:00」\n'
                    '（可以跨午夜；起止相同视为不睡）')
        start, end = raw.split('-', 1)
        if start.strip() == end.strip():
            return '起止时间相同等于不睡，改用「休眠关」更清楚。'
        self._save_and_reload({'sleep_window': raw})
        sleep = getattr(self.r, 'sleep', None)
        return '✅ 休眠时段已改为 %s%s' % (raw, '' if sleep is None else '\n' + sleep.status_text())

    def _cmd_sleep_reset(self, msg: IncomingMessage) -> str:
        sleep = getattr(self.r, 'sleep', None)
        if sleep is None:
            return SLEEP_NOT_READY
        sleep.reset_notice(msg.session.as_text())
        return '✅ 本会话的「已提示过」记录清掉了——下次被叫她会再应一句。'

    def _cmd_set_key(self, msg: IncomingMessage, arg: str) -> str:
        key = arg.strip()
        if not key:
            return '格式: 设置key <API Key>'
        if msg.is_group:
            # 群里发 key = 把钥匙贴在墙上（群历史里会留一份明文）
            return '这个请私聊里发：「设置key <API Key>」。群里发等于把钥匙贴在墙上。'
        # 只写**当前正在用的那一个渠道**。以前会把同一个 key 灌进所有「还没填 key」
        # 的渠道，而那些渠道可能是别家厂商——key 一通、全线 401，等于把钥匙到处撒。
        # 在副本上改，再一次性提交：写盘失败时内存也不会被带歪。
        with plugin_config.CONFIG_LOCK:
            providers = copy.deepcopy(self.r.config.get('providers') or [])
            name = str(getattr(self.r.gateway, '_current_name', '') or '')
            hit = False
            for prov in providers:
                if isinstance(prov, dict) and name and prov.get('name') == name:
                    prov['api_key'] = key
                    hit = True
            changes = {'api_key': key}
            if hit:
                changes['providers'] = providers
            self._save_and_reload(changes)
        where = f'渠道「{name}」' if hit else '单渠道模式（api_key）'
        return (f'✅ 已设置 {where} 的 API Key（{self._mask(key)}），已重载网关并立即生效\n'
                f'数据保存在 {plugin_config.get_config_path()}')

    # ------------- 沉浸 / 旁白 / 生图（以前在 _try_* 里自己解析指令） -------------
    def _immersion_closed(self) -> bool:
        return not self.r.config.get('immersion_enabled', True)

    def _cmd_immersion_entry(self, msg: IncomingMessage, kind: str, arg: str = '') -> str:
        if kind == 'off':
            return self._cmd_immersion_off(msg)
        if self._immersion_closed():
            return '沉浸模式暂时没有开放哦。'
        if kind == 'on':
            if not chapter_files.valid_directory(self.r.store, msg.session.as_text()):
                return '存档目录异常，已保留原记录。'
            return self._cmd_immersion_on(msg, arg)
        return self._cmd_immersion_status(msg)

    def _cmd_immersion_field(self, msg: IncomingMessage, field_cmd: str, arg: str) -> str:
        """`设定角色/场景/关系/约定 内容`：写沉浸设定卡的一个字段。"""
        if self._immersion_closed():
            return '沉浸模式暂时没有开放哦。'
        store = self.r.store
        session_key = msg.session.as_text()
        field = immersion_mod.FIELD_COMMANDS[field_cmd]
        space = current_space(store, session_key)
        label = immersion_mod.FIELDS[field][0]
        card = immersion_mod.get_card(store, session_key, space)
        if card is None:
            return '现在还没进入沉浸剧情，先发「沉浸模式开」吧。'
        if not arg:
            cur = immersion_mod.fields_of(card).get(field)
            tip = f'{field_cmd} 内容（最多 {immersion_mod.FIELDS[field][2]} 字；发「{field_cmd} 清除」可清掉）'
            return f'当前{label}：{self._plain_command_text(cur) if cur else "（未设定）"}\n' + tip
        try:
            with store.transaction():
                cleaned = immersion_mod.set_field(store, session_key, space, field, arg)
        except immersion_mod.CardError as exc:
            return f'{exc}'
        if cleaned:
            return f'✅ 已记下{label}：{self._plain_command_text(cleaned)}'
        return f'✅ 已清除{label}。'

    def _narrator_blocked(self, msg: IncomingMessage) -> str | None:
        """旁白只在「已开放 + 正处在沉浸篇章里」时可用；不可用返回应回复的话。"""
        cfg = self.r.config
        if not cfg.get('narrator_enabled', True) or not cfg.get('immersion_enabled', True):
            return '旁白暂时没有开放哦。'
        session_key = msg.session.as_text()
        if immersion_mod.get_card(self.r.store, session_key, current_space(self.r.store, session_key)) is None:
            return '旁白只在沉浸剧情里用，先发「沉浸模式开」吧。'
        return None

    def _cmd_story_digest(self, msg: IncomingMessage) -> str:
        blocked = self._narrator_blocked(msg)
        if blocked:
            return blocked
        store = self.r.store
        session_key = msg.session.as_text()
        ledger = story_ledger.get_ledger(store, session_key, current_space(store, session_key))
        summary = str((ledger or {}).get('summary') or '').strip()
        scene = (ledger or {}).get('scene') or {}
        fields = (('place', '地点：'), ('time', '时间：'), ('present', '在场：'))
        bits = [f'{label}{scene[key]}' for key, label in fields if str(scene.get(key) or '').strip()]
        if not summary and not bits:
            return '旁白还没有写过内容，也没有可摘要的故事。发「旁白 <想发生什么>」开始吧。'
        lines = ['【故事至今】' + (summary or '（对话还在积累，摘要稍后生成）')]
        if bits:
            lines.append('【当前场景】' + '；'.join(bits))
        return self._plain_command_text('\n'.join(lines))

    def _cmd_narrator(self, msg: IncomingMessage, arg: str) -> str:
        from ..runtime.narrator import AUTO_WORDS, HELP_TEXT  # noqa: PLC0415
        blocked = self._narrator_blocked(msg)
        if blocked:
            return blocked
        if arg == '':
            used = story_ledger.quota_used(self.r.store, str(msg.sender_id))
            limit = int(self.r.config.get('narrator_daily_limit', 20) or 0)
            tail = f'\n今天已用 {used}/{limit} 次。' if limit > 0 else ''
            return HELP_TEXT + tail
        mode, direction = 'narrate', arg
        if arg == '撤回' or arg.startswith(('撤回', '撤销')):
            mode, direction = 'retract', ''
        elif arg.startswith(('重来', '重写')):
            mode, direction = 'redo', arg[2:].lstrip(' ：:，,').strip()
        elif arg.strip('。！!~ ') in AUTO_WORDS:
            mode, direction = 'auto', ''
        direction = immersion_mod.clean_text(direction)
        if len(direction) > self.NARRATOR_MAX_DIRECTION:
            return f'要求太长啦，请控制在 {self.NARRATOR_MAX_DIRECTION} 字以内（现在 {len(direction)} 字）。'
        error = self.r.narrator.submit(msg, direction, mode)
        if error:
            return error
        return '' if mode == 'retract' else '🎬 旁白构思中…'

    def _image_service(self, msg: IncomingMessage):
        service = getattr(self.r, 'image_service', None)
        return None if service is None or msg.sender_is_bot else service

    def _handle_image_followup(self, msg: IncomingMessage) -> bool:
        service = self._image_service(msg)
        receive = getattr(service, 'receive_outfit_picture', None)
        return bool(receive and receive(msg))

    def _cmd_image_cancel(self, msg: IncomingMessage):
        service = self._image_service(msg)
        cancel = getattr(service, 'cancel', None)
        return cancel(msg) if callable(cancel) else '这里没有可取消的图片任务。'

    def _cmd_image_quota(self, msg: IncomingMessage):
        service = self._image_service(msg)
        if service is None:
            return NOT_HANDLED
        reply = service.quota_text(msg)
        return escape_message_text(reply) if reply else ''

    def _cmd_image_style(self, msg: IncomingMessage, mode: str, arg: str = ''):
        service = self._image_service(msg)
        if service is None:
            return NOT_HANDLED
        return escape_message_text(service.style_text(msg, mode, arg))

    def _cmd_image_outfit(self, msg: IncomingMessage, arg: str):
        service = self._image_service(msg)
        if service is None:
            return NOT_HANDLED
        reply = service.request(msg, arg.replace('【图片】', ' ').strip(), change_outfit=True)
        return escape_message_text(reply) if reply else ''

    def _cmd_image_draw(self, msg: IncomingMessage, selfie: bool, arg: str):
        if selfie and arg and not arg.isdecimal():
            return NOT_HANDLED
        service = self._image_service(msg)
        if service is None:
            return NOT_HANDLED
        reply = service.request(msg, arg)
        return escape_message_text(reply) if reply else ''

    # ------------- 卡片（图片回复） -------------
    def send_card(self, msg: IncomingMessage, card, *, plain: bool = False, name: str = '') -> bool:
        """登记表拿到处理函数返回的卡片后调用：能画图就发图，否则发文字（见 presentation/card_sender.py）。"""
        from ..presentation import card_sender  # noqa: PLC0415 - 懒加载：没装 Pillow 的环境不该影响指令路由
        return card_sender.send_card(self.r, msg, card, plain=plain, name=name)

    # ------------- 帮助 -------------
    registry = None   # 由 CommandRouter 设为登记表（避免与 commands.py 循环导入）

    def _cmd_help(self, msg: IncomingMessage, arg: str) -> str:
        """`歌伊帮助 [指令或玩法名]`：骰主/群管指令的说明只对有权限的人展示。"""
        from . import command_menus  # noqa: PLC0415

        def visible(cmd) -> bool:
            return cmd.who == 'everyone' or self._who_ok(msg, cmd.who)

        return command_menus.help_text(self.registry, arg, visible)
