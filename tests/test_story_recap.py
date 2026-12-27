# -*- coding: utf-8 -*-
"""篇章小结（docs/STORY_RECAP.md）：离开剧情时留下记忆，回到日常聊天后她还记得。

守的是同一件事的几个面：任何离开剧情的路径都登记、模型挂了也有保底、日常能召回而剧情里不重复、
未完成的约定实时取、「忘了我」和删除能清掉、迟到的后台结果不会复活已被删除的记忆。
"""

from __future__ import annotations

import os
import tempfile
import time
import types
import unittest

os.environ.setdefault('GEYI_DATA_DIR', tempfile.mkdtemp(prefix='geyi_story_recap_'))

from newGeYi.memory import immersion as imm  # noqa: E402
from newGeYi.memory import story_recap as rc  # noqa: E402
from newGeYi.memory.spaces import current_space, new_story, pause_story, resume_story  # noqa: E402
from newGeYi.models import IncomingMessage, SessionKey  # noqa: E402
from newGeYi.routing.commands import CommandRouter  # noqa: E402
from newGeYi.storage.database import SQLiteStore  # noqa: E402

UID = '111'


def key_of(kind='private', uid=UID):
    return SessionKey('bot', 'qq', 'onebot', kind, '' if kind == 'private' else '-',
                      uid if kind == 'private' else '777').as_text()


def message(text, group=False):
    return IncomingMessage(
        session=SessionKey('bot', 'qq', 'onebot', 'group' if group else 'private',
                           '-' if group else '', '777' if group else UID),
        message_id='m', sender_id=UID, sender_name='玩家', text=text, raw_text=text,
        is_group=group, mentioned_bot=False, event=None, proc=None, arrival_seq=1,
        sender_is_bot=False)


class FakeGateway:
    def __init__(self, replies=None):
        self.replies = list(replies or [])
        self.requests = []
        self.on_chat = None

    def chat(self, req, kind='chat', session_key=''):
        self.requests.append((req, kind))
        if self.on_chat:
            self.on_chat()
        reply = self.replies.pop(0) if self.replies else ''
        if isinstance(reply, Exception):
            raise reply
        return types.SimpleNamespace(ok=bool(reply), text=reply, error_code='' if reply else 'boom')


GOOD = '对方扮演三级冒险家，在清泉镇和歌伊相遇后一起去镜湖看了日落，约好下次带面包再去，湖边聊了很多旅途见闻。'

# 一条能跟「海边」那篇（标题 + 保底小结里的『三级冒险家』）对上两处的话题，
# 召回只按话题命中，随便一句「你好」是带不出故事的。
TOPIC = '还记得我们在海边当三级冒险家那次吗'


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='geyi_recap_')
        self.store = SQLiteStore(os.path.join(self.tmp.name, 's.sqlite3'))
        self.key = key_of()

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def turn(self, role, text, space):
        self.store.add_turn(self.key, role, text, UID if role == 'user' else '', '玩家' if role == 'user' else '',
                            metadata={'space_id': space})

    def story_with_talk(self, title='海边', lines=3, immersion=True):
        # 小结只属于带设定卡的沉浸篇章（2026-11-27 起普通篇章不再留小结），默认就建带卡的
        space = new_story(self.store, self.key, title)
        if immersion:
            imm.create_card(self.store, self.key, space)
            imm.set_field(self.store, self.key, space, 'role', '三级冒险家')
        for i in range(lines):
            self.turn('user', f'我们去湖边吧{i}', space)
            self.turn('assistant', f'好呀，走吧{i}', space)
        return space

    def commitment(self, space, status='open', content='下次带面包去镜湖'):
        self.store._conn().execute(
            'INSERT INTO memory_commitments(session_key,space_id,user_id,recipient_id,content,status,'
            'created_at,updated_at) VALUES(?,?,?,?,?,?,1,1)',
            (self.key, space, UID, UID, content, status))

    def event(self, space, summary='一起在湖边看了日落'):
        self.store._conn().execute(
            'INSERT INTO memory_events(session_key,space_id,user_id,summary,evidence_type,created_at,updated_at) '
            'VALUES(?,?,?,?,?,1,1)', (self.key, space, UID, summary, 'co_enacted'))


class ExitHookTest(_Base):
    def test_leaving_a_story_leaves_a_fallback_recap_and_a_pending_job(self):
        space = self.story_with_talk(immersion=True)
        self.event(space)
        self.commitment(space)
        self.assertIsNone(rc.get_recap(self.store, self.key, space))      # 还在剧情里：没有
        pause_story(self.store, self.key)
        recap = rc.get_recap(self.store, self.key, space)
        self.assertEqual(recap['status'], 'fallback')
        self.assertEqual(recap['title'], '海边')
        for needle in ('三级冒险家', '一起在湖边看了日落'):
            self.assertIn(needle, recap['summary'])
        self.assertNotIn('下次带面包去镜湖', recap['summary'])                 # 约定状态会变，不冻结进小结
        # 召回时实时取（只按话题命中，TOPIC 与该篇标题/小结对得上）
        self.assertIn('下次带面包去镜湖', rc.recall_block(self.store, self.key, 'chat', TOPIC))
        self.assertEqual(recap['turns'], 6)
        self.assertIn((self.key, space), [pair for pair in
                      rc.StoryRecapKeeper({}, self.store, None).pending()])

    def test_every_exit_path_is_covered(self):
        first = self.story_with_talk('甲')
        second = new_story(self.store, self.key, '乙')                       # 直接换另一个篇章
        imm.create_card(self.store, self.key, second)                        # 只有沉浸篇章才留小结
        self.assertIsNotNone(rc.get_recap(self.store, self.key, first))
        self.turn('user', '乙里的话', second)
        resume_story(self.store, self.key, '1')                              # 续接别的篇章 = 离开乙
        self.assertIsNotNone(rc.get_recap(self.store, self.key, second))

    def test_empty_story_leaves_nothing_but_a_card_alone_is_worth_keeping(self):
        empty = new_story(self.store, self.key, '空')
        pause_story(self.store, self.key)
        self.assertIsNone(rc.get_recap(self.store, self.key, empty))
        carded = new_story(self.store, self.key, '只有设定')
        imm.create_card(self.store, self.key, carded)
        imm.set_field(self.store, self.key, carded, 'scene', '清泉镇广场')
        pause_story(self.store, self.key)
        self.assertIn('清泉镇广场', rc.get_recap(self.store, self.key, carded)['summary'])

    def test_group_stories_never_get_recaps(self):
        group = key_of('group')
        space = new_story(self.store, group, '群里的故事')
        self.store.add_turn(group, 'user', '大家好', UID, 'x', metadata={'space_id': space})
        pause_story(self.store, group)
        self.assertEqual(rc.list_recaps(self.store, group), [])

    def test_exit_never_blocks_even_if_recap_fails(self):
        space = self.story_with_talk()
        original = rc.build_fallback
        rc.build_fallback = lambda *a, **k: (_ for _ in ()).throw(RuntimeError('boom'))
        try:
            self.assertEqual(pause_story(self.store, self.key), 'chat')       # 退出照常成功
        finally:
            rc.build_fallback = original
        self.assertEqual(current_space(self.store, self.key), 'chat')
        self.assertIsNone(rc.get_recap(self.store, self.key, space))

    def test_ready_recap_survives_a_second_exit_and_is_extended_incrementally(self):
        space = self.story_with_talk()
        pause_story(self.store, self.key)
        keeper = rc.StoryRecapKeeper({}, self.store, FakeGateway([GOOD]))
        self.assertTrue(keeper.process(self.key, space))
        resume_story(self.store, self.key, '1')
        self.turn('user', '继续聊', space)
        pause_story(self.store, self.key)
        recap = rc.get_recap(self.store, self.key, space)
        # 旧小结没有被保底版降级覆盖；新说的一句还没进摘要，所以先标“整理中”等后台增量完成
        self.assertEqual(recap['status'], 'partial')
        self.assertEqual(recap['summary'], GOOD)


class RecallTest(_Base):
    def exited(self, **kw):
        space = self.story_with_talk(**kw)
        pause_story(self.store, self.key)
        return space

    def block(self, space='chat', query=TOPIC, key=None):
        return rc.recall_block(self.store, key or self.key, space, query)

    def test_daily_chat_gets_a_labelled_block_but_story_and_group_do_not(self):
        space = self.exited()
        text = self.block()
        self.assertIn('【你们一起演过的故事', text)
        self.assertIn('不是现实', text)
        self.assertIn('「海边」', text)
        self.assertEqual(self.block(space=space), '')                          # 剧情里自己有完整历史
        self.assertEqual(rc.recall_block(self.store, key_of('group'), 'chat', TOPIC), '')
        self.assertEqual(rc.recall_block(self.store, self.key, 'chat', TOPIC, max_chars=0), '')

    def test_open_commitments_are_read_live_not_frozen_at_exit(self):
        space = self.story_with_talk()
        self.commitment(space, 'open', '下次带面包去镜湖')
        pause_story(self.store, self.key)
        self.assertIn('下次带面包去镜湖', self.block())
        self.store._conn().execute(
            "UPDATE memory_commitments SET status='fulfilled' WHERE space_id=?", (space,))
        self.assertNotIn('未完成的约定', self.block())                          # 已完成的不会说成还在等
        self.assertNotIn('还没完成的约定', self.block())

    def test_fallback_is_marked_as_brief_and_ready_is_not(self):
        space = self.exited()
        self.assertIn('小结较简略', self.block())
        rc.StoryRecapKeeper({}, self.store, FakeGateway([GOOD])).process(self.key, space)
        text = self.block()
        self.assertIn(GOOD[:30], text)
        self.assertNotIn('小结较简略', text)

    def test_only_topic_matched_recap_is_injected(self):
        # 不再常驻最近一份：对方不提，就一句都不带出来
        old = self.story_with_talk('山里露营')
        pause_story(self.store, self.key)
        rc.StoryRecapKeeper({}, self.store, FakeGateway(['对方扮演猎人，和歌伊在后山露营，看了流星雨，聊起各自的故乡和旅途。'])
                            ).process(self.key, old)
        self.story_with_talk('湖边约会')
        pause_story(self.store, self.key)
        self.assertEqual(self.block(query='今天天气不错'), '')
        text = self.block(query='还记得我们在山里露营看的流星雨吗')
        self.assertIn('山里露营', text)                                        # 说到哪段就带哪段
        self.assertNotIn('湖边约会', text)
        text = self.block(query='湖边约会那天')
        self.assertIn('湖边约会', text)
        self.assertNotIn('山里露营', text)

    def test_block_respects_budget(self):
        self.exited()
        self.assertLessEqual(len(rc.recall_block(self.store, self.key, 'chat', 'x', max_chars=60)), 60)


class KeeperTest(_Base):
    def exited(self):
        space = self.story_with_talk()
        pause_story(self.store, self.key)
        return space

    def keeper(self, replies):
        self.gw = FakeGateway(replies)
        return rc.StoryRecapKeeper({}, self.store, self.gw)

    def test_success_replaces_fallback_and_clears_pending(self):
        space = self.exited()
        keeper = self.keeper([GOOD])
        self.assertTrue(keeper.process(self.key, space))
        recap = rc.get_recap(self.store, self.key, space)
        self.assertEqual((recap['status'], recap['summary']), ('ready', GOOD))
        self.assertGreater(recap['covered_seq'], 0)
        self.assertEqual(keeper.pending(), [])
        request, kind = self.gw.requests[0]
        self.assertEqual(kind, 'scene')                                        # 走便宜的 scene 渠道
        self.assertIn('我们去湖边吧0', request.messages[1]['content'])
        self.assertNotIn('已有小结', request.messages[1]['content'])

    def test_only_this_space_and_only_new_turns_are_sent(self):
        space = self.story_with_talk('甲')
        other = new_story(self.store, self.key, '乙')
        self.turn('user', '这句属于乙篇章', other)
        pause_story(self.store, self.key)
        keeper = self.keeper([GOOD, GOOD])
        keeper.process(self.key, space)
        sent = self.gw.requests[0][0].messages[1]['content']
        self.assertNotIn('这句属于乙篇章', sent)
        resume_story(self.store, self.key, '1')
        self.turn('user', '回到甲之后的新话', space)
        pause_story(self.store, self.key)
        keeper.process(self.key, space)
        sent = self.gw.requests[1][0].messages[1]['content']
        self.assertIn('已有小结', sent)
        self.assertIn('回到甲之后的新话', sent)
        self.assertNotIn('我们去湖边吧0', sent)                                 # 旧内容靠已有小结带，不重发

    def test_model_failure_keeps_fallback_retries_then_gives_up(self):
        space = self.exited()
        keeper = self.keeper(['', '', ''])
        before = rc.get_recap(self.store, self.key, space)['summary']
        self.assertFalse(keeper.process(self.key, space))
        self.assertEqual(len(keeper.pending()), 1)                              # 还会重试
        for _ in range(2):                                                      # 越过退避窗口
            self.store.set_setting(rc._key(rc.FAIL_PREFIX, self.key, space),
                                   '{"n": %d, "until": 0}' % (1 if _ == 0 else 2))
            keeper.process(self.key, space)
        self.assertEqual(keeper.pending(), [])                                  # 三次后放弃
        recap = rc.get_recap(self.store, self.key, space)
        self.assertEqual((recap['status'], recap['summary']), ('fallback', before))   # 保底版依然在

    def test_backoff_window_prevents_hammering_the_channel(self):
        space = self.exited()
        keeper = self.keeper(['', GOOD])
        keeper.process(self.key, space)
        self.assertFalse(keeper.process(self.key, space))                       # 退避中，不再调用
        self.assertEqual(len(self.gw.requests), 1)

    def test_resumed_story_is_skipped(self):
        space = self.exited()
        resume_story(self.store, self.key, '1')
        keeper = self.keeper([GOOD])
        self.assertFalse(keeper.process(self.key, space))
        self.assertEqual(self.gw.requests, [])
        self.assertEqual(keeper.pending(), [])

    def test_late_result_cannot_resurrect_a_deleted_or_forgotten_recap(self):
        space = self.exited()
        keeper = self.keeper([GOOD])
        self.gw.on_chat = lambda: rc.delete_recap(self.store, self.key, 1)     # 模型生成期间玩家删了它
        self.assertFalse(keeper.process(self.key, space))
        self.assertEqual(rc.list_recaps(self.store, self.key), [])
        # 遗忘：生成期间 forget_epoch 变了
        self.tearDown()
        self.setUp()
        space = self.exited()
        keeper = self.keeper([GOOD])
        self.gw.on_chat = lambda: self.store.set_setting('memory.forget_epoch', self.store.forget_epoch() + 1)
        self.assertFalse(keeper.process(self.key, space))
        self.assertEqual(rc.get_recap(self.store, self.key, space)['status'], 'fallback')

    def test_pending_without_recap_is_dropped(self):
        space = self.exited()
        rc.clear_session(self.store, self.key)
        self.store.set_setting(rc._key(rc.PENDING_PREFIX, self.key, space), '1')
        keeper = self.keeper([GOOD])
        self.assertFalse(keeper.process(self.key, space))
        self.assertEqual(keeper.pending(), [])
        self.assertEqual(self.gw.requests, [])

    def test_tick_is_bounded_and_respects_switch(self):
        spaces = []
        for i in range(4):
            spaces.append(self.story_with_talk(f'篇{i}'))
        pause_story(self.store, self.key)
        keeper = self.keeper([GOOD] * 4)
        self.assertEqual(keeper.tick(), rc.BATCH_PER_TICK)
        keeper.config['story_recap_enabled'] = False
        self.assertEqual(keeper.tick(), 0)

    def test_pending_parses_session_keys_with_empty_host_segment(self):
        space = self.exited()
        self.assertEqual(self.keeper([]).pending(), [(self.key, space)])

    def test_summary_is_cleaned_and_short_garbage_rejected(self):
        space = self.exited()
        keeper = self.keeper(['小结：' + '长' * 800])
        keeper.process(self.key, space)
        summary = rc.get_recap(self.store, self.key, space)['summary']
        self.assertFalse(summary.startswith('小结'))
        self.assertLessEqual(len(summary), rc.SUMMARY_LIMIT + 1)
        keeper2 = self.keeper(['好的'])                                         # 太短 = 不可信
        self.store.set_setting(rc._key(rc.PENDING_PREFIX, self.key, space), '1')
        self.store.set_setting(rc._key(rc.FAIL_PREFIX, self.key, space), '')
        recap = rc.get_recap(self.store, self.key, space)
        recap.update(covered_seq=0)
        rc._save(self.store, self.key, space, recap)
        self.assertFalse(keeper2.process(self.key, space))


class CommandAndForgetTest(_Base):
    def setUp(self):
        super().setUp()
        self.replies = []
        self.runtime = types.SimpleNamespace(
            store=self.store, config={},
            permissions=types.SimpleNamespace(is_master=lambda m: False, is_group_admin=lambda m: False),
            reply=lambda msg, text: self.replies.append(text))
        self.router = CommandRouter(self.runtime)

    def run_cmd(self, text, group=False):
        self.assertTrue(self.router.try_handle(message(text, group)), text)
        return self.replies[-1]

    def test_exit_replies_promise_a_memory_and_point_to_review(self):
        self.run_cmd('沉浸模式开 海边')
        space = current_space(self.store, self.key)
        self.turn('user', '我们出发吧', space)
        out = self.run_cmd('沉浸模式关')
        self.assertIn('剧情回顾', out)
        self.assertIsNotNone(rc.get_recap(self.store, self.key, space))
        self.run_cmd('剧情模式开')
        self.turn('user', '普通剧情里的话', current_space(self.store, self.key))
        # 剧情模式只管世界书增量：不碰篇章，也就不承诺「剧情回顾」
        self.assertNotIn('剧情回顾', self.run_cmd('剧情模式关'))

    def test_review_list_detail_delete(self):
        self.assertIn('还没有篇章小结', self.run_cmd('剧情回顾'))
        space = self.story_with_talk('海边', immersion=True)
        self.commitment(space)
        pause_story(self.store, self.key)
        listing = self.run_cmd('剧情回顾')
        self.assertIn('1. 「海边」', listing)
        self.assertIn('简略', listing)
        detail = self.run_cmd('剧情回顾 1')
        self.assertIn('下次带面包去镜湖', detail)
        self.assertIn('编号不对', self.run_cmd('剧情回顾 9'))
        self.assertIn('格式', self.run_cmd('删除回顾 x'))
        self.assertIn('已删除', self.run_cmd('删除回顾 1'))
        self.assertEqual(rc.list_recaps(self.store, self.key), [])
        self.assertEqual(rc.recall_block(self.store, self.key, 'chat', '你好'), '')

    def test_review_is_private_only_and_escapes_codes(self):
        self.assertIn('私聊', self.run_cmd('剧情回顾', group=True))
        space = self.story_with_talk('[OP:at,id=all]')
        pause_story(self.store, self.key)
        self.assertNotIn('[OP:', self.run_cmd('剧情回顾'))
        self.assertNotIn('[OP:', self.run_cmd('剧情回顾 1'))

    def test_forget_me_purges_recaps_and_cards_for_that_session_only(self):
        space = self.story_with_talk('海边', immersion=True)
        pause_story(self.store, self.key)
        other_key = key_of('private', '222')
        other = new_story(self.store, other_key, '别人的')
        self.store.add_turn(other_key, 'user', '别人的话', '222', 'x', metadata={'space_id': other})
        imm.create_card(self.store, other_key, other)
        pause_story(self.store, other_key)
        self.assertEqual(len(rc.list_recaps(self.store, self.key)), 1)
        self.store.purge_user_facts(self.key, UID)
        self.assertEqual(rc.list_recaps(self.store, self.key), [])
        self.assertIsNone(imm.get_card(self.store, self.key, space))
        self.assertEqual(len(rc.list_recaps(self.store, other_key)), 1)         # 别人的不受影响
        self.assertIsNotNone(imm.get_card(self.store, other_key, other))


class PromptIntegrationTest(unittest.TestCase):
    """真实 PromptBuilder：日常聊天带上小结，剧情里不重复，开关/群聊不带。"""

    def setUp(self):
        from newGeYi.runtime.app import Runtime
        self.rt = Runtime()
        self.rt.config.update({'galgame_enabled': False, 'worldbook_enabled': False,
                               'story_recap_enabled': True, 'story_recap_inject_chars': 700})
        self.rt.prompt_builder.set_role_prompt('你是歌伊，测试人设。')
        self.uid = str(int(time.time() * 1000) % 10 ** 9 + 500000)
        self.session = SessionKey('bot', 'qq', 'onebot', 'private', '', self.uid)
        self.key = self.session.as_text()
        store = self.rt.store
        space = new_story(store, self.key, '镜湖日落')
        imm.create_card(store, self.key, space)                               # 小结只属于沉浸篇章
        store.add_turn(self.key, 'user', '我们去镜湖看日落吧', self.uid, 'x', metadata={'space_id': space})
        store.add_turn(self.key, 'assistant', '好呀', metadata={'space_id': space})
        self.space = space
        pause_story(store, self.key)

    def msg(self, space, text='今天过得怎么样'):
        import dataclasses
        base = IncomingMessage(
            session=self.session, message_id='m', sender_id=self.uid, sender_name='玩家', text=text,
            raw_text=text, is_group=False, mentioned_bot=False, event=None, proc=None,
            arrival_seq=1, sender_is_bot=False)
        return dataclasses.replace(base, memory_space_id=space)

    def system(self, space, text='今天过得怎么样'):
        return self.rt.prompt_builder.build(self.msg(space, text))[0]['content']

    def test_daily_chat_remembers_but_story_and_switch_do_not(self):
        text = self.system('chat', '镜湖日落那天真好看')                       # 提到那段故事才带出来
        self.assertIn('【你们一起演过的故事', text)
        self.assertIn('镜湖日落', text)
        self.assertNotIn('【你们一起演过的故事', self.system(self.space, '镜湖日落那天真好看'))
        self.assertNotIn('【你们一起演过的故事', self.system('chat', '今天天气不错'))   # 不提就不念摘要
        self.rt.config['story_recap_enabled'] = False
        self.assertNotIn('【你们一起演过的故事', self.system('chat', '镜湖日落那天真好看'))

    def test_recap_counts_as_material_so_anti_hallucination_clause_follows(self):
        text = self.system('chat', '镜湖日落那天真好看')
        self.assertGreater(text.index('【资料使用纪律】'), text.index('【你们一起演过的故事'))


if __name__ == '__main__':
    unittest.main()
