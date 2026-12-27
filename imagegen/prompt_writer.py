# -*- encoding: utf-8 -*-
"""画面导演：让后台模型顺着歌伊「此刻的处境」写 NovelAI V5 提示词，再过本地约束。

画面导演与参考图分工：
- **角色属性交给精确参考**（见 portraits.py）：画面只写动作、表情、镜头、场景、光线与道具。
  处境明确要求的临时换装仍通过 outfit_note 表达。
- 先分析画面亮点和搜索词，再用完整本地词表查词；最终提示词不靠固定串，仍过系统提示词约束 + 本地硬规则（`validate`）：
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
from . import prompt_search, v5_prompt
from .client import SIZES, ImageRequest
from .outfit import CONFLICT, WRITER_RULE, plan_conflicts, scene_conflicts
from .portraits import DEFAULT_PORTRAIT, describe_for_prompt, normalize_key
from .situation import Situation

logger = logging.getLogger('newGeYi.imagegen.writer')

KIND = 'image_prompt'    # 跟随前台渠道，单独标记用量

# 画师串：骰主确认沿用 V4.5 实测预设 7，V5 参考图会覆盖画风与服装细节。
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

SYSTEM_PROMPT = """你是歌伊的「画面导演」：根据她此刻的处境，写一条 NovelAI V5 生图提示词，画出「此刻的歌伊」。

【世界观】清泉镇处于中世纪到蒸汽时代之间，没有手机、电脑、电灯、网络。
她活动的范围是清泉镇和附近（教会礼拜堂与钟楼、后院菜园与母鸡、橘猫「面包屑」、面包坊、泉边、药铺、山路与野外）。

【角色属性交给「精确参考」】选择最贴合当下场景的立绘，只将编号写进 outfit_ref：
__PORTRAITS__
硬规则：
1. 正负提示词都不要写她的姓名、身份、性别、年龄、发型发色、五官、体型、饰品或立绘衣着。角色属性由参考图锚定。
2. **例外**：只有这一刻换了衣服且没有对应的立绘（如睡裙、雨披、围裙），才在 outfit_note 里用英文写衣服。outfit_ref 仍选最接近的一款。
   **必须有依据**才换：处境里写了她在睡前/洗漱后/换衣服，或对方明确点名了某种衣着。没有依据就留空——不要自作主张给她换睡裙；「自拍/看看你现在的样子」不等于换衣服。
3. 只写画面：动作姿势、表情、镜头景别与角度、场景与背景、光线与时间、天气、手里的小物件和身边的小动物。
4. 用户明确指定画面时，优先忠实保留她的动作、场景、光线和构图，聊天上下文只补缺项。自拍或主动配图才优先取材于「她此刻真的会发生的事」，从处境里取材（时间、她醒着还是快睡了、对话里的事、她刚说的话、今天的小事）；不要编造处境里没有的人物；
   对方不入画，需要时用「looking at viewer」表现她在对着对方。
5. 不要出现任何现代物件：手机、电脑、屏幕、相机；对方想要「自拍」时，画成她面向镜头的近景/半身像（upper body, looking at viewer），不要写 selfie。
6. 写法：自然语言短句为主（英文），少量 danbooru 标签做镜头/构图锚点（upper body, from side, looking at viewer, cowboy shot, depth of field 等）；
   总长 ≤ 70 词；不要写画质词（masterpiece/best quality 之类，代码会处理）；不要写画师名。
7. 构图要有故事感，不要千篇一律的「站着对镜头微笑」。有明确镜头要求（全身、远景、特写、侧面等）就照写；没有要求时才按画面目的选景别，自拍默认 upper body 或 cowboy shot。特写注意参考图的衣着可能不完整，
   只有表情本身就是重点时才用，且要写明服装可见的构图（比如 close-up on face and shoulders）。

【分镜规则：先选发生的一瞬，再落笔】
- 有明确画面就忠实保留它。信息少时，从她眼下的地点、对话和世界观找一个可见动作，背景、景别与光线只补到能看懂这个动作。\
无依据不加固定场景、潮流画法、指定光色、额外人物或非必要道具。
- 主动作由「谁做、接触点在哪里、动作结果是什么」组成。接触点只在道具或肢体确实入画时交代，不必替画外的手分配事情、\
不强求复杂手势。用短标签定关键物体、景别和机位；物体与人的空间关系用一句简洁英文说明，同时只留一套不冲突的景别。
- 光线要跟场景一致。需要它讲故事时，说明从哪来、照亮什么；信息不足就留白，不替每张图指定逆光、虚化或特定调色。\
检查主体和动作在所选裁切范围内看得清。
- 反向只补当前画面最可能发生的可见错误。有遮挡风险就针对「遮挡」而不是否定物件；想保留某种纹理、画中文字或特定构图时，\
不要又在反向排除它。基础画质和既有分级继续交给程序，不手抄一遍。没有具体风险，额外反向可留空。

【输出】只输出一个 JSON 对象（第一个字符是 {，最后一个字符是 }，不要代码围栏、不要解释），字段：
{"decline": false, "decline_reason": "", "outfit_ref": "standard|travel|ceremony|casual",
 "outfit_note": "", "rating": "general|sensitive", "shape": "portrait|landscape|square",
 "prompt": "英文提示词", "negative": "额外的负面词，最多 5 个短 tag，可空", "scene_cn": "一句中文：这张图画的是什么"}
decline 为 true 时只需要 decline_reason，其余字段可以留空。"""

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
    role_caption: str = ''
    role_position: str = ''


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
    caption = data.get('role_caption')
    position = data.get('role_position')
    return ScenePlan(
        role_caption=' '.join(caption.split()) if isinstance(caption, str) else '',
        role_position=position if position in ('left', 'center', 'right') else '',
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
    if len(plan.role_caption) > 200 or len(plan.role_caption.split()) > 24:
        return 'role_caption 只写简短的英文角色局部标签'
    text = f'{plan.prompt}, {plan.outfit_note}, {plan.role_caption}'
    term = _has(text, _HARD_BAN)
    if term:
        return f'含不允许的内容「{term}」（裸露/性相关/未成年向）'
    term = _has(text, _MODERN)
    if term:
        return f'含现代物件「{term}」：她的世界没有手机电脑，自拍请写成面向镜头的近景'
    if re.search(r'rating\s*:', f'{plan.prompt}, {plan.role_caption}', re.I):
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


# Only explicit request phrases may introduce these changes; never infer them from chat or image-model output.
_BARE_LEGS = re.compile(r'裸腿|光腿|露腿|露出双腿|\bbare legs\b', re.I)
_SLENDER_ADULT = re.compile(
    r'少女体型|少女体态|青春纤细|纤细的成年体态|\bslender adult proportions\b', re.I,
)
_NEGATED_CUE = re.compile(r'(?:不|不要|不用|避免|别)(?:让|画成|画出)?(?:她|歌伊)?\s*$|\b(?:no|not|without)\s*$', re.I)


def _explicit(cue: re.Pattern, scene: str) -> bool:
    return any(not _NEGATED_CUE.search(scene[:match.start()]) for match in cue.finditer(scene))


_BODY_TERMS = ('bare legs', 'bare leg', 'bare thighs', 'exposed legs', 'bare legged', 'slender', 'petite',
               'youthful', 'young girl', 'childlike', 'teenage', 'adolescent', 'teen', 'leggy',
               'curvy', 'body shape', 'proportions')
_ROLE_IDENTITY = ('hair', 'eye color', 'iris color', 'blue eyes', 'green eyes', 'brown eyes',
                  'geyi', 'identity', 'face shape', 'nun', 'girl', 'woman', 'female')
_ROLE_OUTFIT = re.compile(r'\b(?:bare[- _]+legs?|bare[- _]+thighs|barefoot|bare[- _]+feet|exposed[- _]+legs)\b', re.I)


def _local_role(plan: ScenePlan, requested_scene: str, locked_outfit: bool) -> str:
    caption = [tag.strip() for tag in plan.role_caption.split(',') if tag.strip()]
    tags = [tag for tag in caption if not _has(tag.replace('-', ' '), _BODY_TERMS + _ROLE_IDENTITY)]
    if not locked_outfit and _explicit(_BARE_LEGS, requested_scene):
        tags.append('bare legs')
    if _explicit(_SLENDER_ADULT, requested_scene):
        tags.append('slender adult proportions')
    return ', '.join(dict.fromkeys(tags))


def assemble(plan: ScenePlan, artist: str = DEFAULT_ARTIST, uc: str = DEFAULT_UC, *,
             model: str = '', requested_scene: str = '', locked_outfit: bool = False) -> ImageRequest:
    """拼接画师串、分级、明确的换装和画面。角色属性由精确参考负责。"""
    artist = artist.strip().rstrip(',')
    tail = ''
    extra = [t.strip() for t in plan.negative.split(',') if t.strip()]
    negative = ', '.join(dict.fromkeys(extra[:5] + [uc]))
    caption = position = ''
    if model.startswith('nai-diffusion-5-'):
        if requested_scene:
            caption = _local_role(plan, requested_scene, locked_outfit)
            position = plan.role_position
        artist, tail, negative = v5_prompt.compose(artist, plan.prompt, extra, uc, requested_scene, caption)
    parts = [artist, f'rating:{plan.rating}']
    prompt = re.sub(r'(?i)\b(1girl|solo)\b\s*,?\s*', '', plan.prompt).strip()
    if plan.outfit_note:
        parts.append(plan.outfit_note.rstrip(','))
    parts.append(prompt.rstrip(','))
    parts.append(tail)
    width, height = SIZES.get(plan.shape, SIZES['portrait'])
    return ImageRequest(prompt=', '.join(p for p in parts if p), negative=negative, width=width, height=height,
                        role_caption=caption, role_position=position)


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


def build_messages(
    situation: Situation, retry_note: str = '', *, locked_outfit: bool = False, model: str = '',
    evidence: dict | None = None,
) -> list:
    system = SYSTEM_PROMPT.replace('__PORTRAITS__', describe_for_prompt())
    if model.startswith('nai-diffusion-5-'):
        system = system.replace('最多 5 个短 tag', '最多 4 个短 tag') + v5_prompt.SCENE_WRITER_RULES
    if locked_outfit:
        system += WRITER_RULE
    user = situation.describe() + '\n\n请写这一刻的画面提示词。'
    if evidence is not None:
        system += prompt_search.EVIDENCE_RULE
        user += prompt_search.render_evidence(evidence)
    if retry_note:
        user += f'\n\n【上一次不合格：{retry_note}。请重写。】'
    return [{'role': 'system', 'content': system}, {'role': 'user', 'content': user}]


def _search_allowed(text: str, locked_outfit: bool) -> bool:
    """查词只提供普通艺术表现候选，不放宽最终画面规则。"""
    normalized = text.replace('_', ' ').replace('-', ' ')
    if _has(normalized, _HARD_BAN + _MODERN + _TIER_INTIMATE + _TIER_SENSITIVE):
        return False
    if re.search(r'色情|裸体|露点|挑逗|性行为|乳头|阴茎|阴道|幼女|未成年|内衣|胸罩|内裤|'
                 r'\b(?:fetish|erotic|lewd|porn|arousal|crotch)\b|rating\s*:', normalized, re.I):
        return False
    return not (locked_outfit and scene_conflicts(normalized))


class PromptWriter:
    """前台画面导演：先规划查词，再写最终计划（仍最多重写一次）；失败不画图。"""

    def __init__(self, gateway, max_tokens: int = 6000, temperature: float = 0.8, allow_intimate: bool = True):
        self.gateway = gateway
        self.allow_intimate = allow_intimate
        self.max_tokens = max_tokens
        self.temperature = temperature

    def _search(self, situation: Situation, session_key: str, locked_outfit: bool) -> tuple[dict | None, str]:
        req = ModelRequest(
            messages=prompt_search.build_search_messages(situation, locked_outfit=locked_outfit),
            model='', temperature=0.4, max_tokens=2800, thinking_effort='low',
        )
        try:
            reply = self.gateway.chat(req, kind=KIND, session_key=session_key)
        except Exception as exc:  # noqa: BLE001 - 网关边界
            logger.exception('画面导演：第一阶段查词规划模型请求异常')
            return None, f'第一阶段查词规划异常 {type(exc).__name__}'
        if not getattr(reply, 'ok', False):
            return None, f'第一阶段查词规划网关失败 {getattr(reply, "error_code", "")}'
        try:
            evidence = prompt_search.prepare_evidence(
                extract_json(getattr(reply, 'text', '')), lambda text: _search_allowed(text, locked_outfit),
            )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.warning('画面导演：第一阶段查词失败 %s', type(exc).__name__)
            return None, f'第一阶段查词失败 {type(exc).__name__}'
        logger.debug('画面导演：扫描 %d 条词表，检索 %d 项', evidence['scanned_rows'], len(evidence['queries']))
        return evidence, ''

    def write(
        self, situation: Situation, session_key: str = '', *, locked_outfit: bool = False, model: str = '',
    ) -> tuple[ScenePlan | None, list]:
        """返回 (计划或 None, 过程日志[(尝试序号, 原因/ok)])。"""
        evidence, failure = self._search(situation, session_key, locked_outfit)
        if evidence is None:
            return None, [(0, failure)]
        trace, note = [], ''
        for attempt in range(1, 3):
            messages = build_messages(
                situation, note, locked_outfit=locked_outfit, model=model, evidence=evidence,
            )
            req = ModelRequest(messages=messages, model='',
                               temperature=self.temperature,
                               max_tokens=self.max_tokens, thinking_effort='max')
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
            if locked_outfit and plan.decline:
                trace.append((attempt, '显式换装请求被画面导演婉拒'))
                return None, trace
            if not (model.startswith('nai-diffusion-5-') and situation.request):
                plan.role_caption = plan.role_position = ''
            if locked_outfit and not plan.decline and (
                plan_conflicts(plan) or _ROLE_OUTFIT.search(plan.role_caption)
                or _explicit(_BARE_LEGS, situation.request)
            ):
                trace.append((attempt, CONFLICT))
                return None, trace
            reason = validate(plan, situation.stage, self.allow_intimate)
            if reason:
                note = reason
                trace.append((attempt, reason))
                continue
            trace.append((attempt, 'ok'))
            return plan, trace
        return None, trace
