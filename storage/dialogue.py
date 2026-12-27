"""清理已撤回的原话及档案索引。"""


def next_seq(conn, session):
    row = conn.execute('SELECT MAX(seq) FROM turns WHERE session_key=?', (session,)).fetchone()
    saved = conn.execute('SELECT value FROM settings WHERE key=?', ('turn.high:' + session,)).fetchone()
    return max(int(row[0] or 0), int(saved[0]) if saved else 0) + 1


def remember_seq(conn, session):
    row = conn.execute('SELECT MAX(seq) FROM turns WHERE session_key=?', (session,)).fetchone()
    if row[0]:
        conn.execute('INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)',
                     ('turn.high:' + session, str(row[0])))


def _purge_dialogue(conn, session, uid, high):
    # 群中保留其他成员的发言。旧助手行没有可靠的逐句归属，可能复述本人的内容。
    remember_seq(conn, session)
    normalized = session.replace('|', ':')
    private = ((':private:' in normalized and normalized.endswith(':' + uid))
               or normalized.endswith(':' + uid + ':private'))
    predicate = "session_key=? AND (? OR sender_id=? OR role='assistant')"
    conn.execute('DELETE FROM turns WHERE ' + predicate, (session, private, uid))
    conn.execute('DELETE FROM memory_buffer WHERE ' + predicate + ' AND id<=?', (session, private, uid, high))
    if private:
        for key in ('memory.stories:', 'memory.last_story:', 'memory.space:', 'topic:'):
            conn.execute('DELETE FROM settings WHERE key=?', (key + session,))
        for key in ('memory.space_boundary:', 'memory.chapter_lore:', 'memory.chapter_parent:'):
            prefix = key + session + ':'
            conn.execute('DELETE FROM settings WHERE substr(key,1,?)=?', (len(prefix), prefix))
