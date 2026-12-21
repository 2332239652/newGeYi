"""只解析、读取当前 OlivOS 消息中明确附上的单张图片。"""

from __future__ import annotations

from .images import IMAGE_CODE_RE, PARAM_RE, ImageContext


class MultipleAttachments(ValueError):
    """这条消息的图片数超过一张。"""


def has_attachment(raw_text: str) -> bool:
    return IMAGE_CODE_RE.search(raw_text or '') is not None


def current_attachment_ref(raw_text: str) -> str | None:
    """只认本消息的原生 CQ/OP 附件，不回看聊天、不读文字中出现的链接或路径。"""
    matches = IMAGE_CODE_RE.finditer(str(raw_text or ''))
    first = next(matches, None)
    if first is None:
        return None
    if next(matches, None) is not None:
        raise MultipleAttachments()
    refs = ImageContext.extract_refs(first.group())
    if not refs:
        raise ValueError('attachment_missing')
    ref = refs[0]
    # 直传 JPEG 的 base64 可用斜杠开头，必须保留方案前缀，避免被当成绝对路径。
    if any(value.strip() == 'base64://' + ref for _, value in PARAM_RE.findall(first.group(1))):
        return 'base64://' + ref
    return ref


def read_attachment_bytes(resolver: ImageContext, ref: str) -> bytes:
    """沿用普通 QQ 附件的域名、地址、缓存目录、体积与魔数校验。"""
    payload, _ = resolver._fetch(ref)
    return payload
