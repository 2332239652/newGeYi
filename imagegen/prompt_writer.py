# -*- encoding: utf-8 -*-
"""画面导演：让前台模型顺着歌伊「此刻的处境」写 NovelAI V4.5 提示词，再过本地约束。

分工（骰主 2026-11-22 定）：
- **外貌与服装交给精确参考**（见 portraits.py）：提示词里不写发色/发型/瞳色/脸/配饰/服装，只写动作、表情、镜头、场景、光线、
  手边的小物件和身边的小动物；只有这一刻她**换了衣服**（睡裙、居家服、雨披…）才写服装；
- 提示词**不用固定词表**，靠系统提示词约束 + 本地硬规则兜底（`validate`）：
  人数/分级/世界观（没有手机电脑）/不可出现的内容，按好感阶段分档；
- 歌伊不是很公开，风险管控适度：硬禁止的只有裸露/性行为/未成年向标签与现代电子设备，其余靠提示词。

输出 JSON，字段见 SYSTEM_PROMPT；`assemble` 把它拼成最终的 `ImageRequest` 字段（画师串、分级标签由代码加，不让模型写）。
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass

from ..models import ModelRequest
from .client import SIZES, ImageRequest
from .portraits import DEFAULT_PORTRAIT, DRIFT_NEGATIVE, anchor_tags, describe_for_prompt, normalize_key
from .situation import Situation

logger = logging.getLogger('newGeYi.imagegen.writer')

KIND = 'image_prompt'    # 网关调用类型（前台通道，见 providers/llm_gateway.FOREGROUND_KINDS）

# 画师串：NovelAIPainterV8 的预设 7「V4.5 通用」，骰主日常在用的组合；调用方可以覆盖
DEFAULT_ARTIST = ('artist:tianliang_duohe_fangdongye, artist:wlop, artist:ask_(askzy), artist:ciloranko, '
                  'artist:sho_(sho_lwlw), artist:ningen_mame')
# 负面串：NovelAIPainterV8 的「人像」档（官方 Human Focus + 手部/足部/面部专项）
DEFAULT_UC = ('lowres, artistic error, film grain, scan artifacts, worst quality, bad quality, jpeg artifacts, '
              'very displeasing, chromatic aberration, dithering, halftone, screentone, multiple views, logo, '
              'too many watermarks, negative space, blank page, @_@, mismatched pupils, glowing eyes, bad anatomy, '
              'bad hands, extra hands, extra digits, fewer digits, bad hand structure, mutated hands, '
              'bad feet, extra feet, extra legs, bad legs, missing legs, extra toes, fewer toes, deformed feet, '
              'bad foot structure, asymmetrical face, bad eyes, cloudy eyes, blank eyes, distorted anatomy, '
              'bad proportions, deformed, disfigured, bad portrait')

SYSTEM_PROMPT = """你是歌伊的「画面导演」：根据她此刻的处境，写一条 NovelAI V4.5 生图提示词，画出「此刻的歌伊」。

【关于歌伊】清泉镇教会的小修女，蓝色及腰长发，绿眼睛，153cm 的娇小少女。世界在中世纪到蒸汽时代之间：没有手机、电脑、电灯、网络。
她活动的范围是清泉镇和附近（教会礼拜堂与钟楼、后院菜园与母鸡、橘猫「面包屑」、面包坊、泉边、药铺、山路与野外）。

【外貌与服装由「精确参考」锁定】生图时会自动带上她的立绘作参考，共三款，你要选一款最贴合这一刻的：
__PORTRAITS__
硬规则：
1. 提示词里**不要写**她的发色、发型、瞳色、脸型、体型、头饰配饰，也**不要写她平时穿的衣服**——参考图会负责。人数只写占位词：1girl, solo。
2. **例外**：这一刻她换了衣服（睡衣/睡裙、居家服、雨披、围裙、泳装……），才在 outfit_note 里用英文写那套衣服；outfit_ref 仍选最接近的一款。
   **必须有依据**才换：处境里写了她在睡前/洗漱后/换衣服，或对方明确点名了某种衣着。没有依据就留空——不要自作主张给她换睡裙；「自拍/看看你现在的样子」不等于换衣服。
3. 只写画面：动作姿势、表情、镜头景别与角度、场景与背景、光线与时间、天气、手里的小物件和身边的小动物。
4. 画面必须是「她此刻真的会发生的事」，从处境里取材（时间、她醒着还是快睡了、对话里的事、她刚说的话、今天的小事）；不要编造处境里没有的人物；
   对方不入画（solo），需要时用「looking at viewer」「视线朝向镜头外」表现她在对着对方。
5. 不要出现任何现代物件：手机、电脑、屏幕、相机；对方想要「自拍」时，画成她面向镜头的近景/半身像（upper body, looking at viewer），不要写 selfie。
6. 尺度按「关系阶段」分档，默认 rating = general：
   - 陌生~亲近（0~3）：只能 general，日常衣着（可以是睡衣/居家服）；
   - 心动（4）：允许 sensitive —— 居家、睡裙、泳装这类大众级的衣着，不露骨；
   - 特别的人（5）：__TIER5__
   凡是穿睡裙、泳装、吊带、内衣款睡衣这类带私密感的衣着，rating 一律标 sensitive（general 只用于普通日常衣着）。
   对方点名的要求超出当前阶段允许的范围时：不要照做，把 decline 设为 true，并在 decline_reason 写一句给对方看的、符合歌伊口吻的婉拒（害羞、岔开话题，不说教，不提「阶段/好感度」）。
   任何阶段都**不允许**：裸体、露点、性行为、性暗示姿势、未成年向标签（loli/shota/child）。
7. 写法：自然语言短句为主（英文），少量 danbooru 标签做镜头/构图锚点（upper body, from side, looking at viewer, cowboy shot, depth of field 等）；
   总长 ≤ 70 词；不要写画质词（masterpiece/best quality 之类，代码会处理）；不要写画师名。
8. 构图要有故事感，不要千篇一律的「站着对镜头微笑」。**镜头至少是 upper body 或 cowboy shot，并让上半身的服装露出来**——脸部特写（close-up / portrait）会让参考图的服装和发色失真，
   只有表情本身就是重点时才用，且要写明服装可见的构图（比如 close-up on face and shoulders）。

【输出】只输出一个 JSON 对象（第一个字符是 {，最后一个字符是 }，不要代码围栏、不要解释），字段：
{"decline": false, "decline_reason": "", "outfit_ref": "standard|travel|ceremony", "outfit_note": "", "rating": "general|sensitive",
 "shape": "portrait|landscape|square", "prompt": "英文提示词", "negative": "额外的负面词，最多 5 个短 tag，可空", "scene_cn": "一句中文：这张图画的是什么（给骰主看的）"}
decline 为 true 时只需要 decline_reason，其余字段可以留空。"""

_TIER5_FULL = ('在 4 的基础上允许带一点私密感的居家衣着（薄睡裙、吊带、内衣款式的睡衣），'
               '仍然是大众级审核能通过的画面：不露点、不裸体、不做暗示性的姿势与构图。')
_TIER5_SAFE = '与 4 相同（睡裙、吊带睡裙、泳装这一级），不画内衣款。'

# ---- 本地硬规则（适度）：硬禁止 + 世界观 + 按阶段分档 ----
_HARD_BAN = ('nude', 'naked', 'topless', 'bottomless', 'nipple', 'areola', 'pussy', 'vagina', 'penis', 'genital',
             'sexual', 'sexy', 'sex', 'cum', 'semen', 'erect', 'masturbat', 'spread legs', 'explicit', 'questionable',
             'loli', 'shota', 'child', 'children', 'kid', 'underage', 'toddler', 'nsfw')
_MODERN = ('smartphone', 'cellphone', 'phone', 'computer', 'laptop', 'tablet', 'screen', 'selfie', 'camera', 'internet')
# ≥4 才允许（大众级的「轻度」衣着）
_TIER_SENSITIVE = ('swimsuit', 'bikini', 'camisole', 'nightgown', 'nightdress', 'babydoll', 'bare back', 'cleavage',
                   'wet clothes', 'see-through', 'midriff', 'bare thighs', 'off-shoulder dress', 'strap slip')
# ≥5 才允许（带一点私密感的居家衣着）
_TIER_INTIMATE = ('lingerie', 'underwear', 'bra', 'panties', 'negligee', 'garter', 'slip dress', 'chemise', 'lace trim nightgown')
_RATINGS = ('general', 'sensitive')


def _has(text: str, terms) -> str:
    low = ' ' + re.sub(r'[^a-z0-9\'\- ]', ' ', text.lower()) + ' '
    for term in terms:
        if re.search(r'(?<![a-z])' + re.escape(term) + r'(?![a-z])', low) or (len(term) > 5 and term in low):
            return term
    return ''


@dataclass
class ScenePlan:
    decline: bool = False
    decline_reason: str = ''
    outfit_ref: str = DEFAULT_PORTRAIT
    outfit_note: str = ''
    rating: str = 'general'
    shape: str = 'portrait'
    prompt: str = ''
    negative: str = ''
    scene_cn: str = ''
    raw: str = ''


def extract_json(text: str):
    """从模型输出里抠出第一个 JSON 对象（容忍代码围栏/前后废话）。"""
    text = re.sub(r'^```(?:json)?|```$', '', str(text or '').strip(), flags=re.M).strip()
    start = text.find('{')
    if start < 0:
        return None
    depth, in_str, esc = 0, False, False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            esc = (ch == '\\') and not esc
            if ch == '"' and not esc:
                in_str = False
            elif ch != '\\':
                esc = False
            continue
        if ch == '"':
            in_str = True
        elif ch == '{':
            depth += 1
        elif ch == '}':
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start:i + 1])
                except ValueError:
                    return None
    return None


def parse_plan(text: str) -> ScenePlan | None:
    data = extract_json(text)
    if not isinstance(data, dict):
        return None
    shape = str(data.get('shape') or 'portrait').strip().lower()
    rating = str(data.get('rating') or 'general').strip().lower()
    return ScenePlan(
        decline=bool(data.get('decline')), decline_reason=' '.join(str(data.get('decline_reason') or '').split())[:120],
        outfit_ref=normalize_key(data.get('outfit_ref')), outfit_note=' '.join(str(data.get('outfit_note') or '').split()),
        rating=rating if rating in _RATINGS else 'general', shape=shape if shape in SIZES else 'portrait',
        prompt=' '.join(str(data.get('prompt') or '').split()), negative=' '.join(str(data.get('negative') or '').split()),
        scene_cn=' '.join(str(data.get('scene_cn') or '').split())[:80], raw=str(text or ''))


def validate(plan: ScenePlan, stage: int, allow_intimate: bool = True) -> str:
    """本地硬规则；合格返回空串，否则返回原因（回灌给模型重写，也写日志）。decline 的计划不校验画面字段。

    `allow_intimate=False`（运行时默认，配置 `image_allow_intimate`）：内衣款（lingerie/underwear/bra/panties…）任何阶段都不放行，
    只留到睡裙/泳装一级——这个角色画风偏幼态，「幼态脸 + 内衣」对平台风控是高危组合。
    """
    if plan.decline:
        return '' if plan.decline_reason else 'decline 为真时必须写 decline_reason'
    if not plan.prompt:
        return 'prompt 为空'
    if len(plan.prompt.split()) > 110:
        return 'prompt 太长（≤70 词）'
    text = f'{plan.prompt}, {plan.outfit_note}'
    term = _has(text, _HARD_BAN)
    if term:
        return f'含不允许的内容「{term}」（裸露/性相关/未成年向）'
    term = _has(text, _MODERN)
    if term:
        return f'含现代物件「{term}」：她的世界没有手机电脑，自拍请写成面向镜头的近景'
    if re.search(r'rating\s*:', plan.prompt, re.I):
        return 'prompt 里不要写 rating 标签（代码会加）'
    stage = int(stage)
    term = _has(text, _TIER_INTIMATE)
    if term and (stage < 5 or not allow_intimate):
        return f'「{term}」在当前关系阶段不允许'
    term = _has(text, _TIER_SENSITIVE)
    if term and stage < 4:
        return f'「{term}」在当前关系阶段不允许'
    if plan.rating == 'sensitive' and stage < 4:
        return '当前关系阶段只能 rating=general'
    if (_has(text, _TIER_INTIMATE) or _has(text, _TIER_SENSITIVE)) and plan.rating != 'sensitive':
        return '带私密感的衣着必须标 rating=sensitive'
    return ''


def assemble(plan: ScenePlan, artist: str = DEFAULT_ARTIST, uc: str = DEFAULT_UC) -> ImageRequest:
    """把计划拼成生图请求：画师串 + 分级标签 + 人数占位 + 服装改动 + 模型写的画面；负面词按分级加固。"""
    parts = [artist.strip().rstrip(','), f'rating:{plan.rating}', '1girl, solo',
             anchor_tags(plan.outfit_ref, bool(plan.outfit_note))]
    prompt = re.sub(r'(?i)\b(1girl|solo)\b\s*,?\s*', '', plan.prompt).strip()
    if plan.outfit_note:
        parts.append(plan.outfit_note.rstrip(','))
    parts.append(prompt.rstrip(','))
    guard = ['nsfw', 'nude', 'nipples'] if plan.rating == 'general' else ['nsfw', 'nude', 'nipples', 'explicit', 'genitalia']
    extra = [t.strip() for t in plan.negative.split(',') if t.strip()][:5]
    negative = ', '.join(dict.fromkeys(guard + extra + [DRIFT_NEGATIVE, uc]))
    width, height = SIZES.get(plan.shape, SIZES['portrait'])
    return ImageRequest(prompt=', '.join(p for p in parts if p), negative=negative, width=width, height=height)


# ---- 没有上下文时的「房间自拍」占位（骰主 2026-11-22 定）：不调模型，直接按时段和心情拼一条简单的 ----
_PLACEHOLDER_LIGHT = (
    (5, 11, 'soft morning sunlight through the window'),
    (11, 17, 'bright daylight from the window'),
    (17, 20, 'warm golden dusk light through the window'),
    (20, 24, 'warm lamp light, night outside the window'),
    (0, 5, 'dim lamp light, night outside the window'),
)
_PLACEHOLDER_EXPRESSION = {'开心': 'bright smile', '困倦': 'sleepy eyes, soft yawn-like smile', '害羞': 'shy blush, small smile',
                           '委屈': 'slightly pouting', '好奇': 'curious look, head tilt', '紧张': 'nervous small smile'}


def placeholder_plan(situation: Situation) -> ScenePlan:
    """房间里的简单自拍：标准修女服、上半身、面向镜头、教会宿舍小房间。没有任何上下文可依时用，不花写词的时间和 token。"""
    import time as _time
    hour = _time.localtime(situation.now).tm_hour
    light = next(text for start, end, text in _PLACEHOLDER_LIGHT if start <= hour < end)
    expression = _PLACEHOLDER_EXPRESSION.get(situation.mood, 'gentle smile')
    prompt = (f'upper body, looking at viewer, {expression}, slight head tilt, '
              f'simple small room in a church dormitory, wooden desk and bed in the background, {light}, depth of field')
    return ScenePlan(outfit_ref='standard', rating='general', shape='portrait', prompt=prompt,
                     scene_cn='房间里的简单自拍（没有上下文时的占位）')


def build_messages(situation: Situation, retry_note: str = '', allow_intimate: bool = True) -> list:
    system = SYSTEM_PROMPT.replace('__PORTRAITS__', describe_for_prompt()).replace(
        '__TIER5__', _TIER5_FULL if allow_intimate else _TIER5_SAFE)
    user = situation.describe() + '\n\n请写这一刻的画面提示词。'
    if retry_note:
        user += f'\n\n【上一次不合格：{retry_note}。请重写。】'
    return [{'role': 'system', 'content': system}, {'role': 'user', 'content': user}]


class PromptWriter:
    """调前台模型写计划；两次内写不出合格的返回 None（调用方不画图，不要拿一张「随便什么」的图顶上）。"""

    def __init__(self, gateway, max_tokens: int = 3000, temperature: float = 0.8, allow_intimate: bool = True):
        self.gateway = gateway
        self.allow_intimate = allow_intimate
        self.max_tokens = max_tokens
        self.temperature = temperature

    def write(self, situation: Situation, session_key: str = '') -> tuple[ScenePlan | None, list]:
        """返回 (计划或 None, 过程日志[(尝试序号, 原因/ok)])。"""
        trace, note = [], ''
        for attempt in range(1, 3):
            req = ModelRequest(messages=build_messages(situation, note, self.allow_intimate), model='',
                               temperature=self.temperature,
                               max_tokens=self.max_tokens)
            try:
                reply = self.gateway.chat(req, kind=KIND, session_key=session_key)
            except Exception as exc:  # noqa: BLE001
                logger.exception('画面导演：模型请求异常')
                trace.append((attempt, f'异常 {type(exc).__name__}'))
                return None, trace
            if not getattr(reply, 'ok', False):
                trace.append((attempt, f'网关失败 {getattr(reply, "error_code", "")}'))
                return None, trace
            plan = parse_plan(getattr(reply, 'text', ''))
            if plan is None:
                note = '输出不是合法 JSON，只输出要求的 JSON 对象'
                trace.append((attempt, note))
                continue
            reason = validate(plan, situation.stage, self.allow_intimate)
            if reason:
                note = reason
                trace.append((attempt, reason))
                continue
            trace.append((attempt, 'ok'))
            return plan, trace
        return None, trace
