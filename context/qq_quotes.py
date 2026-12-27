"""按会话和真实 QQ 消息编号解析一层引用，仅供当前轮模型理解。"""
from __future__ import annotations

import re
import threading
from collections import OrderedDict
from dataclasses import dataclass

import requests

from ..presentation.renderer import op_codes_to_plain

_REPLY = re.compile(r'\[(?:CQ|OP):reply,(?:[^,\]]+,)*?id=(-?\d{1,20})(?:,|\])')


@dataclass(frozen=True)
class Quote:
    sender_id: str
    sender_name: str
    text: str
    refs: tuple
    ts: float


def _segments(data):
    message = data.get('message')
    if isinstance(message, str) and message:
        return message
    if not isinstance(message, list):
        return data.get('raw_message') or ''
    parts = []
    for part in message:
        kind, fields = part['type'], part['data']
        if kind == 'text':
            parts.append(str(fields['text']).replace('[CQ:', '［CQ:').replace('[OP:', '［OP:'))
        elif kind == 'image':
            url = str(fields.get('url') or fields.get('file') or '')
            parts.append('[CQ:image,url=' + url.replace(']', '%5D') + ']')
        elif kind in ('face', 'record', 'video', 'file', 'reply'):
            parts.append('[CQ:' + kind + ']')
        elif kind == 'at':
            parts.append('@某用户')
    return ''.join(parts)


def onebot(msg, action, payload):
    """只访问当前适配器，禁止重定向和环境代理。"""
    post = getattr(getattr(msg.event, 'bot_info', None), 'post_info', None)
    if not post or msg.session.sdk != 'onebot' or msg.session.platform != 'qq':
        return None
    try:
        host = post.host.rstrip('/')
        if not host.startswith(('http://', 'https://')):
            return None
        with requests.Session() as http:
            http.trust_env = False
            headers = {'Authorization': f'Bearer {post.access_token}'} if post.access_token else {}
            response = http.post(f'{host}:{int(post.port)}/{action}', json=payload,
                                 headers=headers, timeout=(0.5, 1.5), allow_redirects=False)
            response.raise_for_status()
            result = response.json()
        return result if isinstance(result, dict) and result.get('retcode') == 0 else None
    except (requests.RequestException, ValueError, TypeError, AttributeError, OverflowError):
        return None


def _visit(msg):
    return (getattr(msg, 'memory_space_id', '') or 'chat', getattr(msg, 'space_generation', 0))


def lookup(msg, ident, extract):
    # OlivOS 的 get_msg 包装会丢弃群号。直接向当前账号的 OneBot 查询并校验会话。
    try:
        result = onebot(msg, 'get_msg', {'message_id': int(ident)})
        if not result:
            return None
        data = result['data']
        if str(data['message_id']) != ident:
            return None
        sender = data['sender']
        uid = str(sender['user_id'])
        bot = str((getattr(msg.event, 'base_info', None) or {}).get('self_id') or '')
        if msg.is_group:
            if str(data.get('group_id')) != msg.session.target_id:
                return None
        elif (data.get('message_type') != 'private' or data.get('group_id')
              or (uid if uid != bot else str(data.get('target_id'))) != msg.session.target_id):
            return None
        raw = _segments(data)
        name = sender.get('card') or sender.get('nickname') or '群友'
        return Quote('assistant' if uid == bot else uid, str(name)[:64], op_codes_to_plain(raw)[:600],
                     tuple(extract(raw)[:10]), float(data.get('time') or 0))
    except (requests.RequestException, ValueError, TypeError, AttributeError, KeyError, OverflowError):
        return None


class QuoteCache:
    def __init__(self):
        self.rows = OrderedDict()
        self.lock = threading.Lock()
        self.ref_size = 0

    def _drop(self, key):
        _, _, quote = self.rows.pop(key)
        self.ref_size -= sum(map(len, quote.refs))

    def remember(self, msg, refs, now):
        ident = getattr(msg, 'message_id', '')
        if not ident or str(ident) in ('0', '-'):
            return
        key = (msg.session.as_text(), str(ident))
        quote = Quote(str(msg.sender_id), str(msg.sender_name)[:64], msg.text[:600],
                      tuple(refs[:10]), now)
        with self.lock:
            if key in self.rows:
                self._drop(key)
            self.ref_size += sum(map(len, quote.refs))
            self.rows[key] = (msg.memory_space_id, msg.space_generation, quote)
            while len(self.rows) > 2048 or self.ref_size > 32 * 1024 * 1024:
                self._drop(next(iter(self.rows)))

    def clear(self, session):
        with self.lock:
            for key in [k for k in self.rows if k[0] == session]:
                self._drop(key)

    def find(self, msg, ident):
        with self.lock:
            row = self.rows.get((msg.session.as_text(), ident))
        if row is None:
            return False, None
        return True, row[2] if row[:2] == (msg.memory_space_id, msg.space_generation) else None

    def resolve(self, msg, extract):
        quotes = []
        attempts = 0
        for part in getattr(msg, 'coalesced_messages', ()) or (msg,):
            match = _REPLY.search(part.raw_text or '')
            if not match:
                continue
            ident = match[1]
            # OlivOS 会把数组里的纯文字拼进 CQ 字符串，手打的伪引用不能触发原文查询。
            packet = getattr(getattr(part.event, 'sdk_event', None), 'json', None)
            segments = packet.get('message') if isinstance(packet, dict) else None
            if isinstance(segments, list) and not any(
                isinstance(seg, dict) and seg.get('type') == 'reply' and isinstance(seg.get('data'), dict)
                and str(seg['data'].get('id')) == ident for seg in segments
            ):
                quotes.append(None)
                continue
            found, quote = self.find(part, ident)
            # OneBot 没有本地篇章和代次。清空/切换之后只能接受已验证出处的缓存引用。
            unbroken = not part.space_generation and (part.memory_space_id or 'chat') == 'chat'
            if not found and unbroken and attempts < 2:
                attempts += 1
                quote = lookup(part, ident, extract)
            quotes.append(quote)
        return quotes
