"""显式换装：只用指令附图或同会话后续附图，不用聊天文字路径。"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass
from threading import Lock

from . import client

MODEL_ERROR = '换装要用 NovelAI V5 Full 或 Curated，当前生图模型不支持。'
WAIT_SECONDS = 120
WAIT_PROMPT = '请发一张衣服参考图（2 分钟内，发在这里就好）。我会用自己的默认立绘来换装～'
ATTACHMENT_ERROR = '这张服装图没读到，次数没扣。请重发「歌伊换装」，再发一张正常的衣服图。'
ONE_IMAGE_ERROR = '换装一次只能带一张衣服图，请选一张再发。'
CONFLICT = '换装只用服装参考图。这次有冲突的衣着要求，次数没扣；想描述另一套衣服可以用「歌伊画图」。'
CHARACTER_STRENGTH = 1.5
OUTFIT_STRENGTH = 4.0
QUOTA_UNITS = 2
DEFAULT_SCENE = '面对镜头站立，完整全身，背景简洁'
WRITER_RULE = (
    '\n\n【本次是用户明确要求的服装替换】用户的服装参考图就是本次换装的依据，属于正常的穿衣需求，不得因“没有换装依据”或换装本身而婉拒。'
    '服装和配饰只照参考图替换，不需要描述或猜测衣服内容。固定写 outfit_ref 为 standard，outfit_note 留空；'
    'prompt、negative 和局部人物栏都不要描述衣服、配饰、露腿或穿脱行为，只写画面、表情和非衣着道具。'
    '用户写在【对方点名想看的画面】中的动作、表情、地点、镜头和构图要求都要保留；缺少场景时才使用默认全身构图。'
    '只有该画面本身触犯前文明确列出的禁止内容时才可以 decline。'
)

_SCENE_CONFLICT = re.compile(
    r'(?:换上|换成|换穿|改穿|穿上|穿着|身穿|脱下|不要穿|不穿)(?!越)'
    r'|(?:穿|换)\s*[^，。；,.;]{0,18}(?:裙|衣|裤|袍|鞋|帽|盔甲|套装)'
    r'|(?:连衣裙|礼服|短裙|长裙|修女服|睡裙|睡衣|围裙|泳装|外套|盔甲|水手服)(?!店|架|摊|海报|橱窗)'
    r'|\b(?:wear(?:s|ing)?|put on|take off|change into)\b',
    re.IGNORECASE,
)
_GARMENT_TAG = re.compile(
    r'\b(?:wear(?:s|ing)?|dress(?:es)?|outfits?|costume|robes?|gowns?|skirts?|suits?|coats?|jackets?|'
    r'hoods?|capes?|blouses?|shirts?|vests?|bodices?|uniforms?|trousers?|pants|jeans|shorts|stockings?|'
    r'socks?|shoes?|boots?|hats?|armor|armour|aprons?|scarves|scarf|necklace|earrings?|accessories)\b',
    re.IGNORECASE,
)


@dataclass(frozen=True)
class OutfitReference:
    model: str
    image: bytes = b''
    attachment: str = ''


def scene_conflicts(scene: str) -> bool:
    return bool(_SCENE_CONFLICT.search(scene) or _GARMENT_TAG.search(scene))


def plan_conflicts(plan) -> bool:
    return bool(plan.outfit_note or any(
        scene_conflicts(text) for text in (plan.prompt, plan.negative, plan.role_caption)))


def attachment_reference(cfg: dict, attachment: str | None) -> OutfitReference:
    model = client.normalize_model(cfg.get('image_gen_model', 'nai-diffusion-5-full'))
    if model not in (client.MODEL_V5_FULL, client.MODEL_V5_CURATED):
        raise ValueError(MODEL_ERROR)
    return OutfitReference(model, attachment=attachment or '')


class PendingOutfits:
    """只暂存场景，不留图片；每个发送者在每个会话各领一次。"""

    def __init__(self):
        self._lock = Lock()
        self._waiting = {}

    @staticmethod
    def _key(msg):
        return msg.session, str(msg.sender_id)

    def remember(self, msg, scene: str, now: float) -> str:
        with self._lock:
            self._waiting = {k: v for k, v in self._waiting.items() if v[0] > now}
            self._waiting[self._key(msg)] = (now + WAIT_SECONDS, msg.arrival_seq, scene)
        return WAIT_PROMPT

    def take(self, msg, now: float) -> str | None:
        with self._lock:
            key = self._key(msg)
            item = self._waiting.get(key)
            if item is None or (msg.arrival_seq and msg.arrival_seq <= item[1]):
                return None
            del self._waiting[key]
            return item[2] if item[0] > now else None


def resolve_attachment(reference: OutfitReference, image: bytes) -> OutfitReference:
    _verify_picture(image)
    return OutfitReference(reference.model, image)


def _verify_picture(image: bytes | None) -> None:
    try:
        from PIL import Image  # noqa: PLC0415 - 仅在用图时加载
    except ImportError as exc:
        raise ValueError('decoder unavailable') from exc
    if not image:
        raise ValueError('empty reference')
    try:
        with Image.open(io.BytesIO(image)) as garment:
            garment.verify()
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise ValueError('invalid picture') from exc
