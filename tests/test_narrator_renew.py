# -*- coding: utf-8 -*-
"""旁白与篇章小结的长篇/并发/投递回归。"""

from __future__ import annotations

import os
import re
import tempfile
import time
import unittest

os.environ.setdefault('GEYI_DATA_DIR', tempfile.mkdtemp(prefix='geyi_narrator_renew_'))

from newGeYi.memory import story_ledger as led  # noqa: E402
from newGeYi.memory import story_recap as rc  # noqa: E402
from newGeYi.memory import story_segments as segments  # noqa: E402
from newGeYi.memory.spaces import pause_story  # noqa: E402
from newGeYi.tests.test_narrator import ServiceBase, reply_json  # noqa: E402
from newGeYi.tests.test_story_recap import GOOD as RECAP_GOOD  # noqa: E402
from newGeYi.tests.test_story_recap import FakeGateway as RecapGateway
from newGeYi.tests.test_story_recap import _Base as RecapBase

UID = '111'


class NarratorDeliveryRenewTest(ServiceBase):
    SUMMARY = '此前两人已经在湖边坐下，并约好日落时一起去栈桥看渔船。'
    NEW_SUMMARY = '补写后的新摘要：两人已经划船到湖心，并约定日落前回到栈桥。'

    def add_prior_dialogue(self, lines=2):
        for i in range(lines):
            self.store.add_turn(self.key, 'user', f'此前对话去湖边{i}', UID, '玩家',
                                metadata={'space_id': self.space})
            self.store.add_turn(self.key, 'assistant', f'此前回应好呀{i}', '', '',
                                metadata={'space_id': self.space})

    def test_rejected_delivery_does_not_advance_or_charge(self):
        seen = []

        def reply(msg, text):
            seen.append(text)
            return False if len(seen) == 1 else None

        self.runtime.reply = reply
        self.run_job(replies=[reply_json()])
        self.assertIsNone(led.get_ledger(self.store, self.key, self.space))
        self.assertEqual(led.quota_used(self.store, UID), 0)
        self.assertIn('平台拒收', seen[-1])

    def test_forget_during_platform_acceptance_never_restores_ledger(self):
        def reply(msg, text):
            if text.startswith('【旁白】'):
                self.store.purge_user_facts(self.key, UID)
            return True

        self.runtime.reply = reply
        self.run_job(replies=[reply_json()])
        self.assertIsNone(led.get_ledger(self.store, self.key, self.space))
        self.assertEqual(led.quota_used(self.store, UID), 0)

    def test_stale_concurrent_result_does_not_overwrite_or_charge(self):
        led.save_ledger(self.store, self.key, self.space, led.blank_ledger())
        original = self.gateway.chat
        raced = {'done': False}

        def racing_chat(req, kind='chat', session_key=''):
            result = original(req, kind=kind, session_key=session_key)
            if kind == 'narrator' and not raced['done']:
                raced['done'] = True
                newer = led.get_ledger(self.store, self.key, self.space)
                led.commit_narration(newer, {'text': '另一条已经送达的旁白，后来才写进账本。',
                                             'direction': '后来的方向', 'auto': False,
                                             'at': time.time()}, {'place': '新地点', 'time': '夜里',
                                                                  'present': '船夫'}, '新计划', [])
                with self.store.transaction():
                    led.save_ledger(self.store, self.key, self.space, newer)
            return result

        self.gateway.chat = racing_chat
        out = self.run_job(replies=[reply_json()])
        self.assertIn('状态刚刚变了', out)
        ledger = self.ledger()
        self.assertEqual(ledger['narrations'][-1]['text'],
                         '另一条已经送达的旁白，后来才写进账本。')
        self.assertEqual(ledger['scene']['place'], '新地点')
        self.assertEqual(led.quota_used(self.store, UID), 0)

    def test_first_narration_without_ledger_summarizes_prior_dialogue_first(self):
        self.add_prior_dialogue()
        out = self.run_job(replies=[self.SUMMARY, reply_json(), self.SUMMARY])
        self.assertTrue(out.startswith('【旁白】'))
        calls = self.gateway.calls
        self.assertGreaterEqual(len(calls), 2)
        self.assertIn('剧情记录员', calls[0][0].messages[0]['content'])
        self.assertIn('此前对话去湖边1', calls[0][0].messages[1]['content'])
        self.assertIn('你是一场双人共演', calls[1][0].messages[0]['content'])
        self.assertIn(self.SUMMARY, calls[1][0].messages[1]['content'])
        ledger = self.ledger()
        self.assertEqual(ledger['summary'], self.SUMMARY)
        self.assertGreater(ledger['covered_seq'], 0)

    def test_catch_up_rewrites_and_rereads_summary_before_generating(self):
        old = led.blank_ledger()
        old['summary'] = '旧摘要内容旧摘要内容旧摘要内容旧摘要内容'
        led.save_ledger(self.store, self.key, self.space, old)
        for i in range(self.svc.CATCH_UP_TURNS + 1):
            self.store.add_turn(self.key, 'user', f'欠下的新对话{i}', UID, '玩家',
                                metadata={'space_id': self.space})
        self.run_job(replies=[self.NEW_SUMMARY, reply_json(), self.NEW_SUMMARY])
        calls = self.gateway.calls
        self.assertGreaterEqual(len(calls), 2)
        self.assertIn('欠下的新对话0', calls[0][0].messages[1]['content'])
        narrator_request = calls[1][0].messages[1]['content']
        self.assertIn(self.NEW_SUMMARY, narrator_request)
        self.assertNotIn('旧摘要内容', narrator_request)
        ledger = self.ledger()
        self.assertEqual(ledger['summary'], self.NEW_SUMMARY)
        self.assertGreaterEqual(ledger['covered_seq'], self.svc.CATCH_UP_TURNS + 1)


class StorySegmentsRenewTest(unittest.TestCase):
    def test_short_pairs_are_segmented_without_skip_or_duplicate(self):
        rows = []
        for i in range(25):
            rows.append({'key': ('t', i * 2 + 1), 'role': 'user', 'content': f'问{i}'})
            rows.append({'key': ('t', i * 2 + 2), 'role': 'assistant', 'content': f'答{i}'})
        seen, offset, left = [], 0, rows
        while left:
            seg = segments.next_segment(left, start_offset=offset, max_rows=10, max_chars=6000)
            seen.extend(seg.completed)
            if seg.resume_key is None:
                break
            left = segments.rows_from(left, seg.resume_key)
            offset = seg.resume_offset
        self.assertEqual(len(seen), 50)
        self.assertEqual(len(set(seen)), 50)

    def test_overlong_single_turn_resumes_from_exact_character_offset(self):
        text = ''.join('%04d' % i for i in range(1000))
        rows = [{'key': ('t', 1), 'role': 'user', 'content': text}]
        left, offset, pieces, resumes = rows, 0, [], []
        while left:
            seg = segments.next_segment(left, start_offset=offset, max_rows=40, max_chars=50)
            for line in seg.transcript.split('\n'):
                self.assertTrue(line.startswith('对方：'))
                pieces.append(line[len('对方：'):])
            if seg.resume_key is None:
                break
            resumes.append((seg.resume_key, seg.resume_offset))
            left = segments.rows_from(left, seg.resume_key)
            offset = seg.resume_offset
        self.assertEqual(''.join(pieces), text)
        self.assertTrue(resumes)
        self.assertTrue(all(key == ('t', 1) and off > 0 for key, off in resumes))


class RecapSegmentRenewTest(RecapBase):
    def exited(self, lines=4):
        space = self.story_with_talk(lines=lines)
        pause_story(self.store, self.key)
        return space

    def keeper(self, replies):
        self.gw = RecapGateway(replies)
        return rc.StoryRecapKeeper({}, self.store, self.gw)

    def test_long_story_covers_every_pair_once_and_is_ready_only_at_the_end(self):
        space = self.exited(lines=45)
        keeper = self.keeper([RECAP_GOOD] * 3)
        self.assertTrue(keeper.process(self.key, space))
        recap = rc.get_recap(self.store, self.key, space)
        self.assertEqual(recap['status'], 'partial')
        self.assertTrue(keeper.pending())
        self.assertTrue(keeper.process(self.key, space))
        self.assertTrue(keeper.pending())
        self.assertTrue(keeper.process(self.key, space))
        recap = rc.get_recap(self.store, self.key, space)
        self.assertEqual(recap['status'], 'ready')
        self.assertEqual(keeper.pending(), [])
        self.assertNotIn('cursor_seq', recap)
        self.assertEqual(len(self.gw.requests), 3)
        seen = []
        for req, _ in self.gw.requests:
            directed = req.messages[1]['content'].split('【新增对话】\n', 1)[1]
            seen.extend(int(n) for n in re.findall(r'我们去湖边吧(\d+)', directed))
        self.assertEqual(seen, list(range(45)))

    def test_overlong_turn_resumes_same_row_without_losing_text(self):
        space = self.story_with_talk(lines=0)
        huge = ''.join('%04d' % i for i in range(3250))
        self.turn('user', huge, space)
        pause_story(self.store, self.key)
        keeper = self.keeper([RECAP_GOOD] * 3)
        for expected in (True, True, True):
            self.assertEqual(keeper.process(self.key, space), expected)
        recap = rc.get_recap(self.store, self.key, space)
        self.assertEqual(recap['status'], 'ready')
        self.assertEqual(recap['covered_seq'],
                         self.store._conn().execute(
                             'SELECT MAX(seq) FROM turns WHERE session_key=? AND metadata LIKE ?',
                             (self.key, f'%{space}%')).fetchone()[0])
        pieces = []
        for req, _ in self.gw.requests:
            directed = req.messages[1]['content'].split('【新增对话】\n', 1)[1]
            for line in directed.split('\n'):
                self.assertTrue(line.startswith('对方：'))
                pieces.append(line[len('对方：'):])
        self.assertEqual(''.join(pieces), huge)

    def test_stale_model_result_cannot_overwrite_concurrent_newer_recap(self):
        space = self.exited()
        keeper = self.keeper([RECAP_GOOD])

        def concurrent_update():
            fresh = rc.get_recap(self.store, self.key, space)
            fresh.update(summary='并发期间另一任务已经写好并提交的新小结，不能被旧结果覆盖。',
                         status='ready', updated_at=int(time.time()),
                         covered_seq=self.store._conn().execute(
                             'SELECT MAX(seq) FROM turns WHERE session_key=? AND metadata LIKE ?',
                             (self.key, f'%{space}%')).fetchone()[0])
            fresh.pop('cursor_seq', None)
            fresh.pop('cursor_offset', None)
            rc._save(self.store, self.key, space, fresh)
            self.store.set_setting(rc._key(rc.PENDING_PREFIX, self.key, space), '')

        self.gw.on_chat = concurrent_update
        self.assertFalse(keeper.process(self.key, space))
        recap = rc.get_recap(self.store, self.key, space)
        self.assertIn('并发期间另一任务', recap['summary'])
        self.assertEqual(recap['status'], 'ready')
        self.assertEqual(keeper.pending(), [])

    def test_legacy_ready_recap_stays_ready_until_new_dialogue_is_pending(self):
        space = self.story_with_talk(lines=2)
        recap = rc.get_recap(self.store, self.key, space) or {
            'title': '海边', 'summary': '旧存档里已经写好的小结。', 'status': 'ready'}
        recap.pop('covered_seq', None)
        recap.update(status='ready', turns=4, summary='旧存档里已经写好的小结。')
        rc._save(self.store, self.key, space, recap)
        self.assertTrue(rc.mark_exit(self.store, self.key, space, now=time.time() + 1))
        self.assertEqual(rc.get_recap(self.store, self.key, space)['status'], 'ready')
        self.turn('user', '新增的一句', space)
        self.assertTrue(rc.mark_exit(self.store, self.key, space, now=time.time() + 2))
        self.assertEqual(rc.get_recap(self.store, self.key, space)['status'], 'partial')


if __name__ == '__main__':
    unittest.main()
