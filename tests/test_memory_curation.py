# -*- encoding: utf-8 -*-
"""记忆整理安全辅助：多人候选、可见旧ID、改口选卡、来源校验、近似改口与调速。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('GEYI_DATA_DIR', tempfile.mkdtemp(prefix='geyi_curation_import_'))

from newGeYi.memory import curation
from newGeYi.memory.curator import MemoryCurator
from newGeYi.models import ModelResult
from newGeYi.storage.database import SQLiteStore


class FixedGateway:
    def __init__(self, data=None):
        self.data = data if data is not None else {}

    def chat(self, request, **kwargs):
        return ModelResult(ok=True, text=json.dumps(self.data, ensure_ascii=False))


class MemoryCurationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='geyi_curation_memory_')
        self.store = SQLiteStore(os.path.join(self.tmp.name, 'memory.sqlite3'))
        self.session = 'bot:qq:onebot:group:-:100'
        self.config = {
            'memory_curate_known_facts': 5,
            'memory_cross_group_enabled': False,
            'memory_episodes_enabled': False,
            'memory_fuzzy_dedup_threshold': 1.0,
            'memory_max_facts_per_user': 200,
        }
        self.curator = MemoryCurator(self.config, self.store, FixedGateway())

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def append(self, text, uid='1', metadata=None):
        meta = metadata if metadata is not None else {'message_id': 'm-' + str(len(text))}
        return self.store.buffer_append(self.session, 'user', text, uid, '群友', metadata=meta)

    def test_many_speakers_all_candidates_written_beyond_twenty(self):
        facts = []
        for index in range(24):
            uid = '%02d' % (index + 1)
            content = '我是用户%s' % uid
            row_id = self.append(content, uid=uid)
            facts.append({'user_id': uid, 'fact': content, 'scope': 'group',
                          'source_record_id': row_id, 'quote': content})
        self.curator.gateway = FixedGateway({'user_facts': facts})
        result = self.curator.run_once(self.session)
        self.assertEqual(result.get('error', ''), '')
        self.assertEqual(result['facts'], 24)
        self.assertEqual(result['unprocessed'], 0)
        for index in range(24):
            uid = '%02d' % (index + 1)
            stored = self.store.list_user_facts(self.session, uid)
            self.assertEqual([item['fact'] for item in stored], ['我是用户%s' % uid])

    def test_upper_limit_keeps_rest_and_counts_sum(self):
        limit = curation.FACT_BATCH_LIMIT
        items = [{'user_id': 'u%03d' % index, 'fact': '事实-%03d' % index}
                 for index in range(limit + 5)]
        valid = {item['user_id'] for item in items}
        stats = self.curator._store_results(self.session, {'user_facts': items}, valid, 1)
        self.assertEqual(stats['facts'], limit)
        self.assertEqual(stats['skipped'], 0)
        self.assertEqual(stats['refused'], 0)
        self.assertEqual(stats['unprocessed'], 5)
        self.assertEqual(stats['facts'] + stats['skipped'] + stats['refused']
                         + stats['unprocessed'], limit + 5)
        stored = self.store.list_user_facts(self.session, 'u000', limit=10)
        self.assertEqual(len(stored), 1)
        self.assertEqual(self.store.list_user_facts(self.session, 'u%03d' % limit, limit=10), [])

    def test_only_displayed_fact_ids_can_expire(self):
        for user in range(1, 14):
            uid = 'u%02d' % user
            for index in range(5):
                self.store.add_user_fact(self.session, uid, '事实-%02d-%d' % (user, index))
        valid = {'u%02d' % user for user in range(1, 14)}
        rows = [{'role': 'user', 'sender_id': 'u01', 'content': '你好'}]
        block, allowed = self.curator._known_facts_block(self.session, valid, rows)
        hidden = self.store.list_user_facts(self.session, 'u13', limit=10)[0]['id']
        shown = self.store.list_user_facts(self.session, 'u01', limit=10)[0]['id']
        self.assertNotIn(hidden, allowed)
        self.assertNotIn(str(hidden), block)
        self.assertIn('[ID=%d]' % shown, block)
        self.assertIn(shown, allowed)
        stats = self.curator._store_results(
            self.session, {'expired_fact_ids': [hidden]}, valid, 1, allowed_fact_ids=allowed)
        self.assertEqual(stats['expired'], 0)
        still_active = self.store.list_user_facts(self.session, 'u13', include_expired=True)
        self.assertTrue(any(item['id'] == hidden and item['valid_to'] == 0
                            for item in still_active))
        stats = self.curator._store_results(
            self.session, {'expired_fact_ids': [shown]}, valid, 1, allowed_fact_ids=allowed)
        self.assertEqual(stats['expired'], 1)

    def test_276_candidates_across_busy_group_batches(self):
        expected = {}
        total = 0
        for batch in range(12):
            items = []
            for index in range(23):
                uid = str(1000000001 + index)
                fact = f'我的值班箱编号是房间{batch:02d}座位{index:02d}'
                row = self.append('我确认' + fact, uid=uid)
                items.append({'user_id': uid, 'fact': fact, 'source_record_id': row, 'quote': fact})
                expected.setdefault(uid, set()).add(fact)
            self.curator.gateway = FixedGateway({'user_facts': items})
            report = self.curator.run_once(self.session)
            self.assertEqual(report['error'], '')
            self.assertEqual((report['facts'], report['refused'], report['unprocessed']), (23, 0, 0))
            total += report['facts']
        self.assertEqual(total, 276)
        self.assertEqual(self.store.buffer_pending(self.session, self.curator.cursor(self.session)), 0)
        for uid, facts in expected.items():
            self.assertEqual({row['fact'] for row in self.store.list_user_facts(self.session, uid)}, facts)

    def test_expiry_requires_valid_replacement_by_same_speaker_in_same_scope(self):
        quote = '我不再喝红茶，改喝乌龙茶了'
        good = self.append(quote, uid='1')
        wrong = self.append(quote, uid='2')
        old1 = self.store.add_user_fact(self.session, '1', '喜欢喝红茶', source='inferred')
        old2 = self.store.add_user_fact(self.session, '2', '喜欢喝红茶', source='inferred')
        manual = self.store.add_user_fact(self.session, '1', '记得我以前常喝红茶', source='manual')
        allowed = {old1, old2, manual}
        rows = self.store.buffer_fetch(self.session)
        item = {'user_id': '1', 'fact': '喜欢喝乌龙茶', 'source_record_id': wrong, 'quote': quote}
        data = {'user_facts': [item], 'expired_fact_ids': list(allowed)}
        stats = self.curator._store_results(self.session, data, {'1', '2'}, wrong, allowed, source_records=rows)
        self.assertEqual((stats['expired'], stats['refused']), (0, 1))
        item['source_record_id'] = good
        stats = self.curator._store_results(self.session, data, {'1', '2'}, wrong, allowed, source_records=rows)
        self.assertEqual((stats['expired'], stats['facts']), (1, 1))
        self.assertIn(old2, {r['id'] for r in self.store.list_user_facts(self.session, '2')})
        self.assertIn(manual, {r['id'] for r in self.store.list_user_facts(self.session, '1')})

    def test_query_relevance_brings_new_correction_card(self):
        for importance, text in ((0.95, '喜欢喝咖啡'), (0.9, '喜欢喝奶茶'),
                                 (0.9, '喜欢喝绿茶'), (0.9, '喜欢喝红茶')):
            self.store.add_user_fact(self.session, '1', text, importance=importance)
        new_id = self.store.add_user_fact(self.session, '1', '喜欢喝乌龙茶', importance=0.1)
        known = curation.choose_known_facts(
            self.store, self.session, {'1'}, 2,
            {'1': '我现在改喝乌龙茶了'}, is_private=False)
        ids = [item['id'] for item in known['1']]
        self.assertIn(new_id, ids)
        self.assertLessEqual(len(ids), 2)

    def test_private_recent_card_not_crowded_out(self):
        session = 'bot:qq:onebot:private:1'
        for importance, text in ((0.95, '旧偏好甲'), (0.9, '旧偏好乙'),
                                 (0.9, '旧偏好丙'), (0.9, '旧偏好丁')):
            self.store.add_user_fact(session, '1', text, importance=importance)
        new_id = self.store.add_user_fact(session, '1', '刚说今天开始夜班', importance=0.1)
        known = curation.choose_known_facts(
            self.store, session, {'1'}, 2, {'1': '今天嗯嗯'}, is_private=True)
        self.assertIn(new_id, [item['id'] for item in known['1']])

    def test_bad_sources_are_refused_and_good_source_writes(self):
        row_good = self.append('我喜欢猫', uid='1')
        self.append('我是二号', uid='2')
        row_other = self.append('我朋友也调到九点', uid='1')
        row_neg = self.append('我不喜欢狗', uid='1')
        data = {'user_facts': [
            {'user_id': '1', 'fact': '喜欢猫', 'source_record_id': row_good,
             'quote': '我喜欢猫'},
            {'user_id': '2', 'fact': '喜欢猫', 'source_record_id': row_good,
             'quote': '我喜欢猫'},
            {'user_id': '1', 'fact': '我调到九点', 'source_record_id': row_other,
             'quote': '我朋友也调到九点'},
            {'user_id': '1', 'fact': '喜欢狗', 'source_record_id': row_neg,
             'quote': '我不喜欢狗'},
            {'user_id': '1', 'fact': '喜欢猫', 'source_record_id': row_good + 999,
             'quote': '我喜欢猫'},
            {'user_id': '1', 'fact': '喜欢猫', 'source_record_id': row_good},
        ]}
        self.curator.gateway = FixedGateway(data)
        result = self.curator.run_once(self.session)
        self.assertEqual(result.get('error', ''), '')
        self.assertEqual(result['facts'], 1)
        self.assertEqual(result['refused'], 5)
        self.assertEqual(result['skipped'], 0)
        self.assertEqual(result['unprocessed'], 0)
        self.assertEqual([item['fact'] for item in self.store.list_user_facts(self.session, '1')],
                         ['喜欢猫'])
        self.assertEqual(self.store.list_user_facts(self.session, '2'), [])

    def test_near_duplicate_new_value_is_not_swallowed(self):
        self.curator.config['memory_fuzzy_dedup_threshold'] = 0.6
        self.store.add_user_fact(self.session, '1', '最喜欢的颜色是蓝色', importance=0.8)
        self.store.add_user_fact(self.session, '1', '养了一只猫', importance=0.8)
        items = [
            {'user_id': '1', 'fact': '最喜欢的颜色是红色'},
            {'user_id': '1', 'fact': '养了两只猫'},
            {'user_id': '1', 'fact': '养了一只猫呀'},
        ]
        stats = self.curator._store_results(self.session, {'user_facts': items}, {'1'}, 1)
        self.assertEqual(stats['facts'], 2)
        self.assertEqual(stats['skipped'], 1)
        facts = [item['fact'] for item in self.store.list_user_facts(
            self.session, '1', limit=50)]
        self.assertIn('最喜欢的颜色是红色', facts)
        self.assertIn('养了两只猫', facts)
        self.assertNotIn('养了一只猫呀', facts)

    def test_backlog_shortens_interval_and_round_robin_is_fair(self):
        config = {'memory_curate_min_interval': 120, 'memory_curate_messages': 40}
        self.assertEqual(curation.curation_interval(config, 40), 120)
        self.assertEqual(curation.curation_interval(config, 80), 60)
        self.assertEqual(curation.curation_interval(config, 160), 30)
        self.assertEqual(curation.curation_interval({'memory_curate_min_interval': 0}, 80), 0)
        self.assertEqual(curation.fair_order(['a', 'b', 'c'], 0), ['a', 'b', 'c'])
        self.assertEqual(curation.fair_order(['a', 'b', 'c'], 1), ['b', 'c', 'a'])
        self.assertEqual(curation.fair_order(['a', 'b', 'c'], 2), ['c', 'a', 'b'])
        for _ in range(80):
            self.append('积压')
        self.store.set_setting('mem.last_run:' + self.session, '1000')
        run_config = dict(self.config, memory_curator_enabled=True, memory_enabled=True,
                          memory_curate_min_interval=120, memory_curate_messages=40,
                          memory_curate_idle_seconds=900)
        curator = MemoryCurator(run_config, self.store, FixedGateway())
        with patch('newGeYi.memory.curator.time.time', return_value=1055):
            self.assertFalse(curator.should_run(self.session))
        with patch('newGeYi.memory.curator.time.time', return_value=1061):
            self.assertTrue(curator.should_run(self.session))
        self.assertEqual(curation.loop_poll_seconds(run_config, self.store, 60), 15.0)


if __name__ == '__main__':
    unittest.main()
