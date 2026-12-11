# -*- encoding: utf-8 -*-
"""剧情/沉浸边界（docs/IMMERSION_MODE.md、docs/STORY_RECAP.md）：开关、篇章归属、提醒、回顾与约定。

守的是这几条线：
  - 「剧情模式」只是世界书增量开关，不建篇章、不动正在演的剧情、不回写旧键；
  - 篇章归沉浸管理：只有带设定卡的篇章留小结，没卡的旧篇章退回日常但历史还在；
  - 一段沉浸演太久（40 条回复 / 48 小时）在回复落库之后提醒一次，同一段只提醒一次；
  - 约定分「已确认未完成」和「待确认」，取消/完成的实时状态照旧。
"""

from __future__ import annotations

import os
import tempfile
import time
import types
import unittest

os.environ.setdefault('GEYI_DATA_DIR', tempfile.mkdtemp(prefix='geyi_story_bounds_'))

from newGeYi.memory import chapter_reminder as reminder  # noqa: E402
from newGeYi.memory import immersion as imm  # noqa: E402
from newGeYi.memory import story_recap as rc  # noqa: E402
from newGeYi.memory.repository import MemoryRepository  # noqa: E402
from newGeYi.memory.spaces import (  # noqa: E402
    EXPLORATION_PREFIX,
    current_space,
    ensure_exploration_space,
    exploration_enabled,
    list_stories,
    new_story,
    pause_story,
    resume_story,
    set_exploration,
    snapshot_space,
    space_boundary,
)
from newGeYi.models import IncomingMessage, SessionKey  # noqa: E402
from newGeYi.storage.database import SQLiteStore  # noqa: E402

UID = '111'


def session_key(kind='private', uid=UID):
    return SessionKey('bot', 'qq', 'onebot', kind, '' if kind == 'private' else '-',
                      uid if kind == 'private' else '777').as_text()


class _StoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='geyi_bounds_')
        self.addCleanup(self.tmp.cleanup)
        self.store = SQLiteStore(os.path.join(self.tmp.name, 's.sqlite3'))
        self.addCleanup(self.store.close)
        self.key = session_key()

    def turns(self, role, space, count=1, extra=None):
        for i in range(count):
            metadata = {'space_id': space}
            metadata.update(extra or {})
            self.store.add_turn(self.key, role, f'{role}话{i}', UID if role == 'user' else '',
                                '玩家' if role == 'user' else '', metadata=metadata)

    def assistant_turn(self, space, count=1):
        self.turns('assistant', space, count, {'outer_role': 'assistant'})


class ExplorationSwitchTest(_StoreCase):
    """剧情模式 = 世界书增量开关：不建篇章、不迁移空间、不回写旧键。"""

    def test_switch_alone_never_creates_a_chapter(self):
        set_exploration(self.store, self.key, True)
        self.assertEqual(current_space(self.store, self.key), 'chat')
        self.assertEqual(list_stories(self.store, self.key), [])

    def test_missing_key_derives_from_old_state_without_writing(self):
        # 旧版「剧情模式开」留下的键：没迁移过就读出 True，但只读推导，不能顺手清掉旧键
        self.store.set_setting('story_mode:' + self.key, '1')
        self.assertTrue(exploration_enabled(self.store, self.key))
        self.assertEqual(self.store.get_setting('story_mode:' + self.key), '1')
        self.assertIsNone(self.store.get_setting(EXPLORATION_PREFIX + self.key))

    def test_cardless_legacy_story_goes_back_to_chat_but_keeps_history(self):
        space = new_story(self.store, self.key, '早先的普通篇章')
        self.turns('user', space, 2)
        self.store.set_setting('story_mode:' + self.key, '1')
        self.assertEqual(ensure_exploration_space(self.store, self.key), 'chat')
        self.assertTrue(exploration_enabled(self.store, self.key))            # 开关保留
        self.assertEqual([row['space_id'] for row in list_stories(self.store, self.key)], [space])
        self.assertGreaterEqual(rc.turn_count(self.store, self.key, space), 2)  # 历史不动
        self.assertIsNone(rc.get_recap(self.store, self.key, space))           # 迁移退出不留小结

    def test_carded_chapter_is_never_migrated(self):
        space = new_story(self.store, self.key, '沉浸里的')
        imm.create_card(self.store, self.key, space)
        self.store.set_setting('story_mode:' + self.key, '1')
        self.assertEqual(ensure_exploration_space(self.store, self.key), space)
        self.assertFalse(exploration_enabled(self.store, self.key))            # 带卡篇章不继承旧开关

    def test_written_value_wins_over_derivation(self):
        self.store.set_setting('story_mode:' + self.key, '1')
        set_exploration(self.store, self.key, False)
        ensure_exploration_space(self.store, self.key)
        self.assertFalse(exploration_enabled(self.store, self.key))

    def test_paused_chapter_survives_a_second_check(self):
        space = new_story(self.store, self.key, '带卡的')
        imm.create_card(self.store, self.key, space)
        pause_story(self.store, self.key)
        self.assertEqual(ensure_exploration_space(self.store, self.key), 'chat')
        self.assertEqual(resume_story(self.store, self.key), space)


class RecapOwnershipTest(_StoreCase):
    """小结只属于沉浸篇章；旧普通篇章的小结手动可看、不自动注入。"""

    def carded_story(self, title='海边'):
        space = new_story(self.store, self.key, title)
        imm.create_card(self.store, self.key, space)
        imm.set_field(self.store, self.key, space, 'role', '三级冒险家')
        self.turns('user', space, 2)
        self.turns('assistant', space, 2)
        return space

    def test_ordinary_chapter_leaves_no_recap(self):
        space = new_story(self.store, self.key, '普通')
        self.turns('user', space, 2)
        pause_story(self.store, self.key)
        self.assertIsNone(rc.get_recap(self.store, self.key, space))
        self.assertEqual(rc.list_recaps(self.store, self.key), [])

    def test_legacy_ordinary_recap_stays_readable_but_never_injected(self):
        space = new_story(self.store, self.key, '旧日常篇章')
        self.turns('user', space, 2)
        # 旧版本留下的普通篇章小结：没有 immersion 来源标记
        rc._save(self.store, self.key, space, {'status': 'ready', 'title': '旧日常篇章',
                                               'summary': '一起在旧日常篇章里聊了很久', 'turns': 2,
                                               'covered_seq': 2, 'ended_at': int(time.time())})
        self.assertEqual(len(rc.list_recaps(self.store, self.key)), 1)          # 「剧情回顾」里照旧能看
        self.assertEqual(rc.recall_block(self.store, self.key, 'chat', '旧日常篇章聊了很久'), '')

    def test_card_added_later_does_not_pull_old_recap_into_daily_chat(self):
        space = new_story(self.store, self.key, '旧篇章')
        self.turns('user', space, 2)
        rc._save(self.store, self.key, space, {'status': 'ready', 'title': '旧篇章',
                                               'summary': '旧篇章里的往事', 'turns': 2,
                                               'covered_seq': 2, 'ended_at': int(time.time())})
        imm.create_card(self.store, self.key, space)                            # 后来补卡升级成沉浸
        self.assertEqual(rc.recall_block(self.store, self.key, 'chat', '旧篇章里的往事还记得吗'), '')

    def test_forget_then_reopen_leaves_a_clean_slate(self):
        space = self.carded_story('忘掉的那篇')
        pause_story(self.store, self.key)
        self.assertIsNotNone(rc.get_recap(self.store, self.key, space))
        self.store.purge_user_facts(self.key, UID)
        self.assertEqual(rc.list_recaps(self.store, self.key), [])
        self.assertIsNone(imm.get_card(self.store, self.key, space))
        fresh = new_story(self.store, self.key, '重新开始')
        imm.create_card(self.store, self.key, fresh)
        self.assertEqual(current_space(self.store, self.key), fresh)
        self.assertEqual(rc.recall_block(self.store, self.key, 'chat', '重新开始的那天'), '')
        self.assertNotEqual(fresh, space)


class CommitmentSplitTest(_StoreCase):
    """约定：只有「已确认未完成」算未完成，「待确认」单独看。"""

    def setUp(self):
        super().setUp()
        self.space = new_story(self.store, self.key, '约定测试')
        imm.create_card(self.store, self.key, self.space)

    def add(self, content, status):
        self.store._conn().execute(
            'INSERT INTO memory_commitments(session_key,space_id,user_id,recipient_id,content,status,'
            'created_at,updated_at) VALUES(?,?,?,?,?,?,1,1)',
            (self.key, self.space, UID, UID, content, status))

    def test_open_and_proposed_are_never_mixed(self):
        self.add('下次带面包去镜湖', 'open')
        self.add('要不要养一只猫', 'proposed')
        self.assertEqual(rc.open_commitments(self.store, self.key, self.space), ['下次带面包去镜湖'])
        self.assertEqual(rc.proposed_commitments(self.store, self.key, self.space), ['要不要养一只猫'])

    def test_cancel_and_fulfil_drop_out_live(self):
        self.add('下次带面包去镜湖', 'open')
        self.assertEqual(len(rc.open_commitments(self.store, self.key, self.space)), 1)
        self.store._conn().execute(
            "UPDATE memory_commitments SET status='fulfilled' WHERE space_id=?", (self.space,))
        self.assertEqual(rc.open_commitments(self.store, self.key, self.space), [])


class _Runtime:
    """提醒只需要 store / config / reply 三样。"""

    def __init__(self, store, accepted=True, raises=None):
        self.store = store
        self.config = {'immersion_enabled': True}
        self.accepted = accepted
        self.raises = raises
        self.sent = []

    def reply(self, msg, text):
        self.sent.append(text)
        if self.raises is not None:
            raise self.raises
        return types.SimpleNamespace(accepted=self.accepted)


class ChapterReminderTest(_StoreCase):
    def setUp(self):
        super().setUp()
        self.space = new_story(self.store, self.key, '长篇章')
        imm.create_card(self.store, self.key, self.space)
        self.gen = int(snapshot_space(self.store, self.key).get('generation') or 0)

    def msg(self, space=None, generation=None, group=False):
        session = SessionKey('bot', 'qq', 'onebot', 'group' if group else 'private',
                             '-' if group else '', '777' if group else UID)
        return IncomingMessage(
            session=session, message_id='m', sender_id=UID, sender_name='玩家', text='继续',
            raw_text='继续', is_group=group, mentioned_bot=True,
            event=types.SimpleNamespace(send=lambda *a: True), proc=None, arrival_seq=1,
            sender_is_bot=False, memory_space_id=self.space if space is None else space,
            space_generation=self.gen if generation is None else generation)

    def test_not_due_before_the_threshold(self):
        self.assistant_turn(self.space, reminder.REPLY_LIMIT - 1)
        rt = _Runtime(self.store)
        self.assertFalse(reminder.maybe_send(rt, self.msg()))
        self.assertEqual(rt.sent, [])

    def test_sends_once_after_enough_replies(self):
        self.assistant_turn(self.space, reminder.REPLY_LIMIT)
        rt = _Runtime(self.store)
        self.assertTrue(reminder.maybe_send(rt, self.msg()))
        self.assertEqual(rt.sent, [reminder.REMINDER_TEXT])
        self.assertFalse(reminder.maybe_send(rt, self.msg()))                  # 同一段只提醒一次
        self.assertEqual(len(rt.sent), 1)

    def test_narration_and_tips_do_not_count_as_replies(self):
        self.turns('assistant', self.space, reminder.REPLY_LIMIT)              # 没有 outer_role: 旁白/提示
        rt = _Runtime(self.store)
        self.assertFalse(reminder.maybe_send(rt, self.msg()))

    def test_time_limit_also_triggers(self):
        boundary = space_boundary(self.store, self.key, self.space)
        later = int(boundary.get('ts') or 0) + reminder.HOURS_LIMIT * 3600 + 1
        rt = _Runtime(self.store)
        self.assertTrue(reminder.maybe_send(rt, self.msg(), now=later))

    def test_resume_starts_a_new_round(self):
        self.assistant_turn(self.space, reminder.REPLY_LIMIT)
        rt = _Runtime(self.store)
        self.assertTrue(reminder.maybe_send(rt, self.msg()))
        pause_story(self.store, self.key)
        resume_story(self.store, self.key, '1')
        self.gen = int(snapshot_space(self.store, self.key).get('generation') or 0)
        self.assistant_turn(self.space, reminder.REPLY_LIMIT)
        self.assertTrue(reminder.maybe_send(rt, self.msg()))                   # 新的一段重新计
        self.assertEqual(len(rt.sent), 2)

    def test_switched_chapter_gets_no_stale_reminder(self):
        self.assistant_turn(self.space, reminder.REPLY_LIMIT)
        other = new_story(self.store, self.key, '另一篇')
        imm.create_card(self.store, self.key, other)
        rt = _Runtime(self.store)
        self.assertFalse(reminder.maybe_send(rt, self.msg()))                  # 冻结的是上一篇
        self.assertEqual(rt.sent, [])

    def test_stale_generation_gets_no_reminder(self):
        self.assistant_turn(self.space, reminder.REPLY_LIMIT)
        rt = _Runtime(self.store)
        self.assertFalse(reminder.maybe_send(rt, self.msg(generation=self.gen - 1)))
        self.assertEqual(rt.sent, [])

    def test_group_and_plain_chat_never_get_it(self):
        self.assistant_turn(self.space, reminder.REPLY_LIMIT)
        rt = _Runtime(self.store)
        self.assertFalse(reminder.maybe_send(rt, self.msg(group=True)))
        self.assertFalse(reminder.maybe_send(rt, self.msg(space='chat')))
        self.assertEqual(rt.sent, [])

    def test_failure_clears_inflight_so_it_can_retry(self):
        self.assistant_turn(self.space, reminder.REPLY_LIMIT)
        rt = _Runtime(self.store, raises=RuntimeError('adapter down'))
        self.assertFalse(reminder.maybe_send(rt, self.msg()))
        self.assertFalse(reminder._load(self.store, self.key, self.space).get('inflight'))
        rt.raises = None
        self.assertTrue(reminder.maybe_send(rt, self.msg()))                   # 下一次还能补发
        self.assertEqual(len(rt.sent), 2)

    def test_attempts_are_bounded(self):
        self.assistant_turn(self.space, reminder.REPLY_LIMIT)
        rt = _Runtime(self.store, raises=RuntimeError('adapter down'))
        for _ in range(reminder.MAX_ATTEMPTS + 2):
            reminder.maybe_send(rt, self.msg())
        self.assertEqual(len(rt.sent), reminder.MAX_ATTEMPTS)                  # 有界，不再轰炸
        self.assertFalse(reminder.already_sent(self.store, self.key, self.space))

    def test_declined_delivery_is_not_counted_as_sent(self):
        self.assistant_turn(self.space, reminder.REPLY_LIMIT)
        rt = _Runtime(self.store, accepted=False)
        self.assertFalse(reminder.maybe_send(rt, self.msg()))
        self.assertFalse(reminder.already_sent(self.store, self.key, self.space))

    def test_disabled_immersion_never_reminds(self):
        self.assistant_turn(self.space, reminder.REPLY_LIMIT)
        rt = _Runtime(self.store)
        rt.config['immersion_enabled'] = False
        self.assertFalse(reminder.maybe_send(rt, self.msg()))

    def test_trimmed_turns_window_still_reaches_the_limit(self):
        """200 条 turns 窗口会把旧的助手轮次挤掉，提醒不能因此永远等不到。

        真实场景：玩家一句话拆成好几条发，每轮只留一条助手回复，
        200 条窗口里剩下的助手回复不到 40 条——只能靠持久计数。
        """
        rt = _Runtime(self.store)
        sent = False
        for i in range(reminder.REPLY_LIMIT):
            self.turns('user', self.space, 5)                                  # 一轮里连发多句
            self.assistant_turn(self.space, 1)
            self._trim_window()                                                # 模拟 KEEP_TURNS_PER_SESSION
            sent = reminder.maybe_send(rt, self.msg())
            if self._window_total() >= 200:
                self.assertEqual(self._window_total(), 200, '窗口应被钉在 200 条')
            if i < reminder.REPLY_LIMIT - 1:
                self.assertFalse(sent, f'第 {i + 1} 轮就提前提醒了')
                self.assertLess(self._window_replies(), reminder.REPLY_LIMIT)   # 窗口里一直不够 40
        self.assertTrue(sent)                                                  # 40 轮时到点
        self.assertEqual(len(rt.sent), 1)

    def _window_total(self):
        row = self.store._conn().execute(
            'SELECT COUNT(*) FROM turns WHERE session_key=?', (self.key,)).fetchone()
        return int(row[0])

    def _window_replies(self):
        row = self.store._conn().execute(
            "SELECT COUNT(*) FROM turns WHERE session_key=? AND role='assistant'",
            (self.key,)).fetchone()
        return int(row[0])

    def _trim_window(self):
        """按 storage/database.py 的 KEEP_TURNS_PER_SESSION 留最近 200 条。"""
        conn = self.store._conn()
        row = conn.execute("SELECT COUNT(*) FROM turns WHERE session_key=?", (self.key,)).fetchone()
        extra = int(row[0]) - 200
        if extra > 0:
            conn.execute(
                'DELETE FROM turns WHERE seq IN (SELECT seq FROM turns WHERE session_key=? '
                'ORDER BY seq LIMIT ?)', (self.key, extra))
            conn.commit()

    def test_hook_without_a_new_reply_does_not_double_count(self):
        self.assistant_turn(self.space, reminder.REPLY_LIMIT - 1)
        rt = _Runtime(self.store)
        for _ in range(3):                                                     # 同一条回复被钩子碰几次
            self.assertFalse(reminder.maybe_send(rt, self.msg()))
        self.assertEqual(int(reminder._load(self.store, self.key, self.space)['replies']),
                         reminder.REPLY_LIMIT - 1)
        self.assistant_turn(self.space, 1)                                     # 再来一条才到点
        self.assertTrue(reminder.maybe_send(rt, self.msg()))

    def test_forget_me_wipes_the_reminder_state(self):
        """真实「忘了我」链路：commands._execute_forget_me → memory.clear_user → purge_user_facts。"""
        self.assistant_turn(self.space, reminder.REPLY_LIMIT)
        reminder.maybe_send(_Runtime(self.store), self.msg())
        self.assertTrue(reminder.already_sent(self.store, self.key, self.space))
        repository = MemoryRepository(self.store)
        repository.clear_user(self.msg())                                      # 忘了我
        self.assertFalse(reminder.already_sent(self.store, self.key, self.space))
        self.assertEqual(reminder._load(self.store, self.key, self.space), {})  # 状态整条没了
        self.assertFalse(reminder.due(self.store, self.key, self.space))       # 重新开篇从头数


if __name__ == '__main__':
    unittest.main(verbosity=2)
