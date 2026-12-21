"""显式换装：使用用户服装图，其他入口与额度保持一致。"""

import base64
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from newGeYi.context.images import ImageContext
from newGeYi.imagegen import client as nai
from newGeYi.imagegen import portraits, quota
from newGeYi.presentation.renderer import op_codes_to_plain
from newGeYi.routing.commands import CommandRouter
from newGeYi.runtime import image_service
from newGeYi.tests.test_image_service import GOOD_PLAN, NOW, UID, make_service, png, say


class OutfitCommandTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.portraits = Path(folder) / 'portraits'
        self.portraits.mkdir()
        (self.portraits / 'standard.jpg').write_bytes(png())
        (self.portraits / 'garment.png').write_bytes(png())
        self.enterContext(patch.object(portraits, 'PORTRAIT_DIR', self.portraits))
        self.enterContext(patch.object(image_service.time, 'time', return_value=NOW))
        self.service, self.runtime, self.client = make_service(image_outfit_reference='garment.png')
        self.runtime.image_service = self.service
        self.runtime.images = ImageContext(self.runtime.config)

    def send(self, text, *, with_image=False):
        if with_image:
            text += f'[CQ:image,file=base64://{base64.b64encode(png()).decode()}]'
        self.assertTrue(CommandRouter(self.runtime).try_handle(replace(say(op_codes_to_plain(text)), raw_text=text)))
        return '\n'.join(self.runtime.replies)

    def test_switch_uses_character_identity_and_independent_costume(self):
        with patch.object(portraits, 'load_portrait', wraps=portraits.load_portrait) as identity:
            self.send('歌伊换装 在湖边散步', with_image=True)
        identity.assert_called_once_with('standard')
        req, = self.client.requests
        self.assertEqual(nai.MODEL_V5_FULL, req.model)
        generated = nai.build_body(req, 42)['parameters']
        self.assertEqual(
            ['character', 'costume'],
            [r['caption']['base_caption'] for r in generated['director_reference_descriptions']],
        )
        self.assertEqual([1.5, 4.0], generated['director_reference_strength_values'])
        self.assertEqual([0.0, 0.0], generated['director_reference_secondary_strength_values'])
        self.assertNotIn('prefer_same_outfit', generated)
        llm, kind = self.runtime.gateway.requests[0]
        self.assertEqual('image_prompt', kind)
        self.assertIn('【本次是用户明确要求的服装替换】', llm.messages[0]['content'])
        self.assertIn('在湖边散步', llm.messages[-1]['content'])
        self.assertEqual(2, quota.used_this_week(self.runtime.store, UID, NOW))

    def test_no_scene_is_default_full_body_request_on_curated(self):
        self.runtime.config['image_gen_model'] = nai.MODEL_V5_CURATED
        self.send('歌伊换装', with_image=True)
        req, = self.client.requests
        self.assertEqual(nai.MODEL_V5_CURATED, req.model)
        llm, _ = self.runtime.gateway.requests[0]
        self.assertIn('完整全身', llm.messages[-1]['content'])

    def test_unavailable_model_and_bad_file_stay_before_quota(self):
        for model, name, expected in (
            (nai.MODEL_V45_FULL, 'garment.png', '当前生图模型不支持'),
            (nai.MODEL_V5_FULL, '', '请发一张'),
            (nai.MODEL_V5_FULL, 'does-not-exist.png', '请发一张'),
            (nai.MODEL_V5_FULL, '../outside.png', '请发一张'),
            (nai.MODEL_V5_FULL, 'invalid.png', '请发一张'),
        ):
            with self.subTest(model=model, name=name):
                (self.portraits / 'invalid.png').write_text('invalid data')
                self.runtime.config.update(image_gen_model=model, image_outfit_reference=name)
                self.runtime.replies.clear()
                self.assertIn(expected, self.send('歌伊换装'))
        self.assertEqual([], self.client.requests)
        self.assertEqual([], self.runtime.gateway.requests)
        self.assertEqual(0, quota.used_this_week(self.runtime.store, UID, NOW))

    def test_user_conflict_rejected_before_quota_and_writer(self):
        for scene in ('穿蓝色连衣裙在湖边散步', '蓝色连衣裙', 'red dress by the lake'):
            with self.subTest(scene=scene):
                self.runtime.replies.clear()
                self.assertIn('有冲突的衣着要求', self.send('歌伊换装 ' + scene))
        self.assertEqual([], self.runtime.gateway.requests)
        self.assertEqual([], self.client.requests)
        self.assertEqual(0, quota.used_this_week(self.runtime.store, UID, NOW))

    def test_writer_conflict_refunds_without_retry_or_success_memory(self):
        conflicting = json.loads(GOOD_PLAN)
        conflicting['prompt'] += ', blue dress'
        self.runtime.gateway.replies = [json.dumps(conflicting), GOOD_PLAN]
        self.assertIn('有冲突的衣着要求', self.send('歌伊换装 在湖边散步', with_image=True))
        self.assertEqual(1, len(self.runtime.gateway.requests))
        self.assertEqual([], self.client.requests)
        self.assertEqual([], self.runtime.tracked)
        self.assertEqual(0, quota.used_this_week(self.runtime.store, UID, NOW))

    def test_normal_draw_keeps_existing_plan_and_outfit_behavior(self):
        replacement = json.loads(GOOD_PLAN)
        replacement['outfit_note'] = 'blue apron'
        self.runtime.gateway.replies = [json.dumps(replacement)]
        with patch.object(portraits, 'load_portrait', wraps=portraits.load_portrait) as identity:
            self.send('歌伊画图 在湖边散步')
        identity.assert_called_once_with('travel')
        req, = self.client.requests
        self.assertEqual(['character'], [r['type'] for r in req.references])
        self.assertIn('blue apron', req.prompt)
        llm, _ = self.runtime.gateway.requests[0]
        self.assertNotIn('【本次是显式换装】', llm.messages[0]['content'])
