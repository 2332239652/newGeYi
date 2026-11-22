# -*- encoding: utf-8 -*-
"""经历/约定候选的逐条校验（2026-11-21）：一条坏候选只丢它自己，不再让整批提炼作废。

背景：线上 6 天里私聊提炼批次 68% 因「某条候选不合格」整批作废（用户事实、群摘要、其他合格候选全丢，
游标不前进，同一批反复重试）。这里守三件事：
  1. 合格的照常入库，坏的只丢那一条；
  2. 同批的用户事实/群摘要不受影响；
  3. 每条候选的校验强度没有降低——伪造来源、整批性错误（遗忘/快照过期）依旧拦得住。
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest

os.environ.setdefault('GEYI_DATA_DIR', tempfile.mkdtemp(prefix='geyi_episode_partial_'))

from newGeYi.memory.curator import MemoryCurator  # noqa: E402
from newGeYi.memory.episodes import EpisodeMemory  # noqa: E402
from newGeYi.models import ModelResult  # noqa: E402
from newGeYi.storage.database import SQLiteStore  # noqa: E402

UID = '1'
SESSION = 'bot:qq:onebot:private:-:1'


class DropInvalidTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='geyi_drop_invalid_')
        self.store = SQLiteStore(os.path.join(self.tmp.name, 's.sqlite3'))
        self.episodes = EpisodeMemory(self.store, {})

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def append(self, role, content):
        meta = {'space_id': 'chat', 'message_id': 'm'}
        if role == 'assistant':
            meta.update(recipient_id=UID, delivery_level='accepted')
        rid = self.store.buffer_append(SESSION, role, content, sender_id=UID if role == 'user' else '', metadata=meta)
        return self.store.buffer_fetch(SESSION, rid - 1, 1)[0]

    def rows(self):
        return [self.append('user', '我和你约好明天一起烤面包'),
                self.append('assistant', '我答应你，我和你约好明天一起烤面包')]

    @staticmethod
    def sources(rows):
        return [{'record_id': r['id'], 'quote': r['content']} for r in rows]

    def good_commitment(self, rows):
        return {'user_id': UID, 'content': '明天一起烤面包', 'status': 'open', 'sources': self.sources(rows)}

    def bad_event(self, rows):
        # co_enacted 必须有双方原话；只引用用户一方 = 不合格
        return {'user_id': UID, 'summary': '我和你约好明天一起烤面包', 'evidence_type': 'co_enacted',
                'sources': self.sources(rows[:1])}

    def test_keeps_the_valid_ones_and_drops_only_the_bad_one(self):
        rows = self.rows()
        snap = self.episodes.snapshot(SESSION, rows)
        data = {'shared_events': [self.bad_event(rows)], 'commitment_changes': [self.good_commitment(rows)],
                'user_facts': [{'user_id': UID, 'fact': '喜欢烤面包'}]}
        clean, dropped = self.episodes.drop_invalid(SESSION, data, rows, snap)
        self.assertEqual(clean['shared_events'], [])
        self.assertEqual(len(clean['commitment_changes']), 1)
        self.assertEqual(clean['user_facts'], data['user_facts'])               # 其他字段原样保留
        self.assertEqual(len(dropped), 1)
        self.assertEqual(dropped[0][0], 'shared_events')
        self.assertIn('both speakers', dropped[0][1])
        plan = self.episodes.validate(SESSION, clean, rows, snap)               # 清理后的整体能通过严格校验
        self.assertEqual(len(plan['operations']), 1)

    def test_validation_strength_is_unchanged_for_every_single_candidate(self):
        rows = self.rows()
        snap = self.episodes.snapshot(SESSION, rows)
        forged = self.good_commitment(rows)
        forged['sources'] = [{'record_id': rows[1]['id'], 'quote': '我答应你一千个月饼'}]   # 引文不在原文里
        clean, dropped = self.episodes.drop_invalid(SESSION, {'commitment_changes': [forged]}, rows, snap)
        self.assertEqual(clean['commitment_changes'], [])
        self.assertIn('literal', dropped[0][1])

    def test_batch_level_errors_still_propagate(self):
        rows = self.rows()
        snap = self.episodes.snapshot(SESSION, rows)
        self.store.set_setting('memory.forget_epoch', self.store.forget_epoch() + 1)   # 用户在途中「忘了我」
        with self.assertRaises(ValueError) as ctx:
            self.episodes.drop_invalid(SESSION, {'commitment_changes': [self.good_commitment(rows)]}, rows, snap)
        self.assertTrue(any(tag in str(ctx.exception) for tag in EpisodeMemory.BATCH_FATAL))
        self.store.set_setting('memory.forget_epoch', snap['forget_epoch'])
        with self.assertRaises(ValueError) as ctx2:
            self.episodes.drop_invalid('other:session', {'commitment_changes': [self.good_commitment(rows)]},
                                       rows, snap)                                       # 快照与会话不符
        self.assertIn('episode snapshot', str(ctx2.exception))

    def test_non_list_oversize_and_duplicates_are_handled_per_item(self):
        rows = self.rows()
        snap = self.episodes.snapshot(SESSION, rows)
        good = self.good_commitment(rows)
        clean, dropped = self.episodes.drop_invalid(
            SESSION, {'shared_events': 'oops', 'commitment_changes': [good, dict(good), dict(good)]}, rows, snap)
        self.assertEqual(clean['shared_events'], [])
        self.assertEqual(len(clean['commitment_changes']), 1)                    # 重复操作只留第一条
        reasons = ' | '.join(reason for _, reason in dropped)
        for needle in ('must be array', 'more than 2', 'duplicate operation'):
            self.assertIn(needle, reasons)

    def test_unknown_update_id_drops_the_item_not_the_batch(self):
        rows = self.rows()
        snap = self.episodes.snapshot(SESSION, rows)
        ghost = dict(self.good_commitment(rows), id=999, version=1)               # 模型编了一个不存在的 ID
        clean, dropped = self.episodes.drop_invalid(
            SESSION, {'commitment_changes': [ghost, self.good_commitment(rows)]}, rows, snap)
        self.assertEqual(len(clean['commitment_changes']), 1)
        self.assertIn('outside snapshot', dropped[0][1])

    def test_empty_and_missing_fields_are_fine(self):
        rows = self.rows()
        snap = self.episodes.snapshot(SESSION, rows)
        self.assertEqual(self.episodes.drop_invalid(SESSION, {}, rows, snap), ({}, []))
        clean, dropped = self.episodes.drop_invalid(SESSION, {'shared_events': []}, rows, snap)
        self.assertEqual((clean, dropped), ({'shared_events': []}, []))


class ScriptedGateway:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []
        self.callback = None

    def chat(self, req, **kwargs):
        self.calls.append(req)
        if self.callback:
            self.callback()
        data = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        return ModelResult(ok=True, text=json.dumps(data, ensure_ascii=False))


class CuratorPartialTest(unittest.TestCase):
    """真实回归：同一批里有一条坏候选时，其余内容照常入库。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='geyi_partial_curator_')
        self.store = SQLiteStore(os.path.join(self.tmp.name, 'm.sqlite3'))
        self.config = {'memory_episodes_enabled': True, 'memory_curate_known_facts': 0,
                       'memory_buffer_retention_seconds': 7200, 'memory_private_enabled': True}
        self.session = 'bot:qq:onebot:group:-:partial-test'

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def curator(self, *responses):
        self.gateway = ScriptedGateway(*responses)
        return MemoryCurator(self.config, self.store, self.gateway)

    def add(self, content, role='user', space='chat'):
        meta = {'space_id': space, 'message_id': 'msg', 'recipient_id': '1', 'delivery_level': 'accepted'}
        return self.store.buffer_append(self.session, role, content, sender_id='1' if role == 'user' else '',
                                        sender_name='甲', metadata=meta)

    def promise(self, rid, quote='我答应明天陪你烤面包'):
        return {'user_id': '1', 'content': '明天陪你烤面包', 'status': 'open',
                'sources': [{'record_id': rid, 'quote': quote}]}

    def known(self, space='chat'):
        return EpisodeMemory(self.store).list_for_user(self.session, '1', space)

    def test_a_bad_candidate_no_longer_voids_the_whole_batch(self):
        self.add('明天一起烤面包吗')
        rid = self.add('我答应明天陪你烤面包', 'assistant')
        data = {'group_summary': '聊起明天一起烤面包',
                'user_facts': [{'user_id': '1', 'fact': '喜欢烤面包', 'scope': 'group'}],
                'commitment_changes': [self.promise(rid, '我答应一个根本没说过的话')]}      # 引文不在原文里：必然不合格
        curator = self.curator(data)
        result = curator.run_once(self.session)
        self.assertEqual(result['error'], '')                                           # 以前是 bad_schema
        self.assertEqual(curator.cursor(self.session), rid)                              # 以前游标不前进、同批反复重试
        self.assertEqual(result['episode_dropped'], 1)
        self.assertEqual(self.known()['commitments'], [])                                # 坏候选没有入库
        self.assertEqual([r['fact'] for r in self.store.list_user_facts(self.session, '1')], ['喜欢烤面包'])
        self.assertEqual(len(self.store.recent_group_summaries(self.session)), 1)         # 摘要也保住了

    def test_valid_candidate_survives_next_to_a_bad_one(self):
        self.add('明天一起烤面包吗')
        rid = self.add('我答应明天陪你烤面包', 'assistant')
        good = self.promise(rid)
        bad = self.promise(rid, '这句话原文里没有')
        curator = self.curator({'commitment_changes': [bad, good]})
        self.assertEqual(curator.run_once(self.session)['error'], '')
        items = self.known()['commitments']
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['status'], 'open')

    def test_corrective_retry_recovers_and_merges_with_the_already_valid(self):
        first = self.add('先跟我回教会吧', 'assistant', space='story:rp1')
        second = self.add('“好哦~”＃跟着歌伊', 'user', space='story:rp1')
        third = self.add('我答应明天陪你烤面包', 'assistant', space='story:rp1')
        quotes = [{'record_id': first, 'quote': '先跟我回教会吧'}, {'record_id': second, 'quote': '“好哦~”＃跟着歌伊'}]
        broken_event = {'user_id': '1', 'summary': '一起回教会休息', 'evidence_type': 'co_enacted', 'sources': quotes}
        fixed_event = {'user_id': '1', 'summary': '先跟我回教会吧', 'evidence_type': 'co_enacted', 'sources': quotes}
        curator = self.curator({'commitment_changes': [self.promise(third)], 'shared_events': [broken_event]},
                               {'shared_events': [fixed_event]})                       # 重提只给了修好的经历，没再给约定
        self.assertEqual(curator.run_once(self.session)['error'], '')
        self.assertEqual(len(self.gateway.calls), 2)
        self.assertIn('校验纠偏提示', self.gateway.calls[1].messages[1]['content'])
        self.assertEqual(len(self.known('story:rp1')['events']), 1)                      # 救回来的
        self.assertEqual(len(self.known('story:rp1')['commitments']), 1)                 # 第一次就合格的没有丢

    def test_retry_that_is_still_bad_does_not_void_anything(self):
        self.add('明天一起烤面包吗')
        rid = self.add('我答应明天陪你烤面包', 'assistant')
        bad = {'group_summary': '聊起烤面包', 'commitment_changes': [self.promise(rid, '依然不是原文')]}
        curator = self.curator(bad, bad)
        self.assertEqual(curator.run_once(self.session)['error'], '')
        self.assertEqual(len(self.gateway.calls), 2)                                    # 只重提一次
        self.assertEqual(len(self.store.recent_group_summaries(self.session)), 1)

    def test_batch_level_failure_still_fails_the_whole_batch(self):
        self.add('明天一起烤面包吗')
        rid = self.add('我答应明天陪你烤面包', 'assistant')
        curator = self.curator({'user_facts': [{'user_id': '1', 'fact': '喜欢烤面包', 'scope': 'group'}],
                                'commitment_changes': [self.promise(rid)]})
        self.gateway.callback = lambda: self.store.set_setting('memory.forget_epoch', self.store.forget_epoch() + 1)
        result = curator.run_once(self.session)
        self.assertEqual(result['error'], 'forgotten')                                   # 用户中途「忘了我」：整批丢弃
        self.assertEqual(self.store.list_user_facts(self.session, '1'), [])
        self.assertEqual(self.known()['commitments'], [])

    def test_legacy_fields_with_bad_schema_still_fail_the_batch(self):
        self.add('随便聊聊')
        curator = self.curator({'user_facts': 'not-an-array'})
        self.assertEqual(curator.run_once(self.session)['error'], 'bad_schema')          # 非经历字段的 schema 错误照旧


if __name__ == '__main__':
    unittest.main()
