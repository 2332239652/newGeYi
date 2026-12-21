import os
import tempfile
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault('GEYI_DATA_DIR', tempfile.mkdtemp(prefix='geyi_search_'))

from newGeYi.runtime import model_search
from newGeYi.models import ModelResult
from newGeYi.runtime.app import Runtime
from newGeYi.tests.test_prompt_builder import make_msg


class ModelSearchTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        env = patch.dict(os.environ, GEYI_DATA_DIR=folder.name)
        env.start()
        self.addCleanup(env.stop)
        self.rt = Runtime()
        self.addCleanup(self.rt.store.close)
        self.rt.config.update(active_shadow=False, sleep_enabled=False)
        self.web = SimpleNamespace(config={}, client=Mock(), resolve_for_message=Mock(return_value=None))
        self.rt.prompt_builder.web_context = self.web
        self.rt.gateway = Mock()
        self.msg = replace(make_msg('那明天呢？', 3), search_turn={})
        self.rt.live_context.append_user(make_msg('上海今天天气怎么样', 1))
        self.web.client.search.return_value = [{'title': '气象台', 'summary': '明天有雨'}]

    def ask(self, *outputs, kind='passive'):
        self.rt.gateway.chat.side_effect = [ModelResult(True, text) for text in outputs]
        return self.rt._ask(self.msg, kind, 0, self.rt.config)[1]

    def requests(self):
        return [call.args[0] for call in self.rt.gateway.chat.call_args_list]

    def test_context_and_retry(self):
        self.assertEqual(self.ask('[SEARCH:上海 明天天气]', '记得带伞'), '记得带伞')
        first, second = self.requests()
        self.assertIn('上海今天天气', str(first.messages))
        self.assertIn('那明天呢', str(first.messages))
        self.assertNotEqual(first.request_id, second.request_id)
        self.assertNotIn('明天有雨', str(first.messages))
        self.assertIn('明天有雨', str(second.messages[-1]))
        self.assertNotIn('明天有雨', second.messages[0]['content'])
        self.assertNotIn('[SEARCH:', str(second.messages))
        self.assertEqual(self.ask('带伞呀'), '带伞呀')
        self.assertIn('明天有雨', str(self.requests()[-1].messages))
        self.web.client.search.assert_called_once_with('上海 明天天气', count=3, need_content=False)

    def test_shortcut_and_detail(self):
        self.msg = make_msg('歌伊查一下天气', 4)
        self.web.resolve_for_message.return_value = '快捷天气资料'
        self.assertEqual(self.ask('晴天'), '晴天')
        self.web.resolve_for_message.assert_called_once_with(self.msg)
        self.web.client.search.assert_not_called()
        self.assertEqual(len(self.requests()), 1)
        self.assertIn('快捷天气资料', str(self.requests()[0].messages))
        self.assertIn('不受日常对话', str(self.requests()[0].messages))

    def test_failure_and_second_marker(self):
        self.web.client.search.side_effect = TimeoutError
        self.assertEqual(self.ask('[SEARCH:上海天气]', '[SEARCH:再查一次]'), '')
        self.assertIn('未取得可用', str(self.requests()[-1].messages))
        self.web.client.search.assert_called_once()

    def test_disallowed(self):
        self.web.config['web_search_enabled'] = False
        self.assertEqual(self.ask('[SEARCH:上海天气]'), '')
        self.assertNotIn(model_search.ASK, str(self.requests()[0].messages))
        self.web.config.clear()
        self.rt.group_profile.allow = Mock(return_value=(False, 'limit'))
        self.assertEqual(self.ask('[SEARCH:上海天气]'), '')
        self.web.client.search.assert_not_called()

    def test_unsafe_and_mixed(self):
        for text in ('[SEARCH:12345678]', '[SEARCH:我的密码]', '[SEARCH:ｈｔｔｐｓ://example.com]',
                     '[SEARCH:上海][SEARCH:北京]', '你好[SEARCH:上海]', '[SEARCH:123 456 789]'):
            self.assertEqual(model_search.query_from(text, self.msg), '')
        self.assertEqual(model_search.query_from('[SEARCH:上海天气]', make_msg('[SEARCH:上海天气]', 1)), '')
        self.assertEqual(self.ask('[SEARCH:12345678]', '你想了解什么？'), '你想了解什么？')
        self.web.client.search.assert_not_called()

    def test_no_web_and_multimodal(self):
        self.rt.prompt_builder.web_context = None
        self.assertEqual(self.ask('你好', kind='active'), '你好')
        self.assertIn('不受日常对话', str(self.requests()[0].messages))
        image = {'type': 'image_url', 'image_url': {'url': 'example'}}
        original = [{'role': 'system', 'content': 's'}, {'role': 'user', 'content': [image]}]
        new = model_search.with_evidence(original, '外部')
        self.assertEqual(new[-1]['content'][0], image)
        self.assertEqual(len(original[-1]['content']), 1)

    def test_job_sends_only_answer(self):
        sent = []
        event = SimpleNamespace(send=lambda *args, **kwargs: sent.append(args))
        self.rt.gateway.chat.side_effect = [ModelResult(True, '[SEARCH:上海 明天天气]'),
                                            ModelResult(True, '明天有雨，记得带伞。')]
        self.rt.process_job(replace(self.msg, search_turn=None, event=event), 'passive')
        self.assertEqual(len(sent), 1)
        self.assertIn('记得带伞', str(sent))
        self.assertNotIn('SEARCH', str(sent))

    def test_private_follow_up_and_space_change(self):
        self.msg = replace(self.msg, is_group=False,
                           session=replace(self.msg.session, session_type='private'))
        self.rt._message_space_current = Mock(side_effect=[True, True, False])
        self.assertEqual(self.ask('[SEARCH:上海 明天天气]'), '')
        self.assertEqual(len(self.requests()), 1)
        self.assertIn('不受日常对话', str(self.requests()[0].messages))
        self.web.client.search.assert_called_once()
