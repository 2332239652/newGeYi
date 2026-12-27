"""互动卡片的画布与编码。沿用卡片的字体和发送路径，Pillow 仍是可选依赖。"""
from __future__ import annotations

from io import BytesIO

from . import pop_art as art
from .card_renderer import _font, _pil

# 内层沿用游戏自己的物理坐标，固定偏移只用于像素绘制。
INSET = 36


def frame(board):
    im, drawing, _ = _pil()
    page = art.sheet(im, drawing, board.width + INSET * 2, board.height + INSET * 2, pad=20)
    page.paste(board, (INSET, INSET))
    return page


def label(draw, xy, text, size, ink, *, bold=True, anchor='mm'):
    draw.text(xy, text, font=_font('bold' if bold else 'body', size), fill=ink, anchor=anchor)


def indexed(canvas, colors):
    """背景只量化一次。动的部分用保留色，避免每帧找调色板和静止区域闪烁。"""
    layer = canvas.quantize(colors=128, method=0)
    palette = layer.getpalette()[:384]
    for color in colors:
        palette.extend(bytes.fromhex(color.lstrip('#')))
    layer.putpalette(palette)
    return layer


def gif(frames, durations):
    buffer = BytesIO()
    frames[0].save(buffer, format='GIF', save_all=True, append_images=frames[1:], duration=durations,
                   loop=0, disposal=1, optimize=False)
    return buffer.getvalue()


def png(image):
    buffer = BytesIO()
    image.save(buffer, format='PNG')
    return buffer.getvalue()
