"""本地升级回归，使用老版本同格式的会话、编号和记录。"""
import os
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import patch

os.environ.setdefault('GEYI_DATA_DIR', tempfile.mkdtemp(prefix='geyi_renew_'))

from newGeYi.context.images import ImageContext
from newGeYi.context.private_history import recent_for_message
from newGeYi.memory import immersion, spaces
from newGeYi.storage.database import SQLiteStore
from newGeYi.tests.test_episode_commands import private_message


class RenewalTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = SQLiteStore(os.path.join(tmp.name, 'test.sqlite3'))
        self.addCleanup(self.db.close)
        self.msg = replace(private_message('刚刚这张图'), memory_space_id='chat')
        self.sk = self.msg.session.as_text()

    def test_private_forget_removes_original_and_story_directory(self):
        db, sk = self.db, self.sk
        sid = spaces.new_story(db, sk, '遗忘标题')
        immersion.create_card(db, sk, sid)
        db.add_turn(sk, 'user', '遗忘原话', sender_id=self.msg.sender_id, metadata={'space_id': sid})
        db.add_turn(sk, 'assistant', '复述遗忘原话')
        db.add_turn('different', 'user', '无关')
        db.purge_user_facts(sk, self.msg.sender_id)
        self.assertEqual(db.recent_turns(sk), [])
        self.assertEqual(spaces.current_space(db, sk), 'chat')
        self.assertEqual(spaces.list_stories(db, sk), [])
        self.assertEqual(len(db.recent_turns('different')), 1)

    def test_clear_keeps_story_watermark_monotone(self):
        seq = self.db.add_turn(self.sk, 'user', '第一幕')
        self.db.clear_turns(self.sk)
        self.assertGreater(self.db.add_turn(self.sk, 'user', '第二幕'), seq)

    def test_scope_before_limit(self):
        self.db.add_turn(self.sk, 'user', '日常')
        for _ in range(105):
            self.db.add_turn(self.sk, 'user', '另一篇', metadata={'space_id': 'story:x'})
        turns = recent_for_message(self.db, self.msg, 100)
        self.assertIn('日常', [row['content'] for row in turns])

    def test_picture_not_recalled_across_visits(self):
        images = ImageContext({})
        raw = '[CQ:image,file=https://example.com/a.png]'
        with patch.object(images, '_prefetch'):
            images.remember(replace(self.msg, raw_text=raw))
            self.assertTrue(images.collect(self.msg)['refs'])
            self.assertFalse(images.collect(replace(self.msg, space_generation=2))['refs'])
            images.remember_assistant(self.sk, raw)
            self.assertFalse(images.collect(replace(self.msg, space_generation=2))['refs'])

    def test_no_unverified_remote_quote_after_boundary(self):
        msg = replace(self.msg, space_generation=2, raw_text='[CQ:reply,id=101]这张图')
        with patch('newGeYi.context.qq_quotes.lookup', return_value=None) as lookup:
            ImageContext({}).collect(msg)
            lookup.assert_not_called()

    def test_old_story_preserves_number_and_separate_lore(self):
        db, sk = self.db, self.sk
        spaces.set_exploration(db, sk, True)
        sid = spaces.new_story(db, sk, '旧篇')
        immersion.create_card(db, sk, sid)
        spaces.set_exploration(db, sk, False)
        spaces.pause_story(db, sk)
        self.assertTrue(spaces.exploration_enabled(db, sk))
        self.assertEqual(spaces.resume_story(db, sk, '1'), sid)
        self.assertFalse(spaces.exploration_enabled(db, sk))
