"""一次选项对应一颗弹珠。用圆形碰撞模拟出本次轨迹，再用同一份轨迹生成动图。"""
from __future__ import annotations

import math
import random

from . import pop_art as art
from .card_renderer import _Ctx, _draw_text, _pil
from .play_art import INSET, gif, indexed, label
from .play_art import frame as framed
from .pop_art import INK
from .pop_art import PAPER as CREAM

COLORS = (*art.COLORS, '#7DBEFF')
GOAL = 408
LEFT, RIGHT = 26, 352
R = 14
PEGS = tuple((x, y) for row, y in enumerate((144, 205, 266, 327, 373))
             for x in range(63 + (row % 2) * 42, RIGHT, 84))


def _bounce(a, bx, by, distance, b=None):
    dx, dy = a[0] - bx, a[1] - by
    norm = math.hypot(dx, dy)
    if not 0 < norm < distance:
        return
    nx, ny = dx / norm, dy / norm
    speed = a[2] * nx + a[3] * ny
    if b is not None:
        speed -= b[2] * nx + b[3] * ny
    shift = (distance - norm) / (2 if b else 1)
    impulse = -min(speed, 0) * (0.88 if b else 1.68)
    for i, change in enumerate((nx * shift, ny * shift, impulse * nx, impulse * ny)):
        a[i] += change
        if b is not None:
            b[i] -= change


def race(count, rng=random):
    """先洗牌分配出发位。只有越线才算赢，极少数卡球局重新发车。"""
    for _ in range(4):
        balls = [[LEFT + (i + .5) * (RIGHT - LEFT) / count, 90., rng.uniform(-80, 80), 0.]
                 for i in range(count)]
        rng.shuffle(balls)
        route = []
        for _tick in range(480):
            for i, ball in enumerate(balls):
                ball[3] += 580 / 120
                ball[0] += ball[2] / 120
                ball[1] += ball[3] / 120
                for x, y in PEGS:
                    if abs(y - ball[1]) < R + 7:
                        _bounce(ball, x, y, R + 7)
                for other in balls[:i]:
                    _bounce(ball, other[0], other[1], R * 2, other)
            for ball in balls:
                if ball[0] < LEFT + R or ball[0] > RIGHT - R:
                    ball[0] = max(LEFT + R, min(RIGHT - R, ball[0]))
                    ball[2] *= -.8
            route.append([(round(b[0]), round(b[1])) for b in balls])
            winner = max(range(count), key=lambda i: balls[i][1])
            if balls[winner][1] >= GOAL:
                return winner, route
    return rng.randrange(count), []


def _board(options):
    im, drawing, _ = _pil()
    image = im.new('RGB', (592, 518), CREAM)
    d = drawing.Draw(image)
    d.polygon([(22, 40), (188, 30), (185, 50), (23, 55)], art.CYAN)
    label(d, (24, 30), '弹珠帮我选', 31, INK, anchor='lm')
    art.spark(d, 214, 28, 18, art.PURPLE, edge=INK)
    art.spark(d, 244, 16, 9, art.RED)
    art.sticker(d, (412, 5, 571, 52), art.YELLOW, radius=24)
    label(d, (492, 27), '先冲线的赢', 22, INK)
    art.sticker(d, (18, 66, 360, 445), art.PURPLE, radius=20, border=3)
    d.rounded_rectangle((25, 72, 353, 438), 16, '#F3EEFF', INK, 2)
    for x, y in PEGS:
        d.ellipse((x - 8, y - 5, x + 8, y + 11), INK)
        d.ellipse((x - 7, y - 7, x + 7, y + 7), art.CYAN if y % 2 else art.RED, INK, 2)
        d.ellipse((x - 4, y - 5, x + 1, y), CREAM)
    for i in range(32):
        for j in range(2):
            x, y = 29 + i * 10, GOAL + j * 10
            d.rectangle((x, y, x + 9, y + 9), CREAM if (i + j) % 2 else INK)
    for i, option in enumerate(options):
        y = 253 + (i - (len(options) - 1) / 2) * 76
        art.sticker(d, (375, y - 32, 573, y + 32), COLORS[i], radius=14, border=3)
        label(d, (397, y - 2), str(i + 1), 20, INK)
        d.line((415, y - 17, 415, y + 17), INK, 2)
        ctx = _Ctx()
        size = 25
        while size > 14 and ctx.width(option, size, 'bold') > 137:
            size -= 1
        _draw_text(d, (425, y - size * .7), ctx.fit(option, size, 137, 'bold'), size, INK, 'bold')
    return image


def _ball(d, x, y, index, font):
    d.ellipse((x - R - 1, y - R + 2, x + R + 1, y + R + 3), 133)
    d.ellipse((x - R, y - R, x + R, y + R), 128 + index)
    d.ellipse((x - 9, y - 10, x - 5, y - 6), 134)
    d.text((x + 1, y - 1), str(index + 1), font=font, anchor='mm', fill=133)


def movie(options, winner, route):
    from .card_renderer import _font

    _, drawing, _ = _pil()
    board = _board(options)
    bottom = board.copy()
    d = drawing.Draw(bottom)
    art.sticker(d, (18, 457, 573, 508), art.CYAN, radius=25, border=3)
    label(d, (296, 480), '看好自己的号码！', 25, INK)
    canvas = indexed(framed(bottom), (*COLORS, INK, CREAM))
    font = _font('bold', 18)
    frames = []
    steps = 54
    for k in range(steps):
        frame = canvas.copy()
        d = drawing.Draw(frame)
        positions = route[round((len(route) - 1) * k / (steps - 1))]
        for i, (x, y) in enumerate(positions):
            _ball(d, x + INSET, y + INSET, i, font)
        frames.append(frame)
    d = drawing.Draw(board)
    art.sticker(d, (18, 457, 573, 508), COLORS[winner], radius=25, border=3)
    text = f'就它了！  {options[winner]}'
    ctx = _Ctx()
    width = ctx.width(text, 29, 'bold')
    _draw_text(d, ((592 - width) / 2, 458), text, 29, INK, 'bold')
    for i, (x, y) in enumerate(route[-1]):
        if i == winner:
            d.ellipse((x - 21, y - 21, x + 21, y + 21), outline=INK, width=3)
        d.ellipse((x - R, y - R, x + R, y + R), COLORS[i], INK, 2)
        label(d, (x, y - 1), str(i + 1), 18, INK)
    frames.append(framed(board).quantize(colors=256, method=0))
    return gif(frames, [650] + [70] * (steps - 2) + [310, 3600])
