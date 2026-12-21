"""从真实生图服务入口检查 V5 质量词和构图冲突。"""
import json
import unittest
from unittest.mock import MagicMock, Mock

from newGeYi.imagegen import outfit
from newGeYi.imagegen.client import MODEL_V5_CURATED, MODEL_V5_FULL, MODEL_V45_FULL, NaiClient, build_body
from newGeYi.imagegen.prompt_writer import PromptWriter, ScenePlan, validate
from newGeYi.imagegen.situation import Situation
from newGeYi.tests.test_image_service import GOOD_PLAN, FakeGateway, make_service, png, say


class V5PromptTest(unittest.TestCase):
    def request(self, scene='', *, style='', negative='', model='nai-diffusion-5-full', asked=''):
        svc, _, _ = make_service(image_gen_model=model)
        return svc._make_image_request({'style': style, 'request': asked}, ScenePlan(prompt=scene, negative=negative))

    def test_default_and_artist_only_styles_get_quality_suffix(self):
        for style in ('', '2', '3'):
            with self.subTest(style=style):
                req = self.request('seated by the window', style=style)
                self.assertTrue(req.prompt.endswith('very aesthetic, masterpiece, no text'))

    def test_composed_style_keeps_quality_and_suppresses_only_conflicting_weight(self):
        req = self.request('wide shot, full body, side view', style='1')
        self.assertNotIn('-2::wide shot::', req.prompt)
        self.assertIn('-2::multiple views, speech bubble, text, background human::', req.prompt)
        self.assertIn('wide shot, full body, side view', req.prompt)
        self.assertEqual(1, req.prompt.count('masterpiece'))

    def test_effects_do_not_cancel_and_negative_is_deduplicated(self):
        req = self.request('film grain, depth of field', negative='bad hands, depth of field, bad anatomy')
        neg = req.negative.split(', ')
        self.assertNotIn('film grain', neg)
        self.assertNotIn('depth of field', neg)
        self.assertEqual(1, neg.count('bad hands'))
        self.assertEqual(1, neg.count('bad anatomy'))
        self.assertIn('worst quality', neg)

    def test_requested_text_is_not_negated(self):
        req = self.request('shop with a wooden sign', style='1', negative='text, bad hands', asked='招牌上写着清泉镇')
        self.assertNotIn('no text', req.prompt)
        self.assertNotIn('text', req.negative.split(', '))
        self.assertNotIn('speech bubble, text', req.prompt)

    def test_v5_live_writer_and_request_keep_mask_and_select_scene_negatives(self):
        plan = json.loads(GOOD_PLAN)
        plan['prompt'] = 'full body, holding a mask beside the window, film grain'
        plan['negative'] = ('bad hands, film grain, mask, mask over face, empty hands, '
                            'cropped feet, two masks, blank prop')
        for model in (MODEL_V5_FULL, MODEL_V5_CURATED):
            with self.subTest(model=model):
                svc, rt, client = make_service(image_gen_model=model)
                rt.gateway = FakeGateway([json.dumps(plan)])
                ask = '全身，手拿面具，保留胶片颗粒'
                svc.request(say(''), ask)
                llm, kind = rt.gateway.requests[0]
                self.assertEqual('image_prompt', kind)
                self.assertIn('一个清楚、可见的主动作', llm.messages[0]['content'])
                self.assertIn('无局部要求就两项留空', llm.messages[0]['content'])
                self.assertIn(ask, llm.messages[-1]['content'])
                req, = client.requests
                self.assertIn(plan['prompt'], req.prompt)
                uc = req.negative.split(', ')
                self.assertNotIn('film grain', uc)
                self.assertNotIn('mask', uc)
                self.assertEqual(1, uc.count('bad hands'))
                self.assertIn('worst quality', uc)
                self.assertEqual(['mask over face', 'empty hands', 'cropped feet', 'two masks'], uc[-4:])
                self.assertNotIn('blank prop', uc)
                self.assertEqual(['character'], [ref['type'] for ref in req.references])

    def test_explicit_v5_role_box_and_reference_share_wire_payload(self):
        data = json.loads(GOOD_PLAN)
        data.update(prompt='full body, summer festival, holding a cow mask by its rim',
                    negative='cow mask, mask over face, empty eye sockets',
                    role_caption='cow mask, bright smile, blue hair', role_position='left')
        for model in (MODEL_V5_FULL, MODEL_V5_CURATED):
            with self.subTest(model=model):
                svc, rt, client = make_service(image_gen_model=model)
                rt.gateway = FakeGateway([json.dumps(data)])
                svc.request(
                    say(''), '夏日祭，歌伊在画面左边，捏着牛面具边缘，笑容明亮，不挡脸，裸腿，少女体态，避免空洞眼窝')
                req, = client.requests
                opener = Mock()
                response = MagicMock()
                response.__enter__.return_value.status = 200
                response.__enter__.return_value.read.return_value = png()
                opener.open.return_value = response
                NaiClient('test-token', hosts=('https://example.invalid',), opener=opener).generate(req)
                opener.open.assert_called_once()
                wire_req = opener.open.call_args.args[0]
                self.assertEqual('POST', wire_req.method)
                self.assertTrue(wire_req.full_url.endswith('/v1/ai/generate-image'))
                params = json.loads(wire_req.data)['parameters']
                self.assertEqual(['character'], [
                    desc['caption']['base_caption'] for desc in params['director_reference_descriptions']
                ])
                self.assertEqual(1, len(params['director_reference_images']))
                role, = params['v4_prompt']['caption']['char_captions']
                self.assertEqual('cow mask, bright smile, bare legs, slender adult proportions', role['char_caption'])
                self.assertEqual([{'x': 0.3, 'y': 0.5}], role['centers'])
                self.assertTrue(params['v4_prompt']['use_coords'])
                self.assertEqual(req.prompt, params['v4_prompt']['caption']['base_caption'])
                self.assertEqual(req.negative, params['v4_negative_prompt']['caption']['base_caption'])
                self.assertIn(data['prompt'], req.prompt)
                self.assertNotIn('cow mask', req.negative.split(', '))
                self.assertIn('mask over face', req.negative.split(', '))
                self.assertIn('empty eye sockets', req.negative.split(', '))

    def test_caption_only_when_relevant_and_without_implicit_body_changes(self):
        svc, _, _ = make_service(image_gen_model=MODEL_V5_FULL)
        plan = ScenePlan(prompt='standing beside the window', role_caption='wry smile, bare legs, petite')
        req = svc._make_image_request({'request': '坏笑，不要让她露出双腿'}, plan)
        params = build_body(req, 7)['parameters']
        self.assertFalse(params['v4_prompt']['use_coords'])
        self.assertEqual('wry smile', params['v4_prompt']['caption']['char_captions'][0]['char_caption'])
        for job, used_plan in (({}, plan), ({'request': '去窗边'}, ScenePlan(prompt=plan.prompt))):
            params = build_body(svc._make_image_request(job, used_plan), 7)['parameters']
            self.assertNotIn('v4_prompt', params)

    def test_position_only_has_nonidentifying_positive_anchor(self):
        svc, _, _ = make_service(image_gen_model=MODEL_V5_FULL)
        req = svc._make_image_request(
            {'request': '在画面右边'}, ScenePlan(prompt='walking by the window', role_position='right'),
        )
        params = build_body(req, 7)['parameters']
        role, = params['v4_prompt']['caption']['char_captions']
        self.assertEqual('woman', role['char_caption'])
        self.assertEqual([{'x': 0.7, 'y': 0.5}], role['centers'])
        self.assertTrue(params['v4_prompt']['use_coords'])
        self.assertEqual('', params['v4_negative_prompt']['caption']['char_captions'][0]['char_caption'])

    def test_role_respects_rating_guards_and_outfit_lock(self):
        for caption in ('nude', 'child', 'rating:sensitive', 'bare thighs'):
            with self.subTest(caption=caption):
                self.assertTrue(validate(ScenePlan(prompt='walking', role_caption=caption), 1))
        data = json.loads(GOOD_PLAN)
        data.update(role_caption='short skirt')
        svc, rt, _ = make_service(image_gen_model=MODEL_V5_FULL)
        rt.gateway = FakeGateway([json.dumps(data)])
        plan, trace = PromptWriter(rt.gateway).write(
            Situation(request='左边露出微笑'), model=MODEL_V5_FULL, locked_outfit=True,
        )
        self.assertIsNone(plan)
        self.assertEqual(outfit.CONFLICT, trace[-1][1])
        data['role_caption'] = 'bright smile'
        writer = PromptWriter(FakeGateway([json.dumps(data)]))
        plan, trace = writer.write(Situation(request='换装，裸腿'), model=MODEL_V5_FULL, locked_outfit=True)
        self.assertIsNone(plan)
        self.assertEqual(outfit.CONFLICT, trace[-1][1])

    def test_explicit_outfit_decline_does_not_wait_for_later_success(self):
        declined = json.dumps({'decline': True, 'decline_reason': '还是不要换装了。'})
        writer = PromptWriter(FakeGateway([declined, GOOD_PLAN]))
        plan, trace = writer.write(
            Situation(request='在湖边散步，微笑着看向镜头'), model=MODEL_V5_FULL, locked_outfit=True,
        )
        self.assertIsNone(plan)
        self.assertEqual(1, len(writer.gateway.requests))
        self.assertIn('婉拒', trace[-1][1])

    def test_v45_writer_does_not_receive_new_scene_rules(self):
        svc, rt, client = make_service(image_gen_model=MODEL_V45_FULL)
        svc.request(say(''), '在水边看书')
        llm, kind = rt.gateway.requests[0]
        self.assertEqual('image_prompt', kind)
        self.assertNotIn('【V5 场景写法】', llm.messages[0]['content'])
        self.assertEqual(MODEL_V45_FULL, client.requests[0].model)

    def test_writer_injects_rules_without_seeding_free_scenes(self):
        from types import SimpleNamespace

        from newGeYi.imagegen.prompt_writer import build_messages

        situation = SimpleNamespace(describe=lambda: '她在安静休息', request='')
        common = build_messages(situation, model=MODEL_V45_FULL)[0]['content']
        v5 = build_messages(situation, model=MODEL_V5_FULL)[0]['content']
        for prompt in (common, v5):
            self.assertIn('先选发生的一瞬', prompt)
            for sample in ('夏祭', '安洁莉娜', '牛面具', '海边', 'summer festival', 'cow mask'):
                self.assertNotIn(sample, prompt)
        self.assertNotIn('【V5 字段判断与提交前检查】', common)
        self.assertIn('【V5 字段判断与提交前检查】', v5)
        self.assertIn('role_caption', v5)

    def test_image_writer_effort_is_provider_scoped(self):
        from dataclasses import replace

        from newGeYi.providers.llm_gateway import RoutingLLMGateway, build_providers
        from newGeYi.tests.test_gateway_failover import FakeStore

        svc, rt, _ = make_service(image_gen_model=MODEL_V5_FULL)
        svc.request(say(''), '放下书，微笑')
        req, kind = rt.gateway.requests[0]
        self.assertEqual('image_prompt', kind)
        self.assertEqual('max', req.thinking_effort)
        self.assertEqual(6000, req.max_tokens)

        settings = {'providers': [
            {'name': 'relay', 'endpoint': 'https://relay.invalid/v1', 'api_key': 'fake',
             'model': 'deepseek-v4.1-flash',
             'extra_body': {'reasoning_effort': 'low', 'thinking': {'type': 'disabled'}}},
            {'name': 'direct', 'endpoint': 'https://direct.invalid/v1', 'api_key': 'fake',
             'model': 'deepseek-flash'},
            {'name': 'other', 'endpoint': 'https://other.invalid/v1', 'api_key': 'fake',
             'model': 'other', 'extra_body': {'reasoning_effort': 'low'}},
        ]}
        gw = RoutingLLMGateway(FakeStore(), settings).background
        relay, direct, other = build_providers(settings)
        for provider in (relay, direct):
            _, body = gw._build_request_body(provider, req)
            self.assertEqual('max', body['reasoning_effort'])
            self.assertEqual({'type': 'enabled'}, body['thinking'])
        _, chat = gw._build_request_body(relay, replace(req, max_tokens=500, thinking_effort=''))
        self.assertEqual('low', chat['reasoning_effort'])
        self.assertEqual('disabled', chat['thinking']['type'])
        _, unchanged = gw._build_request_body(other, req)
        self.assertEqual('low', unchanged['reasoning_effort'])
        self.assertNotIn('thinking', unchanged)

    def test_only_v5_manual_scene_relaxes_reference(self):
        svc, rt, _ = make_service(image_gen_model=MODEL_V5_FULL)
        plan = ScenePlan(prompt='wide shot, full body')
        job = {'mode': 'user', 'request': '坐在草地上比耶', 'selfie': False}
        self.assertEqual(2.5, svc._make_image_request(job, plan).references[0]['strength'])
        self.assertEqual(5.0, svc._make_image_request({**job, 'selfie': True}, plan).references[0]['strength'])
        self.assertEqual(5.0, svc._make_image_request({**job, 'mode': 'proactive'}, plan).references[0]['strength'])
        costume = outfit.OutfitReference(MODEL_V5_FULL, image=png())
        refs = svc._make_image_request({**job, 'outfit_mode': costume}, plan).references
        self.assertEqual([1.5, 4.0], [r['strength'] for r in refs])
        rt.config['image_gen_model'] = MODEL_V5_CURATED
        self.assertEqual(5.0, svc._make_image_request(job, plan).references[0]['strength'])
        rt.config['image_gen_model'] = MODEL_V45_FULL
        self.assertEqual(1.0, svc._make_image_request(job, plan).references[0]['strength'])

    def test_df_sampler_only_changes_v5_full_manual_style_one(self):
        svc, rt, _ = make_service(image_gen_model=MODEL_V5_FULL)
        plan = ScenePlan(prompt='wide shot', shape='landscape')
        job = {'mode': 'user', 'request': '草地全身比耶', 'style': '1'}
        self.assertEqual('k_euler_ancestral', svc._make_image_request(job, plan).sampler)
        variants = ({'style': '3'}, {'selfie': True}, {'mode': 'proactive'},
                    {'outfit_mode': outfit.OutfitReference(MODEL_V5_FULL, image=png())})
        for change in variants:
            self.assertEqual('k_dpmpp_2m', svc._make_image_request({**job, **change}, plan).sampler)
        rt.config['image_gen_model'] = MODEL_V5_CURATED
        self.assertEqual('k_dpmpp_2m', svc._make_image_request(job, plan).sampler)

    def test_v45_is_unchanged(self):
        req = self.request('wide shot', style='1', model=MODEL_V45_FULL)
        self.assertIn('-2::wide shot::', req.prompt)
        self.assertIn('film grain', req.negative)
        self.assertNotIn('no text', req.prompt)
