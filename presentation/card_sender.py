# -*- encoding: utf-8 -*-
"""把卡片发出去：能画图就发图，否则（任何原因）发文字。**指令不能因为画图而失灵。**

退回文字的情形：骰主关了 `card_image_enabled`、用户要文字版（「渠道状态 文字」）、没装 Pillow / 缺字体、
画图或落盘报错、图片被适配器拒绝。每种都只记日志，不打扰用户。

发图用 CQ 码（`[CQ:image,file=file:///…]`）而不是 OP 码——原因见 presentation/renderer.py 开头：
只有 CQ 码在两种消息模式下都能被 onebot SDK 解析成图片，发 OP 码在 olivos_string 下会把代码原样显示在群里。
"""

from __future__ import annotations

import logging
import secrets
import time
from pathlib import Path

from ..config import get_state_dir
from . import card_renderer
from .cards import Card
from .renderer import SEND_IMAGE, escape_message_text, outbound_actions, safe_outbound_text

logger = logging.getLogger('newGeYi.card')

OUT_DIRNAME = 'cards_out'
KEEP_SECONDS = 600           # 发出去的图片文件保留 10 分钟（适配器读取文件有延迟，给足余量），之后清掉
KEEP_FILES = 80
_warned_unavailable = False


def _save(pages: list[bytes]) -> list[Path]:
    out_dir = get_state_dir() / OUT_DIRNAME
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for index, data in enumerate(pages, 1):
        suffix = 'gif' if data.startswith((b'GIF87a', b'GIF89a')) else 'png'
        path = out_dir / f'card_{int(time.time())}_{secrets.token_hex(3)}_{index}.{suffix}'
        path.write_bytes(data)
        paths.append(path)
    _cleanup(out_dir)
    return paths


def _cleanup(out_dir: Path) -> None:
    cutoff = time.time() - KEEP_SECONDS
    files = []
    for path in out_dir.glob('card_*.*'):
        if path.suffix not in ('.png', '.gif'):
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if mtime < cutoff:
            try:
                path.unlink()
            except OSError:
                pass
        else:
            files.append((mtime, path))
    files.sort()
    excess = files[:-KEEP_FILES] if len(files) > KEEP_FILES else []
    for _, path in excess:
        try:
            path.unlink()
        except OSError:
            pass


def send_card(runtime, msg, card: Card, *, plain: bool = False, name: str = '') -> bool:
    """发送卡片，返回是否以图片形式发出。"""
    global _warned_unavailable

    def fallback():
        result = runtime.reply(msg, outbound_actions(safe_outbound_text(card.to_text())))
        if card.on_delivery:
            card.on_delivery(getattr(result, 'accepted', result is not False))
        return False

    if plain or not runtime.config.get('card_image_enabled', True):
        return fallback()
    hint = '（内容较多，只显示前几页，发「%s 文字」看完整文字版）' % name if name else ''
    try:
        paths = _save(card_renderer.render(card, more_hint=hint))
    except card_renderer.CardUnavailable as exc:
        if not _warned_unavailable:                        # 环境问题只提示一次，别刷日志
            logger.warning('卡片无法渲染成图片，退回文字：%s', exc)
            _warned_unavailable = True
        return fallback()
    except Exception:  # noqa: BLE001 - 画图出任何问题都不能让指令失灵
        logger.exception('卡片渲染失败，退回文字：%s', card.title)
        return fallback()
    for index, path in enumerate(paths):
        outcome = runtime.reply(msg, outbound_actions(
            SEND_IMAGE % escape_message_text(f'file:///{path.resolve()}', parameter=True)))
        if not getattr(outcome, 'accepted', outcome is not False):
            logger.warning('卡片图片被适配器拒绝，退回文字：%s | %s', card.title, getattr(outcome, 'error', ''))
            if index == 0:                                  # 第一张就没发出去：整张改发文字；已发出去的页不重复
                return fallback()
            break
    if card.on_delivery:
        card.on_delivery(True)
    return True
