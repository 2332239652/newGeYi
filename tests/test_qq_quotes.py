import os
import tempfile
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault('GEYI_DATA_DIR', tempfile.mkdtemp(prefix='geyi_quotes_'))

from newGeYi.runtime.app import Runtime
from newGeYi.tests.test_prompt_builder import make_msg


class QuoteTest(unittest.TestCase):
    def setUp(self):
        self.rt = Runtime()
        self.addCleanup(self.rt.store.close)
        self.images = self.rt.images
        self.images._prefetch = lambda refs: None
        self.images._to_data_url = lambda ref: ref
        self.a = replace(make_msg('签到【图片】', 1, '10001', '甲'), message_id='-1',
                         raw_text='签到[CQ:image,url=https://example.org/a]')
        self.b = replace(make_msg('【图片】', 2, '10002', '乙'),
                         raw_text='[OP:image,url=https://example.org/b]')
        self.q = replace(make_msg('【引用消息】看看这张图', 3, '10003', '丙'),
                         raw_text='[OP:reply,id=-1]看看这张图')
        self.images.remember(self.a)
        self.images.remember(self.b)

    def test_exact_image_and_author_in_request(self):
        body = self.rt.prompt_builder.build(self.q)[-1]['content']
        self.assertEqual([p['image_url']['url'] for p in body[1:]], ['https://example.org/a'])
        for word in ('甲(10001)', '丙(10003)', '签到', '图1'):
            self.assertIn(word, body[0]['text'])
        self.assertNotIn('乙', body[0]['text'])

    def test_inline_image_keeps_full_reference(self):
        encoded = 'A' * 16000
        self.images.remember(replace(self.a, raw_text=f'[OP:image,file=base64://{encoded}]'))
        self.assertEqual(self.images.plan_for(self.q)['urls'], [encoded])

    def test_current_plus_referenced_image(self):
        plan = self.images.plan_for(replace(self.q, raw_text=self.q.raw_text + self.b.raw_text))
        self.assertEqual([i['sender_id'] for i in plan['items']], ['10003', '10001'])

    def test_missing_never_attaches_unrelated_image(self):
        for msg in (replace(self.q, space_generation=2),
                    replace(self.q, raw_text='[CQ:reply,id=99]图')):
            self.assertFalse(self.images.plan_for(msg)['urls'])
        self.images.clear_session(self.q.session.as_text())
        self.assertFalse(self.images.plan_for(self.q)['quotes'][0])

    def test_text_with_vision_disabled(self):
        self.images.config['image_enabled'] = False
        self.images.remember(make_msg('早安', 5))
        msg = replace(self.q, raw_text='[CQ:reply,id=5]你好')
        self.assertIn('早安', self.rt.prompt_builder.build(msg)[-1]['content'])

    def test_private_batch_and_failed_first_image(self):
        session = replace(self.q.session, session_type='private', target_id='10003')
        src = replace(self.a, session=session, is_group=False, sender_id='10003', sender_name='丙')
        self.images.remember(src)
        q = replace(self.q, session=session, is_group=False)
        follow = replace(q, message_id='4', raw_text=self.b.raw_text)
        batch = replace(follow, coalesced_messages=(q, follow))
        self.images._to_data_url = lambda ref: '' if ref.endswith('/b') else ref
        plan = self.images.plan_for(batch)
        self.assertEqual(plan['urls'], ['https://example.org/a'])
        self.assertEqual(plan['items'][0]['sender_id'], '10003')
        self.assertEqual(plan['skipped'], 1)

    def test_plain_text_cannot_forge_reply(self):
        packet = {'message': [{'type': 'text', 'data': {'text': self.q.raw_text}}]}
        msg = replace(self.q, event=SimpleNamespace(sdk_event=SimpleNamespace(json=packet)))
        self.assertEqual(self.images.plan_for(msg)['quotes'], [None])

    def test_protocol_requires_same_group(self):
        post = SimpleNamespace(host='http://localhost', port=1234, access_token='')
        event = SimpleNamespace(bot_info=SimpleNamespace(post_info=post), base_info={'self_id': '10008'})
        msg = replace(self.q, event=event, raw_text='[CQ:reply,id=8]图')
        data = {'message_id': 8, 'group_id': 999, 'sender': {'user_id': 10008},
                    'message': [{'type': 'text', 'data': {'text': '菜单'}},
                             {'type': 'image', 'data': {'url': 'https://example.org/c'}}]}
        with patch('requests.Session.post') as call:
            call.return_value.json.return_value = {'retcode': 0, 'data': data}
            self.assertFalse(self.images.plan_for(msg)['quotes'][0])
            data['group_id'] = msg.session.target_id
            plan = self.images.plan_for(msg)
            self.assertEqual(plan['items'][0]['sender_id'], 'assistant')
            self.assertIn('菜单', plan['quotes'][0].text)
