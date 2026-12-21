# -*- encoding: utf-8 -*-
"""私聊生成观测：把「这一轮到底送出去了什么」压成一组扁平、有界的数值。

为什么要单独一个模块：`PromptBuilder.build()` 与 `Runtime._ask()` 都已经顶在
`tools/ratchet_baseline.json` 的行数基线上（build=377 行、runtime/app.py 1486 行），
往它们内部塞统计会直接把棘轮打红；更要紧的是**观测键必须与
`providers/usage_probe.safe_observations()` 的白名单一致**——那里出现一个未登记的键
或一个非标量值，丢掉的是**整份 observations**（不是丢一个键）。所以键名与取值口径
集中在这里维护，测试再用白名单反向校验一次。

口径取自**组装过程**而不是回头猜 system 文本：
`record_parts()` 记录的是 `system_parts` 每一次 append 的边界与标题类别，
所以角色原文里有多少空行都不会把分块切错；`record_stage()` / `record_story()` /
`record_immersion()` 复用 build 里**已经算出来的**那几个值，不额外检索。

四条硬约束（破了就等于把诊断做成噪音）：
- 只读 `build()` 的产物与内存里已有的 `msg`/`cfg`：不重复检索世界书与记忆、
  不重复调用 `images.plan_for()`、不改评分与回复内容；
- **绝不为观测碰数据库**：世界书关掉时不再查一次空间，只认 Runtime 已经冻结在
  `msg.memory_space_id` 上的值，拿不到就把 mode 记成 `unknown`（宁缺，不猜）；
- 值只有数值/布尔/None/受控枚举词，不写正文、昵称、QQ、会话 key、渠道名；
- 观测出问题绝不能影响回复：取不到的量就不写这个键，不抛异常给调用方。
"""

from __future__ import annotations

import dataclasses

from ..memory.spaces import exploration_enabled
from ..models import ModelRequest

# ==================== system 分块 ====================
# 每一次 append 都带一个类别，聚合时按类别求和；表外的一律算 other，
# 于是 sum(各块) 恒等于 system 字符数——测试据此核对没有漏算。
_ROLE = 'role'
_EMOTE = 'emote'
_EMOTE_MARK = ('【可用表情包', '【可用立绘')
_KIND_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ('worldbook', ('【人物档案', '【世界书资料')),
    ('memory', ('【群友印象卡片', '【对方的印象卡片', '【该群友在私聊中给你的印象',
                '【对方在群聊中的印象', '【双方经历与约定')),
    ('recap', ('【你们演过', '【你们一起演过')),
    ('scene', ('【正在发生', '【当前场景', '【刚刚发生', '【故事至今')),
    ('immersion', ('【玩家设定', '【沉浸剧情', '【本轮发生在一段共同演出的故事里')),
    ('relation', ('【此刻你与对方的关系', '【这一轮你心里有件事', '【你们的关系刚刚近了一步',
                  '【你今天想跟对方说的一件小事', '【刚才那句有点太亲近了',
                  '【重写要求', '【私聊剧情节奏')),
    ('clause', ('【资料使用纪律', '【剧情探索模式', '【群聊语气', '【时间感知',
                '【对话场景', '【本群背景', '【输出要求（重发）')),
)

# mode 是**实际生成路径**，不是猜测：group=群聊，chat=普通私聊，
# story=私聊世界书增量，immersion=带设定卡的沉浸演出。
# 四者都不是时（世界书关闭且消息没冻结空间）记 unknown，不硬塞成 chat。
_MODE_GROUP = 'group'
_MODE_CHAT = 'chat'
_MODE_STORY = 'story'
_MODE_IMMERSION = 'immersion'
_UNKNOWN = 'unknown'

# ModelRequest 由 A 单（models/providers/storage）演进：字段还没落地时要能退化，
# 否则 B 的改动没法单独合并。只在 import 时反射一次，热路径不再看类型。
_REQUEST_FIELDS = frozenset(field.name for field in dataclasses.fields(ModelRequest))

_BLOCK_KEYS = {
    'worldbook': 'worldbook_chars',
    'memory': 'memory_chars',
    'scene': 'scene_chars',
    'recap': 'recap_chars',
    'immersion': 'immersion_chars',
    'relation': 'relation_chars',
    'clause': 'clause_chars',
    'other': 'other_chars',
}


def _kind_of(text: str, index: int) -> str:
    """给一段 system 块归类：索引 0 一定是角色原文，其余按标题首行认。"""
    if index == 0:
        return _ROLE
    head = text.split('\n', 1)[0]
    if head.startswith(_EMOTE_MARK):
        return _EMOTE
    for kind, markers in _KIND_MARKERS:
        if head.startswith(markers):
            return kind
    return 'other'


class ObservedParts(list):
    """`system_parts` 的记账壳：每次 append 都留一条 (字符数, 类别)。

    只记长度和类别，不记内容——于是这套东西既能精确分块，又不会把提示词正文
    或用户数据带进任何地方。observe 为 None 时退化成普通 list。
    """

    __slots__ = ('_sink',)

    def __init__(self, items, observe):
        super().__init__(items)
        self._sink = None if observe is None else observe.setdefault('blocks', [])
        self._record(0, items[0])

    def append(self, item, category: str | None = None):
        """category 给得出就按它归块，给不出才回落到标题表。

        长期记忆那种块开头是「关于这位群友的已知信息」「旧的自身记忆」之类，
        不在标题表里，靠猜会整段记成 other——所以由调用点直接说清它是什么。
        """
        super().append(item)
        self._record(len(self) - 1, item, category)

    def _record(self, index: int, item, category: str | None = None) -> None:
        if self._sink is None:
            return
        text = item if isinstance(item, str) else str(item)
        self._sink.append((len(text), category or _kind_of(text, index)))


def record_parts(items, observe: dict | None):
    """把 `system_parts` 换成记账壳；observe 为空时行为与普通 list 完全一致。"""
    return ObservedParts(items, observe)


def record_stage(observe: dict | None, stage):
    """记下 build 里已经读到的关系阶段；None = 这一轮没有该值（群聊/功能关闭）。"""
    if observe is not None:
        observe['stage'] = _UNKNOWN if stage is None else int(stage)
    return stage


def record_entries(observe: dict | None, count: int) -> None:
    """记下世界书**真正注入了多少条**。

    不能拿「注入了几个块」当条数：常驻档案是一块 N 条、检索命中是另一块 M 条，
    按块数算永远是 1 或 2，看着像观测坏了。条数只能由组装处 len() 出来。
    """
    if observe is not None:
        observe['worldbook_entries'] = max(0, int(count))


def record_immersion(observe: dict | None, builder, msg):
    """记下有没有沉浸设定卡——它决定这一轮算 immersion 还是 chat。"""
    card = builder._immersion_card(msg)
    if observe is not None:
        observe['immersion'] = card is not None
    return card


def _exploration(builder, msg) -> bool:
    """剧情探索开关（世界书增量）：优先用消息上冻结的值，整轮口径一致。"""
    flag = getattr(msg, 'story_mode_enabled', None)
    if flag is not None:
        return bool(flag)
    try:
        return bool(exploration_enabled(builder.store, msg.session.as_text()))
    except Exception:  # noqa: BLE001 - 开关读不出来按「没开」处理
        return False


def record_story(observe: dict | None, builder, msg):
    """这一轮开没开「剧情探索」（世界书增量），顺手记一笔观测值。

    严格只看独立探索开关，**不再**把「挂在篇章空间里」也算成剧情：篇章归沉浸管，
    2026-11-27 骰主要求只按开关放宽检索条目上限，别让开关一开就整轮换口径。
    """
    story_on = _exploration(builder, msg)
    if observe is not None:
        observe['story'] = bool(story_on)
    return story_on


def _story(observe: dict, msg):
    """True/False/None：None 表示这一轮没人算过、也不许为此再查一次库。"""
    if 'story' in observe:
        return bool(observe['story'])
    flag = getattr(msg, 'story_mode_enabled', None)
    return None if flag is None else bool(flag)


def _mode(observe: dict, msg) -> str:
    if getattr(msg, 'is_group', False):
        return _MODE_GROUP
    if observe.get('immersion'):
        return _MODE_IMMERSION
    story = _story(observe, msg)
    if story is None:
        return _UNKNOWN
    return _MODE_STORY if story else _MODE_CHAT


# ==================== 历史与当前消息 ====================
def _message_text(message) -> str:
    """一条 wire message 的纯文本；图片消息的 content 是分段列表。"""
    content = message.get('content') if isinstance(message, dict) else None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return '\n'.join(part['text'] for part in content
                         if isinstance(part, dict) and isinstance(part.get('text'), str))
    return ''


def _image_count(message) -> int:
    content = message.get('content') if isinstance(message, dict) else None
    if not isinstance(content, list):
        return 0
    return sum(1 for part in content
               if isinstance(part, dict) and str(part.get('type', '')) == 'image_url')


def _history(messages) -> tuple[int, int, int, int]:
    """真正送出去的历史（不含 system 与最后那条当前消息）的四项计数。

    必须在**裁剪之后**数：build 已按 max_context_chars 从新到旧截过一轮，
    按数据库里的条数报会把「没发出去」的历史算进成本。
    """
    user_turns = user_chars = assistant_turns = assistant_chars = 0
    for message in list(messages)[1:-1]:
        if not isinstance(message, dict):
            continue
        size = len(_message_text(message))
        if message.get('role') == 'user':
            user_turns += 1
            user_chars += size
        else:
            assistant_turns += 1
            assistant_chars += size
    return user_turns, user_chars, assistant_turns, assistant_chars


def describe_request(observe: dict | None, messages: list[dict], msg, kind: str,
                     level: int, cfg: dict) -> dict:
    """一次生成请求的观测信封：纯数值、固定键、有界（≤32 项）。

    只放「能判断成本涨在哪」的量：稳定前缀、动态资料分块、历史、当前消息。
    任一取不到的键直接不写——`usage_probe` 是整份校验的，塞 None 冒充数字没意义。
    """
    scratch = observe or {}
    blocks = scratch.get('blocks', [])
    totals = dict.fromkeys(_BLOCK_KEYS.values(), 0)
    worldbook_entries = None
    prefix_chars = emote_chars = 0
    for chars, kind_of_block in blocks:
        if kind_of_block == _ROLE:
            prefix_chars += chars
        elif kind_of_block == _EMOTE:
            emote_chars += chars
        else:
            key = _BLOCK_KEYS.get(kind_of_block)
            if key is None:
                continue
            totals[key] += chars
            if kind_of_block == 'worldbook':
                worldbook_entries = (worldbook_entries or 0) + 1
    if scratch.get('worldbook_entries') is not None:
        # 组装处给了真实条数就用它；只有拿不到时才退回「块数」这个下界。
        worldbook_entries = int(scratch['worldbook_entries'])
    user_turns, user_chars, assistant_turns, assistant_chars = _history(messages)
    system_chars = sum(chars for chars, _kind in blocks)
    observations = {
        'mode': _mode(scratch, msg),
        'rel_stage': scratch.get('stage', _UNKNOWN),
        'is_active': kind == 'active',
        'active_level': int(level),
        'system_chars': system_chars,
        'prefix_chars': prefix_chars,
        'emote_chars': emote_chars,
        'stable_prefix_chars': prefix_chars + emote_chars,
        'worldbook_entries': worldbook_entries or 0,
        'current_chars': len(str(getattr(msg, 'text', '') or '')),
        'image_count': _image_count(messages[-1]) if messages else 0,
        'history_turns': user_turns + assistant_turns,
        'history_chars': user_chars + assistant_chars,
        'history_user_turns': user_turns,
        'history_user_chars': user_chars,
        'history_assistant_turns': assistant_turns,
        'history_assistant_chars': assistant_chars,
        'context_chars': system_chars + user_chars + assistant_chars,
        'max_context_chars': int(cfg.get('max_context_chars', 32000)),
        'max_tokens': int(cfg.get('fast_max_tokens', 8192)),
    }
    observations.update(totals)
    temperature = cfg.get('fast_temperature', 0.7)
    if isinstance(temperature, (int, float)) and not isinstance(temperature, bool):
        observations['temperature'] = float(temperature)
    return observations


def build_request(observe: dict | None, messages: list[dict], msg, kind: str, level: int,
                  cfg: dict, request_id: str) -> ModelRequest:
    """拼 `ModelRequest`；`observations`/`request_id` 字段尚未落地时自动退回旧签名。

    observations 只是旁路信封：渠道层看不到它、回复也不受它影响，
    所以宁可退化成「没有观测」也不能因为模型层没升级让整轮回复失败。
    """
    kwargs = {
        'messages': messages,
        'model': cfg.get('fast_model', 'gemini-3.8-flash-medium'),
        'temperature': float(cfg.get('fast_temperature', 0.7)),
        'max_tokens': int(cfg.get('fast_max_tokens', 8192)),
    }
    if 'request_id' in _REQUEST_FIELDS and request_id:
        kwargs['request_id'] = request_id
    if 'observations' in _REQUEST_FIELDS:
        observations = describe_request(observe, messages, msg, kind, level, cfg)
        if observations:
            kwargs['observations'] = observations
    return ModelRequest(**kwargs)


def turn_observations(result, rendered_text: str, raw_text: str, plain_reply: str,
                      is_group: bool = False) -> dict:
    """写进私聊 assistant turn 的观测字段：模型给了多少 / 实际发出多少。

    `visible_*` 是用户真正看到的，`raw_*` 是模型原始可见输出（未去标记、未截断），
    两者的差就是排版与截断吃掉的量——「越聊越长」要么长在 raw、要么长在排版，
    分开记才判得出来。

    请求关联只认**网关回填的** `ModelResult.request_id`：重试链里最后一次尝试不一定
    是最终发出去的那次，拿本侧生成的 ID 去配对会把「没采用的重写」记成已发。
    拿不到就不写这个键——宁缺，不猜。群聊不记（一轮里多人，逐会话诊断无意义）。
    """
    if is_group:
        return {}
    raw_chars = len(str(raw_text or ''))
    visible_chars = len(str(plain_reply or ''))
    paragraphs = sum(1 for line in str(plain_reply or '').split('\n') if line.strip())
    data = {
        'visible_chars': visible_chars,
        'visible_paragraphs': paragraphs,
        'raw_chars': raw_chars,
        'raw_delta': raw_chars - visible_chars,
    }
    request_id = ''
    try:
        request_id = str(getattr(result, 'request_id', '') or '')
    except (AttributeError, TypeError, ValueError):
        request_id = ''
    if request_id:
        data['request_id'] = request_id
    model_text = getattr(result, 'text', '') or ''
    if model_text:
        data['model_chars'] = len(str(model_text))
    rendered_len = len(str(rendered_text or ''))
    if rendered_len:
        data['rendered_chars'] = rendered_len
    return data
