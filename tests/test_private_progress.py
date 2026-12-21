"""虚构私聊回放。只模拟提炼模型的 JSON，实际执行缓冲、校验、写库与回复上下文组装。"""
import json
import os
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault('GEYI_DATA_DIR', tempfile.mkdtemp(prefix='geyi_progress_'))

from newGeYi.context import scene
from newGeYi.context.prompt_builder import PromptBuilder
from newGeYi.memory.curator import MemoryCurator
from newGeYi.memory.episodes import EpisodeMemory
from newGeYi.memory.repository import MemoryRepository
from newGeYi.models import IncomingMessage, ModelResult, SessionKey
from newGeYi.routing.private_active import PrivateActivePlanner
from newGeYi.storage.database import SQLiteStore

UID = '1000000001'
KEY = SessionKey('fixture-bot', 'qq', 'onebot', 'private', '', UID)
SESSION = KEY.as_text()


class PrivateProgressTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        clock = patch('time.time', return_value=1800000000)
        self.now = clock.start()
        self.addCleanup(clock.stop)
        self.db = SQLiteStore(os.path.join(tmp.name, 'test.sqlite3'))
        self.addCleanup(self.db.close)
        self.config = {'memory_episodes_enabled': True}
        self.curator = MemoryCurator(self.config, self.db, self)
        self.repo = MemoryRepository(self.db, self.config)
        self.episodes = EpisodeMemory(self.db, self.config)
        self.requests = []

    def chat(self, req, **kwargs):
        self.requests.append(req.messages)
        return ModelResult(ok=True, text=json.dumps(self.output, ensure_ascii=False))

    def turn(self, user, assistant='', proof='confirmed', summary=None, **fields):
        sources = []
        for role, text in [('user', user), ('assistant', assistant)]:
            if not text:
                continue
            meta = {'space_id': 'chat'}
            if role == 'assistant':
                meta.update(recipient_id=UID, delivery_level='accepted')
            rid = self.db.buffer_append(SESSION, role, text, sender_id=UID if role == 'user' else '', metadata=meta)
            sources.append({'record_id': rid, 'quote': text})
        event = dict(user_id=UID, summary=summary or user, evidence_type=proof, sources=sources, **fields)
        self.output = {'shared_events': [event]}
        result = self.curator.run_once(SESSION)
        self.assertFalse(result['error'], result)
        return result.get('events', [])

    def prompt(self, text, space='chat'):
        msg = IncomingMessage(KEY, 'm', UID, '小梨', text, text, False, False, None, None, memory_space_id=space)
        messages = PromptBuilder(self.config, self.db, self.repo, None).build(msg)
        return '\n'.join(m['content'] for m in messages if m['role'] == 'system')

    def test_room_progress_survives_topic_change_and_old_wording(self):
        old, = self.turn('我们房间里只有一张床垫', '没错，我们房间里只有一张床垫', 'co_enacted')
        self.now.return_value += 86400 * 10
        new, = self.turn('我们已经把书桌和窗帘都装好了', '没错，书桌和窗帘都装好了', id=old, version=1)
        self.assertIn('书桌和窗帘', self.prompt('我回来啦'))
        self.assertNotIn('只有一张床垫', self.prompt('房间里还是只有床垫吗'))
        self.assertIn('书桌和窗帘', self.prompt('房间里还是只有床垫吗'))
        history = self.prompt('还记得最初房间里的床垫吗')
        self.assertIn('只有一张床垫', history)
        self.assertIn('旧阶段', history)
        self.assertIn('书桌和窗帘', history)
        self.assertNotEqual(old, new)
        self.assertEqual(len(self.requests), 2)
        self.assertIn('一对一私聊', self.requests[-1][0]['content'])
        self.assertIn('旧经历的 id/version', self.requests[-1][0]['content'])
        self.assertIn('我们房间里只有一张床垫', self.requests[-1][1]['content'])

    def test_confirmed_result_without_pronoun_needs_both_speakers(self):
        self.turn('展板已经装好了', '没错，展板已经装好了')
        self.assertIn('展板已经装好了', self.prompt('接着聊'))
        self.assertEqual(self.turn('门票已经取好了'), [])
        self.assertEqual(self.turn('如果门票已经取好了呢？', '没错，门票已经取好了', summary='门票已经取好了'), [])
        self.assertEqual(self.turn('展板已经拆好了', '没错，晚餐已经做好了'), [])
        self.assertNotIn('门票', self.prompt('接着聊'))

    def test_correction_does_not_reuse_old_result_or_original_date(self):
        old, = self.turn('我们把小猫取名小麦', '没错，小猫取名小麦', result='小麦', hook='取名小麦')
        self.now.return_value += 86400 * 40
        self.turn('更正，小猫叫小满', proof='correction', id=old, version=1)
        current = self.prompt('嗯嗯')
        self.assertIn('明确纠正', current)
        self.assertIn('小满', current)
        self.assertNotIn('小麦', self.prompt('小猫叫什么'))
        self.assertIn(time.strftime('%Y-%m-%d %H:%M', time.localtime(self.now.return_value)), current)

    def test_single_report_and_proposal_cannot_displace_confirmation(self):
        old, = self.turn('我们已经提交了参赛作品', '没错，参赛作品已经提交了')
        self.turn('我记得以前撤回过作品', proof='user_report', id=old, version=1)
        self.turn('我们下次再改稿吧', '好呀，我们下次一起改稿')
        self.assertIn('提交了参赛作品', self.prompt('嗯'))
        self.assertNotIn('撤回过作品', self.prompt('嗯'))
        self.assertNotIn('参赛作品', self.prompt('参赛作品', 'story:other'))
        self.assertFalse(self.episodes.build_block(SESSION, '1000000002', 'chat', '参赛作品'))
        self.db.purge_user_facts(SESSION, UID)
        self.assertNotIn('参赛作品', self.prompt('参赛作品'))

    def test_multiple_steps_stale_scene_and_deleted_successor(self):
        first, = self.turn('我们正在挑选画框', '没错，我们正在挑选画框', 'co_enacted')
        scene.save_brief(self.db, SESSION, '仍在挑选画框', 2)
        middle, = self.turn('我们已经装裱完了', '没错，我们已经装裱完了', id=first, version=1)
        last, = self.turn('我们已经办完画展了', '没错，我们已经办完画展了', id=middle, version=1)
        extra, = self.turn('我们今天烤了苹果派', '没错，我们今天烤了苹果派')
        current = self.prompt('画框呢')
        self.assertIn('办完画展', current)
        self.assertNotIn('挑选画框', current)
        self.assertNotIn('装裱完了', current)
        self.assertIn('挑选画框', self.prompt('当初的画框'))
        planner = PrivateActivePlanner(self.db, self.config, self.episodes)
        _, events = planner._memory_hooks(SESSION, UID, 'chat', recent_since=1)
        self.assertEqual({e['id'] for e in events}, {last, extra})
        self.assertTrue(self.episodes.delete_for_user(SESSION, UID, 'event', last))
        self.assertNotIn('办完画展', self.prompt('画展'))
        self.assertNotIn('挑选画框', self.prompt('画框呢'))
        self.assertNotIn('装裱完了', self.prompt('装裱呢'))

    def test_recalled_history_stays_in_its_own_space_and_obeys_caps(self):
        self.turn('我们在海边捡了贝壳', '没错，我们在海边捡了贝壳')
        self.now.return_value += 86400 * 100
        self.turn('我们拿到结业证书了', '没错，我们拿到结业证书了')
        self.assertIn('捡了贝壳', self.prompt('还记得海边的贝壳吗'))
        self.assertIn('结业证书', self.prompt('今天呢'))
        self.assertNotIn('结业证书', self.prompt('结业证书', 'story:other'))
        self.config['memory_resident_enabled'] = False
        self.assertNotIn('结业证书', self.prompt('嗯'))
        self.assertIn('结业证书', self.prompt('结业证书'))
        self.assertFalse(self.episodes.build_block(SESSION, UID, 'chat', '结业证书', max_events=0))
        self.assertLessEqual(len(self.episodes.build_block(SESSION, UID, 'chat', '结业证书', max_chars=70)), 70)
        self.config['memory_episodes_enabled'] = False
        self.assertNotIn('结业证书', self.prompt('结业证书'))

    def test_manual_correction_refreshes_time_not_old_details(self):
        old, = self.turn('我们给乐队取名微光', '没错，乐队取名微光', result='微光')
        self.now.return_value += 86400 * 15
        self.assertTrue(self.episodes.correct_for_user(SESSION, UID, 'event', old, '乐队名字是星光'))
        current = self.prompt('乐队')
        self.assertIn('明确纠正', current)
        self.assertIn('星光', current)
        self.assertNotIn('微光', current)
        self.assertIn(time.strftime('%Y-%m-%d %H:%M', time.localtime(self.now.return_value)), current)

    def test_old_database_upgrades_without_reclassifying_or_losing_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'old.sqlite3')
            conn = sqlite3.connect(path)
            conn.execute('CREATE TABLE memory_events(id INTEGER PRIMARY KEY, session_key TEXT, space_id TEXT, '
                         'user_id TEXT, summary TEXT, evidence_type TEXT, result TEXT, hook TEXT, story_time TEXT, '
                         'version INTEGER, created_at INTEGER, updated_at INTEGER)')
            conn.execute('INSERT INTO memory_events VALUES (1,?,?,?,?,?,?,?,?,1,?,?)',
                         (SESSION, 'chat', UID, '我们看完了流星雨', 'confirmed', '', '', '', time.time(), time.time()))
            conn.commit()
            conn.close()
            for _ in range(2):
                store = SQLiteStore(path)
                try:
                    event, = store.list_episode_records(SESSION, UID)
                    self.assertIsNone(event['superseded_by'])
                    self.assertIn('流星雨', EpisodeMemory(store).build_block(SESSION, UID, 'chat', '嗯'))
                finally:
                    store.close()

    def test_correction_cannot_be_forged_from_speculation_or_someone_elses_words(self):
        old, = self.turn('我们已经选了蓝色封面', '没错，我们已经选了蓝色封面')
        for words in ('如果更正为红色封面呢？', '小说台词：更正，封面是红色', '我记得以前有红色封面'):
            self.assertEqual(self.turn(words, proof='correction', id=old, version=1), [])
        self.assertIn('蓝色封面', self.prompt('嗯'))
        self.assertNotIn('红色封面', self.prompt('封面'))

    def test_no_hit_credit_for_truncated_facts_and_no_stage_bypass(self):
        self.db.add_user_fact(SESSION, UID, '正在学竖琴', importance=0.7)
        msg = IncomingMessage(KEY, 'm', UID, '小梨', '嗯', '嗯', False, False, None, None)
        self.assertFalse(self.repo.build_block(msg, relation={'max_facts': 0}))
        self.assertFalse(self.repo.build_block(msg, max_chars=0))
        self.assertEqual(self.db.list_user_facts(SESSION, UID)[0]['hit_count'], 0)
        self.assertIn('竖琴', self.repo.build_block(msg))
        self.assertEqual(self.db.list_user_facts(SESSION, UID)[0]['hit_count'], 1)

    def test_private_fact_change_is_not_a_duplicate_of_a_frequent_old_fact(self):
        old = self.db.add_user_fact(SESSION, UID, '每周三晚上去合唱团排练', importance=1)
        self.now.return_value += 86400 * 20
        for _ in range(12):
            self.db.touch_user_fact(old)
        self.config['memory_inject_facts'] = 1
        text = '每周五晚上去合唱团排练'
        self.db.buffer_append(SESSION, 'user', '排练改了，' + text, sender_id=UID, metadata={'space_id': 'chat'})
        self.output = {'user_facts': [{'user_id': UID, 'fact': text, 'importance': 0.7}]}
        result = self.curator.run_once(SESSION)
        self.assertEqual(result['facts'], 1)
        self.assertIn(text, self.prompt('每周三还要排练吗'))
        self.assertNotIn('每周三晚上', self.prompt('今晚干嘛'))
        self.assertEqual(len(self.db.list_user_facts(SESSION, UID)), 2)
        self.now.return_value += 86400 * 35
        self.assertIn(text, self.prompt('周三还去合唱团排练吗'))
