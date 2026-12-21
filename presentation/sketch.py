"""把离线矢量笔迹按弧长重放，保留原来的提笔。每次只发一张图。"""
from __future__ import annotations

import math

from .card_renderer import _Ctx, _draw_text, _pil
from .play_art import gif, indexed, label, png

INK = '#1b3349'
SOFT = '#506879'
PAPER = '#fffdf5'
MINT = '#9ae3d3'
RED = '#e04c35'
YELLOW = '#ffcf54'
CREDIT = '笔迹改编自 Google Quick, Draw!  ·  CC BY 4.0'
SIZE = 520


def _board(count, clue):
    image, drawing, _ = _pil()
    page = image.new('RGB', (SIZE, 478), PAPER)
    d = drawing.Draw(page)
    for y in range(81, 393, 24):
        for x in range(20, SIZE, 24):
            d.ellipse((x, y, x + 2, y + 2), '#d6dedb')
    d.line((21, 68, 499, 68), '#d2dfdb', 2)
    d.polygon([(17, 38), (170, 32), (167, 54), (19, 58)], YELLOW)
    label(d, (27, 33), '我画你猜', 33, INK, anchor='lm')
    if clue:
        label(d, (184, 36), '换个画法', 21, RED, anchor='lm')
    d.rounded_rectangle((383, 13, 497, 54), 21, INK)
    label(d, (440, 32), f'{count} 个字', 23, PAPER)
    d.rounded_rectangle((20, 392, 500, 445), 14, '#d5f4e9')
    footer = clue or '直接发答案  ·  也能发「提示」「揭晓」'
    label(d, (260, 417), footer, min(25, 454 // len(footer)), INK)
    label(d, (260, 460), CREDIT, 15, SOFT, bold=False)
    return page


def _strokes(drawing, center, size):
    w = max(max(xs) for xs, _ in drawing)
    h = max(max(ys) for _, ys in drawing)
    scale = size / max(w, h, 1)
    left, top = center[0] - w * scale / 2, center[1] - h * scale / 2
    for xs, ys in drawing:
        yield [(round(left + x * scale), round(top + y * scale)) for x, y in zip(xs, ys, strict=True)]


def _steps(drawing):
    # 每次抬笔也留一点时间。简化过的直线按距离插值，长线不会突然整段跳出来。
    for stroke in _strokes(drawing, (251, 234), 270):
        x, y = stroke[0]
        yield x, y, True
        for nx, ny in stroke[1:]:
            n = max(1, math.ceil(math.hypot(nx - x, ny - y) / 4))
            for step in range(1, n + 1):
                yield round(x + (nx - x) * step / n), round(y + (ny - y) * step / n), False
            x, y = nx, ny


def _pencil(d, x, y):
    def shape(points, fill):
        d.polygon([(x + u, y + v) for u, v in points], fill)

    shape([(0, 0), (5, -19), (38, -52), (43, -52), (52, -43), (52, -38), (19, -5)], 128)
    shape([(6, -5), (9, -17), (17, -9)], 132)
    shape([(9, -18), (32, -41), (41, -32), (18, -9)], 129)
    shape([(11, -18), (31, -38), (33, -36), (13, -16)], 132)
    shape([(34, -43), (39, -48), (42, -48), (48, -42), (48, -39), (43, -34)], 130)


def question(drawing, count, clue=''):
    _, drawing_api, _ = _pil()
    canvas = indexed(_board(count, clue), [INK, YELLOW, RED, MINT, PAPER])
    pen = drawing_api.Draw(canvas)
    steps = list(_steps(drawing))
    frames = []
    i = 0
    x = y = 0
    total = 40
    for k in range(1, total + 1):
        until = math.ceil(k * len(steps) / total)
        while i < until:
            nx, ny, lifted = steps[i]
            if not lifted:
                pen.line((x, y, nx, ny), 128, 6)
            pen.ellipse((nx - 3, ny - 3, nx + 3, ny + 3), 128)
            x, y = nx, ny
            i += 1
        frame = canvas.copy()
        d = drawing_api.Draw(frame)
        if k < total:
            _pencil(d, x, y)
        d.line((22, 68, 22 + round(476 * k / total), 68), 130, 4)
        frames.append(frame)
    return gif(frames, [220] + [90] * (total - 2) + [2800])


def solution(drawings, answer, winner):
    """答案页把同一个词的三种画法并排，没看懂第一幅也能会心一笑。"""
    image, drawing, _ = _pil()
    ctx = _Ctx()
    page = image.new('RGB', (690, 344), PAPER)
    d = drawing.Draw(page)
    if winner:
        _draw_text(d, (26, 21), ctx.fit(winner, 26, 206, 'bold') + '  最先猜中！', 26, INK, 'bold')
    else:
        label(d, (27, 39), '揭晓啦！', 29, RED, anchor='lm')
    answer_text = f'「{answer}」'
    w = ctx.width(answer_text, 36, 'bold')
    d.rectangle((668 - w, 43, 664, 63), YELLOW)
    label(d, (668, 35), answer_text, 36, INK, anchor='rm')
    for i, art in enumerate(drawings):
        x = 23 + i * 219
        d.rounded_rectangle((x, 82, x + 205, 256), 18, ('#e1f7ef', '#feedd3', '#e5eefb')[i])
        for stroke in _strokes(art, (x + 102, 169), 141):
            d.line(stroke, INK, 4, joint='curve')
            for px, py in (stroke[0], stroke[-1]):
                d.ellipse((px - 2, py - 2, px + 2, py + 2), INK)
    label(d, (345, 288), '同一题，三种画法。发「再来一题」继续', 25, INK)
    label(d, (345, 324), CREDIT, 16, SOFT, bold=False)
    return png(page)
