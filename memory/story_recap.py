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
1. **离开沉浸篇章的任何路径**（沉浸模式关、新建/重开/续接别的篇章、骰主重置）都经过
   `spaces._switch`，它在那里调 `mark_exit`：**立刻**写一份不依赖模型的保底小结
   （篇章名 + 设定卡 + 已记下的经历和约定），并登记「待生成」。
   普通篇章（没挂设定卡的）不生成小结——回顾只属于沉浸故事；
2. 后台 `StoryRecapKeeper` 巡检待生成项，用便宜渠道（`kind='scene'`）把对话压成正式小结，覆盖保底版；
   失败退避重试，三次不成就放弃，保底版继续有效——所以**不会因为模型挂了就什么都没记**；
3. 回到日常聊天时，只有对方聊到这段故事（标题/小结与当前话题有词重合）才注入，
   **不再常驻最近一份**；想主动回看用「剧情回顾」。未确认的提议与已确认未完成的约定分开取
   （`proposed_commitments` / `open_commitments`），都实时查表，不会把已经完成的约定说成还在等。

只做私聊：群里的篇章是全群共用的，一个人的小结不该出现在别人面前。
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time

from . import story_progress, story_segments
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
SEGMENT_MAX_ROWS = 40          # 每次摘要调用最多带多少句；优先按一问一答成对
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


def _load_turns(store, session_key: str, space_id: str, after_seq: int) -> list[dict]:
    """按 seq 取这一篇章里非空的新对话，供分段和就绪判断共用。"""
    rows = store._conn().execute(
        'SELECT seq, role, content, metadata FROM turns WHERE session_key=? AND seq>? '
        'AND metadata LIKE ? ORDER BY seq LIMIT ?',
        (session_key, int(after_seq), f'%{space_id}%', TRANSCRIPT_MAX_ROWS)).fetchall()
    out = []
    for seq, role, content, metadata in rows:
        try:
            meta = json.loads(metadata or '{}')
        except (TypeError, ValueError):
            meta = {}
        text = str(content or '')
        if isinstance(meta, dict) and meta.get('space_id') == space_id and text.strip():
            out.append({'seq': int(seq), 'role': role, 'content': text})
    return out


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


def _commitment_lines(store, session_key: str, space_id: str, status: str, limit: int) -> list[str]:
    rows = store._conn().execute(
        'SELECT content, due_text FROM memory_commitments WHERE session_key=? AND space_id=? '
        'AND status=? ORDER BY updated_at DESC, id DESC LIMIT ?',
        (session_key, space_id, status, int(limit))).fetchall()
    out = []
    for content, due in rows:
        text = _squash(content, 60)
        if due:
            text += '（期限：%s）' % _squash(due, 20)
        out.append(text)
    return out


def open_commitments(store, session_key: str, space_id: str, limit: int = 2) -> list[str]:
    """这个篇章里**已确认、还没完成**的约定（实时查表，已完成/取消的不会再被说成「还在等」）。

    只算 `open`：`proposed` 是还没被点头的提议，不能算「未完成的约定」（见 `proposed_commitments`）。
    """
    return _commitment_lines(store, session_key, space_id, 'open', limit)


def proposed_commitments(store, session_key: str, space_id: str, limit: int = 3) -> list[str]:
    """这个篇章里**待确认**的提议（对方提过、还没成约定）。单独展示，不混进未完成。"""
    return _commitment_lines(store, session_key, space_id, 'proposed', limit)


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
    """离开某个**沉浸篇章**：写保底小结并登记「待生成」。只处理私聊里的带卡 story:* 空间。

    剧情回顾只属于沉浸篇章——普通篇章（旧「剧情模式开」留下的、没挂设定卡的）不留小结，
    它们只是聊天分区，离开时不生成故事回顾，也不再往回顾列表里堆东西。

    由 `spaces._switch` 在切换事务里调用；任何异常都吞掉并记日志——
    小结是锦上添花的记忆，绝不能让它阻止玩家退出剧情。
    """
    try:
        if not is_private(session_key) or not str(space_id or '').startswith('story:'):
            return False
        from . import immersion as immersion_mod
        card = immersion_mod.get_card(store, session_key, space_id)
        if card is None:
            return False                                   # 普通篇章：不生成回顾
        count = turn_count(store, session_key, space_id)
        if count == 0 and not immersion_mod.fields_of(card):
            return False                                   # 空卡、又一句没聊：没什么可记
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
            covered = int(ledger.get('covered_seq') or 0)
            status = 'partial' if _load_turns(store, session_key, space_id, covered) else 'ready'
            data = {'title': title, 'summary': ledger_summary, 'status': status,
                    'ended_at': stamp, 'ended_ts': exact, 'ended_seq': seq,
                    'covered_seq': covered, 'updated_at': stamp}
        elif existing and existing.get('status') in ('ready', 'partial'):
            # 已有正式小结：保留它，只更新结束时间；新增对话由后台增量并进去
            data = dict(existing, ended_at=stamp, ended_ts=exact, ended_seq=seq, title=title)
            if 'covered_seq' in existing:
                pending_rows = _load_turns(store, session_key, space_id, int(existing.get('covered_seq') or 0))
            else:                                       # 旧存档没有覆盖位置：用上次登记的对话数判断有没有新增
                pending_rows = count > int(existing.get('turns') or 0)
            if data.get('status') == 'ready' and pending_rows:
                data['status'] = 'partial'
        else:
            data = {'title': title, 'summary': build_fallback(store, session_key, space_id, title),
                    'status': 'fallback', 'ended_at': stamp, 'ended_ts': exact, 'ended_seq': seq,
                    'covered_seq': 0,
                    'updated_at': stamp}
        data['turns'] = count
        # 来源标记：这份小结是「沉浸篇章」留下的。旧普通篇章的小结没有这个标记，
        # 于是只在「剧情回顾」里手动可见，不会因为篇章后来补了设定卡就自动混进日常。
        data['immersion'] = True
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


def _recap_rows(store, session_key: str) -> list[dict]:
    """有故事可讲的回顾：只算**沉浸篇章**留下的（带 `immersion` 来源标记）。

    旧普通篇章的小结没有这个标记——它们在「剧情回顾」里手动可看，
    但不会因为那一篇后来补了设定卡就自动混进日常注入。
    """
    return [row for row in list_recaps(store, session_key) if row.get('immersion')]


def recall_block(store, session_key: str, space_id: str, query: str,
                 max_chars: int = 700, now: float | None = None) -> str:
    """日常聊天（chat 空间）里注入的「你们一起演过的故事」；其它情况返回空串。

    **只按当前话题命中**，不再常驻最近一份：对方聊到这段故事时才提，
    免得每句话都带出一段剧情、把日常聊天变成念摘要。想看全文用「剧情回顾」。
    命中要求与标题/小结有 ≥2 个二字词重合，取最相关的一份。
    """
    if space_id != 'chat' or not is_private(session_key) or max_chars <= 0:
        return ''
    topic = _bigrams(query)
    if not topic:
        return ''
    best, best_score = None, 1
    for row in _recap_rows(store, session_key):
        score = len(topic & _bigrams(str(row.get('title') or '') + str(row.get('summary') or '')))
        if score > best_score:
            best, best_score = row, score
    if best is None:
        return ''
    day = time.strftime('%Y-%m-%d', time.localtime(int(best.get('ended_at') or 0))) if best.get('ended_at') else ''
    text = '- 「%s」%s：%s' % (best.get('title') or '剧情', f'（{day} 退出）' if day else '',
                            _squash(best.get('summary'), PER_RECAP_INJECT))
    pending = open_commitments(store, session_key, best['space_id'])
    if pending:
        text += '；剧情里已确认、还没完成的约定：' + '；'.join(pending)
    if best.get('status') == 'fallback':
        text += '（小结较简略）'
    elif best.get('status') == 'partial':
        text += '（小结还在整理中）'
    block = ('【你们一起演过的故事（剧情里发生的事，不是现实；这是你们的共同回忆，可以自然聊起，'
             '但别把它当成对方现实生活里的事实，也别说得比记录更详细）】\n' + text)
    return block[:max_chars]


def format_list(rows: list[dict]) -> str:
    """「剧情回顾」列表（调用方负责对输出做转义）。"""
    lines = ['【你们演过的故事】']
    for idx, row in enumerate(rows, 1):
        day = time.strftime('%Y-%m-%d', time.localtime(int(row.get('ended_at') or 0))) if row.get('ended_at') else '—'
        if row.get('status') == 'ready':
            state = '小结已生成'
        elif row.get('status') == 'partial':
            state = '小结整理中（已保留当前部分）'
        else:
            state = '小结较简略（后台整理中）'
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
            thread.join(timeout=0.05)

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
        return _load_turns(self.store, session_key, space_id, after_seq)

    @staticmethod
    def _transcript(rows: list[dict]) -> str:
        lines = []
        for row in rows:
            text = ' '.join(str(row['content']).split())
            if text:
                lines.append(('歌伊：' if row['role'] == 'assistant' else '对方：') + text)
        joined = '\n'.join(lines)
        return joined[-TRANSCRIPT_MAX_CHARS:] if len(joined) > TRANSCRIPT_MAX_CHARS else joined

    def _next_rows(self, session_key: str, space_id: str, recap: dict) -> tuple[list[dict], int]:
        """从已确认覆盖处或单行断点处取下一批；返回（行，首行已消费字数）。"""
        covered = int(recap.get('covered_seq') or 0)
        cursor_seq = int(recap.get('cursor_seq') or 0)
        cursor_offset = int(recap.get('cursor_offset') or 0)
        if cursor_seq > covered:
            rows = self._new_turns(session_key, space_id, cursor_seq - 1)
            start = cursor_offset if rows and rows[0]['seq'] == cursor_seq else 0
            return rows, max(0, start)
        return self._new_turns(session_key, space_id, covered), 0

    def process(self, session_key: str, space_id: str) -> bool:
        """生成并保存一份正式小结；返回是否写入了新内容。

        每次只处理一个按行数/字数切好的片段。单行超长时记下断点，只有连续覆盖到末尾
        才标 ready；中途失败或并发变化都不会让 covered_seq 越过未读完的内容。
        """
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
        rows, start = self._next_rows(session_key, space_id, recap)
        if not rows:
            with self.store.transaction():
                fresh = get_recap(self.store, session_key, space_id)
                if fresh and fresh.get('status') == 'partial' and not self._next_rows(
                        session_key, space_id, fresh)[0]:
                    fresh['status'] = 'ready'                      # 没有未读内容了，结束「整理中」
                    fresh.pop('cursor_seq', None)
                    fresh.pop('cursor_offset', None)
                    _save(self.store, session_key, space_id, fresh)
            self._clear_pending(session_key, space_id)
            return False
        items = [{'key': row['seq'], 'role': row['role'], 'content': row['content']} for row in rows]
        segment = story_segments.next_segment(
            items, start_offset=start, max_rows=SEGMENT_MAX_ROWS, max_chars=TRANSCRIPT_MAX_CHARS)
        transcript = segment.transcript
        if not transcript:
            self._clear_pending(session_key, space_id)
            return False
        old = recap.get('summary') if recap.get('status') in ('ready', 'partial') else ''
        user_text = (('【已有小结】\n' + old + '\n\n') if old else '') + '【新增对话】\n' + transcript
        epoch = self.store.forget_epoch()
        baseline = story_progress.recap_token(recap)
        summary = self._ask(session_key, user_text)
        if not summary:
            self._fail(session_key, space_id, now)
            return False
        return self._commit_recap(session_key, space_id, segment, summary, now, epoch, baseline)

    def _commit_recap(self, session_key: str, space_id: str, segment, summary: str,
                      now: float, epoch: int, baseline: str) -> bool:
        with self.store.transaction():
            fresh = get_recap(self.store, session_key, space_id)
            if (self.store.forget_epoch() != epoch or fresh is None
                    or not self.store.get_setting(_key(PENDING_PREFIX, session_key, space_id))
                    or story_progress.recap_token(fresh) != baseline):
                return False                                       # 期间被遗忘/删除/改过：丢弃迟到结果
            fresh.update(summary=summary, status='partial' if segment.more else 'ready',
                         updated_at=int(now), turns=int(fresh.get('turns') or 0))
            if segment.completed:
                fresh['covered_seq'] = max(int(fresh.get('covered_seq') or 0), int(segment.completed[-1]))
            if segment.more and segment.resume_key is not None:
                fresh['cursor_seq'] = int(segment.resume_key)
                fresh['cursor_offset'] = int(segment.resume_offset)
            else:
                fresh.pop('cursor_seq', None)
                fresh.pop('cursor_offset', None)
            _save(self.store, session_key, space_id, fresh)
            self.store.set_setting(_key(FAIL_PREFIX, session_key, space_id), '')
            if not segment.more:
                self._clear_pending(session_key, space_id)
        logger.info('篇章小结%s | %s | %d 字', '继续整理' if segment.more else '已生成',
                    str(session_key)[-14:], len(summary))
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
