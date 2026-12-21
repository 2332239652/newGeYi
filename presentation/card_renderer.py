# -*- encoding: utf-8 -*-
"""卡片渲染：把 `cards.Card` 画成 PNG（风格「圣典」：象牙白底 + 黑金标题带 + 金线卡片）。

只依赖 Pillow 和 Windows 自带字体；两者缺任何一个都抛 `CardUnavailable`，调用方据此退回文字。

**字体回退是关键**：微软雅黑缺 ✅ ⚠ 🔕 📸 ❌ ♥ 等符号，直接画会变方块（HunterSupply 因此干脆禁用 emoji）。
这里逐字符判断，雅黑没有的字符回退到 `seguiemj`（彩色 emoji）或 `seguisym`（单色符号），2026-11-25 实测可全部覆盖。

排版：宽 720px；内容超过一页高度时按分区边界分页（超长分区按条目拆开并标「续」），每页重复标题带。
"""

from __future__ import annotations

import io
import os
import re
import threading
from functools import lru_cache

from .cards import Card, Entry, Section

W = 720
MARGIN = 22
MAX_PAGE_H = 1500          # 单页最高像素；超过就分页
MAX_PAGES = 4              # 最多出几页，再多的内容让用户要文字版
HEAD_H = 100

FONT_DIRS = (os.environ.get('GEYI_FONT_DIR', ''), 'C:/Windows/Fonts/', '/usr/share/fonts/')
FONT_BODY = ('msyh.ttc', 'msjh.ttc', 'simhei.ttf')
FONT_BOLD = ('msyhbd.ttc', 'msjhbd.ttc', 'simhei.ttf')
FONT_TITLE = ('simkai.ttf', 'msyhbd.ttc', 'simhei.ttf')
FONT_SYMBOL = ('seguisym.ttf',)
FONT_EMOJI = ('seguiemj.ttf',)

# 配色：圣典（象牙白 + 黑金）
BG = (250, 247, 240)
TEXT = (28, 26, 28)
MUTED = (122, 114, 100)
GOLD = (176, 138, 58)
OK = (46, 116, 88)
BAD = (150, 40, 52)
CARD_FILL = (255, 253, 248)
CARD_BORDER = (214, 190, 130)
DIVIDER = (232, 220, 190)
HEAD_FILL = (26, 24, 28)
HEAD_TEXT = (244, 232, 200)
HEAD_SUB = (190, 170, 120)
TONE_COLOR = {'': TEXT, 'ok': OK, 'bad': BAD, 'warn': GOLD, 'muted': MUTED}

_lock = threading.Lock()
_TOKEN = re.compile(r'[A-Za-z0-9_.%:/+#@$-]+|\s+|.', re.S)


class CardUnavailable(Exception):
    """画不了（没装 Pillow / 找不到字体）。调用方应退回文字。"""


def _pil():
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError as exc:  # noqa: PLC0415
        raise CardUnavailable('未安装 Pillow') from exc
    return Image, ImageDraw, ImageFont


def _find(names) -> str | None:
    for directory in FONT_DIRS:
        if not directory:
            continue
        for name in names:
            path = os.path.join(directory, name)
            if os.path.isfile(path):
                return path
    return None


@lru_cache(maxsize=64)
def _font(kind: str, size: int):
    _, _, image_font = _pil()
    names = {'body': FONT_BODY, 'bold': FONT_BOLD, 'title': FONT_TITLE, 'sym': FONT_SYMBOL, 'emoji': FONT_EMOJI}[kind]
    path = _find(names)
    if path is None:
        if kind in ('sym', 'emoji'):
            return None                                   # 符号字体缺了不致命，只是缺字会显示成方块
        raise CardUnavailable('找不到中文字体（%s）' % '/'.join(names))
    try:
        return image_font.truetype(path, size)
    except OSError as exc:
        if kind in ('sym', 'emoji'):
            return None
        raise CardUnavailable('字体无法加载：%s' % path) from exc


@lru_cache(maxsize=4096)
def _covers(kind: str, size: int, ch: str) -> bool:
    font = _font(kind, size)
    if font is None:
        return False
    mask, missing = font.getmask(ch), font.getmask('\U0010ffff')
    return mask.size != missing.size or bytes(mask) != bytes(missing)


def available() -> bool:
    try:
        _font('body', 14)
        _font('bold', 14)
        return True
    except CardUnavailable:
        return False


@lru_cache(maxsize=16384)
def _pick(kind: str, size: int, ch: str):
    """这个字符该用哪个字体画：(字体, 是否彩色 emoji)。主字体没有的依次回退到 emoji / 符号字体。"""
    if ch.isascii() or _covers(kind, size, ch):
        return _font(kind, size), False
    if ord(ch) >= 0x2300 and _covers('emoji', size, ch):
        return _font('emoji', size), True
    if _covers('sym', size, ch):
        return _font('sym', size), False
    return _font(kind, size), False


@lru_cache(maxsize=16384)
def _char_w(kind: str, size: int, ch: str) -> float:
    return _pick(kind, size, ch)[0].getlength(ch)


def _runs(text: str, size: int, kind: str):
    """按字符拆成连续片段：[(文字, 字体, 是否彩色 emoji)]。"""
    out = []
    for ch in text:
        font, color = _pick(kind, size, ch)
        if out and out[-1][1] is font:
            out[-1][0] += ch
        else:
            out.append([ch, font, color])
    return out


class _Ctx:
    def __init__(self):
        image, draw, _ = _pil()
        self.image = image
        self.draw_mod = draw
        self.probe = draw.Draw(image.new('RGB', (8, 8)))

    def width(self, text: str, size: int, kind: str = 'body') -> float:
        return sum(_char_w(kind, size, ch) for ch in text)

    def wrap(self, text: str, size: int, max_w: float, kind: str = 'body') -> list[str]:
        """自动换行。连续的英文字母/数字/符号（如 37.2%、gemini-3.8）当作一个词，不会从中间折断。"""
        lines = []
        for para in str(text).split('\n'):
            cur, cur_w = '', 0.0
            for token in _TOKEN.findall(para):
                token_w = self.width(token, size, kind)
                if cur and cur_w + token_w > max_w:
                    lines.append(cur.rstrip())
                    cur, cur_w = '', 0.0
                    token = token.lstrip()
                    token_w = self.width(token, size, kind)
                if token_w > max_w:                       # 单个词就比一行还宽：只好逐字折
                    for ch in token:
                        ch_w = _char_w(kind, size, ch)
                        if cur and cur_w + ch_w > max_w:
                            lines.append(cur)
                            cur, cur_w = '', 0.0
                        cur += ch
                        cur_w += ch_w
                else:
                    cur += token
                    cur_w += token_w
            lines.append(cur.rstrip())
        return lines or ['']

    def fit(self, text: str, size: int, max_w: float, kind: str = 'body') -> str:
        if self.width(text, size, kind) <= max_w:
            return text
        while text and self.width(text + '…', size, kind) > max_w:
            text = text[:-1]
        return text + '…'


def _draw_text(d, xy, text: str, size: int, fill, kind: str = 'body') -> float:
    x, y = xy
    for chunk, font, color in _runs(text, size, kind):
        d.text((x, y), chunk, font=font, fill=fill, embedded_color=color)
        x += d.textlength(chunk, font=font)
    return x


# ---------------------------------------------------------------- 各块的高度与绘制
ROW_H = 34
ENTRY_H = 34
LINE_H = 26
BODY_W = W - 2 * MARGIN - 36         # 卡片内可用宽度


def _kv_lines(ctx: _Ctx, row) -> list[str]:
    return ctx.wrap(row.value, 14, W - 2 * MARGIN - 200 - 18, 'bold')


def _entry_tabular(entry: Entry) -> bool:
    """单行表格式（渠道、名单）：有副标题/小字/标签/行尾说明之一，且没有正文。"""
    return bool(entry.subtitle or entry.meta or entry.badges or entry.aside) and not entry.body


def _entry_lines(ctx: _Ctx, entry: Entry) -> list[str]:
    left = 58 if entry.left else 40
    size = 12 if entry.title else 13
    return ctx.wrap(entry.body, size, W - MARGIN - 18 - left) if entry.body else []


def _entry_height(ctx: _Ctx, entry: Entry) -> int:
    if _entry_tabular(entry):
        return ENTRY_H
    if not entry.title:                                 # 纯正文条目（记忆事实）：正文色、字号稍大
        return 12 + len(_entry_lines(ctx, entry)) * 21
    if not entry.body:                                  # 只有标题（紧凑菜单）：行高收紧
        return 30
    return 26 + len(_entry_lines(ctx, entry)) * 19 + 10


def _section_body_height(ctx: _Ctx, sec: Section) -> int:
    h = 0
    if sec.rows:
        h += sum(max(1, len(_kv_lines(ctx, r))) * 22 + 12 for r in sec.rows) + 8
    if sec.entries:
        h += sum(_entry_height(ctx, e) for e in sec.entries) + 8
    return h


def _section_height(ctx: _Ctx, sec: Section) -> int:
    h = 30 if sec.title else 4
    if sec.note:
        h += 22
    h += _section_body_height(ctx, sec)
    if (sec.rows or sec.entries) and (sec.lines or sec.paragraph):
        h += 8
    if sec.lines:
        h += len(sec.lines) * LINE_H + 4
    if sec.paragraph:
        h += len(ctx.wrap(sec.paragraph, 13, W - 2 * MARGIN - 8)) * 22 + 6
    return h + 14


def _row_cost(ctx: _Ctx, row) -> int:
    return max(1, len(_kv_lines(ctx, row))) * 22 + 12


def _split_section(ctx: _Ctx, sec: Section, room: int) -> tuple[Section, Section | None]:
    """把放不下的分区拆成「放得下的前半」和「续」。只在条目/键值行/文字行之间拆，保证前半至少放一项。"""
    head = Section(title=sec.title, note=sec.note)
    rest = Section(title=(sec.title + '（续）') if sec.title else '')
    used = (30 if sec.title else 4) + (22 if sec.note else 0) + 14
    overflow = False
    for attr, cost in (('rows', lambda r: _row_cost(ctx, r)), ('entries', lambda e: _entry_height(ctx, e)),
                       ('lines', lambda _line: LINE_H)):
        for item in getattr(sec, attr):
            placed_any = bool(head.rows or head.entries or head.lines)
            if overflow or (placed_any and used + cost(item) > room):
                overflow = True
                getattr(rest, attr).append(item)
            else:
                getattr(head, attr).append(item)
                used += cost(item)
    if overflow:
        rest.paragraph = sec.paragraph
        return head, rest
    head.paragraph = sec.paragraph
    return head, None


def _paginate(ctx: _Ctx, card: Card) -> list[list[Section]]:
    room_total = MAX_PAGE_H - HEAD_H - 70
    pages: list[list[Section]] = []
    cur: list[Section] = []
    used = 0
    queue = list(card.sections)
    while queue:
        sec = queue.pop(0)
        h = _section_height(ctx, sec)
        if used + h <= room_total:
            cur.append(sec)
            used += h
            continue
        avail = room_total - used
        if cur and (h <= room_total or avail < 160):     # 另起一页能放下，或者本页剩的地方太少
            pages.append(cur)
            cur, used = [], 0
            queue.insert(0, sec)
            continue
        head, rest = _split_section(ctx, sec, avail)     # 单个分区就比一页还高：在条目之间拆开
        cur.append(head)
        pages.append(cur)
        cur, used = [], 0
        if rest is not None:
            queue.insert(0, rest)
    if cur or not pages:
        pages.append(cur)
    return pages


def _card_box(d, box):
    d.rounded_rectangle(box, radius=4, fill=CARD_FILL, outline=CARD_BORDER)


def _pill(d, ctx: _Ctx, x: int, y: int, label: str, tone: str) -> int:
    color = TONE_COLOR.get(tone, TEXT) if tone else GOLD
    width = int(ctx.width(label, 12, 'bold')) + 18
    soft = tuple(int(c * 0.18 + b * 0.82) for c, b in zip(color, CARD_FILL, strict=True))
    d.rounded_rectangle([x, y, x + width, y + 22], radius=11, fill=soft)
    _draw_text(d, (x + 9, y + 3), label, 12, color, 'bold')
    return width


def _draw_section(d, ctx: _Ctx, y: int, sec: Section) -> int:
    if sec.title:
        _draw_text(d, (28, y), sec.title, 15, GOLD, 'title')
        d.rectangle([28, y + 26, 28 + int(ctx.width(sec.title, 15, 'title')) + 6, y + 27], fill=GOLD)
        y += 30
    else:
        y += 4
    if sec.note:
        _draw_text(d, (30, y - 2), ctx.fit(sec.note, 12, W - 60), 12, MUTED)
        y += 22
    if sec.rows:
        h = sum(max(1, len(_kv_lines(ctx, r))) * 22 + 12 for r in sec.rows) + 8
        _card_box(d, [MARGIN, y, W - MARGIN, y + h])
        yy = y + 4
        for i, row in enumerate(sec.rows):
            lines = _kv_lines(ctx, row)
            if i:
                d.line([34, yy, W - 34, yy], fill=DIVIDER)
            _draw_text(d, (36, yy + 8), row.label, 14, MUTED)
            for j, line in enumerate(lines):
                _draw_text(d, (200, yy + 8 + j * 22), line, 14, TONE_COLOR.get(row.tone, TEXT), 'bold')
            yy += max(1, len(lines)) * 22 + 12
        y += h
    if sec.entries:
        h = sum(_entry_height(ctx, e) for e in sec.entries) + 8
        _card_box(d, [MARGIN, y, W - MARGIN, y + h])
        yy = y + 4
        for i, entry in enumerate(sec.entries):
            if i:
                d.line([34, yy, W - 34, yy], fill=DIVIDER)
            yy = _draw_entry(d, ctx, yy, entry)
        y += h
    if (sec.rows or sec.entries) and (sec.lines or sec.paragraph):
        y += 8
    for line in sec.lines:
        _draw_text(d, (30, y), ctx.fit(line, 13, W - 60), 13, TEXT)
        y += LINE_H
    if sec.lines:
        y += 4
    if sec.paragraph:
        for line in ctx.wrap(sec.paragraph, 13, W - 2 * MARGIN - 8):
            _draw_text(d, (30, y), line, 13, TEXT)
            y += 22
        y += 6
    return y + 14


def _draw_entry(d, ctx: _Ctx, y: int, entry: Entry) -> int:
    left = 58 if entry.left else 40
    if entry.left:
        _draw_text(d, (36, y + 7), entry.left, 14, MUTED)
    if _entry_tabular(entry):
        columns = bool(entry.subtitle or entry.meta or entry.badges)   # 只有「名字 + 说明」时名字列放宽
        _draw_text(d, (left, y + 6), ctx.fit(entry.title, 14, 150 if columns else 280, 'bold'), 14, TEXT, 'bold')
        if entry.subtitle:
            _draw_text(d, (214, y + 9), ctx.fit(entry.subtitle, 12, 165), 12, MUTED)
        if entry.meta:
            _draw_text(d, (388, y + 9), ctx.fit(entry.meta, 12, 60), 12, MUTED)
        x = 456 if columns else 350
        for label, tone in entry.badges:
            x += _pill(d, ctx, x, y + 6, label, tone) + 6
        if entry.aside:
            _draw_text(d, (x + 2, y + 9), ctx.fit(entry.aside, 12, W - MARGIN - 14 - x), 12,
                       TONE_COLOR.get(entry.aside_tone, MUTED))
        return y + ENTRY_H
    lines = _entry_lines(ctx, entry)
    if not entry.title:                                 # 纯正文条目
        for j, line in enumerate(lines):
            _draw_text(d, (left, y + 6 + j * 21), line, 13, TEXT)
        return y + 12 + len(lines) * 21
    _draw_text(d, (left, y + 4), ctx.fit(entry.title, 14, W - MARGIN - 18 - left, 'bold'), 14, TEXT, 'bold')
    for j, line in enumerate(lines):
        _draw_text(d, (left, y + 28 + j * 19), line, 12, MUTED)
    return y + (26 + len(lines) * 19 + 10 if lines else 30)


def _render_page(ctx: _Ctx, card: Card, sections: list[Section], page: int, pages: int, footer: str) -> bytes:
    body = 18 + sum(_section_height(ctx, s) for s in sections) + (34 if footer else 8)
    img = ctx.image.new('RGB', (W, HEAD_H + body), BG)
    d = ctx.draw_mod.Draw(img)
    d.rectangle([0, 0, W, HEAD_H], fill=HEAD_FILL)
    d.rectangle([0, 92, W, 94], fill=GOLD)
    d.rectangle([0, 97, W, 98], fill=GOLD)
    _draw_text(d, (30, 16), card.title, 30, HEAD_TEXT, 'title')
    sub = card.subtitle
    if sub:
        _draw_text(d, (32, 60), ctx.fit(sub, 14, W - 160), 14, HEAD_SUB)
    if pages > 1:
        tag = '%d / %d' % (page, pages)
        _draw_text(d, (W - 30 - ctx.width(tag, 14, 'bold'), 62), tag, 14, GOLD, 'bold')
    y = HEAD_H + 18
    for sec in sections:
        y = _draw_section(d, ctx, y, sec)
    if footer:
        for line in ctx.wrap(footer, 12, W - 60)[:2]:
            _draw_text(d, (30, y + 6), line, 12, GOLD if page == pages else MUTED)
            y += 18
    buf = io.BytesIO()
    img.save(buf, format='PNG', compress_level=3)
    return buf.getvalue()


def render(card: Card, more_hint: str = '') -> list[bytes]:
    """把卡片画成 1~MAX_PAGES 张 PNG，或一张互动图。画不了抛 `CardUnavailable`。

    内容超过 MAX_PAGES 页时只出前 MAX_PAGES 页，并在最后一页脚注提示用户要文字版（`more_hint` 由调用方提供）。
    """
    if not available():
        raise CardUnavailable('字体不可用')
    with _lock:                                         # Pillow 的字体对象不保证线程安全；渲染本身只要几十毫秒
        if card.picture:
            return [card.picture()]
        ctx = _Ctx()
        pages = _paginate(ctx, card)
        clipped = len(pages) > MAX_PAGES
        pages = pages[:MAX_PAGES]
        out = []
        for index, sections in enumerate(pages, 1):
            footer = card.footer if index == len(pages) else ''
            if clipped and index == len(pages) and more_hint:
                footer = (footer + '  ' if footer else '') + more_hint
            out.append(_render_page(ctx, card, sections, index, len(pages), footer))
        return out
