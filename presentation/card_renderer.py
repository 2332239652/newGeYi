# -*- encoding: utf-8 -*-
"""卡片渲染：把 `cards.Card` 画成 PNG（极繁风彩虹纸卡）。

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

from . import pop_art as art
from .cards import Card, Entry, Section

W = 720
MAX_PAGE_H = 1500          # 单页最高像素；超过就分页
MAX_PAGES = 4              # 最多出几页，再多的内容让用户要文字版
HEAD_H = 208

FONT_DIRS = (os.environ.get('GEYI_FONT_DIR', ''), 'C:/Windows/Fonts/', '/usr/share/fonts/')
FONT_BODY = ('msyh.ttc', 'msjh.ttc', 'simhei.ttf')
FONT_BOLD = ('msyhbd.ttc', 'msjhbd.ttc', 'simhei.ttf')
FONT_TITLE = FONT_BOLD
FONT_SYMBOL = ('seguisym.ttf',)
FONT_EMOJI = ('seguiemj.ttf',)

TEXT = art.INK
MUTED = art.SOFT
TONE_COLOR = {'': TEXT, 'ok': '#00635E', 'bad': '#AF193B', 'warn': '#894900', 'muted': MUTED}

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
X = 54
END = W - X
BODY_W = END - X
LINE_H = 25


def _label(d, xy, text, size=17, ink=TEXT, kind='body'):
    if d is not None:
        _draw_text(d, xy, text, size, ink, kind)


def _entry_tabular(entry: Entry) -> bool:
    return bool(entry.subtitle or entry.meta or entry.badges or entry.aside) and not entry.body


def _table(d, ctx, y, entry):
    left = X + (36 if entry.left else 0)
    if entry.left:
        _label(d, (X, y + 6), entry.left, 16, MUTED, 'bold')
    right = END
    for label, tone in reversed(entry.badges):
        width = int(ctx.width(label, 14, 'bold')) + 20
        if d:
            art.sticker(d, (right - width, y + 4, right, y + 32),
                        {'ok': art.CYAN, 'bad': art.RED, 'warn': art.YELLOW}.get(tone, art.PURPLE), shadow=0)
        _label(d, (right - width + 10, y + 8), label, 14, TEXT, 'bold')
        right -= width + 7
    _label(d, (left, y + 5), ctx.fit(entry.title, 17, right - left - 10, 'bold'), 17, TEXT, 'bold')
    detail = '  ·  '.join(v for v in (entry.subtitle, entry.meta, entry.aside) if v)
    y += 35
    if detail:
        for line in ctx.wrap(detail, 15, END - left):
            _label(d, (left, y), line, 15, TONE_COLOR.get(entry.aside_tone, MUTED))
            y += 23
        y += 5
    return y


def _entry(d, ctx, x, y, entry, index):
    if _entry_tabular(entry):
        return _table(d, ctx, y, entry)
    left = x + (39 if entry.left else 24)
    if entry.left:
        _label(d, (x, y + 6), entry.left, 16, MUTED, 'bold')
    elif d:
        art.spark(d, x + 9, y + 19, 9, art.COLORS[index % 4], edge=TEXT)
    if entry.title:
        for line in ctx.wrap(entry.title, 18, END - left, 'bold'):
            _label(d, (left, y + 6), line, 18, TEXT, 'bold')
            y += 26
    if entry.body:
        for line in ctx.wrap(entry.body, 16, END - left):
            _label(d, (left, y + 6), line, 16, MUTED if entry.title else TEXT)
            y += 24
    return y + 11


def _compact(ctx, item):
    return (item.title and not item.left and not item.body and not _entry_tabular(item)
            and ctx.width(item.title, 18, 'bold') <= BODY_W // 2 - 32)


def _section_heading(d, ctx, y, sec):
    x = X
    if sec.title:
        title = ctx.fit(sec.title, 18, BODY_W - 44, 'bold')
        width = int(ctx.width(title, 18, 'bold')) + 40
        if d:
            art.sticker(d, (x, y, x + width, y + 36))
        _label(d, (x + 20, y + 5), title, 18, TEXT, 'bold')
        x += width + 18
    if sec.note:
        if ctx.width(sec.note, 15) > END - x:
            y += 40 if sec.title else 0
            x = X
        for line in ctx.wrap(sec.note, 15, END - x):
            _label(d, (x, y + 8), line, 15, MUTED)
            y += 23
        y -= 23
    elif d and sec.title and END - x > 50:
        d.line((x, y + 19, END - 12, y + 19), '#D8D5E6', 2)
        art.spark(d, END - 6, y + 19, 6, art.PURPLE)
    return y + (44 if sec.title or sec.note else 0)


def _draw_section(d, ctx, y, sec):
    """测量、分页、绘图走同一套排版。紧凑菜单按从左到右、从上到下成对排版。"""
    y = _section_heading(d, ctx, y, sec)
    for i, row in enumerate(sec.rows):
        if d and i % 2 == 0:
            d.rounded_rectangle((X - 6, y, END + 6, y + _row_cost(ctx, row)), 8, '#F4F1FF')
        for j, line in enumerate(ctx.wrap(row.label, 16, 174)):
            _label(d, (X + 5, y + 8 + j * 24), line, 16, MUTED)
        for j, line in enumerate(ctx.wrap(row.value, 17, END - 250, 'bold')):
            _label(d, (242, y + 7 + j * 24), line, 17, TONE_COLOR.get(row.tone, TEXT), 'bold')
        y += _row_cost(ctx, row)
    i = 0
    while i < len(sec.entries):
        item = sec.entries[i]
        if i and d:
            d.line((X, y, END, y), '#EAE7F2')
        next_y = _entry(d, ctx, X, y, item, i)
        i += 1
        if i < len(sec.entries) and _compact(ctx, item) and _compact(ctx, sec.entries[i]):
            _entry(d, ctx, W // 2, y, sec.entries[i], i)
            i += 1
        y = next_y
    for line in sec.lines:
        for part in ctx.wrap(line, 16, BODY_W):
            _label(d, (X, y + 4), part, 16)
            y += LINE_H
    if sec.paragraph:
        for line in ctx.wrap(sec.paragraph, 16, BODY_W):
            _label(d, (X, y + 5), line, 16)
            y += LINE_H
    return y + 17


def _row_cost(ctx, row):
    return 16 + 24 * max(len(ctx.wrap(row.label, 16, 174)), len(ctx.wrap(row.value, 17, END - 250, 'bold')))


def _section_height(ctx, sec):
    return _draw_section(None, ctx, 0, sec)


def _split_section(ctx, sec, room):
    head = Section(title=sec.title, note=sec.note)
    rest = Section(title=(sec.title.removesuffix('（续）') + '（续）') if sec.title else '')
    overflow = False
    for attr in ('rows', 'entries', 'lines'):
        for item in getattr(sec, attr):
            if not overflow:
                placed = bool(head.rows or head.entries or head.lines)
                getattr(head, attr).append(item)
                if not placed or _section_height(ctx, head) <= room:
                    continue
                getattr(head, attr).pop()
                overflow = True
            getattr(rest, attr).append(item)
    if overflow:
        rest.paragraph = sec.paragraph
        return head, rest
    head.paragraph = sec.paragraph
    return head, None


def _paginate(ctx: _Ctx, card: Card) -> list[list[Section]]:
    room_total = MAX_PAGE_H - HEAD_H - 134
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


def _header(img, d, ctx, card, page, pages):
    # 贴纸、标题和副标题分开占位，翻页时页码始终在同一位置。
    art.sticker(d, (X, 53, X + 110, 89))
    art.spark(d, X + 20, 71, 10, TEXT)
    _draw_text(d, (X + 37, 58), 'GEYI', 18, TEXT, 'bold')
    if pages > 1:
        art.sticker(d, (X + 128, 53, X + 222, 89), art.CYAN)
        _draw_text(d, (X + 153, 59), f'{page} / {pages}', 17, TEXT, 'bold')
    else:
        for i, color in enumerate((art.RED, art.PURPLE, art.CYAN)):
            art.spark(d, X + 137 + 26 * i, 71, (8, 12, 7)[i], color)
    planet = art.comet(ctx.image, ctx.draw_mod)
    img.paste(planet, (END - 158, 49), planet)
    title = ctx.fit(card.title, 38, BODY_W - 165, 'title')
    length = int(ctx.width(title, 38, 'title'))
    d.polygon([(X, 133), (X + length + 10, 126), (X + length + 5, 143), (X, 146)], '#B3F3E8')
    _draw_text(d, (X, 95), title, 38, TEXT, 'title')
    if card.subtitle:
        _draw_text(d, (X, 153), ctx.fit(card.subtitle, 17, BODY_W), 17, MUTED)
    img.paste(art.rainbow(ctx.image, BODY_W, 4), (X, HEAD_H - 17))


def _render_page(ctx, card, sections, page, pages, footer):
    size = 16 if ctx.width(footer, 16, 'bold') <= BODY_W - 68 else 15
    lines = ctx.wrap(footer, size, BODY_W - 68, 'bold') if footer else []
    y = HEAD_H + sum(_section_height(ctx, s) for s in sections)
    height = y + 48 + (25 * len(lines) + 24 if lines else 0)
    img = art.sheet(ctx.image, ctx.draw_mod, W, height)
    d = ctx.draw_mod.Draw(img)
    _header(img, d, ctx, card, page, pages)
    y = HEAD_H
    for sec in sections:
        y = _draw_section(d, ctx, y, sec)
    if lines:
        width = min(BODY_W, max(int(ctx.width(line, size, 'bold')) for line in lines) + 68)
        right = END - 3
        bottom = y + 25 * len(lines) + 19
        art.sticker(d, (right - width, y, right, bottom), art.CYAN, radius=22, shadow=4, border=3)
        art.spark(d, right - width + 23, (y + bottom) // 2, 11, TEXT)
        for i, line in enumerate(lines):
            _draw_text(d, (right - width + 43, y + 10 + i * 25), line, size, TEXT, 'bold')
        if right - width > X + 80:
            for i, color in enumerate((art.RED, art.PURPLE, art.YELLOW)):
                art.spark(d, X + 10 + i * 23, (y + bottom) // 2, (7, 11, 7)[i], color, edge=TEXT)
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
