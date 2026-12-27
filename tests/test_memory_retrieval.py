# -*- encoding: utf-8 -*-
"""同预算本地重排、追问承接、跨场合热度与剧情隔离的回归测试。"""

from __future__ import annotations

import os
import tempfile
import types
import unittest

_SCRATCH = tempfile.mkdtemp(prefix='geyi_retrieval_tests_')
os.environ.setdefault('GEYI_DATA_DIR', _SCRATCH)

from newGeYi.memory.occasion_heat import annotate, load_heat, record_heat  # noqa: E402
from newGeYi.memory.repository import MemoryRepository  # noqa: E402
from newGeYi.memory.retrieval import (  # noqa: E402
    followup_prior,
    is_followup_cue,
    lexical_scores,
)
from newGeYi.models import IncomingMessage, SessionKey  # noqa: E402
from newGeYi.storage.database import SQLiteStore  # noqa: E402

UID = '5550001'
OTHER = '5550002'
GID = '7770001'


def _msg(is_group: bool, text: str, space_id: str = 'chat', record_id: int = 0) -> IncomingMessage:
    session = SessionKey(bot_hash='h', platform='qq', sdk='onebot',
                         session_type='group' if is_group else 'private',
                         host_id='-' if is_group else '',
                         target_id=GID if is_group else UID)
    return IncomingMessage(
        session=session, message_id='1', sender_id=UID, sender_name='测试',
        text=text, raw_text=text, is_group=is_group, mentioned_bot=False,
        event=types.SimpleNamespace(send=lambda *a, **k: None), proc=None,
        arrival_seq=1, sender_is_bot=False,
        memory_space_id=space_id, memory_record_id=record_id,
    )


def _row(content: str, created_at: float, sender: str = UID, role: str = 'user',
         row_id: int = 0) -> dict:
    return {'id': row_id, 'role': role, 'sender_id': sender, 'content': content,
            'created_at': created_at, 'metadata': {'space_id': 'chat'}}


class RetrievalPureTest(unittest.TestCase):
    def test_lexical_prefers_query_match(self):
        rows = [{'fact': '喜欢红色雨靴'}, {'fact': '喜欢晴天散步'}]
        scores = lexical_scores(rows, '雨靴')
        self.assertGreater(scores[0], scores[1])

    def test_followup_requires_cue_and_same_speaker(self):
        now = 1_800_000_000.0
        rows = [_row('下雨天穿什么？', now - 60)]
        prior, weight = followup_prior(rows, UID, '那个呢？', now)
        self.assertEqual(prior, '下雨天穿什么？')
        self.assertEqual(weight, 1.0)
        self.assertFalse(is_followup_cue('我们继续聊数据库索引'))
        self.assertEqual(followup_prior(rows, UID, '我们继续聊数据库索引', now), ('', 0.0))
        self.assertEqual(followup_prior(rows, OTHER, '那个呢？', now), ('', 0.0))

    def test_followup_decays_with_interjection_and_gap(self):
        now = 1_800_000_000.0
        rows = [_row('下雨天穿什么？', now - 60), _row('先插一句', now - 30, sender=OTHER)]
        _, weight = followup_prior(rows, UID, '那个呢？', now)
        self.assertAlmostEqual(weight, 0.55)
        old = [_row('下雨天穿什么？', now - 8 * 86400)]
        self.assertEqual(followup_prior(old, UID, '那个呢？', now), ('', 0.0))

    def test_occasion_heat_counters_and_scope(self):
        tmp = tempfile.mkdtemp(prefix='geyi_heat_')
        store = SQLiteStore(os.path.join(tmp, 'heat.sqlite3'))
        self.addCleanup(store.close)
        now = 1_800_000_000.0
        self.assertTrue(record_heat(store, 'sess-a', 'chat', 'facts', ['7'], 'e', now))
        self.assertTrue(record_heat(store, 'sess-a', 'chat', 'facts', ['7'], 'u', now + 1))
        self.assertTrue(record_heat(store, 'sess-a', 'chat', 'facts', ['7'], 'c', now + 2))
        a = load_heat(store, 'sess-a', 'chat')['facts']['7']
        self.assertEqual((a['e'], a['u'], a['c']), (1, 1, 1))
        self.assertEqual(a['at'], int(now + 2))
        self.assertEqual(load_heat(store, 'sess-b', 'chat')['facts'], {})
        decorated = annotate([{'id': 7, 'session_key': 'sess-a', 'fact': 'x'}], 'facts',
                             'sess-a', load_heat(store, 'sess-a', 'chat'))
        self.assertTrue(decorated[0]['_occ_own'])
        self.assertEqual(decorated[0]['_occ_hits'], 1 + 3 + 5)
        foreign = annotate([{'id': 7, 'session_key': 'sess-b', 'fact': 'x'}], 'facts',
                           'sess-a', load_heat(store, 'sess-a', 'chat'))
        self.assertFalse(foreign[0]['_occ_own'])
        self.assertEqual(foreign[0]['_occ_hits'], 9)


class RepositoryRetrievalTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='geyi_retrieval_db_')
        self.store = SQLiteStore(os.path.join(self.tmp, 'retrieval.sqlite3'))
        self.grp_key = 'h:qq:onebot:group:-:%s' % GID
        self.priv_key = 'h:qq:onebot:private:-:%s' % UID
        self.cfg = {
            'memory_impression_enabled': False,
            'memory_episodes_enabled': False,
            'memory_relevance_enabled': True,
            'memory_relevance_weight': 0.25,
            'memory_inject_facts': 2,
            'memory_inject_self': 0,
            'memory_inject_summaries': 0,
            'memory_max_chars': 160,
            'memory_diversity_enabled': True,
            'memory_private_enabled': True,
            'memory_private_to_group': False,
            'memory_cross_group_enabled': True,
        }

    def tearDown(self):
        self.store.close()

    def _repo(self):
        return MemoryRepository(self.store, dict(self.cfg))

    def test_rerank_keeps_budget_and_count_adds_matching_fact(self):
        self.store.add_user_fact(self.grp_key, UID, '红色雨靴', importance=0.6)
        self.store.add_user_fact(self.grp_key, UID, '晴天散步', importance=0.6)
        self.store.add_user_fact(self.grp_key, UID, '热可可', importance=0.6)
        msg = _msg(True, '雨靴')
        without = self._repo()
        without.config['memory_relevance_enabled'] = False
        plain = without.recall(msg)['facts']
        self.assertEqual(len(plain), 2)
        self.assertNotIn('红色雨靴', [row['fact'] for row in plain])
        with_rel = self._repo()
        recalled = with_rel.recall(msg)['facts']
        self.assertEqual(len(recalled), 2)
        self.assertIn('红色雨靴', [row['fact'] for row in recalled])
        block = with_rel.build_block(msg)
        self.assertLessEqual(len(block), self.cfg['memory_max_chars'])

    def test_followup_carry_uses_same_speaker_previous_question(self):
        self.store.add_user_fact(self.grp_key, UID, '下雨天要穿红色雨靴', importance=0.6)
        self.store.add_user_fact(self.grp_key, UID, '晴天散步', importance=0.6)
        self.store.add_user_fact(self.grp_key, UID, '热可可', importance=0.6)
        plain = self._repo().recall(_msg(True, '那个呢？'))['facts']
        self.assertNotIn('下雨天要穿红色雨靴', [row['fact'] for row in plain])
        self.store.buffer_append(self.grp_key, 'user', '下雨天穿什么？', sender_id=UID)
        carried = self._repo().recall(_msg(True, '那个呢？'))['facts']
        self.assertIn('下雨天要穿红色雨靴', [row['fact'] for row in carried])

    def test_cross_occasion_exposure_does_not_heat_group(self):
        low = self.store.add_user_fact(self.grp_key, UID, '群里喜欢吃辣', importance=0.80)
        self.store.add_user_fact(self.grp_key, UID, '群里爱喝奶茶', importance=0.85)
        self.cfg['memory_inject_facts'] = 1
        group_repo = self._repo()
        self.assertIn('群里爱喝奶茶', [r['fact'] for r in group_repo.recall(_msg(True, '喝什么'))['facts']])
        self.cfg['memory_inject_facts'] = 4
        private_repo = self._repo()
        block = private_repo.build_block(_msg(False, '吃辣吗'))
        self.assertIn('群里喜欢吃辣', block)
        group_rows = self.store.list_user_facts(self.grp_key, UID, limit=10)
        self.assertTrue(all(not row['hit_count'] for row in group_rows))
        self.assertEqual(load_heat(self.store, self.grp_key, 'chat')['facts'], {})
        heat = load_heat(self.store, self.priv_key, 'chat')['facts']
        self.assertEqual(heat[str(low)]['e'], 1)
        again = self._repo()
        again.config['memory_inject_facts'] = 1
        top = again.recall(_msg(True, '喝什么'))['facts'][0]
        self.assertEqual(top['fact'], '群里爱喝奶茶')

    def test_foreign_score_uses_only_current_occasion_heat(self):
        now = 1_800_000_000.0
        own = {'fact': 'x', 'importance': 0.5, 'hit_count': 500, 'last_hit_at': now,
               'valid_from': now, 'session_key': self.grp_key}
        foreign = dict(own, _occ_own=False, _occ_hits=0, _occ_last=0)
        repo = self._repo()
        repo.config['memory_relevance_enabled'] = False
        fresh = {'fact': 'x', 'importance': 0.5, 'hit_count': 0, 'last_hit_at': 0,
                 'valid_from': now, 'session_key': self.grp_key}
        self.assertLess(repo.score(foreign, now), repo.score(own, now))
        self.assertAlmostEqual(repo.score(foreign, now), repo.score(fresh, now))

    def test_story_space_hides_real_facts_and_impression(self):
        self.store.add_user_fact(self.priv_key, UID, '私聊说讨厌胡萝卜', importance=0.9)
        self.store.set_user_impression(UID, '私聊里聊得来的人', scope='private')
        msg = _msg(False, '胡萝卜', space_id='story:one')
        data = self._repo().recall(msg)
        self.assertEqual(data['facts'], [])
        self.assertIsNone(data['impression'])
        block = self._repo().build_block(msg)
        self.assertNotIn('胡萝卜', block)
        self.assertNotIn('聊得来', block)


if __name__ == '__main__':
    unittest.main(verbosity=2)
