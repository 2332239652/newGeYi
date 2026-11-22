# -*- encoding: utf-8 -*-
"""歌伊的立绘参考图：三款服装，生图时作为 NovelAI「精确参考」（Character Reference）锁定外貌与服装。

骰主 2026-11-22 定：画面里有歌伊就**必须**带参考图（积分消耗不计较），外观交给精确参考，
提示词里不写发色/服装，避免把修女服画成常规款式。
"""

from __future__ import annotations

from pathlib import Path

PORTRAIT_DIR = Path(__file__).resolve().parent.parent / 'data' / 'portraits'

# key → (文件名, 给提示词模型看的适用场景)
PORTRAITS = {
    'standard': ('standard.jpg', '标准修女服（白色长头纱、黑领结金十字、黑色宽束腰、黑白半裙、白色过膝袜、玛丽珍鞋）：'
                                 '日常、教会里的日常、室内、休息、聊天时的默认样子'),
    'travel': ('travel.jpg', '出行服（白色宽袖外衣、深色短裙与长袜长靴、绿条纹披巾与小白花、十字吊坠、手持水晶法杖）：'
                             '外出、采药、赶路、野外、下雨出门、跟猎人小队同行、施术'),
    'ceremony': ('ceremony.jpg', '典礼礼服（红色斗篷连帽、白色礼袍金饰、桂冠与金色头冠、手持白百合与十字架、赤脚）：'
                                 '典礼、祭祀、节日、正式的祈祷仪式'),
}
DEFAULT_PORTRAIT = 'standard'

# 代码加的「锚点」标签（不让提示词模型写）。第一轮实测（2026-11-22，9 张）：全身/半身时精确参考把外貌和服装锁得很稳，
# 但近景/特写会掉细节——头发被画成银灰、头纱变成贝雷帽、金十字变成星星、耳朵变尖；出行服立绘本身发色偏白青，也会被照画。
# 所以发色瞳色和最容易掉的服装件用权重标签压一压；换了衣服（outfit_note）时服装锚点不加，只留发色瞳色。
HAIR_ANCHOR = '1.2::blue hair::, very long hair, green eyes'
OUTFIT_ANCHORS = {
    'standard': 'white veil, black bow, gold cross, black ascot',
    'travel': 'white long coat, cross necklace, fingerless gloves',
    'ceremony': 'red hood, gold laurel crown, white lily',
}
# 精确参考在近景里偶尔会漏出的错误特征
DRIFT_NEGATIVE = 'pointy ears, elf ears, beret'


def anchor_tags(key: str, outfit_changed: bool = False) -> str:
    parts = [HAIR_ANCHOR]
    if not outfit_changed:
        parts.append(OUTFIT_ANCHORS.get(normalize_key(key), ''))
    return ', '.join(p for p in parts if p)


def has_portraits() -> bool:
    """至少要有 `standard` 立绘。开源仓库不附带角色立绘（见 data/portraits/README.md），没放就不开放生图。"""
    return (PORTRAIT_DIR / PORTRAITS[DEFAULT_PORTRAIT][0]).is_file()


def portrait_keys() -> tuple:
    return tuple(PORTRAITS)


def normalize_key(key) -> str:
    key = str(key or '').strip().lower()
    return key if key in PORTRAITS else DEFAULT_PORTRAIT


def load_portrait(key: str) -> bytes:
    """读立绘字节；文件缺失直接报错（缺了参考图就不该生图，否则歌伊会被画成别人）。"""
    path = PORTRAIT_DIR / PORTRAITS[normalize_key(key)][0]
    if not path.is_file() and normalize_key(key) != DEFAULT_PORTRAIT:
        path = PORTRAIT_DIR / PORTRAITS[DEFAULT_PORTRAIT][0]     # 只放了标准款时，其它款式退回标准款
    return path.read_bytes()


def describe_for_prompt() -> str:
    return '\n'.join(f'- {key}：{desc}' for key, (_file, desc) in PORTRAITS.items())
