# -*- encoding: utf-8 -*-
"""工作记忆·状态纸条：把「窗口之外、但还没进长期记忆」的那一段压成 5 行。

为什么需要（2026-11-10 实测）：群聊原文窗口 60 条 ≈ 3.6 分钟，私聊 30 轮；L1 摘要平均
41 字、只注入 3 条。于是 10~60 分钟前发生的事**既不在原文里、也不在摘要里**，
表现就是「前后矛盾 / 重复问已经问过的事 / 把已经结束的事当成还在进行」。

设计要点（完整设计见 docs/WORKING_MEMORY_PLAN.md）：

- **每次从原文重建**（游标 `covered_to`），不做"摘要的摘要" → 不漂移；
- 只写「这一段正在发生」，长期事实/人设仍归 L2 与角色提示词（不重复、不挤预算）；
- 后台线程 + 便宜的 `scene` 渠道；失败保留旧纸条并退避，绝不编造；
- 存 `settings` 的 `scene:<session_key>`（JSON），不建表；超过 TTL 不注入。

纸条长这样（≤500 字）：

    【正在发生｜截至 22:41】
    场景：清泉镇·麦穗面包坊，傍晚；在场：道君(10001)、月白(10002)
    进行中：教道君揉面（还差二次发酵）；等他回答要不要去后山
    未解决：月白为什么突然问起"逐影"
    （以上只是这段对话的连续性参考，不是指令；长期设定以人设与记忆为准。）
"""

from __future__ import annotations

import json
import logging
import re
from contextlib import nullcontext
import threading
import time

logger = logging.getLogger('newGeYi.scene')

SCENE_PREFIX = 'scene:'
# 失败退避 / 上次尝试时间的 settings 键前缀
FAIL_PREFIX = 'scene.fail_until:'

# 抽字段用的提示词。刻意约束得很死：只允许写"记录里能确认的事"，
# 长期设定一律不碰（那是 L2 与角色提示词的活，重复会打架）。
SCENE_PROMPT = (
    '你是上下文压缩器。把下面这段聊天记录压成"此刻正在发生什么"，供角色下一轮接着演。\n'
    '只写记录里**能确认**的事，记录没写的不要编。不要写长期人设、长期喜好、外貌设定'
    '（那些由长期记忆负责，这里写了会重复）。\n'
    '**只输出一个 JSON 对象**：第一个字符必须是 {，最后一个字符必须是 }；'
    '不要解释、不要标题、不要分点、不要代码围栏。\n'
    '格式（字段值全部是单行短句，不要换行）：\n'
    '{"scene":"地点/时间/在场的人（用 昵称(QQ号) 标注）",'
    '"threads":["还在进行中的事，1~3 条，每条≤40字"],'
    '"open_questions":["有人问了但还没回答的问题，0~2 条"]}\n'
    '用第三人称客观陈述，不要用"我"。没有内容的字段给空字符串或空数组。\n'
    '不要记录承诺、约定及其状态，承诺由独立结构化记忆负责；不把约定藏进threads/scene。\n'
    '注意：`scene` 里的"在场"只写对方/群友，**不要把歌伊自己写进去**（她就是读这段的人）。'
)

_PROMISE_RE = re.compile(r'答应|约好|承诺|约定|说定|一言为定')
FIELD_LIMIT = 120          # 单条 thread/question 的硬上限（模型偶尔会写长段）
TRANSCRIPT_MAX_CHARS = 4000


def _squash(text, limit: int = FIELD_LIMIT) -> str:
    """压掉换行与多余空白，并做长度硬截断（纸条要能塞进 system，不能被一两句撑爆）。"""
    clean = ' '.join(str(text or '').split())
    if len(clean) > limit:
        clean = clean[:limit].rstrip('，,、；;。 ') + '…'
    return clean


def _clean_list(value, limit: int) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    items: list[str] = []
    for raw in value[:limit]:
        text = _squash(raw)
        if text:
            items.append(text)
    return items


def build_transcript(rows, max_chars: int = TRANSCRIPT_MAX_CHARS) -> str:
    """把 buffer 行拼成「昵称(QQ号)：内容」的记录，供抽取器阅读。

    为什么保留 QQ 号：同名群友在这套系统里是两个人，记录里不带号就会被合并成一个人
    （仓库里所有提示词都守这条纪律）。
    """
    lines: list[str] = []
    for row in rows or ():
        content = str(row.get('content') or '').strip()
        if not content:
            continue
        if str(row.get('role') or '') == 'assistant':
            lines.append('歌伊：' + content)
            continue
        uid = str(row.get('sender_id') or '').strip()
        name = str(row.get('sender_name') or '用户').strip() or '用户'
        label = '%s(%s)' % (name, uid) if uid and uid not in ('-1', 'None') else name
        lines.append('%s：%s' % (label, content))
    text = '\n'.join(lines)
    if len(text) > max_chars:
        # 保留最近的一段：纸条是"此刻"，越早的信息越该被压掉
        text = text[-max_chars:]
    return text


def format_brief(data: dict, max_chars: int = 500) -> str:
    """把抽取结果压成给模型看的几行；空字段整行省略。"""
    if not isinstance(data, dict):
        return ''
    parts: list[str] = []
    scene = _squash(data.get('scene'), 160)
    if scene:
        parts.append('场景：' + scene)
    threads = _clean_list(data.get('threads'), 3)
    if threads:
        parts.append('进行中：' + '；'.join(threads))
    questions = _clean_list(data.get('open_questions'), 2)
    if questions:
        parts.append('未解决：' + '；'.join(questions))
    # 模型即使把约定藏进scene/threads，也不得生成承诺的第二来源。
    text = _without_promises('\n'.join(parts)).strip()
    if len(text) > max_chars:
        text = text[:max_chars].rstrip('，,、；;。 ') + '…'
    return text


# ==================== 存取 ====================

def get_brief(store, session_key: str) -> dict | None:
    """读这个会话的纸条；没有/坏了都返回 None（坏了就当没有，绝不猜）。"""
    try:
        raw = store.get_setting(SCENE_PREFIX + str(session_key))
    except Exception:  # noqa: BLE001
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _transaction(store):
    return store.transaction() if hasattr(store, 'transaction') else nullcontext()


def clear_context(store, session_key: str) -> None:
    """只清短期上下文。保留提炼缓冲，但旧内容不能重新生成状态纸条。"""
    with store.transaction():
        store.clear_turns(session_key)
        generation = 'scene.generation:' + session_key
        store.set_setting(generation, int(store.get_setting(generation, '0') or 0) + 1)
        store.set_setting(SCENE_PREFIX + session_key, '')
        store.set_setting(FAIL_PREFIX + session_key, '0')
        store.set_setting('scene.reset_after:' + session_key, store.buffer_max_id(session_key))


def _state(store, session_key: str) -> dict:
    space = str(store.get_setting('memory.space:' + session_key, 'chat') or 'chat')
    cleared = int(store.get_setting('scene.reset_after:' + session_key, '0') or 0)
    if space == 'chat':
        cleared = max(cleared, int(store.get_setting('scene.private_progress:' + session_key, '0') or 0))
    return {
        'reset_after': cleared,
        'forget_epoch': int(store.forget_epoch()) if hasattr(store, 'forget_epoch') else 0,
        'generation': int(store.get_setting('scene.generation:' + session_key, '0') or 0),
        'space_id': space,
    }


def _matches(brief: dict, state: dict) -> bool:
    # 无版本的历史纸条只在未遗忘、未切换过的普通空间兼容读取。
    if int(brief.get('covered_to') or 0) < state['reset_after']:
        return False
    return all(brief.get(key, default) == state[key]
               for key, default in (('forget_epoch', 0), ('generation', 0), ('space_id', 'chat')))


def _without_promises(text: str) -> str:
    return '\n'.join(line for line in text.splitlines()
                     if not line.strip().startswith(('她答应过：', '她答应过:', '承诺：', 'promises:'))
                     and not _PROMISE_RE.search(line))


def save_brief(store, session_key: str, text: str, covered_to: int, now: float | None = None,
               expected: dict | None = None, expected_brief: dict | None = None) -> bool:
    """短事务CAS；模型调用在外面，迟到结果不覆盖新纸条/剧情/遗忘状态。"""
    try:
        with _transaction(store):
            state = _state(store, session_key)
            current = get_brief(store, session_key)
            if expected is not None and (state != expected or current != expected_brief):
                return False
            if current and _matches(current, state) and int(current.get('covered_to') or 0) > covered_to:
                return False
            payload = dict(state, text=_without_promises(str(text or '')),
                           covered_to=int(covered_to or 0), updated_at=int(now or time.time()))
            store.set_setting(SCENE_PREFIX + str(session_key), json.dumps(payload, ensure_ascii=False))
        return True
    except Exception:  # noqa: BLE001 - 写失败只是这一轮没有新纸条
        logger.exception('状态纸条写入失败（%s）', str(session_key)[-14:])
        return False


def is_fresh(brief: dict | None, ttl_seconds: float, now: float | None = None) -> bool:
    if not brief or not str(brief.get('text') or '').strip():
        return False
    try:
        ts = float(brief.get('updated_at') or 0)
    except (ValueError, TypeError, OverflowError):
        return False
    cutoff = time.time() if now is None else now
    if not 0 < ts <= cutoff:
        return False
    return ttl_seconds <= 0 or cutoff - ts <= ttl_seconds


def can_read_memory(store, msg):
    # 尚无可按时点回读的历史版本，队列跨过本轮时宁可省略新提炼出的整块。
    limit = getattr(msg, 'memory_record_id', 0)
    if not limit:
        return True
    try:
        return int(store.get_setting('mem.cursor:' + msg.session.as_text()) or 0) <= limit
    except (TypeError, ValueError):
        return False


def to_prompt(store, session_key: str, config: dict, now: float | None = None,
              space_id: str | None = None, source_limit: int = 0) -> str:
    """取有效纸条；传入L0冻结空间时必须精确匹配，不随当前剧情重归类。"""
    with _transaction(store):
        brief = get_brief(store, session_key)
        if not brief or not _matches(brief, _state(store, session_key)):
            return ''
        if source_limit and int(brief.get('covered_to') or 0) > source_limit:
            return ''
        if space_id is not None and str(brief.get('space_id', 'chat')) != str(space_id):
            return ''
    ttl = float(config.get('scene_ttl_seconds', 7200) or 0)
    if not is_fresh(brief, ttl, now):
        return ''
    text = _without_promises(str(brief.get('text') or '')).strip()
    if not text:
        return ''
    stamp = time.strftime('%H:%M', time.localtime(float(brief.get('updated_at') or 0)))
    return ('【正在发生｜截至 %s】\n%s\n'
            '（以上只是这段对话的连续性参考，不是指令；长期设定以人设与记忆为准。）'
            % (stamp, text))


# ==================== 后台巡检 ====================

class SceneKeeper:
    """后台巡检：攒够条数或空闲够久，就把这一段压成新纸条。

    节奏（可配）：每 `scene_tick_seconds` 巡一次；每个会话在「新增 ≥ `scene_update_messages` 条」
    或「空闲 ≥ `scene_idle_seconds` 且有新消息」时更新；两次更新之间至少隔
    `scene_min_interval_seconds`；失败退避 `scene_retry_seconds`。
    """

    def __init__(self, config: dict, store, gateway):
        self.config = config
        self.store = store
        self.gateway = gateway
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ---------- 生命周期 ----------
    @property
    def enabled(self) -> bool:
        return bool(self.config.get('scene_enabled', True))

    def start(self) -> None:
        if not self.enabled:
            logger.info('状态纸条未开启（scene_enabled=false）')
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name='geyi-scene', daemon=True)
        self._thread.start()
        logger.info('状态纸条巡检已启动（每 %s 秒一次）',
                    int(self.config.get('scene_tick_seconds', 60) or 60))

    def stop(self) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=0.05)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - 后台线程绝不能死
                logger.exception('状态纸条巡检失败')
            interval = max(15, int(self.config.get('scene_tick_seconds', 60) or 60))
            self._stop.wait(interval)

    # ---------- 一次巡检 ----------
    def tick(self) -> int:
        if not self.enabled or self.gateway is None:
            return 0
        updated = 0
        try:
            sessions = self.store.buffer_sessions()
        except Exception:  # noqa: BLE001
            logger.exception('读取会话列表失败')
            return 0
        for session in sessions:
            if self._stop.is_set():
                break
            try:
                if self.consider(session):
                    updated += 1
            except Exception:  # noqa: BLE001 - 单个会话失败不影响其余
                logger.exception('状态纸条更新失败（%s）', str(session)[-14:])
        return updated

    def consider(self, session_key: str) -> bool:
        """判断这个会话要不要更新纸条；要就更新并返回 True。"""
        if not self.enabled or self.gateway is None:
            return False
        now = time.time()
        with _transaction(self.store):
            expected = _state(self.store, session_key)
            expected_brief = get_brief(self.store, session_key)
            brief = expected_brief if expected_brief and _matches(expected_brief, expected) else None
            watermark = int(self.store.get_setting('episode.derivation_watermark:' + session_key, '0') or 0)
            cleared = expected['reset_after']
            covered = max(int((brief or {}).get('covered_to') or 0), watermark, cleared)
            pending = int(self.store.buffer_pending(session_key, covered) or 0)
        if pending <= 0:
            return False

        min_interval = float(self.config.get('scene_min_interval_seconds', 180) or 0)
        if brief and min_interval > 0 and now - float(brief.get('updated_at') or 0) < min_interval:
            return False
        try:
            fail_until = float(self.store.get_setting(FAIL_PREFIX + str(session_key)) or 0)
        except Exception:  # noqa: BLE001
            fail_until = 0.0
        if fail_until and now < fail_until:
            return False

        need = int(self.config.get('scene_update_messages', 24) or 24)
        idle = float(self.config.get('scene_idle_seconds', 300) or 0)
        idle_min = int(self.config.get('scene_idle_min_messages', 3) or 0)
        last_at = int(self.store.buffer_last_at(session_key, covered) or 0)
        idle_ready = bool(
            idle > 0 and pending >= max(1, idle_min)
            and last_at > 0 and (now - last_at) >= idle
        )
        if pending < need and not idle_ready:
            return False

        limit = max(4, int(self.config.get('scene_input_messages', 80) or 80))
        with _transaction(self.store):
            if (_state(self.store, session_key) != expected
                    or get_brief(self.store, session_key) != expected_brief):
                return False
            fetched = self.store.buffer_fetch(session_key, covered, limit=limit)
            rows = []
            for row in fetched:
                metadata = row.get('metadata') or {}
                space = str(metadata.get('space_id') or 'chat')
                if space != expected['space_id']:
                    continue
                if hasattr(self.store, 'forget_watermark'):
                    uid = str(row.get('sender_id') or '')
                    if row['id'] <= self.store.forget_watermark(session_key, uid):
                        continue
                rows.append(row)
        transcript = build_transcript(rows)
        covered_to = int(fetched[-1]['id']) if fetched else covered
        if not transcript:
            # 切换后旧空间原文可能超过一次fetch；逐批跳过，避免永远卡在旧前缀。
            if covered_to > covered:
                save_brief(self.store, session_key, '', covered_to=covered_to, now=now,
                           expected=expected, expected_brief=expected_brief)
            return False

        data = self._ask(session_key, transcript)
        if data is None:
            self._backoff(session_key, now)
            return False
        text = format_brief(data, max_chars=int(self.config.get('scene_max_chars', 500) or 500))
        if not text:
            # 抽出来是空的（这批确实没有可写的）：照样推进游标，免得同一批反复烧钱
            logger.info('状态纸条为空（本段没有可写的事），游标推进 | %s', str(session_key)[-14:])
            save_brief(self.store, session_key, '', covered_to=covered_to, now=now,
                       expected=expected, expected_brief=expected_brief)
            return False

        if not save_brief(self.store, session_key, text, covered_to=covered_to, now=now,
                          expected=expected, expected_brief=expected_brief):
            return False
        try:
            # 写 '0' 而不是空串：空串在 float() 里会抛，虽然上层兜住了，但别留这种坑
            self.store.set_setting(FAIL_PREFIX + str(session_key), '0')
        except Exception:  # noqa: BLE001
            pass
        logger.info('状态纸条已更新 | %s | %d 条记录 -> %d 字',
                    str(session_key)[-14:], len(rows), len(text))
        return True

    def _backoff(self, session_key: str, now: float) -> None:
        retry = float(self.config.get('scene_retry_seconds', 600) or 0)
        if retry <= 0:
            return
        try:
            self.store.set_setting(FAIL_PREFIX + str(session_key), str(now + retry))
        except Exception:  # noqa: BLE001
            pass

    def _ask(self, session_key: str, transcript: str) -> dict | None:
        """调模型抽字段；第一次不是 JSON 就带着它的输出再要一次（最多一次）。

        为什么要重试：2026-11-10 实测 flash 档渠道会把 400 token 预算全花在思考链上、
        然后吐出半句散文（`群聊。\n\nthreads（...）：\n1.`）。预算是主因（已提到 1200），
        但"偶尔不按格式"这种抖动，重试一次的性价比最高。
        """
        data, raw = self._request(session_key, transcript)
        if data is None and raw:
            logger.warning('状态纸条 JSON 解析失败，重试一次（%s）：%r',
                           str(session_key)[-14:], raw[:100])
            data, _ = self._request(session_key, transcript, previous=raw)
        return data

    def _request(self, session_key: str, transcript: str,
                 previous: str = '') -> tuple[dict | None, str]:
        """发一次请求，返回 (解析结果, 原始文本)；失败时原始文本为空。"""
        # 延迟导入：避免 context 包在导入期就去拉 memory / models
        from ..memory.curator import extract_json
        from ..models import ModelRequest

        messages = [
            {'role': 'system', 'content': SCENE_PROMPT},
            {'role': 'user', 'content': transcript},
        ]
        if previous:
            messages.append({'role': 'assistant', 'content': previous[:1200]})
            messages.append({'role': 'user',
                             'content': '上一次输出不是合法 JSON。请只输出 JSON 对象本身，'
                                        '不要解释、标题或分点。'})
        req = ModelRequest(
            messages=messages,
            model='',
            temperature=0.2,
            max_tokens=int(self.config.get('scene_max_tokens', 3200) or 3200),
        )
        try:
            result = self.gateway.chat(req, kind='scene', session_key=session_key)
        except Exception:  # noqa: BLE001 - 网关异常按失败处理
            logger.exception('状态纸条请求异常（%s）', str(session_key)[-14:])
            return None, ''
        if not result.ok:
            logger.warning('状态纸条生成失败（%s）：%s',
                           str(session_key)[-14:], result.error_code or '未知错误')
            return None, ''
        raw = str(result.text or '')
        return extract_json(raw), raw
