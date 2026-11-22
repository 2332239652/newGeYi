# -*- encoding: utf-8 -*-
"""篇章小结：离开一段剧情时把它记下来，回到日常聊天后她还记得（docs/STORY_RECAP.md）。

为什么需要（2026-11-21，骰主提出）
--------------------------------
剧情篇章里的经历与约定按空间隔离（2.10.0），这是对的——剧情里的事不该变成对方的现实档案。
但副作用是：玩家演完一段剧情回到日常聊天，歌伊**完全不记得**（日常空间召回不到剧情空间的经历），
玩家会觉得"她把我们一起做的事忘了"，这是最伤人的一种遗忘。

做法：不把剧情内容并进现实记忆，而是**单独存一份带标签的「篇章小结」**，日常聊天里作为
「你们一起演过的故事（剧情里的事，不是现实）」注入——她能自然聊起，但模型知道这是剧情。

流程
----
1. **离开篇章的任何路径**（沉浸/剧情模式关、新建/重开/续接别的篇章、骰主重置）都经过
   `spaces._switch`，它在那里调 `mark_exit`：**立刻**写一份不依赖模型的保底小结
   （篇章名 + 设定卡 + 已记下的经历和约定），并登记「待生成」；
2. 后台 `StoryRecapKeeper` 巡检待生成项，用便宜渠道（`kind='scene'`）把对话压成正式小结，覆盖保底版；
   失败退避重试，三次不成就放弃，保底版继续有效——所以**不会因为模型挂了就什么都没记**；
3. 回到日常聊天时 `recall_block` 取最近一段（以及与当前话题相关的一段）注入；
   未完成的约定从约定表**实时**取，不会把已经完成的约定说成还在等。

只做私聊：群里的篇章是全群共用的，一个人的小结不该出现在别人面前。
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time

from .spaces import current_space, list_stories

logger = logging.getLogger('newGeYi.story_recap')

RECAP_PREFIX = 'story.recap:'
PENDING_PREFIX = 'story.recap_pending:'
FAIL_PREFIX = 'story.recap_fail:'

SUMMARY_LIMIT = 500          # 单份小结的字数上限
FALLBACK_LIMIT = 400
PER_RECAP_INJECT = 320       # 注入时每份小结最多取多少字
TRANSCRIPT_MAX_CHARS = 6000
TRANSCRIPT_MAX_ROWS = 300
MAX_ATTEMPTS = 3
RETRY_SECONDS = 300
BATCH_PER_TICK = 2           # 骰主一次性重置很多会话时，每轮最多处理几个，免得瞬间打爆渠道

RECAP_PROMPT = (
    '你是记录员。下面是玩家与歌伊在一段共同演出的故事里的对话（开头可能有「已有小结」，要和新增内容合并）。\n'
    '请写一份故事小结，供歌伊以后在日常聊天里回忆这段共同经历：\n'
    '- 第三人称、过去时，不超过 400 字；\n'
    '- 只写记录里**确实发生**的事：对方扮演的角色、去了哪里、做了什么、关键的对话和情绪、双方做过什么约定、'
    '还没聊完的线索；人名地名按原样。约定只写“约了什么”，**不要写是否已经完成或还在等**（完成状态由别处实时记录）；\n'
    '- 不要编造，不要评价，不要写成对话体，不要加标题或分点；\n'
    '- 这是剧情里发生的事，不要写成对方的现实经历。\n'
    '直接输出小结正文。'
)


def is_private(session_key: str) -> bool:
    return ':private:' in str(session_key or '')


def _key(prefix: str, session_key: str, space_id: str) -> str:
    return f'{prefix}{session_key}:{space_id}'


def get_recap(store, session_key: str, space_id: str) -> dict | None:
    try:
        raw = store.get_setting(_key(RECAP_PREFIX, session_key, space_id))
    except Exception:  # noqa: BLE001
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get('summary') else None


def list_recaps(store, session_key: str) -> list[dict]:
    """这个会话的全部篇章小结，按结束时间从旧到新；每项带 space_id。"""
    prefix = f'{RECAP_PREFIX}{session_key}:'
    rows = []
    try:
        items = store.settings_with_prefix(prefix)
    except Exception:  # noqa: BLE001
        return []
    for key, raw in items:
        try:
            data = json.loads(raw) if raw else None
        except (TypeError, ValueError):
            data = None
        if isinstance(data, dict) and data.get('summary'):
            data = dict(data)
            data['space_id'] = key[len(prefix):]
            rows.append(data)
    # Windows 计时器只有毫秒级精度，同一刻连续退出两段剧情会得到相同时间；用单调序号兜底，
    # 保证「最近一段」永远确定。
    rows.sort(key=lambda r: (float(r.get('ended_ts') or r.get('ended_at') or 0),
                             int(r.get('ended_seq') or 0), r['space_id']))
    return rows


def _save(store, session_key: str, space_id: str, data: dict) -> None:
    store.set_setting(_key(RECAP_PREFIX, session_key, space_id), json.dumps(data, ensure_ascii=False))


def _squash(text, limit: int) -> str:
    clean = ' '.join(str(text or '').split())
    if len(clean) > limit:
        clean = clean[:limit].rstrip('，,、；;。 ') + '…'
    return clean


def _title_of(store, session_key: str, space_id: str) -> str:
    for row in list_stories(store, session_key):
        if row.get('space_id') == space_id:
            return str(row.get('title') or '').strip() or '剧情'
    return '剧情'


def turn_count(store, session_key: str, space_id: str) -> int:
    row = store._conn().execute(
        'SELECT COUNT(*) FROM turns WHERE session_key=? AND metadata LIKE ?',
        (session_key, f'%{space_id}%')).fetchone()
    return int(row[0]) if row else 0


def open_commitments(store, session_key: str, space_id: str, limit: int = 2) -> list[str]:
    """这个篇章里**现在**还没完成的约定（实时查表，已完成/取消的不会再被说成"还在等"）。"""
    rows = store._conn().execute(
        'SELECT content, due_text FROM memory_commitments WHERE session_key=? AND space_id=? '
        "AND status IN ('open','proposed') ORDER BY updated_at DESC, id DESC LIMIT ?",
        (session_key, space_id, int(limit))).fetchall()
    out = []
    for content, due in rows:
        text = _squash(content, 60)
        if due:
            text += '（期限：%s）' % _squash(due, 20)
        out.append(text)
    return out


def build_fallback(store, session_key: str, space_id: str, title: str) -> str:
    """不依赖模型的保底小结：篇章名 + 设定卡 + 已记下的经历/约定。"""
    from . import immersion as immersion_mod
    parts = [f'故事「{title}」']
    fields = immersion_mod.fields_of(immersion_mod.get_card(store, session_key, space_id))
    for key in immersion_mod.FIELD_ORDER:
        if key in fields:
            parts.append(f'{immersion_mod.FIELDS[key][1]}：{_squash(fields[key], 80)}')
    events = store._conn().execute(
        'SELECT summary, result FROM memory_events WHERE session_key=? AND space_id=? '
        'ORDER BY updated_at DESC, id DESC LIMIT 3', (session_key, space_id)).fetchall()
    if events:
        parts.append('发生过：' + '；'.join(
            _squash(s + ('（结果：%s）' % r if r else ''), 80) for s, r in events))
    # 约定的状态会变（完成/取消），所以**不写进**保底小结，召回与回顾时从约定表实时取
    if len(parts) == 1:
        parts.append('共演过一段剧情，细节没有留下可靠的记录')
    return _squash('。'.join(parts), FALLBACK_LIMIT)


def mark_exit(store, session_key: str, space_id: str, now: float | None = None) -> bool:
    """离开某个篇章：写保底小结并登记「待生成」。只处理私聊里的 story:* 空间。

    由 `spaces._switch` 在切换事务里调用；任何异常都吞掉并记日志——
    小结是锦上添花的记忆，绝不能让它阻止玩家退出剧情。
    """
    try:
        if not is_private(session_key) or not str(space_id or '').startswith('story:'):
            return False
        from . import immersion as immersion_mod
        count = turn_count(store, session_key, space_id)
        has_card = bool(immersion_mod.fields_of(immersion_mod.get_card(store, session_key, space_id)))
        if count == 0 and not has_card:
            return False                                   # 开了又立刻关，没有内容可记
        exact = time.time() if now is None else float(now)
        stamp = int(exact)
        title = _title_of(store, session_key, space_id)
        existing = get_recap(store, session_key, space_id)
        from . import story_ledger
        ledger = story_ledger.get_ledger(store, session_key, space_id)
        ledger_summary = str((ledger or {}).get('summary') or '').strip()
        seq = 1 + max([int(r.get('ended_seq') or 0) for r in list_recaps(store, session_key)] or [0])
        if ledger_summary:
            # 旁白一直在维护这篇剧情的滚动摘要：直接用它，覆盖到的对话之后的增量由后台再并进去
            data = {'title': title, 'summary': ledger_summary, 'status': 'ready',
                    'ended_at': stamp, 'ended_ts': exact, 'ended_seq': seq,
                    'covered_seq': int(ledger.get('covered_seq') or 0), 'updated_at': stamp}
        elif existing and existing.get('status') == 'ready':
            # 已有正式小结：保留它，只更新结束时间；新增对话由后台增量并进去
            data = dict(existing, ended_at=stamp, ended_ts=exact, ended_seq=seq, title=title)
        else:
            data = {'title': title, 'summary': build_fallback(store, session_key, space_id, title),
                    'status': 'fallback', 'ended_at': stamp, 'ended_ts': exact, 'ended_seq': seq,
                    'covered_seq': 0,
                    'updated_at': stamp}
        data['turns'] = count
        _save(store, session_key, space_id, data)
        store.set_setting(_key(PENDING_PREFIX, session_key, space_id), str(stamp))
        store.set_setting(_key(FAIL_PREFIX, session_key, space_id), '')
        return True
    except Exception:  # noqa: BLE001
        logger.exception('篇章小结登记失败（%s）', str(session_key)[-14:])
        return False


def clear_session(store, session_key: str) -> int:
    """删掉这个会话的全部篇章小结与待办（「忘了我」用）。返回删除的小结份数。"""
    removed = len(list_recaps(store, session_key))
    for prefix in (RECAP_PREFIX, PENDING_PREFIX, FAIL_PREFIX):
        full = f'{prefix}{session_key}:'
        try:
            for key, _ in store.settings_with_prefix(full):
                store.set_setting(key, '')
        except Exception:  # noqa: BLE001
            logger.exception('清理篇章小结失败')
    return removed


def delete_recap(store, session_key: str, index: int) -> bool:
    """按「剧情回顾」列表里的编号（从 1 起）删除一份小结。"""
    rows = list_recaps(store, session_key)
    if not 1 <= index <= len(rows):
        return False
    space_id = rows[index - 1]['space_id']
    for prefix in (RECAP_PREFIX, PENDING_PREFIX, FAIL_PREFIX):
        store.set_setting(_key(prefix, session_key, space_id), '')
    return True


# ==================== 召回 ====================

def _bigrams(text: str) -> set:
    clean = re.sub(r'[\W_]+', '', str(text or ''))
    return {clean[i:i + 2] for i in range(len(clean) - 1)}


def recall_block(store, session_key: str, space_id: str, query: str,
                 max_chars: int = 700, now: float | None = None) -> str:
    """日常聊天（chat 空间）里注入的「你们一起演过的故事」；其它情况返回空串。

    取最近结束的一段；如果还有另一段与当前话题有 ≥2 个二字词重合，也带上（最多两段）。
    """
    if space_id != 'chat' or not is_private(session_key) or max_chars <= 0:
        return ''
    recaps = list_recaps(store, session_key)
    if not recaps:
        return ''
    picked = [recaps[-1]]
    topic = _bigrams(query)
    if topic and len(recaps) > 1:
        best, best_score = None, 1
        for row in recaps[:-1]:
            score = len(topic & _bigrams(row.get('title', '') + row.get('summary', '')))
            if score > best_score:
                best, best_score = row, score
        if best is not None:
            picked.append(best)
    lines = []
    for row in picked:
        day = time.strftime('%Y-%m-%d', time.localtime(int(row.get('ended_at') or 0))) if row.get('ended_at') else ''
        text = '- 「%s」%s：%s' % (row.get('title') or '剧情', f'（{day} 退出）' if day else '',
                                _squash(row.get('summary'), PER_RECAP_INJECT))
        pending = open_commitments(store, session_key, row['space_id'])
        if pending and '未完成的约定' not in text:
            text += '；剧情里还没完成的约定：' + '；'.join(pending)
        if row.get('status') == 'fallback':
            text += '（小结较简略）'
        lines.append(text)
    block = ('【你们一起演过的故事（剧情里发生的事，不是现实；这是你们的共同回忆，可以自然聊起，'
             '但别把它当成对方现实生活里的事实，也别说得比记录更详细）】\n' + '\n'.join(lines))
    return block[:max_chars]


def format_list(rows: list[dict]) -> str:
    """「剧情回顾」列表（调用方负责对输出做转义）。"""
    lines = ['【你们演过的故事】']
    for idx, row in enumerate(rows, 1):
        day = time.strftime('%Y-%m-%d', time.localtime(int(row.get('ended_at') or 0))) if row.get('ended_at') else '—'
        state = '小结已生成' if row.get('status') == 'ready' else '小结较简略（后台整理中）'
        lines.append(f'{idx}. 「{row.get("title") or "剧情"}」 {day} 退出 · {state}')
        lines.append('   ' + _squash(row.get('summary'), 90))
    lines.append('查看全文：剧情回顾 编号 | 删除：删除回顾 编号')
    return '\n'.join(lines)


# ==================== 后台生成 ====================

class StoryRecapKeeper:
    """后台巡检：把「待生成」的篇章小结用便宜渠道整理成正式版。"""

    TICK_SECONDS = 20

    def __init__(self, config: dict, store, gateway):
        self.config = config
        self.store = store
        self.gateway = gateway
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.config.get('story_recap_enabled', True))

    def start(self) -> None:
        if not self.enabled:
            logger.info('篇章小结未开启（story_recap_enabled=false）')
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name='geyi-story-recap', daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=2.0)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - 后台线程绝不能死
                logger.exception('篇章小结巡检失败')
            self._stop.wait(self.TICK_SECONDS)

    def pending(self) -> list[tuple[str, str]]:
        out = []
        for key, value in self.store.settings_with_prefix(PENDING_PREFIX):
            if not value:
                continue
            rest = key[len(PENDING_PREFIX):]
            # 会话键固定 6 段（bot:平台:sdk:类型:host:目标），其后才是 space_id（story:<uuid>，自带冒号）
            parts = rest.split(':', 6)
            if len(parts) == 7:
                out.append((':'.join(parts[:6]), parts[6]))
        return out

    def tick(self) -> int:
        if not self.enabled or self.gateway is None:
            return 0
        try:
            today = self.store.today_stats()
            budget = int(self.config.get('daily_call_budget', 999999) or 999999)
            if today.get('calls', 0) >= budget:
                return 0
        except Exception:  # noqa: BLE001
            pass
        done = 0
        for session_key, space_id in self.pending()[:BATCH_PER_TICK]:
            if self._stop.is_set():
                break
            try:
                if self.process(session_key, space_id):
                    done += 1
            except Exception:  # noqa: BLE001
                logger.exception('篇章小结生成失败（%s）', str(session_key)[-14:])
        return done

    # ---------- 一份小结 ----------
    def _clear_pending(self, session_key: str, space_id: str) -> None:
        self.store.set_setting(_key(PENDING_PREFIX, session_key, space_id), '')

    def _fail(self, session_key: str, space_id: str, now: float) -> None:
        key = _key(FAIL_PREFIX, session_key, space_id)
        try:
            state = json.loads(self.store.get_setting(key) or '{}')
        except (TypeError, ValueError):
            state = {}
        attempts = int(state.get('n') or 0) + 1
        if attempts >= MAX_ATTEMPTS:
            logger.warning('篇章小结连续 %d 次生成失败，保留保底版（%s）', attempts, str(session_key)[-14:])
            self._clear_pending(session_key, space_id)
            self.store.set_setting(key, '')
            return
        self.store.set_setting(key, json.dumps({'n': attempts, 'until': now + RETRY_SECONDS}))

    def _backing_off(self, session_key: str, space_id: str, now: float) -> bool:
        try:
            state = json.loads(self.store.get_setting(_key(FAIL_PREFIX, session_key, space_id)) or '{}')
        except (TypeError, ValueError):
            return False
        return now < float(state.get('until') or 0)

    def _new_turns(self, session_key: str, space_id: str, after_seq: int) -> list[dict]:
        rows = self.store._conn().execute(
            'SELECT seq, role, content, metadata FROM turns WHERE session_key=? AND seq>? '
            'AND metadata LIKE ? ORDER BY seq LIMIT ?',
            (session_key, int(after_seq), f'%{space_id}%', TRANSCRIPT_MAX_ROWS)).fetchall()
        out = []
        for seq, role, content, metadata in rows:
            try:
                meta = json.loads(metadata or '{}')
            except (TypeError, ValueError):
                meta = {}
            if isinstance(meta, dict) and meta.get('space_id') == space_id:
                out.append({'seq': int(seq), 'role': role, 'content': str(content or '')})
        return out

    @staticmethod
    def _transcript(rows: list[dict]) -> str:
        lines = []
        for row in rows:
            text = ' '.join(str(row['content']).split())
            if text:
                lines.append(('歌伊：' if row['role'] == 'assistant' else '对方：') + text)
        joined = '\n'.join(lines)
        return joined[-TRANSCRIPT_MAX_CHARS:] if len(joined) > TRANSCRIPT_MAX_CHARS else joined

    def process(self, session_key: str, space_id: str) -> bool:
        """生成并保存一份正式小结；返回是否写入了新内容。"""
        now = time.time()
        recap = get_recap(self.store, session_key, space_id)
        if recap is None:
            self._clear_pending(session_key, space_id)             # 被「忘了我」/删除清掉了
            return False
        if current_space(self.store, session_key) == space_id:
            self._clear_pending(session_key, space_id)             # 玩家又回到了这段剧情，退出时会重新登记
            return False
        if self._backing_off(session_key, space_id, now):
            return False
        covered = int(recap.get('covered_seq') or 0)
        rows = self._new_turns(session_key, space_id, covered)
        if not rows:
            self._clear_pending(session_key, space_id)             # 没有新内容：现有小结（保底或正式）就是最新
            return False
        epoch = self.store.forget_epoch()
        transcript = self._transcript(rows)
        old = recap.get('summary') if recap.get('status') == 'ready' else ''
        user_text = (('【已有小结】\n' + old + '\n\n') if old else '') + '【新增对话】\n' + transcript
        summary = self._ask(session_key, user_text)
        if not summary:
            self._fail(session_key, space_id, now)
            return False
        with self.store.transaction():
            fresh = get_recap(self.store, session_key, space_id)
            if (self.store.forget_epoch() != epoch or fresh is None
                    or not self.store.get_setting(_key(PENDING_PREFIX, session_key, space_id))):
                return False                                       # 期间被遗忘/删除：丢弃迟到的结果
            fresh.update(summary=summary, status='ready', covered_seq=rows[-1]['seq'],
                         updated_at=int(now), turns=int(fresh.get('turns') or 0))
            _save(self.store, session_key, space_id, fresh)
            self._clear_pending(session_key, space_id)
            self.store.set_setting(_key(FAIL_PREFIX, session_key, space_id), '')
        logger.info('篇章小结已生成 | %s | %d 句 -> %d 字', str(session_key)[-14:], len(rows), len(summary))
        return True

    def _ask(self, session_key: str, user_text: str) -> str:
        from ..models import ModelRequest
        req = ModelRequest(
            messages=[{'role': 'system', 'content': RECAP_PROMPT}, {'role': 'user', 'content': user_text}],
            model='', temperature=0.3,
            max_tokens=int(self.config.get('story_recap_max_tokens', 2400) or 2400))
        try:
            result = self.gateway.chat(req, kind='scene', session_key=session_key)
        except Exception:  # noqa: BLE001
            logger.exception('篇章小结请求异常')
            return ''
        if not result.ok:
            logger.warning('篇章小结生成失败（%s）：%s', str(session_key)[-14:], result.error_code or '未知错误')
            return ''
        text = str(result.text or '').strip()
        text = re.sub(r'^(?:故事)?小结[:：]\s*', '', text)
        text = _squash(text, SUMMARY_LIMIT)
        return text if len(text) >= 20 else ''
