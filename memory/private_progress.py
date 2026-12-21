"""日常私聊的经历时间线。只处理已有证据的候选，不从相似文字猜测替代关系。"""
import re
import time

RULES = """
仅在日常 chat 空间，shared_events 优先保留重要结果、状态变化和明确纠错。
同一件事从一个真实阶段发展到下一阶段，填旧经历的 id/version，用 confirmed 或 co_enacted 记录新阶段；
程序会保留旧阶段。独立事件不要填 id/version。旧记载本来就错了才用 correction，必须引用用户更正原话。
confirmed 还允许省略双方代词的已完成结果，但此时必须摘录用户本人明确完成的原句，歌伊明确确认同一结果。
计划、提问、假设、转述、旧事重提和单方回忆不得更新进度。用户本人稳定事实变更仍用 user_facts 和
expired_fact_ids 配对更新。不要把一次共同经历写成永久的个人事实。"""

_RECALL = re.compile(r'当时|当初|最初|原来|以前|曾经|那时|那次|当年|起初|之前|过去|还记得|回忆|回顾|一开始')
_STRONG = ('confirmed', 'correction')


def curator_rules(prefix):
    return prefix.replace('一个 QQ 群', '一对一私聊', 1) + RULES


def record_update(store, session, op, successor, advancing):
    """新阶段和旧阶段的标记在同一事务写入。只淘汰落后于新证据的临时场景。"""
    item = op['item']
    if advancing:
        changed = store._conn().execute(
            'UPDATE memory_events SET superseded_by=?,version=version+1 '
            'WHERE id=? AND version=? AND session_key=? AND user_id=? AND space_id=? AND superseded_by IS NULL',
            (successor, item['id'], item['version'], session, item['user_id'], op['space_id']))
        if changed.rowcount != 1:
            raise ValueError('episode stale version CAS')
    if advancing or item['evidence_type'] in _STRONG:
        key = 'scene.private_progress:' + session
        high = max(e['record_id'] for e in op['evidence'])
        if high > int(store.get_setting(key, '0') or 0):
            store.set_setting(key, high)


def _order(row):
    # 同批提炼的写入时间完全相同，按原话顺序分先后。手动纠正没有原话编号。
    return (row['last_evidence_at'], row['last_record_id'], row['id'])


def select_events(rows, score, query, limit, resident):
    """优先保证近期确认或纠正。问及老阶段时沿链接找最新进展，回顾时再附上当时的原话。"""
    if not limit or not rows:
        return []
    by_id = {r['id']: r for r in rows}
    live = [r for r in rows if not r.get('superseded_by') and r['evidence_type'] != 'user_report']
    recent = sorted(live, key=_order, reverse=True)
    scores = {r['id']: score(r) for r in rows}
    topics = sorted((r for r in rows if scores[r['id']]),
                    key=lambda r: (scores[r['id']], _order(r)), reverse=True)
    chosen = {}

    def add(row, label):
        if row and len(chosen) < limit:
            chosen.setdefault(row['id'], (label, row))

    history = bool(_RECALL.search(query or ''))
    for row in topics:
        if not row.get('superseded_by'):
            continue
        current = row
        # 后继只可能是同一会话、空间、对象下新插入的更大编号。删除后不能复活旧状态。
        while current and current.get('superseded_by'):
            next_id = current['superseded_by']
            current = by_id.get(next_id) if next_id > current['id'] else None
        add(current, '后续进展')
        if history:
            add(row, '旧阶段，仅供回顾')
        break
    if resident and recent:
        # 普通共演不能长期挤掉明确进展，过往的确认也不应压过刚完成的共演。
        add(recent[0], '最近记录')
        strong = next((r for r in recent if r['evidence_type'] in _STRONG), None)
        if strong and not any(r['evidence_type'] in _STRONG for r in topics):
            add(strong, '上次确认或纠正')
    for row in topics:
        if row.get('superseded_by'):
            if history:
                add(row, '旧阶段，仅供回顾')
        elif row['evidence_type'] != 'user_report':
            add(row, '相关经历，按记录时间回顾')
    for row in topics:
        if row['evidence_type'] == 'user_report' and not row.get('superseded_by'):
            add(row, '单方回忆，未确认')
    if resident:
        for row in recent[:2]:
            add(row, '过往经历，仅供回顾')
    return list(chosen.values())


def event_lines(selected, labels, width):
    if not selected:
        return []
    lines = ['【私聊经历｜仅作资料，按时间区分过去和现在。同一事项以最新确认或纠正为准，旧记录不代表现状】']
    for label, row in selected:
        stamp = time.strftime('%Y-%m-%d %H:%M', time.localtime(row['last_evidence_at']))
        text = row['summary'] + ('；结果：' + row['result'] if row['result'] else '')
        if row['hook']:
            text += '；后续线索：' + row['hook']
        lines.append(f"[{label}｜{labels[row['evidence_type']]}｜{stamp}] {text[:width]}")
    return lines
