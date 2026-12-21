"""Personal chat-model preference for active QQ sponsors."""

from dataclasses import replace

from .sponsors import is_sponsor


def eligible(config, msg):
    return msg.session.platform == 'qq' and is_sponsor(config, msg.sender_id)


def _key(msg):
    return f'sponsor.chat_model:{msg.session.bot_hash}:{msg.sender_id}'


def with_preference(runtime, msg, req, kind):
    if kind not in ('chat', 'passive') or not eligible(runtime.config, msg):
        return req
    choice = runtime.store.get_setting(_key(msg), '')
    return replace(req, preferred_provider=choice) if choice else req


def command(runtime, msg, arg=''):
    if not eligible(runtime.config, msg):
        return '当前只有有效赞助者可以设置自己的聊天模型。'

    options = runtime.gateway.personal_model_catalog()
    values = dict(options)
    key = _key(msg)
    arg = arg.strip()
    if arg in ('默认', '重置', '自动'):
        runtime.store.set_setting(key, '')
        return '已恢复跟随歌伊的默认模型。'
    if not arg:
        name = runtime.store.get_setting(key, '')
        chosen = values.get(name)
        current = f'{chosen}（{name}）' if chosen else '跟随默认'
        listing = '\n'.join(f'{i}. {model}（{name}）' for i, (name, model) in enumerate(options, 1))
        return (f'我的聊天模型：{current}\n'
                f'{listing or "暂无可选模型"}\n'
                '使用「歌伊模型 编号」选择，或「歌伊模型 默认」恢复。')

    name = arg
    if arg.isascii() and arg.isdecimal() and len(arg) <= 4:
        index = int(arg) - 1
        name = options[index][0] if 0 <= index < len(options) else ''
    if name not in values:
        return '没有这个可选模型。发「歌伊模型」查看列表。'
    runtime.store.set_setting(key, name)
    return f'以后回复你的消息时优先用 {values[name]}（{name}）。不可用时跟随默认。'
