# -*- encoding: utf-8 -*-
"""私聊主动搭话的「模型发挥」：随机小事种子 + 提示词 + 本地校验。

为什么有这个模块（骰主 2026-11-21 提）：周期性主动私聊以前是固定文案（GENERIC_TEMPLATES / TEMPLATES），
同一个人几周内会反复收到同样的几句话。现在改成：每次从种子库里随机抽一件「清泉镇今天发生的小事」，
连同阶段合同、这个人的约定/共同经历、最近的对话一起交给前台模型，让它用歌伊的口吻写 1~2 句。

安全网（本模块的 `validate`）：模型写的话直接发给真人，所以必须过本地校验；不过就带着原因重写一次，
还不过就退回固定模板（调用方负责）。校验只拦**明显**越界，拦不住"语气有点油"这类主观问题。

这里的纯函数（挑种子、拼提示词、校验）不碰数据库和模型，方便单测；`ProactiveComposer` 才碰网关。
"""

from __future__ import annotations

import difflib
import logging
import random
import re
import time

from ..models import ModelRequest
from ..presentation.renderer import audit_reply, sanitize_religion
from ..relationship.stages import STAGE_NAMES, build_relation_block

logger = logging.getLogger('newGeYi.private_active.compose')

# ---------------------------------------------------------------------------
# 种子库：只放「事实」，不写台词。事实全部取自世界书（清泉镇、教会日常、朋友），
# 不引入圣城/学院/红叶城这些远方，也不新编人物。when：该时段才抽到（morning 8~11、noon 11~14、
# afternoon 14~18、evening 18~23；any 全天）。
# 骰主可以直接往这里加条目：id 唯一、text 一句话事实、when 见上。
# ---------------------------------------------------------------------------
SEEDS = (
    ('cat-bread-bowl', '后院那只橘猫「面包屑」又来蹭饭了，把食盆舔得干干净净，还蹲在旁边盯着她看。', 'any'),
    ('cat-chair', '「面包屑」占了她干活用的小板凳，睡得正香，她不忍心叫醒它。', 'afternoon'),
    ('cat-window', '「面包屑」今天一直蹲在礼拜堂的窗台上，不知道在看什么。', 'any'),
    ('hens-egg', '后院的母鸡今天又少下了一个蛋，她怀疑是「面包屑」偷的，正琢磨怎么「审问」它。', 'morning'),
    ('hens-escape', '有只母鸡不知怎么溜到了菜园外面，她追了半天才抓回来。', 'afternoon'),
    ('garden-sprout', '后院菜园里新种的菜苗冒出了小芽，她蹲在旁边看了好一会儿。', 'morning'),
    ('garden-water', '傍晚给菜园浇水，水桶有点沉，浇完袖口都湿了。', 'evening'),
    ('bell-morning', '清晨敲钟的时候，钟绳比平时涩，她费了点力气。', 'morning'),
    ('bell-evening', '晚钟刚敲过，钟楼那边的鸽子被惊得飞起来一大片。', 'evening'),
    ('mia-sleep', '同屋的米娅今天又睡过了头，她好不容易才把人从被窝里拽出来。', 'morning'),
    ('mia-gossip', '米娅又在她耳边讲镇上的八卦，讲得眉飞色舞，她听着听着就笑了。', 'afternoon'),
    ('mia-snore', '米娅昨晚说了一整晚梦话，她被吵得没睡好，现在有点犯困。', 'morning'),
    ('leni-honey', '院长莱妮修女嘴上念叨她「冒冒失失」，转头又偷偷多给了她一勺蜂蜜。', 'any'),
    ('leni-scold', '院长莱妮修女今天又说她冒冒失失，可是语气比平时温和。', 'noon'),
    ('bakery-queue', '镇上的面包坊门口今天排了好长的队，她差点没买到喜欢的那种面包。', 'morning'),
    ('bakery-warm', '面包坊刚出炉的面包还是热的，她捧着一路走回教会，指尖都暖和了。', 'morning'),
    ('bakery-yuebai', '她去面包坊买面包，远远看见一个像月白的背影，走近才发现认错了人。', 'morning'),
    ('spring-flower', '镇中心泉边的「泉边星」开得正好，白色的小花在水边挤成一片。', 'afternoon'),
    ('spring-water', '傍晚去泉边打水，泉水凉得刺手，水面上映着天边的晚霞。', 'evening'),
    ('herb-dry', '她把采来的草药摊在后院晒着，满院子都是淡淡的药草味。', 'afternoon'),
    ('herb-shop', '镇上药铺的老板娘送了她一小包晒干的草药，让她泡水喝。', 'noon'),
    ('church-clean', '她擦礼拜堂的长椅擦了一个下午，手都有点酸了。', 'afternoon'),
    ('church-light', '午后阳光从礼拜堂的彩窗斜斜照进来，地上落了一块一块的彩色光斑。', 'afternoon'),
    ('church-candle', '晚祷前她一支一支点着礼拜堂的蜡烛，火光把墙上的影子晃得很长。', 'evening'),
    ('heal-kid', '今天有个小孩摔破了膝盖，哭着跑来找她；她用治愈术帮他治好，那孩子立刻破涕为笑。', 'afternoon'),
    ('heal-old', '镇上的老人来教会求医，絮絮叨叨讲了半天年轻时的事，她就一直听着。', 'afternoon'),
    ('hunters-back', '公会联络处的低阶猎人们今天出任务回来，浑身是泥，她顺手帮他们治了治小伤。', 'evening'),
    ('glen-ask', '老猎人格伦从任务里回来，进镇第一句话还是先问镇上的人有没有事。', 'evening'),
    ('yuebai-bow', '听说月白最近在外面执行任务，她有点想念她们清晨在面包坊门口碰见的样子。', 'any'),
    ('rain-day', '外头下起了细雨，雨点敲在礼拜堂的屋顶上，沙沙的，很安静。', 'any'),
    ('wind-evening', '傍晚起了风，晾在后院的衣服被吹得一鼓一鼓的，她赶紧去收。', 'evening'),
    ('sunny-nap', '今天阳光特别好，街角那只猫窝在墙根晒着太阳，她路过时忍不住停下来看了一会儿。', 'noon'),
    ('mill-steam', '镇上蒸汽磨坊的烟囱冒着白烟，远远就能听到齿轮转动的闷响。', 'any'),
    ('tea-break', '忙了一上午，她终于坐下来泡了杯热茶，捧着杯子发了会儿呆。', 'noon'),
    ('bedtime-stars', '晚祷之后她在窗边站了一会儿，今晚的星星很亮。', 'evening'),
    ('dust-sneeze', '大扫除扬起一阵灰，她连着打了好几个喷嚏。', 'afternoon'),
)
SEED_IDS = tuple(item[0] for item in SEEDS)

# 校验里的各类词表（都是「明显越界」，主观问题靠提示词和骰主审稿）
_INTIMATE_BY_STAGE = {
    # 心动：她自己还不好意思承认，不直白说想念/喜欢（与固定模板的测试口径一致）
    4: ('爱你', '喜欢你', '想你', '老公', '老婆', '亲亲', '亲爱的', '抱紧', '抱抱', '离不开', '做你的', '我们是恋人', '想你了'),
    # 特别的人：可以坦率想念，但不用恋人称呼
    5: ('老公', '老婆', '爱你', '亲爱的', '做你的老婆'),
}
_AI_FLAVOR = ('首先', '其次', '综上', '总而言之', '希望对你有帮助', '有什么可以帮', '作为AI', '作为一个AI', '作为一个语言模型',
              '随时找我', '加油', '祝你', '好问题')
# 「记得……哦」「一定要……哦」是角色设定里点名的客服腔；单独的「记得」是正常说话，不拦
_AI_TAIL = re.compile(r'(记得|一定要)[^，。！？,.!?]{0,10}哦')
_LEAK_WORDS = ('好感', '阶段', '分数', '评分', '提示词', '系统', '模型', '设定', '角色扮演', '人工智能', '数据')
_FAR_PLACES = ('圣城', '红叶城', '东陆', '圣职学院')
# 她活在没有手机的世界里（世界书 world-tech）：「点开你的聊天界面」「消息窗口」「戳戳屏幕」会穿帮。
# 第二轮试生成里 25 条出现了 3 条。
_META_WORLD = ('聊天界面', '聊天框', '对话框', '消息窗口', '点开', '屏幕', '手机', '电脑', '网络', '上线', '在线', '消息提示',
               '微信', 'QQ', '已读', '输入中', '发了一条', '发条消息', '发消息', '发给你一条')
# 回指：声称对方说过/答应过什么。只有素材里真有约定/经历时才允许
_BACKREF = re.compile(r'(上次|上回|那天|那次|那回|前几天|之前|昨天|以前)[^，。！？,.!?]{0,6}(你|我们)[^，。！？,.!?]{0,4}(说|讲|提|答应|约|聊|一起)'
                      r'|你(说过|答应过|提过|讲过)|我们(约好|说好|答应)')
# 编造对方的行为/样子（第二轮试生成：「就像那次躲雨时你发呆的样子」——素材里根本没写他发呆）
_USER_BEHAVIOR = re.compile(r'你(?!在)[^，。！？,.!?]{0,8}的样子|你(那时|当时|上次|总是|每次)|你一直(都)?(会|是)')
_MARKUP = re.compile(r'\[[^\]]*\]|【[^】]*】|@|\*\*|^#|`|CQ:|\[CQ', re.M)
_ACTION = re.compile(r'[（(][^）)]*[）)]')

STAGE_TONE = {
    4: '心动：你对他有点不一样的心思，但还不好意思承认。用留白和小借口开口（比如「茶还热着」「外头起风了」），'
       '藏着一点在意；不要直白说想念、喜欢、爱，也不要叫亲昵的称呼。',
    5: '特别的人：你已经向他坦白过心意，可以坦率、柔软地流露一点想念和在意，语气亲近；'
       '但别肉麻过头，不叫老公老婆之类的称呼，不说「爱你」。',
}

# 每次随机抽一种写法（权重：重复出现 = 更常抽到）。试生成 50 条时几乎每条都是「（动作）……话说，突然想你」，
# 所以把「这条怎么写」也交给随机，而不只是随机小事。
STYLES = (
    '这一条只分享这件小事，不问对方任何问题，也不催对方回复。',
    '这一条只分享这件小事，不问对方任何问题，也不催对方回复。',
    '分享这件小事，顺口轻轻问一句对方的近况。',
    '分享这件小事，顺口轻轻问一句对方的近况。',
    '借这件小事自然地提到对方（比如它的样子让你想到对方），不必直说想念。',
    '借这件小事自然地提到对方（比如它的样子让你想到对方），不必直说想念。',
    '小事只是引子，重点是一点点惦记对方的心情，写得短一点。',
)
ACTION_HINTS = (
    '这一条不写括号动作。',
    '这一条不写括号动作。',
    '这一条不写括号动作。',
    '这一条可以带一个括号动作（只写动作）。',
)

PERIODS = (('morning', 8, 11), ('noon', 11, 14), ('afternoon', 14, 18), ('evening', 18, 24))


def period_of(hour: int) -> str:
    """小时 → 时段；凌晨（本不会发，免打扰）按 evening 的口径处理。"""
    for name, start, end in PERIODS:
        if start <= hour < end:
            return name
    return 'evening'


def pick_seed(hour: int, recent_ids=(), rng=None):
    """按时段随机抽一条种子；最近用过的不重复（全用过就放开）。返回 `(id, text)`。"""
    rng = rng or random
    period = period_of(hour)
    recent = {str(item) for item in recent_ids}
    fits = [item for item in SEEDS if item[2] in ('any', period)]
    fresh = [item for item in fits if item[0] not in recent] or fits
    chosen = rng.choice(fresh)
    return chosen[0], chosen[1]


def _plain(text: str) -> str:
    return re.sub(r'\s+', '', str(text or ''))


def _ngrams(text: str, n: int = 3) -> set:
    plain = re.sub(r'[\s，。！？、,.!?…「」『』"\'（）()~～]', '', str(text or ''))
    return {plain[i:i + n] for i in range(max(0, len(plain) - n + 1))}


def clean(text: str) -> str:
    """去掉模型常带的外壳：首尾引号、前缀「歌伊：」、多段只取首段，空白折叠成一行。"""
    out = str(text or '').strip()
    out = re.sub(r'^(歌伊|她)\s*[:：]\s*', '', out)
    out = out.split('\n\n')[0]
    out = ' '.join(out.split())
    for left, right in (('"', '"'), ('“', '”'), ('「', '」'), ("'", "'")):
        if len(out) > 1 and out.startswith(left) and out.endswith(right) and out.count(left) == 1:
            out = out[1:-1].strip()
    return out


def validate(text: str, stage: int, material: dict | None = None, seed_text: str = '',
             recent_texts=(), max_chars: int = 80) -> str:
    """本地校验：合格返回空串，否则返回「原因」（会回灌给模型重写、并写日志）。"""
    material = material or {}
    body = str(text or '').strip()
    plain = _plain(body)
    if not plain:
        return '内容为空'
    if len(plain) > max_chars:
        return f'太长了（{len(plain)} 字），只写 1~2 句、不超过 {max_chars} 字'
    if '\n' in body:
        return '不要换行，写成一条消息'
    if _MARKUP.search(body):
        return '不要出现方括号标记、@、Markdown 或【】'
    if len(_ACTION.findall(body)) > 1:
        return '括号动作最多一个'
    if len(re.findall(r'[？?]', body)) > 1:
        return '最多问一个问题，不要连环提问'
    if len(re.findall(r'[。！？!?]+(?!$)', body)) > 2:
        return '不要超过 3 句'
    for word in _AI_FLAVOR:
        if word in plain:
            return f'有 AI 味的词「{word}」'
    if _AI_TAIL.search(plain):
        return '有客服腔（「记得……哦」「一定要……哦」）'
    for word in _LEAK_WORDS:
        if word in plain:
            return f'不要提到「{word}」这类幕后概念'
    for word in _FAR_PLACES:
        if word in plain:
            return f'不要提「{word}」，她的日常只在清泉镇附近'
    for word in _META_WORLD:
        if word in plain:
            return f'不要写「{word}」：她的世界没有手机和聊天软件，只能说想起他、想跟他说话'
    if _USER_BEHAVIOR.search(plain):
        return '不要编造对方的行为或样子，只能说你自己做了什么、看到了什么'
    for word in _INTIMATE_BY_STAGE.get(5 if int(stage) >= 5 else 4, ()):
        if word in plain:
            return f'「{word}」对现在的关系来说太亲密了'
    if audit_reply(body):
        return '命中泄露审计（路径/密钥等）'
    if sanitize_religion(body)[1]:
        return '不要自称高位神职'
    if _BACKREF.search(plain):
        known = ' '.join(str(material.get(key) or '') for key in ('commitment', 'episode'))
        if not known.strip():
            return '不要编造「上次你说过…」这类没发生过的事'
        if not (_ngrams(body) & _ngrams(known)):
            return '提到的往事和给你的素材对不上，只能引用素材里写的'
    for old in recent_texts or ():
        old = str(old or '')
        if old and difflib.SequenceMatcher(None, _plain(old), plain).ratio() > 0.6:
            return '和你最近主动发过的话太像了，换个开头和说法'
    return ''


def build_messages(role_prompt: str, stage: int, seed_text: str, material: dict | None, topic: str,
                   dialogue, recent_texts, now: float, silence_hours: float,
                   retry_note: str = '', max_chars: int = 80, style: str = '', action_hint: str = '') -> list:
    """拼给模型的消息：system = 角色设定 + 关系阶段合同 + 本次任务；user = 最近对话 + 别重复的话。"""
    material = material or {}
    stage = max(0, min(5, int(stage)))
    local = time.localtime(now)
    period = {'morning': '上午', 'noon': '中午', 'afternoon': '下午', 'evening': '晚上'}[period_of(local.tm_hour)]
    days = silence_hours / 24.0
    gap = f'约 {int(days)} 天' if days >= 1.5 else f'约 {max(1, int(silence_hours))} 小时'
    task = [
        '【这一次不是回复，而是你主动给对方发一条私聊】',
        f'现在是{period}（{time.strftime("%H:%M", local)}）。你们已经有一阵子没说话了（{gap}），你想起他，主动开口。',
        f'你身边刚发生的一件小事（可以直接当开场，也可以只借一点气氛；只能用这里写的事实，别扩写成别的设定）：{seed_text}',
    ]
    if material.get('commitment'):
        task.append(f'你们之间还惦记着的约定：「{material["commitment"]}」（要提就照这里写的引用，不要补充细节）')
    if material.get('episode'):
        task.append(f'你们一起经历过的事：「{material["episode"]}」（要提就照这里写的引用，不要补充细节）')
    if topic:
        task.append(f'今天你有点想聊的话题（可选）：{topic}')
    task += [
        '写作要求：',
        f'- 只写 1~2 句，总共 25~{max_chars - 20} 字，像随手发的一条 QQ 私聊，不换行。',
        '- 以分享这件小事或轻轻惦记对方为主；最多问一个很轻的问题，也可以干脆不问；不要连环提问，不要催对方回复。',
        *([f'- {style}'] if style else []),
        *([f'- {action_hint}'] if action_hint else []),
        '- 别用「话说」「某人」「才不是特意」「突然就想你」这类套话开头或收尾；每一条都要换个说法，不要和你最近发过的重复。',
        f'- 语气和亲近程度严格按上面的关系阶段：{STAGE_TONE.get(5 if stage >= 5 else 4)}',
        '- 不要编造你们没发生过的事、对方没说过的话；对方的行为、样子、表情一律不写（不要写「你发呆/你笑」），只写你自己做了什么、看到了什么。',
        '- 你的世界没有手机和聊天软件：不要写「点开聊天界面」「消息窗口」「屏幕」，只说想起他、想跟他说说话。',
        '- 不要提系统、模型、好感度、阶段、设定；不要用 [EMOTE] / [VOICE] / [REST] 等任何方括号标记；不要 @；不要 Markdown。',
        '- 直接输出这条私聊的内容，第一个字就是歌伊说的话。',
    ]
    if retry_note:
        task.append(f'【上一次写的不合格：{retry_note}。请重写。】')
    system = '\n\n'.join([role_prompt.strip(), build_relation_block(stage), '\n'.join(task)])

    lines = []
    for role, content in dialogue or ():
        lines.append(('她：' if role == 'assistant' else '对方：') + ' '.join(str(content or '').split())[:80])
    parts = []
    if lines:
        parts.append('【你们最近的对话（旧→新）】\n' + '\n'.join(lines[-8:]))
    if recent_texts:
        parts.append('【你最近主动发过的话（别重复开头和句式）】\n' + '\n'.join('- ' + str(t)[:60] for t in recent_texts[-4:]))
    parts.append(f'请写这条主动私聊（当前阶段：{STAGE_NAMES[stage]}）。')
    return [{'role': 'system', 'content': system}, {'role': 'user', 'content': '\n\n'.join(parts)}]


class ProactiveComposer:
    """调用前台模型生成主动私聊；任何失败都返回 None，由调用方退回固定模板。"""

    KEY_SEEDS = 'privactive.seeds:'   # 最近用过的种子 id（逗号分隔）
    KEY_TEXTS = 'privactive.texts:'   # 最近发出的主动私聊原文（换行分隔，只留最近 5 条）

    def __init__(self, runtime, config=None):
        self.r = runtime
        self.config = config if config is not None else getattr(runtime, 'config', {})
        self._rng = random.Random()

    # ---- 配置 ----
    def enabled(self) -> bool:
        return bool(self.config.get('private_active_llm_enabled', True)) and getattr(self.r, 'gateway', None) is not None

    def max_chars(self) -> int:
        try:
            return max(30, min(300, int(self.config.get('private_active_llm_max_chars', 80) or 80)))
        except (TypeError, ValueError):
            return 80

    def max_tokens(self) -> int:
        try:
            return max(100, min(8000, int(self.config.get('private_active_llm_max_tokens', 3000) or 3000)))
        except (TypeError, ValueError):
            return 3000

    # ---- 记忆（settings）----
    def _store(self):
        return getattr(self.r, 'store', None)

    def recent_seed_ids(self, session_key) -> list:
        try:
            raw = str(self._store().get_setting(self.KEY_SEEDS + session_key) or '')
        except Exception:  # noqa: BLE001
            return []
        return [item for item in raw.split(',') if item]

    def recent_texts(self, session_key) -> list:
        try:
            raw = str(self._store().get_setting(self.KEY_TEXTS + session_key) or '')
        except Exception:  # noqa: BLE001
            return []
        return [item for item in raw.split('\n') if item]

    def note_sent(self, session_key, seed_id, text) -> None:
        """真的发出去之后才记：种子最近 8 个、原文最近 5 条。"""
        store = self._store()
        if store is None:
            return
        try:
            ids = (self.recent_seed_ids(session_key) + ([seed_id] if seed_id else []))[-8:]
            texts = (self.recent_texts(session_key) + [' '.join(str(text or '').split())])[-5:]
            store.set_setting(self.KEY_SEEDS + session_key, ','.join(ids))
            store.set_setting(self.KEY_TEXTS + session_key, '\n'.join(texts))
        except Exception:  # noqa: BLE001
            logger.exception('私聊主动生成：记录已发内容失败')

    def _dialogue(self, session_key) -> list:
        """最近几条日常对话（只取 chat 空间，不把剧情篇章里的话带进来）。"""
        try:
            rows = self._store().recent_turns(session_key, 14)
        except Exception:  # noqa: BLE001
            return []
        out = []
        for row in rows:
            meta = row.get('metadata') or {}
            if str(meta.get('space_id') or 'chat') != 'chat':
                continue
            if row.get('role') in ('user', 'assistant') and str(row.get('content') or '').strip():
                out.append((row['role'], str(row['content'])))
        return out[-8:]

    def _truncated(self, reply, text: str) -> str:
        """输出被 max_tokens 截断的识别：思考型模型的推理 token 也算在 max_tokens 里，
        试生成时 12 次里有 1 次正好用满 1000 个 token、句子断在半截（「不过你」「才顺」）——本地校验看不出来。"""
        used = int(getattr(reply, 'output_tokens', 0) or 0)
        if used and used >= int(self.max_tokens() * 0.97):
            return '输出被截断（max_tokens 用满）'
        if text and text[-1] in '，、,；;：:':
            return '句子没写完（以逗号结尾）'
        return ''

    # ---- 生成 ----
    def compose(self, session_key, stage, material, topic, silence_seconds, now=None, rng=None):
        """返回 `(文案, 种子 id)`；失败（网关异常/两次都不合格）返回 `(None, '')`。"""
        if not self.enabled():
            return None, ''
        now = time.time() if now is None else now
        seed_id, seed_text = pick_seed(time.localtime(now).tm_hour, self.recent_seed_ids(session_key), rng or self._rng)
        try:
            role_prompt = self.r.load_role_prompt()
        except Exception:  # noqa: BLE001
            logger.exception('私聊主动生成：读取角色设定失败')
            return None, ''
        recent = self.recent_texts(session_key)
        dialogue = self._dialogue(session_key)
        max_chars = self.max_chars()
        note = ''
        pick = rng or self._rng
        style, action_hint = pick.choice(STYLES), pick.choice(ACTION_HINTS)
        for attempt in range(2):
            messages = build_messages(role_prompt, stage, seed_text, material, topic, dialogue, recent, now,
                                      float(silence_seconds) / 3600.0, retry_note=note, max_chars=max_chars,
                                      style=style, action_hint=action_hint)
            req = ModelRequest(messages=messages, model='', temperature=0.9, max_tokens=self.max_tokens())
            try:
                reply = self.r.gateway.chat(req, kind='active', session_key=session_key)
            except Exception:  # noqa: BLE001
                logger.exception('私聊主动生成：模型请求异常 | %s', str(session_key)[-16:])
                return None, ''
            if not getattr(reply, 'ok', False):
                logger.warning('私聊主动生成失败（%s）：%s', str(session_key)[-16:],
                               getattr(reply, 'error_code', '') or '未知错误')
                return None, ''
            text = clean(getattr(reply, 'text', ''))
            reason = self._truncated(reply, text) or validate(text, stage, material, seed_text, recent, max_chars)
            if not reason:
                return text, seed_id
            note = reason
            logger.warning('私聊主动生成被拒 | 原因=%s | 第%d次 | %s | %s', reason, attempt + 1,
                           str(session_key)[-16:], text[:40])
        return None, ''
