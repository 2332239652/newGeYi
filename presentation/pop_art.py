"""所有图片卡片共用的极繁风画布。Pillow 由调用方按需提供，动图先画一遍静态底板。"""
from __future__ import annotations

import math

INK = '#1A1A1A'
RED = '#FF6B6B'
YELLOW = '#FFE66D'
CYAN = '#4ECDC4'
PURPLE = '#A78BFA'
PAPER = '#FFFFFF'
SOFT = '#505063'
COLORS = (RED, YELLOW, CYAN, PURPLE)


def spark(d, x, y, r, fill, *, edge=None):
    pts = [(x + round(a * r), y + round(b * r))
           for a, b in ((0, -1), (.27, -.27), (1, 0), (.27, .27),
                        (0, 1), (-.27, .27), (-1, 0), (-.27, -.27))]
    d.polygon(pts, fill)
    if edge:
        d.line(pts + pts[:1], edge, max(1, r // 8), joint='curve')


def sticker(d, box, color=YELLOW, *, radius=18, shadow=3, border=2):
    x, y, xx, yy = box
    if shadow:
        d.rounded_rectangle((x + shadow, y + shadow, xx + shadow, yy + shadow), radius, INK)
    d.rounded_rectangle(box, radius, color, INK, border)


def _rgb(color):
    return tuple(bytes.fromhex(color[1:]))


def rainbow(im, length, height):
    band = im.new('RGB', (4, 1))
    band.putdata([_rgb(c) for c in COLORS])
    return band.resize((length, height), getattr(im, 'Resampling', im).BILINEAR, box=(.5, 0, 3.5, 1))


def sheet(im, drawing, width, height, pad=24):
    """四角渐变、半调网点、双色硬投影和圆角白纸。装饰始终在文字安全区以外。"""
    tile = im.new('RGB', (3, 3))
    tile.putdata([_rgb(c) for c in (RED, YELLOW, CYAN, YELLOW, CYAN, PURPLE, CYAN, PURPLE, RED)])
    page = tile.resize((width, height), getattr(im, 'Resampling', im).BILINEAR, box=(.5, .5, 2.5, 2.5))
    d = drawing.Draw(page, 'RGBA')
    for y in range(4, height, 10):
        step = (y // 10 % 2) * 5
        for start, stop in ((0, width),) if y < pad or y > height - pad else ((0, pad), (width - pad, width)):
            for x in range(start + step, stop, 10):
                d.ellipse((x, y, x + 2, y + 2), (26, 26, 26, 58))
    x, y = width - pad - 1, height - pad - 1
    for offset, fill in ((-5, CYAN), (9, RED), (0, PAPER)):
        d.rounded_rectangle((pad + offset, pad + offset, x + offset, y + offset), pad, fill,
                            INK if not offset else None, 4)
    page.paste(rainbow(im, width - 4 * pad, 9), (2 * pad, pad + 4))
    return page


def comet(im, drawing):
    """标题角上的星球贴纸，局部高分辨率绘制再缩小。"""
    tile = im.new('RGBA', (480, 288))
    d = drawing.Draw(tile)
    orbit = [(240 + round(179 * math.cos(t) + 22 * math.sin(t)),
              146 + round(-63 * math.cos(t) + 40 * math.sin(t)))
             for t in (i * math.pi / 80 for i in range(161))]
    d.line(orbit, INK, 8)
    d.ellipse((153, 55, 347, 249), INK)
    d.ellipse((143, 43, 337, 237), PURPLE, INK, 9)
    d.arc((174, 73, 302, 205), 202, 260, PAPER, 12)
    d.line(orbit[:81], INK, 27)
    d.line(orbit[:81], CYAN, 12)
    spark(d, 333, 87, 79, YELLOW, edge=INK)
    spark(d, 109, 84, 47, RED, edge=INK)
    spark(d, 405, 201, 36, INK)
    d.ellipse((46, 135, 68, 157), PURPLE, INK, 6)
    d.ellipse((426, 51, 451, 76), RED, INK, 6)
    return tile.resize((160, 96), getattr(im, 'Resampling', im).LANCZOS)
