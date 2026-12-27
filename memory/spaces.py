# -*- encoding: utf-8 -*-
"""完整会话级剧情空间。

current_space 只读；ensure_exploration_space 迁移旧剧情开关（开关不再建篇章），
已有 chat 须显式续接（resume_story / new_story 才分配篇章）。
切换在同一短事务中保存空间、scene 代际和历史边界，不删除任何原始消息。
历史记录应优先按 metadata.space_id 过滤；boundary 是旧记录的兼容水位，
source_seq/buffer_id 均为切换前已存在记录的上界，同秒记录不要只凭 ts 判断。
"""

from __future__ import annotations

import json
import time
import uuid

SPACE_PREFIX = 'memory.space:'
STORIES_PREFIX = 'memory.stories:'
BOUNDARY_PREFIX = 'memory.space_boundary:'
# 「剧情模式」= 世界书增量的独立开关，与空间解耦：开着只是多注入几条设定，
# 不建篇章、不暂停、不碰设定卡。旧键 `story_mode:<会话>` 只作为一次性迁移的输入。
EXPLORATION_PREFIX = 'memory.exploration:'
LEGACY_STORY_MODE_PREFIX = 'story_mode:'


def current_space(store, session_key: str) -> str:
    """返回 chat 或 story:uuid；损坏/缺失设置按 chat 读取。"""
    value = str(store.get_setting(SPACE_PREFIX + session_key) or '')
    if value == 'chat':
        return value
    if value.startswith('story:'):
        try:
            return 'story:' + str(uuid.UUID(value[6:]))
        except ValueError:
            pass
    return 'chat'


def snapshot_space(store, session_key: str) -> dict:
    """原子读取空间与 scene 代际，供在途任务提交时比较。"""
    with store.transaction():
        return {
            'space_id': current_space(store, session_key),
            'generation': int(store.get_setting('scene.generation:' + session_key, '0') or 0),
        }


def list_stories(store, session_key: str) -> list[dict]:
    """按创建顺序返回篇章；编号稳定，只在当前完整会话内选择。"""
    try:
        rows = json.loads(store.get_setting(STORIES_PREFIX + session_key) or '[]')
    except (ValueError, TypeError):
        return []
    if not isinstance(rows, list):
        return []
    return [dict(row) for row in rows if isinstance(row, dict)
            and isinstance(row.get('space_id'), str) and row['space_id'].startswith('story:')]


def space_boundary(store, session_key: str, space_id: str | None = None) -> dict:
    """读取最近一次进入该空间的边界（恢复篇章时，旧篇章metadata仍可读取）。"""
    key = BOUNDARY_PREFIX + session_key + ':' + (space_id or current_space(store, session_key))
    try:
        value = json.loads(store.get_setting(key) or '{}')
        return {name: int(value.get(name, 0)) for name in ('source_seq', 'ts', 'buffer_id')}
    except (ValueError, TypeError, AttributeError):
        return {'source_seq': 0, 'ts': 0, 'buffer_id': 0}


def _derive_exploration(store, session_key: str) -> bool:
    """新键缺失时的只读推导——预览、还没收到第一条消息时的直接命令也要准。

    旧代码里世界书增量看的是「有没有进篇章」，所以：
    - 带卡沉浸：旧开关是沉浸命令自动写的，不算玩家主动探索 → False；
    - 无卡且还活跃的旧 story 空间：一直在享受扩展 → 即使缺旧 flag 也算 True；
    - 其余（在 chat）：沿用旧 flag 的真值。
    """
    space = current_space(store, session_key)
    if space.startswith('story:'):
        return not _carded(store, session_key, space)
    legacy = str(store.get_setting(LEGACY_STORY_MODE_PREFIX + session_key) or '').strip()
    return legacy in ('1', 'on', 'true', 'True')


def exploration_enabled(store, session_key: str) -> bool:
    """只读：「剧情模式」开着吗（世界书单轮注入上限提高）。

    新键优先；没写过就按老状态推导（见 `_derive_exploration`）。读值公式只此一处。
    """
    space = current_space(store, session_key)
    value = store.get_setting(_lore_key(session_key, space))
    if value is None and space != 'chat':
        value = store.get_setting(EXPLORATION_PREFIX + session_key)
    if value is None:
        return _derive_exploration(store, session_key)
    return str(value).strip() in ('1', 'on', 'true', 'True')


def _lore_key(session_key, space):
    if space == 'chat':
        return EXPLORATION_PREFIX + session_key
    return 'memory.chapter_lore:' + session_key + ':' + space


def set_exploration(store, session_key: str, enabled: bool) -> None:
    """写「剧情模式」开关；不建篇章、不暂停、不碰设定卡。"""
    store.set_setting(_lore_key(session_key, current_space(store, session_key)), '1' if enabled else '')


def _carded(store, session_key: str, space_id: str) -> bool:
    """这个空间是不是沉浸篇章（带设定卡）。延迟导入避免与 immersion 互相导入。"""
    if not str(space_id or '').startswith('story:'):
        return False
    from .immersion import get_card
    return get_card(store, session_key, space_id) is not None


def ensure_exploration_space(store, session_key: str) -> str:
    """冻结消息时调用：把旧状态搬到「探索开关 + 沉浸篇章」两套独立状态上，返回当前空间。

    幂等，且**两步各自独立**：
    - 开关：新键没写过就按 `_derive_exploration` 落一次值；写过就尊重现值，不覆盖
      （管理员重置等入口可能先写过这个键）；
    - 归位：只要还停在**无卡普通篇章**（旧「剧情模式开」留下的），就退回日常——
      历史/约定/回顾/旧编号全留着，这一刻不生成篇章小结（不是玩家真的演完）。
      每次都检查，所以先被别人写过开关的会话也不会永远卡在旧篇章里。
    - 旧 `story_mode:` 键**不清**：加法式兼容、回滚可读，新写入的空值本身就防止二次导入。
    """
    with store.transaction() as conn:
        if store.get_setting(EXPLORATION_PREFIX + session_key) is None:
            store.set_setting(EXPLORATION_PREFIX + session_key, '1' if _derive_exploration(store, session_key) else '')
        space = current_space(store, session_key)
        if space.startswith('story:') and (':group:' in session_key or not _carded(store, session_key, space)):
            _switch(store, conn, session_key, 'chat', recap=False)
        return current_space(store, session_key)


def _switch(store, conn, session_key: str, space_id: str, recap: bool = True) -> str:
    previous = store.get_setting(SPACE_PREFIX + session_key)
    if previous == space_id:
        return space_id
    boundary = {
        'source_seq': int(conn.execute(
            'SELECT COALESCE(MAX(seq),0) FROM turns WHERE session_key=?', (session_key,),
        ).fetchone()[0]),
        'buffer_id': int(conn.execute(
            'SELECT COALESCE(MAX(id),0) FROM memory_buffer WHERE session_key=?', (session_key,),
        ).fetchone()[0]),
        'ts': int(time.time()),
    }
    if space_id.startswith('story:') and store.get_setting(_lore_key(session_key, space_id)) is None:
        daily = store.get_setting(EXPLORATION_PREFIX + session_key)
        if daily is None:
            daily = '1' if _derive_exploration(store, session_key) else ''
        store.set_setting(_lore_key(session_key, space_id), daily)
    store.set_setting(SPACE_PREFIX + session_key, space_id)
    if space_id.startswith('story:'):
        store.set_setting('memory.last_story:' + session_key, space_id)
    store.set_setting(BOUNDARY_PREFIX + session_key + ':' + space_id, json.dumps(boundary))
    generation_key = 'scene.generation:' + session_key
    generation = int(store.get_setting(generation_key, '0') or 0)
    store.set_setting(generation_key, generation + 1)
    conn.execute('DELETE FROM settings WHERE key IN (?,?)',
                 ('scene:' + session_key, 'scene.fail_until:' + session_key))
    if recap and str(previous or '').startswith('story:'):
        # 离开一段剧情：留下篇章小结，回到日常后她还记得（见 story_recap.py）。
        # 延迟导入避免与 story_recap 互相导入；mark_exit 自己吞异常，不会拦住退出。
        from .story_recap import mark_exit
        mark_exit(store, session_key, str(previous))
    return space_id


def _new_story(store, conn, session_key: str, title: str) -> str:
    from .chapter_files import valid_directory
    if not valid_directory(store, session_key):
        raise ValueError('存档目录异常，已保留原记录')
    rows = list_stories(store, session_key)
    space_id = 'story:' + str(uuid.uuid4())
    rows.append({'space_id': space_id, 'title': str(title or '').strip()[:80] or f'篇章 {len(rows) + 1}',
                 'created_at': int(time.time())})
    store.set_setting(STORIES_PREFIX + session_key, json.dumps(rows, ensure_ascii=False))
    return _switch(store, conn, session_key, space_id)


def new_story(store, session_key: str, title: str = '') -> str:
    """明确新开/重开始终分配新的 UUID，即便标题相同。"""
    with store.transaction() as conn:
        return _new_story(store, conn, session_key, title)


def pause_story(store, session_key: str) -> str:
    """回日常，仅暂停篇章，保留所有经历/消息及续接选择。"""
    with store.transaction() as conn:
        return _switch(store, conn, session_key, 'chat')


def resume_story(store, session_key: str, selector: str = '') -> str:
    """续接篇章；支持列表编号、精确标题、完整空间 ID。

    无参时续接最近的带卡篇章；旧的无卡篇章须明确选择。
    """
    with store.transaction() as conn:
        from .chapter_files import valid_directory
        if not valid_directory(store, session_key):
            raise ValueError('存档目录异常，已保留原记录')
        rows = list_stories(store, session_key)
        value = str(selector or '').strip()
        if not rows:
            raise ValueError('暂无可续接的篇章')
        if not value:
            carded = [item for item in rows if _carded(store, session_key, item['space_id'])]
            last = store.get_setting('memory.last_story:' + session_key)
            if carded:
                row = next((item for item in carded if item['space_id'] == last), carded[-1])
            else:
                raise ValueError('请选择要续接的篇章编号')
        elif value.isdecimal():
            number = int(value)
            if number < 1 or number > len(rows):
                raise ValueError('篇章编号不存在')
            row = rows[number - 1]
        else:
            matches = [item for item in rows if value in (item['space_id'], item.get('title'))]
            if len(matches) != 1:
                raise ValueError('请选择唯一的篇章编号')
            row = matches[0]
        return _switch(store, conn, session_key, row['space_id'])
