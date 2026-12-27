"""私聊入库早于生成，用当前消息的编号截断排队期间新增的历史。"""

from ..models import IncomingMessage


def recent_for_message(store, msg: IncomingMessage, limit: int) -> list[dict]:
    """先限定本轮上界再取最近几条，否则后来的消息会把前文挤出窗口。"""
    row_id = getattr(msg, 'history_row_id', 0)
    space = getattr(msg, 'memory_space_id', '')
    # 旧版 turns 每会话最多留 200 行。先在这批原文里分篇，再限制本次阅读量。
    kwargs = {'through_id': row_id} if row_id else {}
    rows = store.recent_turns(msg.session.as_text(), limit=max(limit, 200) if space else limit, **kwargs)
    if not space:
        return rows
    return [r for r in rows if ((r.get('metadata') or {}).get('space_id') or 'chat') == space][-limit:] if limit else []


def through_current(rows: list[dict], msg: IncomingMessage) -> list[dict]:
    """保留到本轮为止，交给调用方按原规则剥离本轮。旧记录无编号时仍按文本处理。"""
    message_id = str(getattr(msg, 'message_id', '') or '')
    if not message_id or not getattr(msg, 'history_pre_recorded', False):
        return rows
    for index in range(len(rows) - 1, -1, -1):
        row = rows[index]
        if row.get('role') != 'user' or str(row.get('sender_id')) != str(msg.sender_id):
            continue
        metadata = row.get('metadata') or {}
        if str(metadata.get('message_id') or '') == message_id and row.get('content') == msg.text:
            return rows[:index + 1]
    return rows
