import os
import tempfile
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault('GEYI_DATA_DIR', tempfile.mkdtemp(prefix='geyi_react_'))

from newGeYi.context.qq_reactions import split_action
from newGeYi.models import ModelResult
from newGeYi.runtime.app import Runtime
from newGeYi.tests.test_prompt_builder import make_msg


class ReactionTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        env = patch.dict(os.environ, GEYI_DATA_DIR=folder.name)
        env.start()
        self.addCleanup(env.stop)
        self.rt = Runtime()
        self.addCleanup(self.rt.store.close)
        self.rt.config.update(active_shadow=False, sleep_enabled=False)
        self.rt.sleep.phase = lambda: 'off'
        self.rt._send_allowed = Mock(return_value=True)
        self.rt.is_resting = Mock(return_value=False)
        self.r = self.rt.reactions
        self.now = 1000
        self.r.clock = lambda: self.now
        evt = SimpleNamespace(base_info={'self_id': '10008'}, bot_info=SimpleNamespace(post_info=True))
        self.msg = replace(make_msg('这只猫好可爱', 2, '10002', '乙'), event=evt)
        self.rt.images.remember(self.msg)
        self.r.remember(self.msg)
        self.notice = {'self_id': '10008', 'group_id': self.msg.session.target_id, 'message_id': 2,
                       'notice_type': 'group_msg_emoji_like', 'user_id': '10003', 'is_add': True,
                       'likes': [{'emoji_id': '76', 'count': 12}]}

    def prompt(self, active=True):
        messages = [{'role': 'system', 'content': ''},
                    {'role': 'user', 'content': [{'type': 'text', 'text': '你好'}]}]
        self.r.prepare(self.msg, messages, active)
        return messages[0]['content'], messages[1]['content'][0]['text']

    def test_notice_hook_duplicate_cancel_and_multiple_users(self):
        original = Mock(return_value=42)
        sdk = SimpleNamespace(get_Event_from_SDK=original)
        self.r.install(sdk)
        self.r.install(sdk)
        event = SimpleNamespace(sdk_event=SimpleNamespace(json=self.notice))
        self.assertEqual(sdk.get_Event_from_SDK(event), 42)
        original.assert_called_once_with(event)
        self.r.receive(self.notice)
        self.r.receive({**self.notice, 'user_id': '10004'})
        self.r.receive({**self.notice, 'group_id': '999', 'user_id': '10005'})
        self.r.receive({**self.notice, 'user_id': '10008'})
        context = self.prompt()[1]
        self.assertIn('乙(10002)', context)
        self.assertIn('这只猫好可爱', context)
        self.assertEqual(context.count('10003'), 1)
        self.assertIn('10004', context)
        self.assertNotIn('10005', context)
        self.assertNotIn('10008', context)
        self.r.receive({**self.notice, 'is_add': False})
        self.assertNotIn('10003', self.prompt()[1])
        self.now += 601
        self.assertEqual(self.prompt()[1], '你好')
        self.r.close()
        self.assertIs(sdk.get_Event_from_SDK, original)

    def test_switches_and_parser(self):
        self.assertIn('REACT', self.prompt()[0])
        self.assertEqual(split_action('好呀[REACT:爱心]'), ('好呀', '66'))
        self.assertEqual(split_action('[REACT:赞][REACT:爱心]'), ('', ''))
        self.assertEqual(split_action('好[REACT:未知]'), ('好', ''))
        self.rt.config.update(reaction_active_enabled=False, reaction_with_reply_enabled=False,
                              reaction_observe_enabled=False)
        self.r.receive(self.notice)
        self.assertEqual(self.prompt(), ('', '你好'))

    @patch('newGeYi.context.qq_reactions.onebot', return_value={'retcode': 0})
    def test_limits(self, post):
        for i in range(10):
            msg = replace(self.msg, message_id=str(i + 1))
            self.assertTrue(self.r.send(msg, '76', True, False))
            self.assertFalse(self.r.send(replace(msg, message_id='101'), '66', False, True))
            self.now += 60
            self.assertFalse(self.r.send(msg, '66', True, False))
        self.assertFalse(self.r.send(replace(msg, message_id='102'), '66', True, False))
        self.assertEqual(post.call_count, 10)

    @patch('newGeYi.context.qq_reactions.onebot')
    def test_guards(self, post):
        self.assertFalse(self.r.send(replace(self.msg, sender_is_bot=True), '66', True, False))
        self.assertFalse(self.r.send(replace(self.msg, is_group=False), '66', True, False))
        self.rt.config['active_shadow'] = True
        self.assertFalse(self.r.send(self.msg, '66', True, False))
        self.rt.is_resting.return_value = True
        self.assertFalse(self.r.send(self.msg, '66', False, True))
        self.rt.is_resting.return_value = False
        self.rt._send_allowed.return_value = False
        self.assertFalse(self.r.send(self.msg, '66', False, True))
        post.assert_not_called()

    @patch('newGeYi.context.qq_reactions.onebot', return_value={'retcode': 0})
    def test_only_reaction(self, post):
        result = ModelResult(ok=True, text='[REACT:赞]')
        self.rt._active_cycle = Mock(return_value=(result, result.text, 1))
        self.rt.reply = Mock()
        self.rt.process_job(self.msg, 'active')
        self.rt.reply.assert_not_called()
        self.assertEqual(post.call_args.args[2], {'message_id': 2, 'emoji_id': '76', 'set': True})

    @patch('newGeYi.context.qq_reactions.onebot', return_value={'retcode': 0})
    def test_reply_delivery_first(self, post):
        result = ModelResult(ok=True, text='好可爱呀[REACT:爱心]')
        self.rt._ask = Mock(return_value=(result, result.text, False))
        self.rt.reply = Mock(return_value=SimpleNamespace(accepted=False))
        self.rt.process_job(self.msg, 'passive')
        post.assert_not_called()
        self.assertNotIn('REACT', self.rt.reply.call_args.args[1])
        self.rt.reply.return_value = SimpleNamespace(accepted=True, level='accepted')
        self.rt.process_job(self.msg, 'passive')
        self.assertEqual(post.call_count, 1)
