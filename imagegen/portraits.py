# -*- encoding: utf-8 -*-
"""歌伊的立绘参考图：四款服装，生图时作为 NovelAI「精确参考」（Character Reference）锁定外貌与服装。

骰主 2026-11-22 定：画面里有歌伊就**必须**带参考图（积分消耗不计较），外观交给精确参考，
提示词里不写发色/服装，避免把修女服画成常规款式。
"""

from __future__ import annotations

from pathlib import Path

from ..config import get_data_dir, get_state_dir

_BUNDLED = Path(__file__).resolve().parent.parent / 'data' / 'portraits'

PORTRAIT_DIR = _BUNDLED


def _root() -> Path:
    if PORTRAIT_DIR != _BUNDLED:
        return PORTRAIT_DIR
    custom = get_state_dir() / 'portraits'
    if custom.is_dir():
        return custom
    return _BUNDLED if _BUNDLED.is_dir() else get_data_dir() / 'portraits'


# key → (文件名, 给提示词模型看的适用场景)
PORTRAITS = {
    'standard': ('standard.jpg', '标准修女服：教会里的日常、值勤、聊天时的默认样子'),
    'travel': ('travel.jpg', '出行服：外出、采药、赶路、野外、下雨出门、跟猎人小队同行、施术'),
    'ceremony': ('ceremony.jpg', '典礼礼服：典礼、祭祀、节日、正式的祈祷仪式'),
    'casual': ('casual.jpg', '休闲常服：休息日、闲逛、买花、茶歇等轻松日常'),
}
DEFAULT_PORTRAIT = 'standard'


def has_portraits() -> bool:
    """至少要有 `standard` 立绘。开源仓库不附带角色立绘（见 data/portraits/README.md），没放就不开放生图。"""
    return (_root() / PORTRAITS[DEFAULT_PORTRAIT][0]).is_file()


def portrait_keys() -> tuple:
    return tuple(PORTRAITS)


def normalize_key(key) -> str:
    key = str(key or '').strip().lower()
    return key if key in PORTRAITS else DEFAULT_PORTRAIT


def load_portrait(key: str) -> bytes:
    """读立绘字节；文件缺失直接报错（缺了参考图就不该生图，否则歌伊会被画成别人）。"""
    path = _root() / PORTRAITS[normalize_key(key)][0]
    if not path.is_file() and normalize_key(key) != DEFAULT_PORTRAIT:
        path = _root() / PORTRAITS[DEFAULT_PORTRAIT][0]     # 只放了标准款时，其它款式退回标准款
    return path.read_bytes()


def load_optional_reference(filename: str) -> bytes | None:
    """读可选画风/服装参考；只允许引用 data/portraits 下的文件。"""
    name = str(filename or '').strip()
    if not name:
        return None
    root = _root().resolve()
    path = (root / name).resolve()
    if root not in path.parents or not path.is_file():
        raise FileNotFoundError(f'参考图必须是存在的 data/portraits 子文件：{name}')
    return path.read_bytes()


def describe_for_prompt() -> str:
    return '\n'.join(f'- {key}：{desc}' for key, (_file, desc) in PORTRAITS.items())
