"""记忆文本、统计与 SQLite 快照必须指向同一批数据。"""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from newGeYi.memory import exporter
from newGeYi.storage.database import SQLiteStore


class MemoryExportTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = SQLiteStore(str(self.root / 'live.sqlite3'))
        self.addCleanup(self.store.close)
        self.folder = str(self.root / '导出 #1')
        self.store.add_turn('chat', 'user', '原文', '1000000001', '测试甲')
        self.store.add_user_fact('chat', '1000000001', '偏好海边')
        self.store.add_self_memory('chat', '我带了相机')
        self.store.add_group_summary('group', '约好周日见面')
        self.store.buffer_append('chat', 'user', '出发了')
        self.store.add_active_decision('group', 'model', 'observe', reason='model_declined')

    def test_snapshot_and_report_agree_while_live_chat_continues(self):
        backup = self.store.snapshot_to

        def snapshot_then_write(target):
            backup(target)
            self.store.add_user_fact('chat', '1000000001', '稍后才写入')
            self.store.add_turn('chat', 'assistant', '新回复')

        with patch.object(self.store, 'snapshot_to', side_effect=snapshot_then_write):
            result = exporter.export_memory(self.store, {}, out_dir=self.folder)
        text = Path(result['text']).read_text(encoding='utf-8')
        with closing(sqlite3.connect(result['snapshot'])) as db:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            self.assertEqual(db.execute('SELECT count(*) FROM turns').fetchone()[0], 1)
        self.assertEqual(self.store.count_all_memory()['turns'], 2)
        self.assertEqual(result['counts']['turns'], 1)
        self.assertEqual(result['counts']['user_facts'], 1)
        for term in ('偏好海边', '测试甲', '我带了相机', '约好周日见面', '出发了', '模型觉得没什么可说'):
            self.assertIn(term, text)
        self.assertNotIn('稍后才写入', text)

    def test_names_stay_paired_after_an_interrupted_export(self):
        folder = Path(self.folder)
        folder.mkdir()
        stamp = '20261212-120000'
        existing = folder / f'记忆快照-{stamp}.sqlite3'
        existing.write_bytes(b'fixture')
        with patch.object(exporter.time, 'strftime', return_value=stamp):
            result = exporter.export_memory(self.store, {}, out_dir=self.folder)
        self.assertEqual(existing.read_bytes(), b'fixture')
        self.assertEqual(Path(result['snapshot']).stem.removeprefix('记忆快照-'),
                         Path(result['text']).stem.removeprefix('记忆导出-'))

    def test_failed_backup_leaves_no_empty_snapshot(self):
        with patch.object(self.store, 'snapshot_to', side_effect=sqlite3.OperationalError('fixture')):
            with self.assertRaises(sqlite3.OperationalError):
                exporter.export_memory(self.store, {}, out_dir=self.folder)
        self.assertEqual(list(Path(self.folder).iterdir()), [])

    def test_directory_and_capped_session_count(self):
        self.store.add_group_summary('other', '另一个会话')
        result = exporter.export_memory(self.store, {}, out_dir=self.folder, limit=1)
        text = Path(result['text']).read_text(encoding='utf-8')
        self.assertIn(str(exporter.get_state_dir()), text)
        self.assertIn('2 条 · 2 个会话', text)
        self.assertIn('另一个会话', text)
        self.assertNotIn('约好周日见面', text)
