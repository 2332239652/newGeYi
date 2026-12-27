# -*- encoding: utf-8 -*-
"""生图任务的场景绑定：原空间、代次、设定卡、清空、遗忘与许可。

一张图从「想拍」到「真的发出去」要几十秒；期间用户可能切换篇章、清空上下文、
遗忘资料、改设定卡或关闭功能。这里只保存可比较的只读指纹，不存正文；
提交、开始生成和实际投递前都用 `matches` 复查，失配就取消并退额度。

空间规则：
- 日常（chat）：允许读日常内较早的对话（同属日常，切去剧情再回来仍是日常）；
- 剧情（story:*）：只读当前空间、当前代次的对话；无代次的旧剧情行不回灌，
  剧情状态改由账本与设定卡提供，防止把上一次进这篇的动作当成现在。
- 群聊：不读私聊关系与心情；带图的记录只有写明收件人的那一条才算请求者的上文。
"""

from __future__ import annotations

import hashlib
import logging
from contextlib import nullcontext
from threading import Lock

from ..memory import immersion, spaces, story_ledger

logger = logging.getLogger('newGeYi.image_scope')

GENERATION_KEY = 'scene.generation:'
FORGET_GROUP = 'global'
FORGET_SCOPES = ('session', FORGET_GROUP, 'impression', 'relationship')
IMAGE_MARK = '（给对方发了一张图'


def _transaction(store):
    return store.transaction() if hasattr(store, 'transaction') else nullcontext()


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def card_fingerprint(store, session_key: str, space_id: str) -> str:
    """设定卡内容指纹；卡被改、被删、被损坏都会变。空卡记为 ''。"""
    raw = str(store.get_setting(immersion.card_key(session_key, space_id)) or '')
    if not raw:
        return ''
    return hashlib.sha256(raw.encode('utf-8', 'replace')).hexdigest()


def _forget_generations(store, session_key: str, uid: str) -> dict:
    fn = getattr(store, 'forget_generation', None)
    if not callable(fn):
        return {}
    out = {}
    for name in FORGET_SCOPES:
        scope = session_key if name == 'session' else name
        try:
            out[name] = _int(fn(scope, uid))
        except Exception:  # noqa: BLE001 - 读不出就按 0，不因缺方法阻断配图
            logger.debug('读取遗忘代次失败', exc_info=True)
            out[name] = 0
    return out


def capture(store, session_key: str, uid: str, *, space_id: str | None = None,
            generation: int | None = None, permission: dict | None = None) -> dict:
    """冻结一份任务指纹。给出 frozen space/generation 时按原值记录（随后用 matches 判定是否已过期）。"""
    with _transaction(store):
        current_space = spaces.current_space(store, session_key)
        current_gen = _int(store.get_setting(GENERATION_KEY + session_key))
        space = current_space if not space_id else str(space_id)
        gen = current_gen if generation is None else int(generation)
        card = card_fingerprint(store, session_key, space)
        forget = _forget_generations(store, session_key, str(uid))
    scope = {'session_key': str(session_key), 'uid': str(uid), 'space_id': space,
             'generation': gen, 'card': card, 'forget': forget}
    if permission is not None:
        scope['permission'] = dict(permission)
    return scope


def matches(store, scope: dict | None, permission: dict | None = None) -> tuple[bool, str]:
    """复查：空间、代次、设定卡、本人遗忘代次，以及可选的许可快照。"""
    if not isinstance(scope, dict) or not scope.get('space_id'):
        return False, 'scope'
    session_key = str(scope.get('session_key') or '')
    uid = str(scope.get('uid') or '')
    try:
        with _transaction(store):
            current_space = spaces.current_space(store, session_key)
            current_gen = _int(store.get_setting(GENERATION_KEY + session_key))
            card = card_fingerprint(store, session_key, scope['space_id'])
            forget = _forget_generations(store, session_key, uid)
    except Exception:  # noqa: BLE001 - 读不出场景就宁可不发
        logger.debug('复查场景失败', exc_info=True)
        return False, 'read'
    if str(scope['space_id']) != current_space:
        return False, 'space'
    if _int(scope.get('generation')) != current_gen:
        return False, 'generation'
    if str(scope.get('card') or '') != card:
        return False, 'card'
    if dict(scope.get('forget') or {}) != forget:
        return False, 'forget'
    if permission is not None and dict(scope.get('permission') or {}) != dict(permission):
        return False, 'permission'
    return True, ''


def turn_visible(meta: dict, role: str, content: str, scope: dict, *, is_group: bool,
                 uid: str) -> bool:
    """一条 turn 能否作为这个任务的上文。"""
    meta = meta if isinstance(meta, dict) else {}
    space = str(meta.get('space_id') or 'chat')
    if space != str(scope.get('space_id')):
        return False
    if space != 'chat':
        row_gen = meta.get('space_generation')
        if row_gen is None:
            return _int(scope.get('generation')) == 0          # 旧剧情行只在未切代时兼容
        if _int(row_gen) != _int(scope.get('generation')):
            return False
    if is_group and role == 'assistant':
        recipient = str(meta.get('recipient_id') or '')
        if recipient and recipient != uid:
            return False
        if meta.get('image') and recipient != uid:
            return False
        if not recipient and str(content or '').startswith(IMAGE_MARK):
            return False                                     # 无收件人的旧图片记录不能算给这个人
    return True


def story_material(store, session_key: str, space_id: str, max_chars: int = 900) -> str:
    """剧情自拍的取材：当前设定卡 + 账本场景 + 最近旁白 + 摘要（不读旁白小纸条）。"""
    if not str(space_id or '').startswith('story:'):
        return ''
    parts = []
    try:
        fields = immersion.fields_of(immersion.get_card(store, session_key, space_id))
    except Exception:  # noqa: BLE001 - 卡读坏时不阻断，只少一份材料
        logger.debug('读取设定卡失败', exc_info=True)
        fields = {}
    labels = (('role', '对方角色'), ('scene', '故事场景'), ('relation', '剧情关系'), ('promise', '开场约定'))
    bits = [f'{label}：{fields[key]}' for key, label in labels if str(fields.get(key) or '').strip()]
    if bits:
        parts.append('【本篇设定】' + '；'.join(bits))
    try:
        ledger = story_ledger.get_ledger(store, session_key, space_id)
    except Exception:  # noqa: BLE001
        logger.debug('读取剧情账本失败', exc_info=True)
        ledger = None
    if ledger:
        scene = ledger.get('scene') or {}
        bits = [f'{label}{scene[key]}' for key, label in
                (('place', '地点：'), ('time', '时间：'), ('present', '在场：'))
                if str(scene.get(key) or '').strip()]
        if bits:
            parts.append('【剧情当前场景】' + '；'.join(bits))
        narrations = ledger.get('narrations') or []
        if narrations:
            last = narrations[-1]
            text = last.get('text') if isinstance(last, dict) else last
            if str(text or '').strip():
                parts.append('【刚发生的旁白】' + str(text).strip())
        summary = str(ledger.get('summary') or '').strip()
        if summary:
            parts.append('【故事至今】' + summary)
    text = '\n'.join(parts)
    if len(text) > max_chars:
        text = text[:max_chars].rstrip('，,、；;。 ') + '…'
    return text


def save_delivery(store, scope, content, metadata):
    with _transaction(store):
        if not matches(store, scope)[0]:
            return False
        store.add_turn(scope['session_key'], 'assistant', content, metadata=metadata)
        return True


class PendingOutfits:
    """显式换装的等待：每个发送者每个会话各领一次，并绑定发出指令时的场景。"""

    def __init__(self):
        self._lock = Lock()
        self._waiting = {}

    @staticmethod
    def _key(msg):
        return msg.session, str(msg.sender_id)

    def remember(self, msg, scene: str, now: float, wait_seconds: float, scope: dict) -> None:
        with self._lock:
            self._waiting = {k: v for k, v in self._waiting.items() if v[0] > now}
            self._waiting[self._key(msg)] = (
                now + wait_seconds, msg.arrival_seq, scene, dict(scope),
            )

    def take(self, msg, now: float, store) -> str | None:
        with self._lock:
            key = self._key(msg)
            item = self._waiting.get(key)
            if item is None or (msg.arrival_seq and msg.arrival_seq <= item[1]):
                return None
            del self._waiting[key]
        if item[0] <= now:
            return None
        if not matches(store, item[3])[0]:
            return None
        return item[2]

    def cancel(self, msg) -> bool:
        with self._lock:
            return self._waiting.pop(self._key(msg), None) is not None

    def clear(self) -> None:
        with self._lock:
            self._waiting.clear()
