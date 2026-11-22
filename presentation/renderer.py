# -*- encoding: utf-8 -*-
"""渲染器：把模型输出变成安全、合规的可发送消息。

原则：模型只负责语言，动作/格式由程序决定。
- 只允许 [EMOTE:名称]（映射到已安装表情）与单个 @ 当前发言人
- 其他 OP / CQ 码一律剥离，禁止模型输出任意路径/参数
- 空回复、超长回复被拦截
- 表情包：emote_enabled 总开关；一条消息最多一张；同一会话不连用同一张；
  未知名称或图片缺失时静默移除标签，绝不把 [EMOTE:...] 原样发出去
- 回复审计：命中本机路径/凭据特征时整条不发（见 AUDIT_RULES 说明）

发送为什么用 CQ 码而不是 OP 码（2026-09 对照 OlivOS 源码实测）：
onebotSDK.formatMessage() 固定按 old_string 解析待发消息，而 API.__message_router
会先把插件给的串按 app.json 的 message_mode(tx) 解析、再按 SDK 侧格式(rx) 取出。
两种 rx 下实测结果：
    rx=old_string   : 发 OP → 转成 CQ ✓   | 发 CQ → 原样 CQ ✓
    rx=olivos_string: 发 OP → 原样 OP ✗   | 发 CQ → 原样 CQ ✓
只有 CQ 码在两种情况下都能被 formatMessage 解析成图片；发 OP 码在
rx=olivos_string 时会被当纯文本发出去（[OP:image,...] 直接显示在群里）。
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import threading
import time

from ..config import BASE_DIR, SKIP_ACTIVE, get_data_dir, get_state_dir
from ..models import IncomingMessage, RenderedReply
from ..routing.group_other_ai import mask_other_ai_names

logger = logging.getLogger('newGeYi.renderer')

# 发送统一用 CQ 码（原因见模块开头）
SEND_AT = '[CQ:at,qq=%s]'
SEND_IMAGE = '[CQ:image,file=%s]'


def escape_message_text(text: str, *, parameter: bool = False) -> str:
    """按 CQ/OP 文本规则编码；只让程序生成的白名单动作保留语法。"""
    text = str(text).replace('&', '&amp;').replace('[', '&#91;').replace(']', '&#93;')
    return text.replace(',', '&#44;') if parameter else text

# 立绘表：名称 -> {'file': 文件名, 'desc': 什么时候用}
#
# 为什么放在数据文件里而不是写死在代码里（2026-09 改）：
# 立绘属于**素材**，会随整合包替换、增删。写死在代码里意味着「换一张图要改代码 + 跑测试」，
# 而且模型根本不知道每张图长什么样、该什么时候发。
# 现在换成：emotes.json 描述「有哪些立绘、各自什么时机」，
# 提示词里的【可用立绘】由它自动生成 —— 加一张图只需要改数据。
EMOTE_TABLE_FILE = 'emotes.json'
# file 留空时按「文件名主干 == 名称」找，这些扩展名都认
IMAGE_SUFFIXES = ('.png', '.jpg', '.jpeg', '.webp', '.gif')

# ===== 立绘节流：硬闸门 =====
# 提示词里写了「每 5 条最多 1 张」这类纪律，但**模型不一定听**——线上实测过。
# 只靠提示词的后果就是群里说一句甩一张图，看起来像刷屏机器人。
# 所以这里再兜一层，而且这一层是**确定性**的：不满足就静默把标记摘掉，
# 文字照常发出去（少一张图无所谓，整条不发才是事故）。
EMOTE_MIN_GAP_SECONDS = 180      # 同一会话两次发图至少隔这么久
EMOTE_WINDOW_REPLIES = 5         # 滑动窗口：最近这几条回复里最多出现 1 张
EMOTE_HOURLY_CAP = 6             # 同一会话每小时上限

# 内置兜底表：插件包里的 emotes.json 读不到时才用。
# 本插件故意留空——歌伊的素材全部由 data/emotes.json 描述，代码里不写死任何角色素材。
EMOTE_MAP: dict[str, str] = {}


def load_emote_table(paths) -> dict:
    """从若干候选路径里读第一份能用的 emotes.json，返回 {名称: {'file','desc'}}。

    读不到就返回空字典（调用方自己决定兜底），不抛异常——
    素材文件缺失不该让插件起不来。
    """
    for path in paths:
        try:
            if not path or not os.path.exists(path):
                continue
            with open(path, 'r', encoding='utf-8') as f:
                raw = json.load(f)
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        items = raw.get('emotes') if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            continue
        table: dict[str, dict] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            name = str(item.get('name', '')).strip()
            if not name:
                continue
            table[name] = {
                'file': str(item.get('file', '') or '').strip(),
                'desc': str(item.get('desc', '') or '').strip(),
            }
        if table:
            return table
    return {}

OP_TAG_RE = re.compile(r'\[OP:[^\]]*\]')
CQ_TAG_RE = re.compile(r'\[CQ:[^\]]*\]')
EMOTE_RE = re.compile(r'[\[【［]\s*(?:EMOTE|emote|发送了表情包|表情包|立绘)\s*[:：]\s*([^\]】］]+)[\]】］]')
VOICE_TAG_RE = re.compile(
    r'[\[【［]\s*(?:VOICE|语音|voice)\s*[:：]\s*(?:(?P<emotion>[^|\]】］]+)\s*\|\s*)?(?P<text>[^\]】］]+)[\]】］]',
    re.I,
)
# 自我保护：模型判断「这个群我待不下去」时可以退场。
# 允许几种写法，防止模型换了个词就整条漏进群里（[REST] 后面没有原因也算触发）。
REST_TAG_RE = re.compile(
    r'[\[【［]\s*(?:REST|rest|休息|回避)\s*(?:[:：]\s*)?([^\]】］]*)[\]】］]',
    re.I,
)
# 模型可能写 OP 或 CQ 两种形态的 @，统一归一化
AT_TAG_RE = re.compile(r'\[(?:OP:at,id|CQ:at,qq)=([^,\]]+)[^\]]*\]')
# 入参侧：@码 → @名字（第二组是为了把 `,name=…` 取出来，见 op_codes_to_plain）
AT_CODE_RE = re.compile(r'\[(?:OP:at,id|CQ:at,qq)=([^,\]]+)((?:,[^\]]*)?)\]')
# 输出侧：模型爱写 `【@123456】` / `【@某人】`，括号+数字对读者毫无意义
AT_BRACKET_RE = re.compile(r'[\[【［]\s*@\s*([^\]】］\s]{1,40})\s*[\]】］]')
# 输出侧：没括号的光杆 @数字（`@1732011974 我错了`）
AT_BARE_NUMBER_RE = re.compile(r'(?<![\w@])@(\d{5,12})(?!\d)')
FENCE_RE = re.compile(r'```[\s\S]*?```|`[^`\n]+`')

# 模型表示「这次不回复」的标记（主动搭话用 SKIP_ACTIVE，另兼容常见写法）。
# 只要标记出现在回复里，就整轮丢弃不下发：漏发一条只是少说一句，
# 而标记本身漏进群里会让角色瞬间出戏（调研里反复出现的翻车点）。
SILENT_MARKS = (SKIP_ACTIVE, '[NO_REPLY]', '【不回复】')

# 模型经常把标记写得**没有括号**：线上实测 11 次整条发出 `歌伊忽略`（10-30~10-31，
# 横跨 4 个群），另外 `[歌伊忽略]`、`（歌伊忽略）` 这类写法也出现过。
# 只要整条消息去掉括号/空白/标点之后等于这些内核，就同样按「不回复」丢弃。
SILENT_CORES = ('歌伊忽略', '不回复', 'NOREPLY')

# 判定「整条只是标记」时忽略的字符：括号、引号、空白、标点、markdown 修饰符
_MARK_JUNK_RE = re.compile(
    r'[\s【】\[\]（）()<>《》「」『』"\'`*#·\-—_。,，、!！?？…~～:：;；]')


def is_silent_reply(text: str) -> bool:
    """模型输出是否表示「这次不回复」。"""
    cleaned = str(text or '').strip()
    if not cleaned:
        return False
    if any(mark and mark in cleaned for mark in SILENT_MARKS):
        return True
    core = _MARK_JUNK_RE.sub('', cleaned).upper()
    return bool(core) and core in {item.upper() for item in SILENT_CORES}


# ===== 回复审计：防泄露的最后一道闸门 =====
# 为什么要有这一层（2026-09 新增）：
# 提示词里写了「不泄露本机路径/凭据」，但模型不一定听；而这一条一旦漏了就是**不可逆**的
# ——消息已经发进群里，撤回也来不及。所以凡是「绝对不能发生」的事，都不能只写在提示词里，
# 代码里得再拦一道。（这个思路来自开源项目 qq-bridge 的回复审计设计。）
#
# 做法：命中就**整条不发**，而不是把敏感片段抠掉。抠掉之后剩下的半句往往残缺、更奇怪，
# 而且会把问题掩盖掉——日志里也就看不到模型真的犯过。
#
# 误伤是有代价的（用户那边表现为「她突然不说话」），所以每条规则都加了边界约束，
# 避免把网址、正常数字误判成路径/密钥；命中时写一条 warning，带上规则名和片段，方便定位。
AUDIT_RULES = (
    # Windows 盘符路径。前面不能紧跟字母数字，否则 http:// 里的 "p:/" 会被误判成本机路径。
    (re.compile(r'(?<![A-Za-z0-9])[A-Za-z]:[\\/]'), '本机路径'),
    # Unix 家目录/系统目录。前面不能紧跟字母数字或点，否则网址里的 x.com/home/ 会被误判。
    (re.compile(r'(?<![A-Za-z0-9.\-])/(?:home|Users|root|etc|var|opt|srv)/'), '本机路径'),
    # 凭据字样后面跟着赋值号，例如 token= / api_key: / 密钥＝
    # ⚠️ 这里**不能用 `\b`**：Python 的 `\w` 包含汉字，而「的api_key=」里
    # 「的」和「a」之间没有词边界 → 整条规则失效，只有空格分隔才拦得住。
    # 2026-11-03 审查实测：「我的api_key=…」「密钥是sk-…」全都放行。
    (re.compile(r'(?i)(?<![A-Za-z0-9])(?:api[_-]?key|access[_-]?token|auth[_-]?token'
                r'|secret|password|passwd|credential'
                r'|密码|密钥|口令|令牌|私钥)\s*[:=：＝]'), '凭据'),
    # 典型密钥字面量（同样不能用 \b，理由同上）
    (re.compile(r'(?i)(?<![A-Za-z0-9])sk-[A-Za-z0-9_\-]{12,}'), '密钥'),
    # 32 位以上的十六进制串（要求至少含一个字母，免得把一长串纯数字误判成密钥）
    (re.compile(r'(?<![0-9a-fA-F])(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{32,}(?![0-9a-fA-F])'),
     '疑似密钥'),
    # 上游服务商安全拦截/策略拒绝报错泄露
    (re.compile(r'(?i)(?:The prompt could not be submitted|Generative AI Prohibited Use policy|'
                r'violate[s]? Google\'s|ai\.google\.dev/gemini-api|'
                r'content management policy|content filter|'
                r'HARM_CATEGORY_|SAFETY_RATING|'
                r'Request was rejected due to safety policies)'), '上游服务商安全策略拦截报错'),
    # 模型思考前言漏网：整行只有一个 **粗体标题**（线上实测形如 **My Response**）。
    # strip_english_preamble 会先尝试把它连同后面的英文计划一起砍掉；
    # 走到这里说明还有残留，那就整条不发——发出去就是把思考过程发进群。
    (re.compile(r'(?m)^\s*\*\*[^*\n]{2,80}\*\*\s*$'), '模型思考前言'),
)


def audit_reply(text: str) -> str:
    """回复审计：命中返回「规则名（片段）」，没命中返回空串。

    只判能不能发，不做任何改写——改写会让人以为模型没犯过错。
    """
    if not text:
        return ''
    for pattern, label in AUDIT_RULES:
        found = pattern.search(text)
        if found:
            return f'{label}｜命中片段 {found.group(0)[:40]!r}'
    return ''


# ===== 神职头衔削弱（2026-11 新增，防 QQ 内容风控）=====
# 为什么要这一层：v2.9.0 世界书上线后她身边全是教会设定，跟人玩「封官过家家」时
# 开始自称「本教皇」「本大主教」，还顺手给别人封大主教。
# 线上实测（turns 表 715 条回复）：自称神职高位 44 条 = 6.2%，且集中在同一分钟连发十几条。
# 「自称宗教领袖」是 QQ 内容风控最敏感的一类，成串命中后果不可逆——消息发出去就收不回来。
#
# 口径（很重要）：**只削头衔，不删背景**。修女、教会、祈祷、礼拜堂、净化术是她的职业和
# 住处，一个字都不动；教皇／大主教／主教／圣女／祭司／先知这几个「位置」才是问题。
# 她想过家家的瘾照样过——换成世俗头衔（本队长／本店长／本大魔王）风控不管。
#
# 为什么是替换而不是整条不发：这条只是玩梗过火，不是错误输出。
# 整条砍掉的代价是她突然不说话（用户那边看起来像坏了），替换之后语义还在，
# 而且「本大主教」→「本小姐」的中二感一点没丢。
#
# 顺序有讲究：`大主教大人` 包含 `主教大人`，必须长的在前，否则会替成「大大人」。
RELIGION_SELF_TITLE = (
    ('本大主教', '本小姐'),
    ('本教皇', '本小姐'),
    ('本主教', '本小姐'),
    ('本圣女', '本小姐'),
    ('本祭司', '本小姐'),
    ('本先知', '本小姐'),
)
RELIGION_ADDRESS_TITLE = (
    ('大主教大人', '大人'),
    ('教皇大人', '大人'),
    ('主教大人', '大人'),
    ('圣女大人', '大人'),
    ('祭司大人', '大人'),
)


def sanitize_religion(text: str) -> tuple[str, int]:
    """把「自称神职高位」换掉，返回 (新文本, 替换处数)。

    只处理她**自称**和**称呼对方**这两种明确形态；修女／教会／祈祷这些背景词一律不动
    ——那是她的职业与住处，去掉就不是歌伊了。
    """
    if not text:
        return text, 0
    hits = 0
    for pattern, replacement in RELIGION_SELF_TITLE + RELIGION_ADDRESS_TITLE:
        count = text.count(pattern)
        if count:
            text = text.replace(pattern, replacement)
            hits += count
    return text, hits


# ===== 「把写稿备忘当台词发出去」检测（2026-11-01 线上实测）=====
# 小群 1894435455，一条 B 站愚人节剧情视频触发的**主动搭话**，模型把写给自己的提纲整段发了出去：
#
#     （或者顺着刚才聊的边狱话题发出来的），作为歌伊，可以结合愚人节剧情被创飞的梗、
#     或者画风突变女仆卡戎/马娘那些离谱镜像世界来吐槽或搭话。
#     - 风格：口语、30~70字以内，自然，不换行，可带一个动作或[EMOTE]。
#     - 注意情绪立绘：惊讶/死鱼眼/晕乎乎等。选“惊讶”或“死鱼眼”都很贴切。
#     - 构思：这个愚人节剧情简直精神污染啊，看完感觉整个人都要被卡戎的车来回碾两遍了
#
# 现有的三道清洗都拦不住它：不是 `【…】` 方括号（`_strip_thinking_process` ②），
# 不是 `<think>`，也不是「条列提纲 + 短标题」那种（`_strip_outline_draft` 要求有
# 纯标题行或 ≥2 个列表项且能切出台词）。而它有个非常稳定的特征：
#   **行首是「标签：」**（风格 / 构思 / 注意情绪立绘 / 字数 / 方向 …），
# 正常台词不会以这些词加冒号开头。
#
# 判据放在 render() 最前面、对**原始输出**判——放到清洗之后就认不出来了（会被改成别的形状）。
# 命中就**整条不发**：这种输出往往通篇都是提纲，抠掉标签只会剩半句不像人话的东西，
# 而且会把「模型犯过错」这件事掩盖掉（与 AUDIT_RULES 的口径一致）。
PLAN_LABEL_RE = re.compile(
    r'(?m)^[ \t]*(?:[-*•·][ \t]*)?[*_]{0,2}'
    r'(?:风格|构思|方向|思路|语气|字数|长度|要点|备注|人设'
    r'|情绪立绘|注意情绪立绘|立绘|表情|表情包|可用立绘'
    r'|回复策略|拟定回复|拟定|草稿|写作要点|输出要求)'
    r'[*_]{0,2}[ \t]*[:：]'
)
# 「作为歌伊，可以/应该…」是写给自己的指令口吻。她平时自称「人家/我」，
# 不会用第三人称给自己派活——单独成句时也是同一类泄露。
PLAN_VOICE_RE = re.compile(r'作为歌伊[，,][ \t]*(?:可以|应当|应该|要|需要|不妨|不如|最好|能)')


def looks_like_plan(text: str) -> str:
    """这条输出是「写稿备忘/提纲」还是台词？命中返回原因，没命中返回空串。"""
    if not text:
        return ''
    hit = PLAN_LABEL_RE.search(text)
    if hit:
        return f'提纲标签 {hit.group(0).strip()[:24]!r}'
    hit = PLAN_VOICE_RE.search(text)
    if hit:
        return f'写稿口吻 {hit.group(0)[:24]!r}'
    return ''


# ===== 「提示词规则回声」型思考泄露（2026-11-22 线上实例，骰主反馈）=====
# 模型（线上是 gemini-3.8-flash，思考档 low，经中转站走 Anthropic 协议）偶发把思考过程当成回复的一部分发出来，
# **整段是中文、没有换行、没有任何标记**，最后才是真正的台词：
#
#     进化？这个词听起来像是小精灵升级了一样。 某群友 调侃「歌伊进化了」，回一句俏皮的吐槽/反问即可。
#     保持自然，30-50字，不当客服，不加多余空行，可以带个动作。 短句回应：「进化？说得人家像什么魔兽进阶了一样嘛……」
#     加上表情包或语音？刚才没发过表情包，可以配一张。不发语音，语音需要克制。进化？听起来好像什么魔物进阶了一样……
#
# 它不是 <think>、不是【…】、不是「标签：」开头的提纲，所以上面几道（looks_like_plan / _strip_outline_draft /
# strip_english_preamble）都认不出来。共同特征是**模型在复述提示词里的规则**（字数、不当客服、不换行、动作、立绘/语音要不要发、
# 「回一句…即可」），而这些话歌伊作为角色永远不会说。用「规则回声」词表识别：
#   · 强特征（出现一个就算）：不当客服 / 多余空行 / 违禁AI词 / 纯文本一段 / 语音需要克制 / 短句回应 / 检查要求 …
#   · 弱特征（分 7 组，至少命中两组才算）：字数、格式、人设规则、动作规则、立绘语音规划、「回一句…即可」、转述对方的话再下指令。
# 命中后先重问一次（runtime/app.py `_retry_if_meta_leak`），重问也漏就用 `salvage_meta_leak` 取最后一段台词，取不出来才整条不发。
_META_STRONG_RE = re.compile(
    r'不当客服|别当客服|多余空行|违禁(?:AI)?词|纯文本一段|语音需要克制|短句回应|检查要求|审查指令|不自称AI|一条一段')
_META_WEAK_RES = (
    re.compile(r'\d{2}\s*[-~～—到至]\s*\d{2}\s*字|字数(?:合适|适中|符合|够|控制)|约\s*\d+\s*字'),
    re.compile(r'不换行|无换行|单段|不加[^。！？\n]{0,4}空行'),
    re.compile(r'称呼用|自称用|保持自然|符合(?:人设|性格)'),
    re.compile(r'可以带个?动作|带一个动作|动作一个|一个动作'),
    re.compile(r'(?:立绘|表情包?|语音)[^。！？\n]{0,10}(?:不用|不需要|不发|克制|可以配|没发过|发过|强行|配一张)'),
    re.compile(r'回(?:一)?句[^。！？\n]{0,14}(?:即可|就行|就好)|即可[。！]|拟定|草拟|定稿|草稿|构思'),
    re.compile(r'别长篇大论|不用\s*Markdown|是否发(?:立绘|表情)|先保持文字|也可以加一个|可以来一个'),
    re.compile(r'(?m)^[^\n「]{0,12}(?:调侃|吐槽|询问|问|说|发了)[^\n「]{0,4}「[^」\n]{2,40}」[，,]\s*(?:回|要|需要|应该|可以)'),
)
# 结构特征：编号 + 粗体小标题（「1.  **用户输入分析**：」），一条就算
_META_NUMBERED_RE = re.compile(r'(?m)^\s*\d+\.\s+\*\*[^*\n]{2,30}\*\*\s*[:：]')
_META_ANY_RES = (_META_STRONG_RE,) + _META_WEAK_RES + (_META_NUMBERED_RE,)
_SENTENCE_RE = re.compile(r'[^。！？!?\n]*[。！？!?]+[」』”"]?|[^。！？!?\n]+')
_META_QUOTE_LABEL_RE = re.compile(r'^\s*[^\s：:「]{1,8}[:：]\s*[「“]')


def detect_meta_leak(text: str) -> str:
    """这条输出里有没有「模型复述规则/计划」的思考泄露？命中返回原因，没命中返回空串。"""
    body = str(text or '')
    if len(body) < 12:
        return ''
    strong = _META_STRONG_RE.search(body)
    if strong:
        return f'规则回声 {strong.group(0)!r}'
    numbered = _META_NUMBERED_RE.search(body)
    if numbered:
        return f'编号分析 {numbered.group(0).strip()[:20]!r}'
    groups = [index for index, pattern in enumerate(_META_WEAK_RES) if pattern.search(body)]
    if len(groups) >= 2:
        return f'规则回声（{len(groups)} 组）'
    return ''


def salvage_meta_leak(text: str) -> str:
    """从泄露的输出里取出最后那段真正的台词；取不出来返回空串（调用方整条不发）。

    做法：把全文切成句子，找到**最后一句**带规则回声的，它后面的才是台词。
    必须同时满足：至少 8 个汉字、自己不再带规则回声、不以列表符号开头。
    台词被抄了两遍（先草拟、后定稿）时只留第一遍。
    """
    body = str(text or '').strip()
    if not body:
        return ''
    sentences = [item for item in _SENTENCE_RE.findall(body) if item.strip()]
    last = -1
    for index, sentence in enumerate(sentences):
        if any(pattern.search(sentence) for pattern in _META_ANY_RES) or _META_QUOTE_LABEL_RE.match(sentence):
            last = index
    if last < 0 or last >= len(sentences) - 1:
        return ''
    candidate = ''.join(sentences[last + 1:]).strip()
    candidate = re.sub(r'^[\s\-*•·：:，,。]+', '', candidate).strip()
    head = candidate[:12]
    if len(head) >= 10 and candidate.count(head) >= 2:
        candidate = candidate[:candidate.find(head, 1)].strip()
    if len(re.findall(r'[\u4e00-\u9fff]', candidate)) < 8 or detect_meta_leak(candidate):
        return ''
    return candidate


# 模型有强烈的「用括号写舞台提示」倾向。歌伊的（）动作描写是有意设计、要发出去的，
# 但同一个通道也会漏出「（内心：好烦）」这种不该出现在群里的东西——线上同类翻车点
# 在 qq-bridge 里被单独写了一条规则（它那边是括号内心戏被当成正式消息发出去）。
# 只拦「括号一开头就是自白词」的情况，正常的（歪头）（眨眼）（笑）一律不动。
INNER_MONOLOGUE_RE = re.compile(
    r'[（(]\s*(?:内心|心里|心想|暗想|心理活动|心声|脑内|os|OS|旁白)\s*[:：]?[^）)]*[）)]'
)


# ===== 英文推理前言 =====
# 线上实测（2026-10-28，Gemini 系走中转站）：模型会把「先写一段英文计划、再给中文台词」
# 整段吐出来，形如
#
#     **My Response**
#     Okay, so the user thinks I and 伊尔达 are cute... I need to sound cute.
#     （叉腰气鼓鼓）才不是什么外国歌伊啦！
#
# 它既不是 <think> 标签，也不是【…】方括号，原来的规则一条都拦不住。
# 特征很稳定：开头是纯英文（或 **粗体标题**）的行，回复本体在后面。
_CJK_RE = re.compile(r'[\u4e00-\u9fff\u3040-\u30ff]')
_BOLD_LINE_RE = re.compile(r'^\*\*[^*\n]{2,80}\*\*$')
_LATIN_RE = re.compile(r'[A-Za-z]')
# 判「这一行是英文写的」：字母够多，且中文字数远少于字母数
# （不能要求纯 ASCII——“I and 伊尔达”这种夹了人名的英文句也得认出来）
_REASON_OPENERS_RE = re.compile(
    r'^\s*(?:Okay|Ok|Alright|So|The user|User |They|He |She |I need|I should|I must'
    r'|I\'ll|Let me|Now|Given|Since|This is|We |Looking)', re.I)


def looks_english_line(line: str) -> bool:
    """这一行像不像「用英文写的推理」。"""
    stripped = str(line or '').strip()
    if not stripped:
        return False
    if _BOLD_LINE_RE.match(stripped):
        return True
    letters = len(_LATIN_RE.findall(stripped))
    cjk = len(_CJK_RE.findall(stripped))
    if letters >= 12 and letters > cjk * 3:
        return True
    # 很短的英文导语（"Okay, so..."）也算——它在中文回复里几乎不可能自然出现
    if letters >= 6 and cjk == 0 and _REASON_OPENERS_RE.match(stripped):
        return True
    return False


def strip_english_preamble(text: str) -> str:
    """砍掉回复开头的英文推理前言；整条都是前言时返回空串。

    保守原则：找不到「中文回复本体」就一个字都不动（她偶尔真的会说英文），
    只有确认后面还有中文台词时才整段砍掉前面。
    """
    if not text:
        return text
    lines = text.split('\n')
    first_reply = None
    for index, line in enumerate(lines):
        # 「有中文」还不够——英文前言里常夹着人名（"I and 伊尔达 are cute"），
        # 所以要求这一行有中文**且不像英文**才算回复本体。
        if _CJK_RE.search(line) and not looks_english_line(line):
            first_reply = index
            break
    if first_reply is not None and first_reply == 0:
        return text
    head = lines[:first_reply] if first_reply is not None else lines
    # 头部只要有一行「既不是英文、也不是粗体标题」，就认为不是前言，不动
    if any(not looks_english_line(line) for line in head if line.strip()):
        return text
    if first_reply is None:
        # 通篇英文：整条丢弃（发出去就是把思考过程发进群）
        joined = '\n'.join(lines).strip()
        if len(joined) >= 60:
            logger.warning('模型输出整条都是英文推理前言，已丢弃：%r', joined[:120])
            return ''
        return text
    logger.warning('已剥掉英文推理前言 %d 行：%r',
                   first_reply, '\n'.join(head).strip()[:120])
    kept = '\n'.join(lines[first_reply:]).strip()
    # 残留草稿：砍完前言后剩下的还是一大段英文（形如 I'm thinking... something like, "…"），
    # 说明模型从头到尾就没正经写台词——整条丢弃，绝不发出去。
    if len(_LATIN_RE.findall(kept)) > 30 and not _CJK_RE.match(kept):
        logger.warning('砍掉前言后仍是英文草稿，整条丢弃：%r', kept[:120])
        return ''
    return kept


# ===== 「条列提纲式」内心草稿（2026-10-30 线上实例）=====
# 模型偶尔会把心里那份计划原样吐出来，而不是直接说话。方括号版草稿（【拟定回复】…）
# 有专门规则拦，但纯文本提纲以前一条都拦不住：
#
#     赛博刀子：
#     - 夸歌伊厉害，但安抚熠暗"你们的赛道暂时不相交"
#     歌伊的反应：
#     - 长度约 40-60 字。一条一段。
#     - 是否发立绘？…
#     - 别长篇大论。不用 Markdown。那当然啦～（得意地昂了昂下巴）…
#
# 最后一行里才藏着真正的台词。所以这里按「最后一个元信息短语」切开，只留后面的人话；
# 切开后如果没剩下人话，就整条丢弃（宁可少说一句，也不把草稿发进群）。
_OUTLINE_META_RE = re.compile(
    r'(?:长度约|字数约|一条一段|是否发(?:立绘|表情)|不用\s*Markdown|别长篇大论|'
    r'符合(?:性格|人设)|语气(?:轻松|自然)|先保持文字|可以来一个|也可以加一个|'
    r'回复策略|思考过程|构思草稿)'
)
_OUTLINE_HEADER_RE = re.compile(r'^[^\s：:]{1,16}[：:]\s*$')
_OUTLINE_BULLET_RE = re.compile(r'^[-*•·]\s+\S')
# 同一行里「英文前言 + 中文台词」。两种真实形态都出现过：
#   ① `I should be straightforward. 诶？今天是万圣节吗？`（句号收尾）
#   ② `Here's what I'll say: "哼哼，这种事情不用搜也是…"`（**冒号 + 引号**收尾，2026-10-30 大群事故）
# 以前按行判断（strip_english_preamble）抓不到——英文和中文在同一行里。
_LEAD_EN_CHUNK_RE = re.compile(r'^\s*([^\u4e00-\u9fff【]{1,240})')
_LEAD_EN_WORD_RE = re.compile(r"[A-Za-z][A-Za-z']*")
_LEAD_EN_TAIL_RE = re.compile(r'[.?!:：][\s"“\'』」]*$')


def _strip_lead_english(text: str) -> str:
    """摘掉同一行开头的英文前言，只留后面的中文台词。

    保守约束：英文片段至少两个单词、且以 `.?!:` 之一收尾，才认为是前言——
    这样 `Token Stamp 做圆形棋子…`（专有名词开头）不会被误删。
    """
    if not text:
        return text
    match = _LEAD_EN_CHUNK_RE.match(text)
    if not match:
        return text
    chunk = match.group(1).strip()
    if len(_LEAD_EN_WORD_RE.findall(chunk)) < 2 or not _LEAD_EN_TAIL_RE.search(chunk):
        return text
    rest = text[match.end():].lstrip(' \t"“\'『「')
    if len(re.findall(r'[\u4e00-\u9fff]', rest)) < 2:
        return text
    # 台词可能被引号整体包住（"哼哼…吗～"）
    if len(rest) >= 2 and rest[0] in '“"\'『「' and rest[-1] in '”"\'』」':
        rest = rest[1:-1]
    rest = rest.rstrip('"”\'』」').strip()      # 前言吞掉了开引号、台词尾部还留着闭引号
    logger.warning('已剥掉行内英文前言：%r', chunk[:60])
    return rest.strip()


def _strip_outline_draft(text: str) -> tuple[str, bool]:
    """剥掉「条列提纲式」草稿，只留最后的台词。返回 (新文本, 是否命中)。

    保守约束（防止误伤正常回复）：
      · 只看前 12 行（草稿只可能出现在开头）；
      · 至少 2 个特征同时出现；
      · 必须有短标题行（"xxx："）或 ≥2 个列表项，纯元信息短语不算数。
    """
    if not text:
        return text, False
    lines = text.split('\n')
    signals = headers = bullets = 0
    cut_line, cut_pos = -1, 0
    for index, line in enumerate(lines[:12]):
        stripped = line.strip()
        if _OUTLINE_HEADER_RE.match(stripped):
            headers += 1
            signals += 1
        if _OUTLINE_BULLET_RE.match(stripped):
            bullets += 1
            signals += 1
        for match in _OUTLINE_META_RE.finditer(line):
            signals += 1
            cut_line, cut_pos = index, match.end()
    if signals < 2 or cut_line < 0 or (headers < 1 and bullets < 2):
        return text, False
    tail = lines[cut_line][cut_pos:]
    rest = ([tail] if tail.strip() else []) + lines[cut_line + 1:]
    cleaned = '\n'.join(rest).strip()
    cleaned = re.sub(r'^[-*•·\s：:，,。]+', '', cleaned).strip()
    if len(re.findall(r'[\u4e00-\u9fff]', cleaned)) < 4:
        logger.warning('模型输出整条都是条列提纲草稿，已丢弃：%r', text.strip()[:120])
        return '', True
    logger.warning('已剥掉条列提纲草稿（%d 行），保留台词：%r',
                   cut_line + 1, cleaned[:80])
    return cleaned, True


def collapse_duplicate_lines(text: str) -> str:
    """连续重复的同一行只留一行。

    模型在「先想、再答」时容易把答案抄两遍（**My Response** 后面接两段一模一样的中文），
    发进群里就像复读机。
    """
    if not text:
        return text
    kept: list[str] = []
    for line in text.split('\n'):
        if kept and line.strip() and line.strip() == kept[-1].strip():
            continue
        kept.append(line)
    return '\n'.join(kept)


def op_codes_to_plain(text: str, names: dict | None = None) -> str:
    """把收到的码转成模型能看懂的标记（入参前清洗，OP 为主、兼容 CQ）。

    `@` 一律折成 **`@名字`**：一开始这里写的是 `【@<id>】`，等于把一串数字喂给模型，
    模型照猫画虎，自己回复里也开始 `【@1732011974】`（2026-11-04 线上原话）。
    QQ 的 `[OP:at,id=…,name=…]` 本来就带昵称，没理由丢掉；
    实在没有昵称（少数协议端不上报）才退成 `@某用户`，绝不再吐数字。
    """
    if not text:
        return ''

    def _at(match: re.Match) -> str:
        ident = match.group(1)
        rest = match.group(2) or ''
        for part in rest.split(','):
            part = part.strip()
            if part.startswith('name=') and part[5:].strip():
                return '@' + part[5:].strip()
        known = (names or {}).get(str(ident))
        return '@' + known if known else '@某用户'

    text = AT_CODE_RE.sub(_at, text)
    text = re.sub(r'\[(?:OP|CQ):image[^\]]*\]', '【图片】', text)
    text = re.sub(r'\[(?:OP|CQ):face[^\]]*\]', '【表情】', text)
    text = re.sub(r'\[(?:OP|CQ):record[^\]]*\]', '【语音】', text)
    text = re.sub(r'\[(?:OP|CQ):video[^\]]*\]', '【视频】', text)
    text = re.sub(r'\[(?:OP|CQ):file[^\]]*\]', '【文件】', text)
    text = re.sub(r'\[(?:OP|CQ):reply[^\]]*\]', '【引用消息】', text)
    text = re.sub(r'\[OP:[^\]]*\]', '', text)
    text = re.sub(r'\[CQ:[^\]]*\]', '', text)
    return text.strip()


class Renderer:
    def __init__(self, config: dict, relationship=None):
        self.config = config
        # 关系服务（可为 None）：只用来问"这段关系到第几阶段了"，
        # 好让高好感的私聊不被 1200 字的通用上限砍掉半句心里话。
        self.relationship = relationship
        # 用户通过「加载立绘」加进来的图放 state 目录 —— 放 data/ 里的话，
        # OlivOS 每次重载都会把 data/ 整个删掉重建（见 config.get_state_dir 说明）
        self.emote_dir = get_state_dir() / 'emote'
        self.emote_dir.mkdir(parents=True, exist_ok=True)
        # 兜底查找路径：OlivOS 释放出来的副本、插件包里的原件、以及历史遗留的 emote/
        self.released_emote_dir = get_data_dir() / 'emote'
        self.bundled_emote_dir = BASE_DIR / 'data' / 'emote'
        self._baked_emote_dir = BASE_DIR / 'emote'
        # 立绘表：用户改的优先（且活得过重载），其次 OlivOS 释放的副本，最后插件包原件。
        # 三份都没有才退回代码里的内置兜底表。
        self.emote_table: dict[str, dict] = load_emote_table([
            get_state_dir() / EMOTE_TABLE_FILE,
            get_data_dir() / EMOTE_TABLE_FILE,
            BASE_DIR / 'data' / EMOTE_TABLE_FILE,
        ])
        if not self.emote_table:
            self.emote_table = {
                name: {'file': fname, 'desc': ''} for name, fname in EMOTE_MAP.items()
            }
        self._last_emote: dict[str, str] = {}
        # 上一条回复是不是以省略号开头（防止连着两条都「……」开头）
        self._last_head: dict[str, bool] = {}
        # 节流状态：每个会话一份
        self._emote_at: dict[str, list[float]] = {}      # 发图时间戳
        self._recent_replies: dict[str, list[bool]] = {}  # 最近几条回复带没带图
        self._lock = threading.Lock()
        # 群聊「其他 AI」名单（由 Runtime 注入）：回复里登记过的昵称要断词，
        # 免得被对方当成关键词再唤醒一次。为 None 时整段跳过（见 routing/group_other_ai.py）
        self.store = None

    # ---------------- 立绘 ----------------
    def _candidates(self, key: str) -> list[str]:
        """某个名称可能对应的文件名（按优先级）。

        emotes.json 里显式写了 file 就用它；留空则按「主干 == 名称」找，扩展名不限。
        """
        entry = self.emote_table.get(key) or {}
        fname = str(entry.get('file') or '').strip()
        if fname:
            return [fname]
        return [key + ext for ext in IMAGE_SUFFIXES]

    def _find_emote(self, key: str):
        """按优先级找立绘文件：用户目录 > OlivOS 释放目录 > 插件包 > 历史遗留。"""
        for fname in self._candidates(key):
            for folder in (self.emote_dir, self.released_emote_dir,
                           self.bundled_emote_dir, self._baked_emote_dir):
                path = folder / fname
                if path.exists():
                    return path
        return None

    def available_emotes(self) -> list[tuple[str, str]]:
        """已经装好文件的立绘：[(名称, 使用时机说明)]，保持 emotes.json 里的顺序。

        给 prompt_builder 用：只有图真的存在才写进提示词，缺图的条目等于不存在，
        不会白白占 token，也不会让模型发一个发不出来的名字。
        """
        out: list[tuple[str, str]] = []
        for name, entry in self.emote_table.items():
            if self._find_emote(name) is None:
                continue
            out.append((name, str(entry.get('desc') or '')))
        return out

    # ---------------- 立绘节流 ----------------
    def _cfg_num(self, key: str, default):
        try:
            return type(default)(self.config.get(key))
        except (TypeError, ValueError):
            return default

    def _emote_allowed(self, session: str, now: float) -> bool:
        """硬闸门：不满足就把标记静默摘掉（文字照常发出去）。"""
        if not session:
            return True
        gap = self._cfg_num('emote_min_gap_seconds', EMOTE_MIN_GAP_SECONDS)
        window = self._cfg_num('emote_window_replies', EMOTE_WINDOW_REPLIES)
        cap = self._cfg_num('emote_hourly_cap', EMOTE_HOURLY_CAP)
        with self._lock:
            stamps = self._emote_at.get(session, [])
            if stamps and now - stamps[-1] < gap:
                return False
            if sum(1 for stamp in stamps if now - stamp < 3600) >= cap:
                return False
            if any(self._recent_replies.get(session, [])[-window:]):
                return False
        return True

    def _note_emote(self, session: str, now: float) -> None:
        with self._lock:
            stamps = [t for t in self._emote_at.get(session, []) if now - t < 3600]
            stamps.append(now)
            self._emote_at[session] = stamps

    def _note_reply(self, session: str, had_emote: bool) -> None:
        """每条回复都记一笔（带没带图），给滑动窗口用。"""
        if not session:
            return
        window = max(1, self._cfg_num('emote_window_replies', EMOTE_WINDOW_REPLIES))
        with self._lock:
            recent = self._recent_replies.setdefault(session, [])
            recent.append(bool(had_emote))
            del recent[:max(0, len(recent) - window)]

    def emote_budget(self, session: str, now: float | None = None) -> str:
        """当前会话的立绘额度，给「立绘状态」用。"""
        now = time.time() if now is None else now
        gap = self._cfg_num('emote_min_gap_seconds', EMOTE_MIN_GAP_SECONDS)
        cap = self._cfg_num('emote_hourly_cap', EMOTE_HOURLY_CAP)
        window = self._cfg_num('emote_window_replies', EMOTE_WINDOW_REPLIES)
        with self._lock:
            stamps = [t for t in self._emote_at.get(session, []) if now - t < 3600]
            recent = list(self._recent_replies.get(session, []))
        wait = 0.0
        if stamps:
            wait = max(0.0, gap - (now - stamps[-1]))
        return (f'本群：最近 1 小时 {len(stamps)}/{cap} 张 | '
                f'最近 {len(recent)} 条回复里 {sum(recent)} 张 | '
                + (f'还需等 {wait:.0f} 秒' if wait > 0 else '现在可以发'))

    def emote_message(self, key: str, session: str = '') -> str:
        """立绘名称 -> 可直接发送的图片码；不可用时返回空串。

        session 非空时启用两道会话级限制：
        - 同一张不连续用（防复读）
        - 节流闸门：最短间隔 / 滑动窗口比例 / 每小时上限
        """
        if not self.config.get('emote_enabled', True):
            return ''
        key = str(key).strip()
        if key not in self.emote_table:
            return ''
        path = self._find_emote(key)
        if path is None:
            return ''
        if session:
            now = time.time()
            if not self._emote_allowed(session, now):
                return ''
            with self._lock:
                if self._last_emote.get(session) == key:
                    return ''
                self._last_emote[session] = key
            self._note_emote(session, now)
        return SEND_IMAGE % escape_message_text(f'file:///{path.resolve()}', parameter=True)

    def setup_emotes(self, source_dir: str) -> int:
        """从指定目录（含子目录）复制立绘进来，返回成功张数。

        认两种文件：① emotes.json 里显式写了 file 的；② 文件名主干正好是某个立绘名称的。
        递归是为了兼容「解压后多包了一层」的目录，例如 立绘包/立绘包/*.png。

        如果整合包的文件名跟立绘名称对不上（很常见，比如 歌伊_01.png），
        就在 emotes.json 里给对应条目写上 file，再跑一次本命令。
        """
        copied = 0
        if not source_dir or not os.path.isdir(source_dir):
            return 0
        # 目标文件名（小写）-> 实际要写进去的文件名
        wanted: dict[str, str] = {}
        for key in self.emote_table:
            for fname in self._candidates(key):
                wanted[fname.lower()] = fname
        for root, _dirs, files in os.walk(source_dir):
            for name in files:
                target = wanted.get(name.lower())
                if not target:
                    continue
                try:
                    shutil.copy2(os.path.join(root, name), self.emote_dir / target)
                    copied += 1
                except OSError:
                    pass
        return copied

    def emote_locations(self) -> list[str]:
        """立绘的查找目录，用于状态显示。"""
        return [str(self.emote_dir), str(self.released_emote_dir),
                str(self.bundled_emote_dir), str(self._baked_emote_dir)]

    def reload_emotes(self) -> int:
        """重新读 emotes.json，返回新的条目数。

        立绘表是 __init__ 时读进来的，所以改完 data/emotes.json 得让插件重载才生效。
        给个「立绘重载」指令，省得为了加一张图去重启整个插件。
        """
        table = load_emote_table([
            get_state_dir() / EMOTE_TABLE_FILE,
            get_data_dir() / EMOTE_TABLE_FILE,
            BASE_DIR / 'data' / EMOTE_TABLE_FILE,
        ])
        if not table:
            table = {name: {'file': fname, 'desc': ''} for name, fname in EMOTE_MAP.items()}
        with self._lock:
            self.emote_table = table
            # 防复读记的是名称，表换了就可能指到别的图，清掉更安全
            self._last_emote.clear()
        return len(table)

    def emote_status(self) -> tuple[int, list[str]]:
        loaded = 0
        lines = []
        for key in self.emote_table:
            path = self._find_emote(key)
            if path is not None:
                loaded += 1
            shown = path.name if path is not None else self._candidates(key)[0]
            lines.append(f"  {'[OK]' if path is not None else '[--]'} {key}: {shown}")
        return loaded, lines

    # ---------------- 渲染 ----------------
    def render(self, text: str, msg: IncomingMessage) -> RenderedReply | None:
        """清洗模型输出为可发送的回复。"""
        if not text:
            return None
        # 静默标记：主动/被动一视同仁，绝不让它漏进群里
        if is_silent_reply(text):
            return None
        session = msg.session.as_text()

        def _mask_text(value: str, *, protected_re: re.Pattern[str] | None = None) -> str:
            if msg.is_group:
                return mask_other_ai_names(value, self.store, session, protected_re=protected_re)
            return value

        # 规则回声型思考泄露（见 detect_meta_leak）：对原始输出判，优先取最后一段台词，取不出来才整条不发。
        # runtime 通常已经先重问过一次；走到这里说明重问也漏了（或这条不能重问）。
        meta_leak = detect_meta_leak(text) if self.config.get('meta_leak_guard_enabled', True) else ''
        if meta_leak:
            salvaged = salvage_meta_leak(text)
            if salvaged:
                logger.warning('已从思考泄露里取出台词（%s）：%r ← %r', meta_leak, salvaged[:60], text.strip()[:80])
                text = salvaged
            else:
                logger.warning('回复整条都是规则复述/思考过程，整条不发（%s）：%r', meta_leak, text.strip()[:160])
                fallback_text = str(self.config.get('reply_audit_fallback', '') or '').strip()
                return RenderedReply(text=escape_message_text(_mask_text(fallback_text))) if fallback_text else None
        # 写稿备忘/提纲（模型把「给自己的备忘」当台词说了）：整条不发。
        # 必须放在所有清洗**之前**，对原始输出判——清洗之后它就不是这个形状了。
        plan_leak = looks_like_plan(text)
        if plan_leak:
            logger.warning('回复像是「写稿备忘」而不是台词，整条不发（%s）：%r',
                           plan_leak, text.strip()[:160])
            fallback_text = str(self.config.get('reply_audit_fallback', '') or '').strip()
            return RenderedReply(text=escape_message_text(_mask_text(fallback_text))) if fallback_text else None
        # 去掉代码围栏
        text = FENCE_RE.sub('', text).strip()
        # 思考过程/思维链/草稿：剥除混入的思考过程，防止模型思维链漏出到群里
        text = self._strip_thinking_process(text).strip()
        # 括号内心戏：先摘掉，免得它既被当成正式消息发出去、又去触发下面的审计
        text = INNER_MONOLOGUE_RE.sub('', text).strip()
        # 自我保护：捕获 [REST:原因]。放在这里是因为它可能**没有正文**
        # （她直接退场），后面所有「空正文就返回 None」的分支都要认这个标记。
        rest_reason = ''
        rest_hit = False
        rest_match = REST_TAG_RE.search(text)
        if rest_match:
            rest_hit = True
            rest_reason = (rest_match.group(1) or '').strip().strip('：: 　')
            if not rest_reason:
                # 只写了 [REST] 没写原因：照样认，别让她想退场却只换来一条空消息
                rest_reason = '未说明'
            text = REST_TAG_RE.sub('', text).strip()

        def _drop() -> RenderedReply | None:
            """正文为空时的返回：有退场要求就带上，否则整轮丢弃。"""
            return RenderedReply(text='', rest_reason=rest_reason) if rest_hit else None

        # 伴生语音：捕获并分离 [VOICE:情绪|简短日文]，确保正文不残留任何日文音标或方括号
        voice_payload: tuple[str, str] | None = None
        voice_match = VOICE_TAG_RE.search(text)
        if voice_match:
            raw_emotion = (voice_match.group('emotion') or '撒娇').strip()
            raw_voice_text = voice_match.group('text').strip()
            if raw_voice_text:
                voice_payload = (raw_emotion, raw_voice_text)
            text = VOICE_TAG_RE.sub('', text).strip()
        if not text:
            return _drop()
        # 英文推理前言（**My Response** + 英文计划）：放在标签剥离之后，
        # 这样即使英文段里夹着 [REST:...]/[VOICE:...] 也已经先被摘走了
        text = strip_english_preamble(text)
        if not text:
            return _drop()
        # 同一句话被抄了两遍（「先想、再答」的典型副作用）
        text = collapse_duplicate_lines(text)
        # 神职头衔削弱：放在审计之前，让审计看到的就是最终要发出去的文本
        if self.config.get('religion_guard_enabled', True):
            text, religion_hits = sanitize_religion(text)
            if religion_hits:
                logger.warning('已削弱神职头衔 %d 处（防内容风控）：%r',
                               religion_hits, text[:100])
        # 回复审计：必须放在表情码替换**之前**——替换之后正文里会带上我们自己生成的
        # file:/// 本机路径，那时候再审计就是自己拦自己。
        if self.config.get('reply_audit_enabled', True):
            hit = audit_reply(text)
            if hit:
                logger.warning('回复被审计拦截（%s）：%r', hit, text[:120])
                fallback = str(self.config.get('reply_audit_fallback', '') or '').strip()
                if fallback or rest_hit:
                    return RenderedReply(text=escape_message_text(_mask_text(fallback)),
                                         rest_reason=rest_reason)
                return None
        # 动作和昵称都用临时标记避开清洗。每次渲染生成独立前缀，避免删除标签时拼出同名标记。
        marker = '\ue000' + secrets.token_urlsafe(8)
        actions: dict[str, str] = {}
        mentions: dict[str, str] = {}

        def _placeholder(value: str, *, action: bool) -> str:
            token = f'{marker}{len(actions) + len(mentions)}\ue001'
            (actions if action else mentions)[token] = value
            return token

        at_used = False

        def _at_action(match: re.Match) -> str:
            nonlocal at_used
            sender_id = str(msg.sender_id)
            # all、分隔符或嵌套语法绝不成为目标参数。
            valid_id = sender_id not in ('', 'all') and not re.search(r'[\s,\[\]&]', sender_id)
            if match.group(1) != sender_id or not valid_id:
                return '【@某用户】'
            if at_used:
                return ''
            at_used = True
            return _placeholder(SEND_AT % escape_message_text(sender_id, parameter=True), action=True)

        text = AT_TAG_RE.sub(_at_action, text)
        # 删除完整的模型码时保留边界空格，避免删除内层后重组出外层新码。
        text = OP_TAG_RE.sub(' ', text)
        text = CQ_TAG_RE.sub(' ', text)
        # 模型会把「@某人」写成【@数字】——她是照着上下文里 `【@<id>】` 的旧格式学的
        # （2026-11-04 线上原话：`【@1732011974】我刚才明明讲了流血电弧…`）。
        # 数字对群里读者没有意义，所以这里统一收口：
        #   @到当前发言人 → 他的昵称；不认识的人 → @某用户；括号一律去掉。
        source = text

        def _at_text(match: re.Match) -> str:
            token = (match.group(1) or '').strip()
            if token.isdigit():
                if token == str(msg.sender_id) and msg.sender_name:
                    # 昵称先冻结成文本片段，避免其中的 EMOTE 等标记再次触发动作解析。
                    shown = _placeholder('@' + msg.sender_name, action=False)
                else:
                    shown = '@某用户'
            else:
                shown = '@' + token
            # 去掉 】之后要补一个空格，否则「@某人我刚才…」会糊在一起
            nxt = source[match.end():match.end() + 1]
            if nxt and not nxt.isspace() and nxt not in '，。！？、；：,.!?;:）)」』】':
                shown += ' '
            return shown

        text = AT_BRACKET_RE.sub(_at_text, text)
        text = AT_BARE_NUMBER_RE.sub(
            lambda m: _placeholder('@' + msg.sender_name, action=False)
            if (m.group(1) == str(msg.sender_id) and msg.sender_name) else '@某用户',
            text,
        )
        # 剥除称呼时误带的纯数字 QQ 账号（例如 "某人(1000000001)" -> "某人"）
        text = re.sub(r'\s*[（(]\s*\d{5,12}\s*[）)]', '', text)
        # 表情：一条消息最多一张，同一会话不连用同一张
        state = {'used': False}

        # 兼容处理：若模型误写成了【图片:名称】或[图片:名称]，自动纠正为 [EMOTE:名称]
        def _alias_emote(m: re.Match) -> str:
            name = m.group(1).strip()
            if name in self.emote_table:
                return f'[EMOTE:{name}]'
            return ''

        text = re.sub(r'[【\[［(（]\s*(?:图片|表情|立绘)\s*[:：]\s*([^】\]］)）]+)[】\]］)）]', _alias_emote, text)

        def _emote(match: re.Match) -> str:
            if state['used']:
                return ''
            op = self.emote_message(match.group(1), session=session)
            if op:
                state['used'] = True
            return _placeholder(op, action=True) if op else ''

        text = EMOTE_RE.sub(_emote, text)
        # 彻底清除模型输出的任何裸【图片】/【表情】/（图片）及【发送了表情包:...】占位文字，杜绝将占位符发进群聊
        text = re.sub(r'[【\[［(（]\s*(?:发送了(?:表情包|表情|图片|立绘|语音)|图片|表情|立绘|image|pic)[^】\]］)）]*[】\]］)）]', '', text)
        # 记一笔「这条回复带没带图」——节流的滑动窗口要用
        self._note_reply(session, state['used'])
        # 形态整备：群聊统一成单段，私聊保留正常分段（见方法说明）。
        text = self._tidy_reply(text, session, single_paragraph=msg.is_group)
        # 长度上限
        max_len = int(self.config.get('max_reply_chars', 1200))
        # 高阶好感放宽：最亲密的阶段正是她会大段说心事的时候，
        # 1200 字一刀切会把话截在半句——这是玩家最容易察觉的"她话到嘴边又咽回去"。
        if max_len > 0 and not msg.is_group and self.relationship is not None:
            try:
                stage = self.relationship.stage_for(msg)
            except Exception:  # noqa: BLE001 - 读不到阶段就按通用上限走
                stage = None
            if stage is not None:
                if stage >= 5:
                    max_len = int(max_len * 2)
                elif stage >= 4:
                    max_len = int(max_len * 1.5)
        if len(text) > max_len:
            # 截断落进动作/昵称标记时退回片段起点，避免发出半个内部标记。
            for token in (*actions, *mentions):
                start = text.find(token)
                if start >= 0 and start < max_len < start + len(token):
                    max_len = start
                    break
            text = text[:max_len].rstrip() + '…'
        text = text.strip()
        if not text:
            return _drop()
        # 回填可见昵称后统一断词，低档按整条回复记一次机会。只有真实动作切开文本。
        for token, mention in mentions.items():
            text = text.replace(token, mention)
        action_re = re.compile('(' + '|'.join(map(re.escape, actions)) + ')') if actions else None
        text = _mask_text(text, protected_re=action_re)
        # 编码用户可见文本，再原样还原程序动作。
        parts = action_re.split(text) if action_re is not None else [text]
        text = ''.join(actions[part] if part in actions else escape_message_text(part) for part in parts)
        return RenderedReply(text=text, voice_payload=voice_payload,
                             rest_reason=rest_reason)

    # ---------------- 输出形态整备 ----------------
    # 为什么要用代码兜：这两件事提示词里都写了，但**模型不一定听**——
    # 尤其「省略号别每句都用」这种风格类要求，实测压不住（同类教训见
    # 「没什么想说的就忽略」拦不住模型）。能用代码保证的形态就别指望提示词。
    _ELLIPSIS_HEAD_RE = re.compile(r'^\s*(?:…{1,}|\.{3,}|。{2,})+\s*')
    _BLANK_LINE_RE = re.compile(r'\n\s*\n+')

    def _tidy_reply(self, text: str, session: str, *, single_paragraph: bool = False) -> str:
        """把模型输出整成「一条聊天消息」的样子。

        群聊中的一条回复统一压成单段，避免模型把草稿式多行文本直接显示成
        多条视觉消息；私聊仍按配置保留正常分段。
        ① **折叠空行**：连续空行压成一个换行，行首行尾的空白也去掉。
        ② **剥掉重复的开头省略号**：她连着两条都以「……」开头就太假了。
        ③ **剥掉结尾句号**：中文聊天里句号看着像生气或者冷淡，真人几乎不打。
        """
        if not text:
            return text
        # ① 先统一换行编码，再折叠空行与两段式短句，避免裸 CR 绕过 split('\n')。
        text = str(text).replace('\r\n', '\n').replace('\r', '\n')
        text = self._BLANK_LINE_RE.sub('\n', text)
        lines = [line.strip() for line in text.split('\n') if line.strip()]
        if single_paragraph:
            # 群聊的一条回复就是一段；模型的普通换行不能变成多条视觉消息。
            text = ' '.join(lines)
        elif self.config.get('collapse_short_multiline', False):
            if len(lines) == 2 and len(text) < 70 and not any(lines[0].startswith(c) for c in ('-', '*', '1.', '2.')):
                punc = ('，', '。', '！', '？', '…', '~', '、', ',', '!', '?')
                first, second = lines
                if first.endswith(punc):
                    text = f'{first} {second}'
                else:
                    text = f'{first}……{second}'
            else:
                text = '\n'.join(lines)
        else:
            text = '\n'.join(lines)
        text = text.strip()
        if not text:
            return text
        # ② 重复的开头省略号
        if self.config.get('strip_repeated_ellipsis', True):
            starts_with_ellipsis = bool(self._ELLIPSIS_HEAD_RE.match(text))
            with self._lock:
                previous = self._last_head.get(session, False)
                self._last_head[session] = starts_with_ellipsis
            if starts_with_ellipsis and previous:
                stripped = self._ELLIPSIS_HEAD_RE.sub('', text).strip()
                if stripped:          # 别把整条只剩省略号的回复清空
                    text = stripped
        # ③ 结尾句号
        if self.config.get('strip_trailing_period', True):
            text = self._drop_trailing_period(text)
        return text

    @staticmethod
    def _drop_trailing_period(text: str) -> str:
        """去掉结尾那**一个**句号。

        - 「好的。。。」不动 —— 那是表示无语的聊天写法，是有意打的
        - 剥完变成空串就保留原样 —— 别把一条回复整没了
        """
        stripped = text.rstrip()
        if not stripped.endswith('。') or stripped.endswith('。。'):
            return text
        result = stripped[:-1].rstrip()
        return result if result else text

    @staticmethod
    def _strip_thinking_process(text: str) -> str:
        """剥除模型输出中混入的思考过程、分析草稿或标签。

        包含：
        ① XML 思考标签：<think>...</think> 或未闭合的 <think>
        ② 结构化思考分析块：如【当前用户】、【用户特点】、【思考过程】、【回复思路】等
        ③ 视觉解析与多模态构思草稿：如「xxx发了截图... 人设：... 可以吐槽/安慰：...」
        """
        if not text:
            return text
        # ⓪ 条列提纲式草稿（"角色：" + "- 长度约 xx 字" …）与行内英文前言
        #    （"I should be straightforward. 诶？…"）——这两类既不是 <think> 也不是【…】，
        #    2026-10-30 在线上各漏过一次，放在最前面先切掉。
        text, _ = _strip_outline_draft(text)
        if not text:
            return ''
        text = _strip_lead_english(text)
        if not text:
            return ''
        # ① 去除 XML 思考标签
        text = re.sub(r'<(?:think|thought)>[\s\S]*?</(?:think|thought)>', '', text, flags=re.IGNORECASE)
        if re.match(r'^\s*<(?:think|thought)>', text, re.IGNORECASE):
            parts = re.split(r'</(?:think|thought)>', text, maxsplit=1, flags=re.IGNORECASE)
            if len(parts) > 1:
                text = parts[1]

        # ② 检查是否包含元分析 / 思考规划特征（文本草稿模式）
        meta_patterns = [
            r'【(?:提炼|核心|人设|约束|要求|检查|表情包|拟定|草稿|思考|思路|步骤|分析|用户|特点|画像|问题|态度|任务|目标|背景|审核|复核|评价)[^】]*】',
            r'(?:思考过程|回复思路|思考步骤|思维链|分析过程|构思草稿|拟定回复|思考|思路|分析|字数)\s*[:：]',
            r'(?:歌伊|角色|人物)?人设\s*[:：]',
            r'(?:可以|建议)?(?:吐槽|回复|安慰|开玩笑|发个?)\s*[:：]',
            r'(?:或者|也可)?(?:发个?|说|回复|吐槽|安慰)\s*[:：]',
            r'对方正在.*?(?:边缘|抽|说|问|聊)',
            r'发了.*?的截图',
            r'约\d+字[。！？\s]*符合',
        ]
        has_meta = any(re.search(p, text) for p in meta_patterns)

        if has_meta:
            candidate = ''
            # A. 优先寻找显式的最终输出标识（包括【拟定回复】、【最终回复】等）
            anchor = re.search(r'(?:最终回复|实际回复|正式回复|输出|回复|拟定回复|拟定)\s*[:：\]】]\s*([^\n]+(?:\n[^\n]+)*)$', text)
            if anchor:
                candidate = anchor.group(1).strip()
            else:
                # B. 逐行排查，过滤掉所有分析规划行
                lines = text.split('\n')
                kept = []
                for line in lines:
                    sline = line.strip()
                    if not sline:
                        continue
                    if any(re.search(p, sline) for p in meta_patterns):
                        continue
                    # 过滤掉单行纯引号草稿行
                    if re.match(r'^[“"『「].*[”"』」]$', sline):
                        continue
                    kept.append(sline)
                if kept:
                    candidate = '\n'.join(kept).strip()

            if not candidate:
                candidate = text.strip()

            # C. 清洗字数自审与字数自评草稿（如 "约40字。符合。"、"字数：38字"）
            candidate = re.sub(r'约\d+字[。！？\s]*(?:符合|达标|合适)?[。！？\s]*', '', candidate)
            candidate = re.sub(r'字数\s*[:：][^。！？\n]*[。！？\n]?', '', candidate)

            # D. 处理修改重构导致的双重动作拼接（仅在明确出现草稿/拟定等构思痕迹时才触发裁剪，保护连贯的正常角色多动作不被误删）
            if re.search(r'(?:草稿|定稿|拟定|修改|重构|思路|思考|字数)', text):
                actions = list(re.finditer(r'([（(][^）)]+[）)][^（(]+)', candidate))
                if len(actions) >= 2:
                    last_action = actions[-1].group(0).strip()
                    if len(last_action) >= 10:
                        candidate = last_action

            # E. 若结尾仍有残余引号草稿粘连，摘掉引号草稿部分
            candidate = re.sub(r'^[“"『「][^”"』」]+[”"』」]\s*', '', candidate)
            return candidate.strip()
        return text.strip()
