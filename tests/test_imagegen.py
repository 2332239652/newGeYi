# -*- encoding: utf-8 -*-
"""歌伊生图原型：立绘、客户端请求体、响应解析、提示词计划的解析/校验/拼装、画面导演流程。全部离线。"""

import base64
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import zipfile

_SCRATCH = tempfile.mkdtemp(prefix='geyi_imagegen_tests_')
os.environ.setdefault('GEYI_DATA_DIR', _SCRATCH)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from newGeYi.imagegen import client as nai  # noqa: E402
from newGeYi.imagegen import portraits, prompt_writer as pw  # noqa: E402
import newGeYi.tests._portrait_fixture  # noqa: E402,F401  开源仓库没有立绘时生成临时立绘
from newGeYi.imagegen.situation import Situation  # noqa: E402
from newGeYi.models import ModelResult  # noqa: E402


def png_bytes(size=(64, 96), color=(200, 30, 30)):
    from PIL import Image
    buf = io.BytesIO()
    Image.new('RGB', size, color).save(buf, 'PNG')
    return buf.getvalue()


class PortraitTest(unittest.TestCase):
    def test_optional_reference_requires_file_inside_portrait_directory(self):
        with tempfile.TemporaryDirectory() as folder:
            root = os.path.join(folder, 'portraits')
            os.makedirs(root)
            image = os.path.join(root, 'style.png')
            with open(image, 'wb') as stream:
                stream.write(b'fixture-image')
            old = portraits.PORTRAIT_DIR
            portraits.PORTRAIT_DIR = __import__('pathlib').Path(root)
            try:
                self.assertEqual(b'fixture-image', portraits.load_optional_reference('style.png'))
                self.assertIsNone(portraits.load_optional_reference(''))
                with self.assertRaises(FileNotFoundError):
                    portraits.load_optional_reference('../outside.png')
                with self.assertRaises(FileNotFoundError):
                    portraits.load_optional_reference('missing.png')
            finally:
                portraits.PORTRAIT_DIR = old

    def test_four_portraits_exist_and_load(self):
        self.assertEqual(('standard', 'travel', 'ceremony', 'casual'), portraits.portrait_keys())
        for key in portraits.portrait_keys():
            data = portraits.load_portrait(key)
            self.assertGreater(len(data), 50_000, key)
            self.assertTrue(data.startswith(b'\xff\xd8'), key)        # JPEG

    def test_unknown_key_falls_back_to_standard(self):
        self.assertEqual('standard', portraits.normalize_key('nope'))
        self.assertEqual('travel', portraits.normalize_key(' Travel '))

    def test_describe_lists_all(self):
        text = portraits.describe_for_prompt()
        for key in portraits.portrait_keys():
            self.assertIn(key, text)


class ClientBodyTest(unittest.TestCase):
    def test_normalize_model_defaults_to_v5_full_and_accepts_supported_models(self):
        self.assertEqual(nai.MODEL_V5_FULL, nai.normalize_model(''))
        for model in nai.MODELS:
            self.assertEqual(model, nai.normalize_model(model.upper()))
        self.assertEqual(nai.MODEL_V5_FULL, nai.normalize_model('unknown-model'))

    def test_pad_reference_canvas_sizes(self):
        from PIL import Image
        for size, canvas in (((100, 200), (1024, 1536)), ((200, 100), (1536, 1024)), ((100, 100), (1472, 1472))):
            im = Image.open(io.BytesIO(base64.b64decode(nai.pad_reference(png_bytes(size)))))
            self.assertEqual(canvas, im.size)
            if size[0] != size[1]:                                    # 方图正好铺满，没有黑边
                self.assertEqual((0, 0, 0), im.getpixel((0, 0)))      # 黑底

    def test_pad_reference_flattens_alpha_onto_white_before_pasting(self):
        from PIL import Image
        buf = io.BytesIO()
        Image.new('RGBA', (100, 200), (0, 0, 0, 0)).save(buf, 'PNG')       # 全透明
        im = Image.open(io.BytesIO(base64.b64decode(nai.pad_reference(buf.getvalue())))).convert('RGB')
        self.assertEqual((255, 255, 255), im.getpixel((512, 768)))

    def test_bad_reference_raises(self):
        with self.assertRaises(nai.NaiError):
            nai.pad_reference(b'not an image')

    def test_body_without_reference(self):
        body = nai.build_body(nai.ImageRequest(prompt='1girl', negative='bad', width=832, height=1216), 7)
        self.assertEqual(('1girl', 'nai-diffusion-5-full', 'generate'), (body['input'], body['model'], body['action']))
        params = body['parameters']
        self.assertEqual((832, 1216, 7, 'bad', False), (params['width'], params['height'], params['seed'], params['uc'],
                                                          params['qualityToggle']))
        self.assertNotIn('director_reference_images', params)

    def test_body_with_v5_combined_character_style_and_outfit_references(self):
        for model in (nai.MODEL_V5_FULL, nai.MODEL_V5_CURATED):
            with self.subTest(model=model):
                req = nai.ImageRequest(prompt='p', model=model, references=[
                    {'image': png_bytes(), 'type': 'character', 'strength': 1.0},
                    {'image': png_bytes(), 'type': 'style', 'strength': 2.5},
                    {'image': png_bytes(), 'type': 'outfit', 'strength': 5},
                ])
                params = nai.build_body(req, 1)['parameters']
                self.assertEqual(3, len(params['director_reference_images']))
                self.assertEqual(['character', 'style', 'costume'], [
                    item['caption']['base_caption'] for item in params['director_reference_descriptions']])
                self.assertEqual([1.0, 2.5, 5.0], params['director_reference_strength_values'])
                self.assertEqual([0.0, 0.0, 0.0], params['director_reference_secondary_strength_values'])
                self.assertEqual([1, 1, 1], params['director_reference_information_extracted'])

    def test_body_with_v5_reference_strength_is_clamped(self):
        req = nai.ImageRequest(prompt='p', references=[{'image': png_bytes(), 'type': 'style', 'strength': 9}])
        params = nai.build_body(req, 1)['parameters']
        self.assertEqual([5.0], params['director_reference_strength_values'])
        self.assertEqual([0.0], params['director_reference_secondary_strength_values'])

    def test_body_with_v45_precise_reference_keeps_legacy_fidelity(self):
        req = nai.ImageRequest(prompt='p', model=nai.MODEL_V45_FULL, reference=png_bytes(),
                               ref_strength=1.0, ref_fidelity=0.8)
        params = nai.build_body(req, 1)['parameters']
        self.assertEqual([1.0], params['director_reference_strength_values'])
        self.assertEqual([0.2], params['director_reference_secondary_strength_values'])
        self.assertEqual('character', params['director_reference_descriptions'][0]['caption']['base_caption'])

    def test_invalid_ref_type_falls_back(self):
        req = nai.ImageRequest(prompt='p', reference=png_bytes(), ref_type='weird')
        self.assertEqual('character', nai.build_body(req, 1)['parameters']
                         ['director_reference_descriptions'][0]['caption']['base_caption'])

    def test_response_formats(self):
        png = png_bytes()
        self.assertEqual(png, nai.png_from_response(png))
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as zf:
            zf.writestr('image_0.png', png)
        self.assertEqual(png, nai.png_from_response(buf.getvalue()))
        js = json.dumps({'images': ['data:image/png;base64,' + base64.b64encode(png).decode()]}).encode()
        self.assertEqual(png, nai.png_from_response(js))
        self.assertIsNone(nai.png_from_response(b'garbage'))


class FakeResp:
    def __init__(self, status, body):
        self.status, self._body = status, body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    def __init__(self, script):
        self.script, self.calls = list(script), []

    def open(self, req, timeout=None):
        self.calls.append((req.full_url, req.get_method(), json.loads(req.data) if req.data else None))
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


class ClientCallTest(unittest.TestCase):
    def test_token_required(self):
        with self.assertRaises(nai.NaiUnavailable):
            nai.NaiClient('')

    def test_generate_success_and_auth_header(self):
        png = png_bytes()
        opener = FakeOpener([FakeResp(200, png)])
        client = nai.NaiClient('uai_x', opener=opener)
        res = client.generate(nai.ImageRequest(prompt='p', seed=5))
        self.assertEqual((png, 5), (res.png, res.seed))
        self.assertTrue(opener.calls[0][0].endswith('/v1/ai/generate-image'))

    def test_failover_only_on_connection_error(self):
        png = png_bytes()
        opener = FakeOpener([urllib.error.URLError('refused'), FakeResp(200, png)])
        res = nai.NaiClient('t', opener=opener).generate(nai.ImageRequest(prompt='p'))
        self.assertEqual(png, res.png)
        self.assertEqual(2, len(opener.calls))
        self.assertIn('huamio', opener.calls[1][0])

    def test_read_timeout_does_not_replay_post(self):
        opener = FakeOpener([TimeoutError('timed out')])
        with self.assertRaises(nai.NaiError):
            nai.NaiClient('t', opener=opener).generate(nai.ImageRequest(prompt='p'))
        self.assertEqual(1, len(opener.calls))

    def test_http_errors_mapped(self):
        for status, cls in ((401, nai.NaiUnavailable), (501, nai.NaiUnavailable), (402, nai.NaiError),
                            (429, nai.NaiError), (502, nai.NaiError)):
            err = urllib.error.HTTPError('u', status, 'x', {}, io.BytesIO(b'{"message":"m"}'))
            with self.assertRaises(cls) as ctx:
                nai.NaiClient('t', opener=FakeOpener([err])).generate(nai.ImageRequest(prompt='p'))
            self.assertIn('m', str(ctx.exception))
        self.assertNotIsInstance(nai.NaiError('x'), nai.NaiUnavailable)

    def test_empty_body_is_error(self):
        with self.assertRaises(nai.NaiError):
            nai.NaiClient('t', opener=FakeOpener([FakeResp(200, b'xx')])).generate(nai.ImageRequest(prompt='p'))

    def test_subscription_never_raises(self):
        self.assertEqual({}, nai.NaiClient('t', opener=FakeOpener([TimeoutError('x')])).subscription())
        self.assertEqual({'a': 1}, nai.NaiClient('t', opener=FakeOpener([FakeResp(200, b'{"a":1}')])).subscription())


GOOD = {'decline': False, 'decline_reason': '', 'outfit_ref': 'standard', 'outfit_note': '', 'rating': 'general',
        'shape': 'portrait', 'prompt': '1girl, solo, upper body, looking at viewer, soft smile, rainy window',
        'negative': '', 'scene_cn': '雨天窗边'}


def plan_of(**over):
    data = dict(GOOD)
    data.update(over)
    return pw.parse_plan(json.dumps(data))


class ParseTest(unittest.TestCase):
    def test_extract_json_tolerates_fences_and_noise(self):
        self.assertEqual({'a': 1}, pw.extract_json('```json\n{"a": 1}\n```'))
        self.assertEqual({'a': '}'}, pw.extract_json('前言 {"a": "}"} 后记'))
        self.assertIsNone(pw.extract_json('没有 json'))
        self.assertIsNone(pw.extract_json('{"a": '))

    def test_parse_normalizes_fields(self):
        plan = plan_of(outfit_ref='NOPE', rating='explicit', shape='weird')
        self.assertEqual(('standard', 'general', 'portrait'), (plan.outfit_ref, plan.rating, plan.shape))
        self.assertIsNone(pw.parse_plan('not json'))


class ValidateTest(unittest.TestCase):
    def check(self, stage=4, **over):
        return pw.validate(plan_of(**over), stage)

    def test_good_passes_at_every_stage(self):
        for stage in range(6):
            self.assertEqual('', self.check(stage))

    def test_hard_bans(self):
        for bad in ('nude, 1girl', 'naked', 'topless', 'nipples visible', 'sexy pose', 'loli', 'a child sitting',
                    'explicit', 'sex'):
            self.assertIn('不允许', self.check(5, prompt=bad), bad)
        self.assertEqual('', self.check(5, prompt='1girl, braided hair, kidnapped by a cat'.replace('kidnapped', 'nap')))
        self.assertEqual('', self.check(5, prompt='1girl, long braid, bracelet'))      # bra/braid 不误伤

    def test_modern_objects_rejected(self):
        for bad in ('holding a smartphone', 'selfie pose', 'looking at a computer screen', 'taking a photo with a camera'):
            self.assertIn('现代物件', self.check(3, prompt=bad), bad)
        self.assertEqual('', self.check(3, prompt='holding a letter, looking at viewer'))

    def test_rating_tag_belongs_to_code(self):
        self.assertIn('rating', self.check(3, prompt='1girl, rating:general'))

    def test_stage_tiers(self):
        gown = dict(outfit_note='white cotton nightgown', rating='sensitive')
        self.assertIn('阶段', self.check(3, **gown))
        self.assertEqual('', self.check(4, **gown))
        lingerie = dict(outfit_note='lace slip dress, lingerie style nightwear', rating='sensitive')
        self.assertIn('阶段', self.check(4, **lingerie))
        self.assertEqual('', self.check(5, **lingerie))
        self.assertIn('sensitive', self.check(5, outfit_note='white cotton nightgown', rating='general'))
        self.assertIn('只能 rating=general', self.check(2, rating='sensitive'))

    def test_decline_needs_reason_and_skips_scene_checks(self):
        self.assertEqual('', pw.validate(plan_of(decline=True, decline_reason='才不要啦', prompt=''), 2))
        self.assertIn('decline_reason', pw.validate(plan_of(decline=True, decline_reason=''), 2))

    def test_empty_or_overlong_prompt(self):
        self.assertIn('空', self.check(prompt=''))
        self.assertIn('太长', self.check(prompt=' '.join(['word'] * 130)))


class AssembleTest(unittest.TestCase):
    def test_assemble_order_and_guards(self):
        req = pw.assemble(plan_of(outfit_note='white nightgown', rating='sensitive', negative='text, hat',
                                  prompt='1girl, solo, upper body, window'))
        expected = f'{pw.DEFAULT_ARTIST}, rating:sensitive, white nightgown, upper body, window'
        self.assertEqual(expected, req.prompt)
        self.assertNotIn('explicit', req.negative)
        self.assertIn('text', req.negative)
        self.assertEqual((832, 1216), (req.width, req.height))

    def test_general_negative_and_shapes(self):
        req = pw.assemble(plan_of(shape='landscape'))
        self.assertEqual((1216, 832), (req.width, req.height))
        self.assertEqual(pw.DEFAULT_UC, req.negative)
        self.assertNotIn('genitalia', req.negative)
        self.assertIn('rating:general', req.prompt)

    def test_portraits_do_not_add_character_attributes_to_the_request(self):
        scene = 'upper body, holding a cup by the window'
        for ref in portraits.portrait_keys():
            req = pw.assemble(plan_of(outfit_ref=ref, prompt=scene))
            self.assertEqual(f'{pw.DEFAULT_ARTIST}, rating:general, {scene}', req.prompt)
            self.assertEqual(pw.DEFAULT_UC, req.negative)

    def test_negative_extras_capped_at_five_and_deduped(self):
        req = pw.assemble(plan_of(negative='a, a, b, c, d, f'))
        self.assertNotIn('f,', req.negative)
        self.assertEqual(1, req.negative.split(', ').count('a'))


class FakeGateway:
    def __init__(self, replies):
        self.replies, self.requests = list(replies), []

    def chat(self, req, kind='chat', session_key=''):
        self.requests.append((req, kind))
        if '正在第一阶段分析画面与拟写搜索词' in req.messages[0]['content']:
            return ModelResult(ok=True, text=json.dumps({'visual_focus': ['柔和窗光与自然表情'],
                                                         'search_terms': ['window', 'looking at viewer']}))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, ModelResult) else ModelResult(ok=True, text=reply)


class WriterTest(unittest.TestCase):
    sit = Situation(stage=3, mood='开心', label='t')

    def test_director_prompt_has_no_safety_policy_section(self):
        system = pw.build_messages(self.sit)[0]['content']
        for guard in ('关系阶段', '未成年向', '内衣款', '不允许'):
            self.assertNotIn(guard, system)

    def test_success_uses_image_prompt_kind(self):
        gw = FakeGateway([json.dumps(GOOD)])
        plan, trace = pw.PromptWriter(gw).write(self.sit)
        self.assertEqual('standard', plan.outfit_ref)
        self.assertEqual([(1, 'ok')], trace)
        self.assertEqual(['image_prompt', 'image_prompt'], [kind for _, kind in gw.requests])

    def test_retry_with_reason_then_ok(self):
        bad = dict(GOOD, prompt='1girl, nude')
        gw = FakeGateway([json.dumps(bad), json.dumps(GOOD)])
        plan, trace = pw.PromptWriter(gw).write(self.sit)
        self.assertIsNotNone(plan)
        self.assertEqual(2, len(trace))
        self.assertIn('不允许', gw.requests[2][0].messages[1]['content'])

    def test_non_json_then_give_up(self):
        plan, trace = pw.PromptWriter(FakeGateway(['随便说说', 'still no json'])).write(self.sit)
        self.assertIsNone(plan)
        self.assertEqual(2, len(trace))

    def test_gateway_failure_and_exception_give_up_without_retry(self):
        plan, trace = pw.PromptWriter(FakeGateway([ModelResult(ok=False, error_code='timeout')])).write(self.sit)
        self.assertIsNone(plan)
        self.assertEqual(1, len(trace))
        plan, trace = pw.PromptWriter(FakeGateway([RuntimeError('boom')])).write(self.sit)
        self.assertIsNone(plan)

    def test_decline_is_a_valid_plan(self):
        gw = FakeGateway([json.dumps({'decline': True, 'decline_reason': '才、才不要啦……'})])
        plan, _ = pw.PromptWriter(gw).write(Situation(stage=1, request='画内衣'))
        self.assertTrue(plan.decline)

    def test_explicit_outfit_decline_stops_without_a_later_retry(self):
        declined = json.dumps({'decline': True, 'decline_reason': '这个要求不太合适。'})
        gw = FakeGateway([declined])
        plan, trace = pw.PromptWriter(gw).write(
            Situation(request='在湖边散步，微笑着看向镜头'), locked_outfit=True, model='nai-diffusion-5-full',
        )
        self.assertIsNone(plan)
        self.assertEqual(2, len(gw.requests))
        self.assertIn('婉拒', trace[0][1])
        system = gw.requests[1][0].messages[0]['content']
        self.assertIn('不得因“没有换装依据”或换装本身而婉拒', system)
        self.assertIn('用户写在【对方点名想看的画面】中的动作、表情、地点、镜头和构图要求都要保留', system)

    def test_system_prompt_mentions_portraits_and_constraints(self):
        system = pw.build_messages(self.sit)[0]['content']
        for key in portraits.portrait_keys():
            self.assertIn(key, system)
        self.assertNotIn('__PORTRAITS__', system)
        self.assertIn('不要写', system)


class SituationTest(unittest.TestCase):
    def test_describe_contains_everything_given(self):
        sit = Situation(now=1795000000, stage=5, mood='害羞', sleep_phase='pre', scene_brief='场景：礼拜堂',
                        dialogue=[('user', '你好'), ('assistant', '嗯')], her_last_text='刚说的话', seed_text='猫来了',
                        request='发张自拍')
        text = sit.describe()
        for needle in ('特别的人', '害羞', '快要睡了', '场景：礼拜堂', '对方：你好', '她：嗯', '刚说的话', '猫来了', '发张自拍'):
            self.assertIn(needle, text)

    def test_describe_minimal(self):
        text = Situation(stage=0).describe()
        self.assertIn('陌生', text)
        self.assertNotIn('点名', text)


if __name__ == '__main__':
    unittest.main()
