# -*- encoding: utf-8 -*-
"""指令登记表：骰主 / 主人专用指令（普通用户、群管指令在 command_table.py）。

写法约定同 command_table.py。本文件的指令 `who` 一律是 MASTER，非骰主敲了会得到统一的拒绝文案。
命名约定：「表情包」是正名（菜单、提示、文档都用它）；「立绘」是旧叫法，保留成隐藏别名——
另有「角色立绘」（data/portraits，生图用的参考图）是完全不同的东西，不要混叫。
"""

from __future__ import annotations

from .command_registry import FREE, ID, MASTER, OPTIONAL, Command


def M(cid: str, names: str, handler: str, **kw) -> Command:
    return Command(id=cid, names=tuple(names.split('|')), handler=handler, who=MASTER, **kw)


ADMIN: tuple[Command, ...] = (
    # ---- 私聊 ----
    M('private.enable', '私聊开|开启私聊', '_cmd_private', bind=(True,), section='私聊', menu='admin', usage='私聊开/关',
      summary='全局开 / 关私聊回复'),
    M('private.disable', '私聊关|关闭私聊', '_cmd_private', bind=(False,)),
    M('private.usage', '私聊额度状态|私聊用量', '_cmd_private_usage', section='私聊', menu='admin',
      summary='看私聊的并发保护与额度、触发词模式现状（用户自己查的是「今日额度」）'),
    M('private.trigger_on', '私聊触发词开', '_cmd_private_trigger_only', bind=(True,), section='私聊', menu='admin',
      usage='私聊触发词开/关', summary='开＝私聊只在命中触发词时才回；关＝每句都回'),
    M('private.trigger_off', '私聊触发词关', '_cmd_private_trigger_only', bind=(False,)),

    # ---- 记忆 ----
    M('memory.status', '记忆状态', '_cmd_memory_status', section='记忆', menu='admin', summary='看自动记忆（提炼）运行情况'),
    M('memory.export', '导出记忆', '_cmd_export_memory', section='记忆', menu='admin', summary='把记忆导出成文件，方便查看和备份'),
    M('share.list', '群聊记忆列表', '_cmd_share_list', section='记忆', menu='admin',
      summary='看哪些私聊单独改过「群聊记忆开/关」'),
    M('share.reset_user', '群聊记忆重置', '_cmd_share_reset', args=FREE, section='记忆', menu='admin',
      usage='群聊记忆重置 <QQ/全部>', summary='把某人（或全部）私聊的「群聊记忆」设置恢复成跟随默认'),

    # ---- 称呼 ----
    M('alias.list', '称呼列表', '_cmd_alias_list', section='称呼', menu='admin', summary='看大家设置的称呼'),
    M('alias.admin_reset', '称呼重置', '_cmd_alias_admin_reset', args=FREE, section='称呼', menu='admin',
      usage='称呼重置 <QQ>', summary='把某人的称呼恢复默认'),

    # ---- 世界书 / 剧情模式 ----
    M('worldbook.on', '世界书开', '_cmd_worldbook_toggle', bind=(True,), section='世界书', menu='admin',
      usage='世界书开/关', summary='全局开 / 关世界书'),
    M('worldbook.off', '世界书关', '_cmd_worldbook_toggle', bind=(False,)),
    M('worldbook.reload', '世界书重载', '_cmd_worldbook_reload', section='世界书', menu='admin',
      summary='重新读取世界书文件（改了 worldbook.json 之后用）'),
    M('story_mode.list', '剧情模式列表', '_cmd_story_mode_list', section='世界书', menu='admin',
      summary='看哪些人 / 群开着剧情模式'),
    M('story_mode.reset', '剧情模式重置', '_cmd_story_mode_reset', args=FREE, section='世界书', menu='admin',
      usage='剧情模式重置 <QQ/全部>', summary='把某人（或全部）的剧情模式关掉'),

    # ---- 渠道 ----
    M('channel.status', '渠道状态', '_card_channels', card=True, section='渠道', menu='admin', summary='看各个模型渠道的健康度与当前在用的'),
    M('channel.switch', '切换渠道', '_cmd_switch_channel', args=FREE, section='渠道', menu='admin',
      usage='切换渠道 <名称/序号> | 切换渠道 自动', summary='手动切到某个渠道（锚定）；「自动」＝恢复自动选择'),
    M('model.switch', '切换模型', '_cmd_switch_model_tombstone', args=OPTIONAL, deny_bare=True, legacy=True,
      summary='【已删除】早期「智慧歌伊」双模型的残留；发它只会得到一句改用「切换渠道」的说明'),

    # ---- 全局 ----
    M('global.passive_on', '全局被动开', '_cmd_global_passive', bind=(True,), section='全局', menu='admin',
      usage='全局被动开/关', summary='全局：被点名时回不回复'),
    M('global.passive_off', '全局被动关', '_cmd_global_passive', bind=(False,)),
    M('global.active_on', '全局主动开|主动搭话开', '_cmd_global_active', bind=(True,), section='全局', menu='admin',
      usage='全局主动开/关', summary='全局：群里没人叫我时，我会不会偶尔自己接话'),
    M('global.active_off', '全局主动关|主动搭话关', '_cmd_global_active', bind=(False,)),
    M('active.observe', '主动观察|搭话观察', '_cmd_active_observe', section='全局', menu='admin', summary='看主动搭话最近的判断记录'),
    M('active.shadow_on', '主动影子开|搭话影子开', '_cmd_active_shadow', bind=(True,), section='全局', menu='admin',
      usage='主动影子开/关', summary='影子模式：主动搭话照常判断但只记录、不真的发'),
    M('active.shadow_off', '主动影子关|搭话影子关', '_cmd_active_shadow', bind=(False,)),
    M('config.reload', '重载设定', '_cmd_reload', section='全局', menu='admin',
      summary='重新读取角色设定与配置文件'),
    M('config.set_key', '设置key', '_cmd_set_key', args=FREE, section='全局', menu='admin',
      usage='设置key <API Key>（仅私聊）', summary='给当前在用的渠道设置 API Key，立即生效（群里发等于公开密钥，所以只许私聊）'),

    # ---- 好感度 ----
    M('relation.enable', '关系系统开|好感度开', '_cmd_relation_admin_cmd', bind=('好感度开',), section='关系', menu='admin',
      usage='关系系统开/关', summary='全局开 / 关私聊好感度系统'),
    M('relation.disable', '关系系统关|好感度关', '_cmd_relation_admin_cmd', bind=('好感度关',)),
    M('relation.shadow_on', '关系影子开|好感度影子开', '_cmd_relation_admin_cmd', bind=('好感度影子开',), section='关系',
      menu='admin', usage='关系影子开/关', summary='影子模式：评审照跑但不生效，只记账'),
    M('relation.shadow_off', '关系影子关|好感度影子关', '_cmd_relation_admin_cmd', bind=('好感度影子关',)),
    M('relation.detail', '关系详情', '_cmd_relation_admin_cmd', args=FREE, bind=('关系详情',), section='关系', menu='admin',
      usage='关系详情 <QQ>', summary='看某人的好感详情'),
    M('relation.set', '关系设置', '_cmd_relation_admin_cmd', args=FREE, bind=('关系设置',), section='关系', menu='admin',
      usage='关系设置 <QQ> <0-5>', summary='把某人的关系阶段强制设为 0~5'),
    M('relation.reset', '关系重置', '_cmd_relation_admin_cmd', args=FREE, bind=('关系重置',), section='关系', menu='admin',
      usage='关系重置 <QQ>', summary='重置某人的关系（流水保留）'),

    # ---- 维护 ----
    M('rest.list', '静默列表', '_cmd_rest_list', section='维护', menu='admin',
      summary='看哪些会话处于「静默」（私聊退场是无限期的，只能手动放）'),
    M('rest.clear', '解除静默|解除本群静默', '_cmd_clear_rest', section='维护', menu='admin', usage='解除静默 [号码]',
      summary='解除当前会话（或指定号码）的静默'),
    M('rest.clear_any', '解除静默', '_cmd_clear_rest_any', args=FREE),
    M('ops.test_notify', '测试通知|通知测试', '_cmd_test_notify', section='维护', menu='admin',
      summary='给骰主发一条测试通知，确认通知渠道通畅'),
    M('ops.panel', '面板地址|歌伊面板|调试台', '_cmd_panel_url', section='维护', menu='admin',
      summary='给出网页调试台的地址'),
    M('image_understanding.on', '图片理解开', '_cmd_image_toggle', bind=(True,), section='维护', menu='admin',
      usage='图片理解开/关', summary='开＝群里发图我会看；关＝图片只留占位符，省 token'),
    M('image_understanding.off', '图片理解关', '_cmd_image_toggle', bind=(False,)),
    M('trigger.add', '添加触发词', '_cmd_trigger_add', args=FREE, section='维护', menu='admin', usage='添加/删除触发词 <词>',
      summary='增加 / 删除「叫我名字就会回」的触发词'),
    M('trigger.delete', '删除触发词', '_cmd_trigger_del', args=FREE),

    # ---- 表情包（旧叫法「立绘」保留为别名） ----
    M('emote.status', '表情包状态|立绘状态', '_cmd_emote_status', section='表情包', menu='admin',
      summary='看表情包开关、已加载数量、缺哪些图'),
    M('emote.on', '表情包开|开启表情包|开启立绘', '_cmd_emote_toggle', bind=(True,), section='表情包', menu='admin',
      usage='表情包开/关', summary='开 / 关我发表情包'),
    M('emote.off', '表情包关|关闭表情包|关闭立绘', '_cmd_emote_toggle', bind=(False,)),
    M('emote.load', '加载表情包|加载立绘', '_cmd_load_emotes', args=FREE, section='表情包', menu='admin',
      usage='加载表情包 <路径>', summary='从某个文件夹导入表情包图片'),
    M('emote.reload', '表情包重载|立绘重载', '_cmd_emote_reload', section='表情包', menu='admin',
      summary='重新读取表情包表（改了 emotes.json 或换了图之后用）'),

    # ---- 语音 ----
    M('voice.status', '语音状态|.voice status', '_cmd_voice_status', section='语音', menu='admin',
      summary='看伴生语音的开关与运行情况'),
    M('voice.test', '测试语音|.voice test', '_cmd_voice_test', args=OPTIONAL, deny_bare=True, section='语音', menu='admin',
      usage='测试语音 [情绪] [日文]', summary='合成一条测试语音发出来，确认语音能用'),
    M('voice.on', '语音开|开启语音', '_cmd_voice_toggle', bind=(True,), section='语音', menu='admin', usage='语音开/关',
      summary='开 / 关伴生日语原声语音'),
    M('voice.off', '语音关|关闭语音', '_cmd_voice_toggle', bind=(False,)),
    M('voice.reload', '语音重载', '_cmd_voice_reload', section='语音', menu='admin', summary='重新读取语音配置'),

    # ---- 作息 ----
    M('sleep.status', '休眠状态', '_cmd_sleep_status', section='作息', menu='admin', summary='看作息（休眠）开没开、时段、现在醒着还是睡着'),
    M('sleep.on', '休眠开', '_cmd_sleep_toggle', bind=(True,), section='作息', menu='admin', usage='休眠开/关',
      summary='开＝夜里按时段休眠（被叫会应一句说在休息）；关＝24 小时都在'),
    M('sleep.off', '休眠关', '_cmd_sleep_toggle', bind=(False,)),
    M('sleep.window', '休眠时间', '_cmd_sleep_window', args=ID, section='作息', menu='admin',
      usage='休眠时间 <HH:MM-HH:MM>', summary='设置休眠时段，可跨午夜，如「休眠时间 23:30-07:00」'),
    M('sleep.reset', '休眠重置', '_cmd_sleep_reset', section='作息', menu='admin',
      summary='清掉本会话的「已提示过在休息」记录，下次被叫我会再应一句'),

    # ---- 赞助 ----
    M('sponsor.list', '赞助名单', '_card_sponsors', card=True, section='赞助', menu='admin', summary='看赞助者名单与到期时间'),
    M('sponsor.add', '赞助加', '_cmd_sponsor_add', args=FREE, section='赞助', menu='admin',
      usage='赞助加 <QQ> [1/2] [月数]', summary='登记赞助者（档位 1/2，可带月数）'),
    M('sponsor.renew', '赞助续', '_cmd_sponsor_renew', args=FREE, section='赞助', menu='admin',
      usage='赞助续 <QQ> <±月数>', summary='给赞助者续期（负数＝减月数）'),
    M('sponsor.remove', '赞助删', '_cmd_sponsor_remove', args=FREE, section='赞助', menu='admin',
      usage='赞助删 <QQ>', summary='移除赞助者'),
)
