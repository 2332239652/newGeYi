"""会话历史的序号分配、写入与裁剪应当一起提交。"""

import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from newGeYi.storage.database import KEEP_TURNS_PER_SESSION, SQLiteStore


class TurnTransactionTest(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.store = SQLiteStore(str(Path(root) / 'history.sqlite3'))
        self.addCleanup(self.store.close)

    def test_concurrent_writers_preserve_order_and_retention(self):
        workers = 4
        ready = Barrier(workers)

        def write(i):
            try:
                self.store._conn()
                ready.wait(timeout=5)
                return [(self.store.add_turn('chat', 'user', f'{i}-{j}'), f'{i}-{j}')
                        for j in range(KEEP_TURNS_PER_SESSION // workers + 1)]
            finally:
                self.store.close()

        with ThreadPoolExecutor(max_workers=workers) as pool:
            entries = sorted(pair for batch in pool.map(write, range(workers)) for pair in batch)
        self.assertEqual(len({seq for seq, _ in entries}), len(entries))
        rows = self.store.recent_turns('chat', limit=len(entries))
        self.assertEqual([row['content'] for row in rows],
                         [text for _, text in entries[-KEEP_TURNS_PER_SESSION:]])

    def test_prune_error_does_not_leave_insert_committed(self):
        self.store.add_turn('chat', 'user', '保留')
        conn = self.store._conn()
        conn.execute('INSERT INTO turns(session_key, seq, role, content, created_at) VALUES(?,?,?,?,?)',
                     ('chat', KEEP_TURNS_PER_SESSION, 'user', '末条', 0))
        conn.execute("CREATE TRIGGER fail_prune BEFORE DELETE ON turns BEGIN SELECT RAISE(ABORT, 'fixture'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'fixture'):
            self.store.add_turn('chat', 'assistant', '应当回滚')
        self.assertEqual([row['content'] for row in self.store.recent_turns('chat')], ['保留', '末条'])
