# -*- encoding: utf-8 -*-
"""旁白（GM）：沉浸篇章里的"跑团主持人"（docs/NARRATOR.md）。

玩家发导演指令（`旁白 …`），旁白用**和歌伊本体同一组前台模型**（kind='narrator'，路由与聊天一致）
写一小段场景推进，单独作为一条消息发出。旁白**不进歌伊的对话记录和记忆缓冲**，只存在于剧情账本
（memory/story_ledger.py）里：摘要持续压缩整段剧情，「剧情小纸条」把下一步计划留给下一次调用，
撤回就是把账本回滚到上一版。歌伊只在 prompt 里看到摘要、场景和刚发生的旁白，看不到小纸条。

本模块的纯函数（build_messages / parse_output / validate_narration）不碰数据库和网络，单独可测；
`NarratorService` 把它们接上调度器、账本和网关。
"""

from __future__ import annotations

import copy
import dataclasses
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from ..memory import immersion as immersion_mod
from ..memory import story_ledger as ledger_mod
from ..memory import story_progress, story_quota, story_segments
from ..memory.curator import extract_json
from ..models import ModelRequest
from ..presentation.renderer import audit_reply, outbound_actions, safe_outbound_text
from ..relationship.stages import MAX_STAGE, STAGE_NAMES, STAGES, audit_overstep

logger = logging.getLogger('newGeYi.narrator')

SUMMARY_SEGMENT_ROWS = 40
SUMMARY_SEGMENT_CHARS = 6000

AUTO_WORDS = ('继续', '推进', '自动', '接着', '下一步', '往下', '然后')
AUTO_DIRECTION = '（玩家没有想法）请按小纸条和当前局面，自然地往前推进一步，别一次写太多。'
HELP_TEXT = (
    '🎬 旁白用法（沉浸剧情里）：\n'
    '· 旁白 <你想发生什么>：例如「旁白 我们坐运麦车去镜湖，傍晚到」\n'
    '· 旁白 继续：没有灵感时，让旁白自己往下推进一步\n'
    '· 旁白 重来 [新方向]：不满意就撤回并重写（不写方向沿用上次的）\n'
    '· 撤回旁白：撤回上一段旁白，故事摘要和旁白的计划一起回到它之前\n'
    '· 剧情摘要：看看旁白眼里的故事至今\n'
    '旁白只写环境和事件，不替你的角色或歌伊说话、做决定。')

# 注意：模板里有字面花括号（JSON 示例），占位符只有 {max_chars}，用 replace 填，不要改成 str.format
NARRATOR_SYSTEM = (
    '你是一场双人共演的「旁白」，像跑团的主持人（KP/DM）。场上有两个角色：玩家扮演的角色，'
    '和歌伊（清泉镇的小修女，由另一个模型扮演）。你只负责世界，不扮演任何一方。\n'
    '【你能写】环境与天气、光线声音气味、路人与店主等配角的举动、突发事件、行动的客观结果、时间流逝与转场。\n'
    '【你不能写】歌伊说的话、做的决定、她的内心与感受；玩家角色说的话、做的决定、内心。'
    '需要他们回应的地方，把局面停在一个可以回应的瞬间，留给他们。\n'
    '【篇幅与口吻】{max_chars} 字以内的一小段；称玩家的角色为「你」，歌伊用名字；不分点、不加标题、不用括号动作；'
    '画面具体、节奏克制，别替他们总结情绪。\n'
    '【世界】只能用下面【世界资料】里写明的设定；国家、城邦、地图、历史、组织高层等不要新编。'
    '清泉镇一带之内的普通场景细节（路人、天气、店面陈设）可以即兴补充，补充要与已有内容一致。\n'
    '【活动范围】歌伊去不了清泉镇一带之外的远方。玩家想去远处时，用剧情中的阻碍自然挡住'
    '（山口封路、车次取消、天色已晚、院长不批……），并把注意力引回近处；不要生硬拒绝玩家，也不要让故事离开设定范围。\n'
    '【尺度】两人的亲昵程度不能超过【亲昵上限】；玩家推进过快时，用环境事件打断或转场，不要替歌伊回应。不写露骨内容。\n'
    '【保密】标注「未解锁」的资料只用来保持前后一致，旁白里绝不能提到、暗示或引出它们。\n'
    '【小纸条】你会收到上次留下的「剧情小纸条」，这是你自己的计划：只在不违背玩家方向时参考；'
    '玩家给了方向就以玩家为准，并重写计划。\n'
    '【输出】只输出一个 JSON 对象，第一个字符是 {，最后一个字符是 }，不要解释、不要代码围栏：\n'
    '{"narration":"旁白正文","scene":{"place":"地点","time":"时间/天气","present":"在场的人（含配角）"},'
    '"plan":"接下来 1~3 步的计划，≤120 字","threads":["未解线索，最多 3 条，每条≤30 字"]}')

SUMMARY_PROMPT = (
    '你是剧情记录员。下面是一段玩家与歌伊共同演出的故事：先是「已有摘要」（可能为空），再是新增的旁白与对话。\n'
    '请把它们合并成一份更新后的故事摘要，供旁白在后续长篇剧情里保持连贯：\n'
    '- 不超过 {chars} 字，第三人称、过去时；按这几块组织，没有内容的块省略：'
    '【人物与设定】【已发生】【未解线索】【约定】；\n'
    '- 只写记录里确实发生的事，人名地名原样保留，不要编造、不要评价；\n'
    '- 越早的事越要压缩，近期的事保留关键细节；已有摘要里仍然有效的内容不要丢；\n'
    '- 约定只写“约了什么”，不写是否完成。\n'
    '直接输出摘要正文。')

# 歌伊「说话/想法」的归属句式——旁白不能替她说或替她想
_GEYI_SPEECH = re.compile(r'歌伊[^。！？\n「」“”"]{0,8}(?:说|道|答|问|喊|叫|低语|轻声|小声|嘀咕|喃喃|心想|暗想|想道|心里想)')
_GEYI_QUOTE = re.compile(r'歌伊[^。！？\n]{0,12}[：:]\s*[「“"]')
_GEYI_THOUGHT = re.compile(r'歌伊(?:的)?(?:内心|心里|心中|心底)')


# ==================== 纯函数 ====================

def stage_ceiling_text(stage: int) -> str:
    """【亲昵上限】：直接取关系阶段合同里的称呼/可以/不要。最高阶段没有硬禁令，但仍要求含蓄。"""
    stage = max(0, min(MAX_STAGE, int(stage)))
    spec = STAGES[stage]
    text = f'当前阶段「{STAGE_NAMES[stage]}」：{spec["summary"]}可以：{spec["allowed"]}'
    if stage < MAX_STAGE and spec.get('forbidden'):
        text += f'；不要：{spec["forbidden"]}'
    else:
        text += '；仍保持含蓄克制，不写露骨内容'
    return text


def lore_text(always: list, hits: list, stage: int) -> tuple[str, list]:
    """【世界资料】文本 + 本地泄露校验要用的「未解锁词表」。

    旁白对世界书**全开**（为了前后一致），但超出玩家当前阶段的条目逐条标注「未解锁」，
    并把它们的强关键词收集起来——旁白输出里出现这些词（且不是玩家/歌伊自己先提到的）就判不合格。
    `hits` 是 `inspect_lookup` 的结果，每项需带 id/content/min_stage/keywords（keywords 由调用方补上）。
    """
    lines = []
    candidates: list = []
    open_text = [str(c) for c in always]
    for content in always:
        lines.append('- ' + str(content).replace('\n', '\n  '))
    for hit in hits:
        locked = hit.get('min_stage') is not None and int(hit['min_stage']) > int(stage)
        label = '[未解锁·仅供一致，禁止在旁白里提到] ' if locked else ''
        lines.append('- ' + label + str(hit['content']).replace('\n', '\n  '))
        if locked:
            candidates.extend(str(k).lower() for k in hit.get('keywords') or [] if len(str(k)) >= 2)
        else:
            open_text.append(str(hit['content']))
    # 已解锁资料里也出现的词（如「偏远」「书信」）是普通词，不当禁词——否则旁白写句「偏远的山路」就被误判泄露，
    # 白白重试甚至失败；真正要拦的是只属于未解锁条目的专有说法（如「逐影」）。
    visible = '\n'.join(open_text).lower()
    gated_terms = [term for term in candidates if term not in visible]
    return '\n'.join(lines), sorted(set(gated_terms))


def build_messages(*, max_chars: int, card: dict | None, ledger: dict, lore: str, stage: int,
                   dialogue: list, direction: str, auto: bool, retry_note: str = '') -> list:
    """旁白请求的 messages。dialogue 是 `[(role, text)]`，role 为 user/assistant。"""
    parts = []
    card_text = immersion_mod.card_block(card)
    parts.append(card_text if card_text else '【玩家的角色与设定】（玩家还没写设定，边演边定）')
    summary = str(ledger.get('summary') or '').strip()
    parts.append('【故事摘要】\n' + (summary or '（故事刚开始，还没有摘要）'))
    scene = ledger.get('scene') or {}
    scene_bits = [f'{label}{scene[key]}' for key, label in (('place', '地点：'), ('time', '时间：'), ('present', '在场：'))
                  if str(scene.get(key) or '').strip()]
    parts.append('【当前场景】' + ('；'.join(scene_bits) if scene_bits else '（还没有定）'))
    plan = str(ledger.get('plan') or '').strip()
    threads = [str(t) for t in ledger.get('threads') or [] if str(t).strip()]
    plan_lines = [f'计划：{plan}' if plan else '计划：（没有）']
    if threads:
        plan_lines.append('未解线索：' + '；'.join(threads))
    parts.append('【上次留下的剧情小纸条（只有你看得到）】\n' + '\n'.join(plan_lines))
    narrations = ledger.get('narrations') or []
    if narrations:
        parts.append('【最近的旁白】\n' + '\n'.join('- ' + str(n.get('text') or '') for n in narrations[-2:]))
    if dialogue:
        lines = []
        for role, text in dialogue:
            clean = ' '.join(str(text or '').split())[:160]
            if clean:
                lines.append(('歌伊：' if role == 'assistant' else '玩家：') + clean)
        if lines:
            parts.append('【最近的对话】\n' + '\n'.join(lines))
    parts.append('【世界资料】\n' + (lore or '（没有命中的资料）'))
    parts.append('【亲昵上限】' + stage_ceiling_text(stage))
    parts.append('【玩家这次的要求】' + (AUTO_DIRECTION if auto else str(direction)))
    if retry_note:
        parts.append('【上一次不合格，请重写】' + retry_note)
    return [{'role': 'system', 'content': NARRATOR_SYSTEM.replace('{max_chars}', str(int(max_chars)))},
            {'role': 'user', 'content': '\n\n'.join(parts)}]


def _short(value, limit: int) -> str:
    return ' '.join(str(value or '').split())[:limit]


def _trim_to_sentence(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(mark) for mark in '。！？…')
    return cut[:end + 1] if end >= limit // 2 else cut.rstrip('，,、；; ') + '…'


def parse_output(raw: str, max_chars: int) -> dict | None:
    """模型输出 → `{narration, scene, plan, threads}`；不合格返回 None。

    容忍两种常见偏差：夹带代码围栏/废话（extract_json 处理）；整段是纯文本没给 JSON——
    此时把它当旁白，场景与小纸条沿用旧的（返回的 scene/plan 为 None 表示"不更新"）。
    """
    raw = str(raw or '').strip()
    if not raw:
        return None
    data = extract_json(raw)
    if data is None:
        if '{' in raw or '}' in raw:
            return None
        narration, scene, plan, threads = raw, None, None, None
    else:
        narration = str(data.get('narration') or '').strip()
        scene = data.get('scene') if isinstance(data.get('scene'), dict) else None
        plan = _short(data['plan'], 160) if isinstance(data.get('plan'), str) else None
        threads = ([_short(t, 40) for t in data['threads'][:3] if _short(t, 40)]
                   if isinstance(data.get('threads'), list) else None)
    narration = re.sub(r'\s*\n\s*', ' ', narration).strip()
    if not narration or len(narration) > int(max_chars * 1.6):
        return None
    if scene is not None:
        scene = {key: _short(scene.get(key), 40) for key in ('place', 'time', 'present')}
    return {'narration': _trim_to_sentence(narration, int(max_chars)), 'scene': scene, 'plan': plan,
            'threads': threads}


def validate_narration(text: str, *, stage: int, gated_terms: list, allowed_text: str) -> str:
    """本地硬校验；通过返回空串，否则返回原因（会写进重试提示，也进日志）。

    1. 通用回复审计（路径/密钥/上游报错之类）；
    2. 不替歌伊说话、不替她想；
    3. 亲昵越界词（沿用关系系统的审计，最高阶段不查）；
    4. 未解锁条目泄露：出现未解锁关键词，且玩家/歌伊/设定卡里没有先提到。
    """
    hit = audit_reply(text)
    if hit:
        return '触发了回复审计：' + hit
    if _GEYI_SPEECH.search(text) or _GEYI_QUOTE.search(text):
        return '替歌伊说话了：旁白不能写歌伊说的话，只写环境与事件'
    if _GEYI_THOUGHT.search(text):
        return '替歌伊写了内心：旁白不能写她的想法与感受'
    word = audit_overstep(text, int(stage))
    if word:
        return f'出现了超出当前阶段的亲昵用词「{word}」'
    lowered, allowed = text.lower(), str(allowed_text or '').lower()
    for term in gated_terms:
        if term in lowered and term not in allowed:
            return f'提到了未解锁的设定「{term}」，旁白不能揭示它'
    return ''


# ==================== 服务 ====================

class NarratorService:
    """把旁白接上调度器、账本和网关。`runtime` 需要提供 config/store/gateway/worldbook/relationship/
    permissions/scheduler/reply/_freeze_message_space/_message_space_current。"""

    CATCH_UP_TURNS = 20            # 摘要落后这么多句对话，就在旁白之前先补一次

    def __init__(self, runtime):
        self.r = runtime
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='geyi-narrator-sum')
        self._lock = threading.Lock()

    # ---------- 配置 ----------
    @property
    def cfg(self) -> dict:
        return self.r.config

    def enabled(self) -> bool:
        return bool(self.cfg.get('narrator_enabled', True))

    def limit(self) -> int:
        return int(self.cfg.get('narrator_daily_limit', 20) or 0)

    def shutdown(self) -> None:
        try:
            self._pool.shutdown(wait=False)
        except Exception:  # noqa: BLE001
            pass

    # ---------- 入口：命令层调用 ----------
    def submit(self, msg, direction: str, mode: str = 'narrate') -> str:
        """把一条旁白任务排进该会话的串行队列；返回给玩家的错误文本，成功返回空串。

        冻结空间放在这里做（命令拦截发生在冻结之前），任务排队期间玩家切走剧情，process 会据此作废。
        """
        job = dataclasses.replace(msg, text=str(direction or ''), narrator_mode=mode)
        job = self.r._freeze_message_space(job)
        if not self.r.scheduler.submit(job, 'narrator'):
            return '旁白排不上队（前面的任务还没做完），稍等一会儿再发。'
        return ''

    # ---------- 任务：调度器线程里执行 ----------
    def process(self, msg) -> None:
        store, session, space = self.r.store, msg.session.as_text(), msg.memory_space_id
        try:
            self._process(msg, store, session, space)
        except Exception:  # noqa: BLE001 - 旁白出任何事都不能影响会话继续
            logger.exception('旁白任务失败 | %s', session[-16:])
            self._say(msg, '旁白这次走神了，再发一次试试（这次不计次数）。')

    def _say(self, msg, text: str) -> bool:
        try:
            result = self.r.reply(msg, outbound_actions(safe_outbound_text(text)))
        except Exception:  # noqa: BLE001 - 发送失败按未送达处理
            logger.exception('旁白发送异常')
            return False
        if result is None:
            return True                         # reply 没有返回值的旧宿主：视为已送出
        if hasattr(result, 'accepted'):
            return bool(result.accepted)
        return bool(result)

    def _process(self, msg, store, session: str, space: str) -> None:
        mode = getattr(msg, 'narrator_mode', '') or 'narrate'
        if not self.enabled():
            return self._say(msg, '旁白暂时没有开放哦。')
        if not self.r._message_space_current(msg) or not immersion_mod.is_immersion(store, session, space):
            return self._say(msg, '剧情已经切换了，这条旁白作废啦。')
        if mode == 'retract':
            return self._retract(msg, store, session, space)

        uid = str(msg.sender_id)
        is_master = self._is_master(msg)
        limit = self.limit()
        lease = None
        if not is_master:
            lease = story_quota.reserve(store, uid, limit)
            if lease is None:
                return self._say(msg, f'今天的旁白次数用完了（每天 {limit} 次），明天再来～')
        try:
            self._narrate(msg, store, session, space, mode, uid, lease)
        finally:
            if lease is not None and not lease.committed:
                story_quota.refund(store, lease)

    def _narrate(self, msg, store, session: str, space: str, mode: str, uid: str,
                 lease) -> None:
        self._catch_up(session, space)
        if not self.r._message_space_current(msg):
            return
        base = ledger_mod.get_ledger(store, session, space) or ledger_mod.blank_ledger()
        baseline = story_progress.narration_token(base)
        direction = str(msg.text or '').strip()
        auto = mode == 'auto'
        working = copy.deepcopy(base)
        if mode == 'redo':
            removed = ledger_mod.retract_last(working)
            if removed is None:
                return self._say(msg, '没有可以重来的旁白（最近一段旁白已经撤回或太久远了）。')
            if not direction:
                direction, auto = str(removed.get('direction') or ''), bool(removed.get('auto'))
        result = self._generate(msg, store, session, space, working, direction, auto)
        if not isinstance(result, dict):
            return self._say(msg, '旁白这次走神了，再发一次试试（这次不计次数）。')
        accepted = self._deliver(msg, store, session, space, result, baseline, mode, auto, direction, lease)
        if accepted:
            try:
                self._pool.submit(self._summarize_safe, session, space)
            except RuntimeError:                    # 线程池已关闭（退出中）
                pass

    def _deliver(self, msg, store, session: str, space: str, result: dict, baseline: str,
                 mode: str, auto: bool, direction: str, lease) -> bool:
        with self._lock:
            if not self.r._message_space_current(msg):
                self._say(msg, '剧情已经切换了，这条旁白作废啦。')
                return False
            fresh = ledger_mod.get_ledger(store, session, space) or ledger_mod.blank_ledger()
            if story_progress.narration_token(fresh) != baseline:
                self._say(msg, '旁白状态刚刚变了，这条结果作废，请再发一次。')
                return False
            final = copy.deepcopy(fresh)
            if mode == 'redo' and ledger_mod.retract_last(final) is None:
                self._say(msg, '旁白状态刚刚变了，重来取消，请再发一次。')
                return False
            if not self._say(msg, '【旁白】' + result['narration']):
                self._say(msg, '这条旁白被平台拒收了，这次不计次数，剧情也没有推进。请稍后再发一次。')
                return False
            if lease is not None:
                lease.committed = True              # 平台已接受：从这一刻起算一次
            scene = result['scene'] if result['scene'] is not None else final.get('scene')
            plan = result['plan'] if result['plan'] is not None else final.get('plan', '')
            threads = result['threads'] if result['threads'] is not None else final.get('threads', [])
            entry = {'text': result['narration'], 'direction': '' if auto else direction, 'auto': auto,
                     'at': time.time()}
            try:
                with store.transaction():
                    if (not self.r._message_space_current(msg)
                            or not immersion_mod.is_immersion(store, session, space)):
                        return False           # 已送出、照常结算，但切篇或遗忘后不恢复账本
                    ledger_mod.commit_narration(final, entry, scene, plan, threads)
                    ledger_mod.save_ledger(store, session, space, final)
            except Exception:  # noqa: BLE001 - 消息已发出，不能谎称没送出去或退款
                logger.exception('旁白已送达但账本保存失败 | %s', session[-16:])
                self._say(msg, '旁白已经发出，但剧情记录没能保存；请稍后再发一次确认。')
            return True

    def _is_master(self, msg) -> bool:
        try:
            return bool(self.r.permissions.is_master(msg))
        except Exception:  # noqa: BLE001
            return False

    # ---------- 撤回 ----------
    def _retract(self, msg, store, session: str, space: str) -> None:
        with self._lock, store.transaction():
            ledger = ledger_mod.get_ledger(store, session, space)
            removed = ledger_mod.retract_last(ledger) if ledger else None
            if removed is not None:
                ledger_mod.save_ledger(store, session, space, ledger)
        if removed is None:
            return self._say(msg, '没有可以撤回的旁白。')
        preview = ' '.join(str(removed.get('text') or '').split())[:24]
        self._say(msg, f'↩️ 已撤回上一段旁白（「{preview}…」），故事摘要和旁白的计划也回到了它之前。\n'
                       '提示：已经发出的那条消息 QQ 里还在，撤回的是旁白的记录；歌伊这期间说过的话不会被改写。')

    # ---------- 生成 ----------
    def _stage_for(self, msg) -> int:
        try:
            stage = self.r.relationship.stage_for(msg)
        except Exception:  # noqa: BLE001
            stage = None
        return 0 if stage is None else int(stage)

    def _generate(self, msg, store, session: str, space: str, ledger: dict, direction: str, auto: bool):
        cfg = self.cfg
        # 用户可见的旁白正文按阶段预算再压 15%（与沉浸回复同一比例）；内部摘要与生成 token 不动：
        # 模型仍需要空间把话说完整，否则截断落在半句上；缩完至少留 1 字，别让小上限变成 0。
        max_chars = max(1, int(int(cfg.get('narrator_max_chars', 180) or 180) * 0.85))
        stage = self._stage_for(msg)
        card = immersion_mod.get_card(store, session, space)
        turns = ledger_mod.turns_in_space(store, session, space,
                                          limit=int(cfg.get('narrator_recent_turns', 8) or 8), newest=True)
        dialogue = [(t['role'], t['content']) for t in turns]
        lore, gated = self._lore(msg, stage, direction, ledger, dialogue)
        allowed = '\n'.join([direction, immersion_mod.card_block(card)] + [t for _, t in dialogue])
        retry_note = ''
        for attempt in range(2):
            messages = build_messages(max_chars=max_chars, card=card, ledger=ledger, lore=lore, stage=stage,
                                      dialogue=dialogue, direction=direction, auto=auto, retry_note=retry_note)
            req = ModelRequest(messages=messages, model='', temperature=0.8,
                               max_tokens=int(cfg.get('narrator_max_tokens', 1800) or 1800))
            try:
                reply = self.r.gateway.chat(req, kind='narrator', session_key=session)
            except Exception:  # noqa: BLE001
                logger.exception('旁白请求异常 | %s', session[-16:])
                return None
            if not reply.ok:
                logger.warning('旁白生成失败（%s）：%s', session[-16:], reply.error_code or '未知错误')
                return None
            parsed = parse_output(reply.text, max_chars)
            if parsed is None:
                retry_note = '输出不是合法的 JSON，或旁白正文为空/过长。请只输出要求的 JSON 对象。'
                logger.warning('旁白输出不合格（格式），%s | %s', '重试' if attempt == 0 else '放弃', session[-16:])
                continue
            reason = validate_narration(parsed['narration'], stage=stage, gated_terms=gated, allowed_text=allowed)
            if reason:
                retry_note = reason
                logger.warning('旁白未过本地校验（%s），%s | %s', reason, '重试' if attempt == 0 else '放弃',
                               session[-16:])
                continue
            return parsed
        return None

    def _lore(self, msg, stage: int, direction: str, ledger: dict, dialogue: list) -> tuple[str, list]:
        """世界书对旁白全开（阶段 5 检索），超出玩家阶段的条目标「未解锁」并收集关键词做泄露校验。"""
        wb = self.r.worldbook
        if wb is None or not self.cfg.get('worldbook_enabled', False):
            return '', []
        scene = ledger.get('scene') or {}
        query = ' '.join([direction, str(scene.get('place') or ''), str(scene.get('time') or '')]
                         + [str(n.get('text') or '') for n in (ledger.get('narrations') or [])[-1:]])
        recent = [t for _, t in dialogue][-6:]
        try:
            hits = wb.inspect_lookup(query, recent=recent, stage=MAX_STAGE, scope='private', story_mode=True,
                                     max_entries=int(self.cfg.get('narrator_lore_entries', 10) or 10),
                                     max_total_chars=3600)
            always = wb.always_entries(stage=MAX_STAGE, scope='private')
        except Exception:  # noqa: BLE001 - 世界书出问题时旁白照写，只是没有资料
            logger.exception('旁白检索世界书失败')
            return '', []
        by_id = getattr(wb, '_by_id', {}) or {}
        for hit in hits:
            entry = by_id.get(hit['id'])
            hit['keywords'] = list(getattr(entry, 'keywords', []) or [])
        return lore_text(always, hits, stage)

    # ---------- 滚动摘要 ----------
    def _catch_up(self, session: str, space: str) -> None:
        """旁白之前补齐欠的摘要；第一次没有账本也要先收下此前对话。"""
        try:
            while True:
                store = self.r.store
                ledger = ledger_mod.get_ledger(store, session, space)
                first = False
                if ledger is None:
                    if not ledger_mod.turns_in_space(store, session, space, limit=1):
                        return
                    with self._lock, store.transaction():
                        ledger = ledger_mod.get_ledger(store, session, space)
                        if ledger is None:
                            ledger = ledger_mod.blank_ledger()
                            ledger_mod.save_ledger(store, session, space, ledger)
                    first = True
                behind = ledger_mod.turns_in_space(store, session, space,
                                                   after_seq=int(ledger.get('covered_seq') or 0),
                                                   limit=self.CATCH_UP_TURNS + 1)
                if (not first and len(behind) <= self.CATCH_UP_TURNS) or not self.summarize(session, space):
                    return
        except Exception:  # noqa: BLE001
            logger.exception('旁白前补摘要失败')

    def _summarize_safe(self, session: str, space: str) -> None:
        try:
            self.summarize(session, space)
        except Exception:  # noqa: BLE001 - 后台线程绝不能带着异常死掉
            logger.exception('剧情摘要更新失败 | %s', session[-16:])

    def _summary_rows(self, ledger: dict, turns: list[dict]) -> list[dict]:
        """把新旁白和新对话按时间排好，供分段器续读。"""
        ordered = []
        for n in ledger.get('narrations') or []:
            if int(n.get('id') or 0) > int(ledger.get('sum_nid') or 0):
                text = ' '.join(str(n.get('text') or '').split())
                ordered.append((float(n.get('at') or 0), 0, {
                    'key': ('n', int(n.get('id') or 0)), 'role': 'narrator', 'label': '旁白：', 'content': text}))
        for turn in turns:
            ordered.append((float(turn['at']), 1, {
                'key': ('t', int(turn['seq'])), 'role': turn['role'], 'content': turn['content']}))
        ordered.sort(key=lambda item: (item[0], item[1]))
        return [item[2] for item in ordered]

    def _ask_summary(self, session: str, old: str, transcript: str, chars: int) -> str:
        req = ModelRequest(
            messages=[{'role': 'system', 'content': SUMMARY_PROMPT.replace('{chars}', str(int(chars)))},
                      {'role': 'user', 'content': (('【已有摘要】\n' + old + '\n\n') if old else '')
                       + '【新增内容】\n' + transcript}],
            model='', temperature=0.3, max_tokens=int(self.cfg.get('narrator_max_tokens', 1800) or 1800))
        try:
            reply = self.r.gateway.chat(req, kind='scene', session_key=session)
        except Exception:  # noqa: BLE001
            logger.exception('剧情摘要请求异常 | %s', session[-16:])
            return ''
        if not reply.ok:
            logger.warning('剧情摘要生成失败（%s）：%s', session[-16:], reply.error_code or '未知错误')
            return ''
        summary = _short(reply.text, chars + 40)
        return summary if len(summary) >= 20 else ''

    def _commit_summary_update(self, session: str, space: str, epoch: int, baseline: str,
                               summary: str, done_keys: list) -> str:
        store = self.r.store
        with self._lock:
            with store.transaction():
                now_ledger = ledger_mod.get_ledger(store, session, space)
                if (now_ledger is None or store.forget_epoch() != epoch
                        or story_progress.ledger_token(now_ledger) != baseline):
                    return ''                        # 期间被遗忘、撤回或已有别的新结果
                now_ledger['summary'] = summary
                for kind, number in done_keys:
                    if kind == 't':
                        now_ledger['covered_seq'] = max(int(now_ledger.get('covered_seq') or 0), int(number))
                    else:
                        now_ledger['sum_nid'] = max(int(now_ledger.get('sum_nid') or 0), int(number))
                ledger_mod.save_ledger(store, session, space, now_ledger)
                return story_progress.ledger_token(now_ledger)

    def summarize(self, session: str, space: str) -> bool:
        """把旧摘要 + 新旁白 + 新对话分段合并；返回是否写入。

        每个片段只带不超过上限的行数和字数，超长单行可跨片段续读；提交时核对账本版本，
        期间被「忘了我」、撤回、或已有别的新结果，就丢弃迟到的部分，绝不跳过未处理内容。
        """
        store = self.r.store
        ledger = ledger_mod.get_ledger(store, session, space)
        if ledger is None:
            return False
        turns = ledger_mod.turns_in_space(store, session, space, after_seq=int(ledger.get('covered_seq') or 0),
                                          limit=200)
        fresh = [n for n in ledger.get('narrations') or []
                 if int(n.get('id') or 0) > int(ledger.get('sum_nid') or 0)]
        if not turns and not fresh:
            return False
        rows = self._summary_rows(ledger, turns)
        epoch = store.forget_epoch()
        baseline = story_progress.ledger_token(ledger)
        old = str(ledger.get('summary') or '').strip()
        chars = int(self.cfg.get('narrator_summary_chars', 700) or 700)
        wrote, done, offset = False, [], 0
        while rows:
            segment = story_segments.next_segment(
                rows, start_offset=offset, max_rows=SUMMARY_SEGMENT_ROWS, max_chars=SUMMARY_SEGMENT_CHARS,
                merge_pairs=False, labels={'user': '玩家：', 'assistant': '歌伊：'})
            if segment.transcript:
                summary = self._ask_summary(session, old, segment.transcript, chars)
                if not summary:
                    return wrote
                old = summary
            done.extend(segment.completed)
            if segment.all_complete:
                new_baseline = self._commit_summary_update(session, space, epoch, baseline, old, done)
                if not new_baseline:
                    return wrote
                wrote, baseline, done = True, new_baseline, []
            if segment.resume_key is None:
                break
            rows = story_segments.rows_from(rows, segment.resume_key)
            offset = segment.resume_offset
        if wrote:
            logger.info('剧情摘要已更新 | %s | %d 句+%d 段旁白 -> %d 字',
                        session[-16:], len(turns), len(fresh), len(old))
        return wrote
