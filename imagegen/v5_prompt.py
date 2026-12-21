"""V5 专用的画质补词与正反词消歧，不改 V4.5 配方。"""
from __future__ import annotations

import re

SCENE_WRITER_RULES = """
【V5 场景写法】全局正向只设一个清楚、可见的主动作，再写和动作一致的场景、光线、镜头与人数；保留点名的道具和文字。
稳定身份、外貌和原有衣着交给角色精确参考，不要在任何栏复写脸、发色或其他固定特征。
仅在用户指定了歌伊自己的位置、手持道具或表情时，可增加一个局部人物栏（不会增加人数）。\
可选 JSON 字段 role_caption（英文短标签，只写道具或表情）与 role_position（left/center/right，仅明确指定位置才填）。\
无局部要求就两项留空。
主动作和整体布景仍放全局。若明确要求裸腿或青春纤细的成年体态，程序会单独处理，不要在任何文字栏重写。
额外负面词只列这张图特有的少量具体干扰，最多四条，无依据可留空。不要重复通用画质词，也不要否定正向或点名的内容。

【V5 字段判断与提交前检查】
- 全局 prompt 给出主体关系、一个主要动作、环境和镜头。角色精确参考负责固定身份；\
可选 role_caption 只限定属于歌伊的本轮道具、表情或用户指定的局部变化，避免在全局和角色框重复完整动作与外貌。
- role_position 只在有明确位置意图时设置。文字构图、人物位置和留白方向必须一致。没有局部指定就保持默认自动排布；\
有局部信息时也只补一个角色框，不增加人物数。
- 人物局部造型要区分不同需求：裸腿是腿部衣着，赤脚才涉及鞋袜，身形要求不是改角色年龄。仅按本轮明确要求处理，\
服装参考锁定时不再用角色框改衣着。
- 反向补丁最多四个，先删重复的，再查是否抵消全局或角色框已要求的元素。要的是不挡住表情，就针对遮挡状态，\
不抹掉参与动作的道具。不要自行排除文字、颗粒或景深等用户明确想要的效果。
- 交出 JSON 前只检查三件事：动作在这一镜里画得出来；道具、表情与位置都归对角色；反向不和正向打架。以上是选择规则，\
不是固定构图、背景、光线或动作库。
"""

_WEIGHT = re.compile(r'(-\d+(?:\.\d+)?)::([^:]+)::')
_QUALITY = {'masterpiece', 'best quality', 'amazing quality', 'great quality'}
_AESTHETIC = {'aesthetic', 'very aesthetic', 'top aesthetic'}
# 只放画面效果和构图词。内容与人物限制不因正面词而被取消。
_EFFECTS = {
    'film grain', 'dithering', 'halftone', 'screentone', 'chromatic aberration', 'negative space',
    'depth of field', 'watercolor', 'sketch', 'lineart', 'wide shot', 'full body',
}
_TEXT = re.compile(
    r'(?:写着|文字内容|招牌上写|标语|字幕|文字[:：]|带文字|\btext\s*:|'
    r'\b(?:sign|lettering|caption|banner)\s+(?:that reads|reading|saying)\b)',
    re.I,
)


def _key(tag: str) -> str:
    tag = re.sub(r'^[+-]?\d+(?:\.\d+)?::', '', tag.strip())
    return ' '.join(tag.lower().replace('_', ' ').strip(' []{}:').split())


def _wanted(scene: str, requested_scene: str) -> set[str]:
    normalized = (scene + ' ' + requested_scene).lower().replace('_', ' ')
    wanted = {tag for tag in _EFFECTS if re.search(r'\b' + tag + r'\b', normalized)}
    if re.search(r'远景|远镜头|大远景', requested_scene):
        wanted.add('wide shot')
    if '全身' in requested_scene:
        wanted.add('full body')
    if '颗粒' in requested_scene:
        wanted.add('film grain')
    if _TEXT.search(scene + ' ' + requested_scene):
        wanted.update(('text', 'speech bubble', 'no text'))
    return wanted


def _remove_conflicting_emphasis(style: str, wanted: set[str]) -> str:
    def replace_group(match):
        tags = [tag.strip() for tag in match[2].split(',') if _key(tag) not in wanted]
        return f'{match[1]}::{", ".join(tags)}::' if tags else ''

    revised = _WEIGHT.sub(replace_group, style)
    # Clean only a comma left by a removed group. Do not split or reassemble artist weights.
    return re.sub(r',\s*(?:,\s*)+', ', ', revised).strip(' ,')


def _scene_extras(scene: str, requested_scene: str, extra: list[str], excluded: set[str]) -> list[str]:
    # 删除和正面同名的词、通用词或重复词，不把更具体的合理反项一起删掉。
    positive = ' ' + ' '.join(re.findall(r'[a-z0-9]+', (scene + ' ' + requested_scene).lower())) + ' '
    accepted = []
    for tag in extra:
        key = _key(tag)
        phrase = ' '.join(re.findall(r'[a-z0-9]+', key))
        if not phrase or key in excluded or f' {phrase} ' in positive:
            continue
        excluded.add(key)
        accepted.append(tag.strip())
        if len(accepted) == 4:
            break
    return accepted


def compose(artist: str, scene: str, extra: list[str], default_uc: str, requested_scene: str, role_caption: str = ''):
    """返回画风、尾部质量词、UC；不把正面画师串按逗号打散重排。"""
    wanted = _wanted(scene, requested_scene)
    artist = _remove_conflicting_emphasis(artist, wanted)
    tags = {_key(tag) for tag in (artist + ', ' + scene).split(',')}
    tail = []
    if not tags & _AESTHETIC:
        tail.append('very aesthetic')
    if not tags & _QUALITY:
        tail.append('masterpiece')
    if 'text' not in wanted and 'no text' not in tags:
        tail.append('no text')
    neg_by_key = {}
    for tag in default_uc.split(','):
        key = _key(tag)
        if key and key not in wanted:
            neg_by_key.setdefault(key, tag.strip())
    for tag in _scene_extras(scene + ', ' + role_caption, requested_scene, extra, wanted | neg_by_key.keys()):
        neg_by_key[_key(tag)] = tag
    return artist, ', '.join(tail), ', '.join(neg_by_key.values())
