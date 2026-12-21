"""显式换装只接收发起人的真实 QQ 图片附件。"""

import base64
import io
from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

from newGeYi.context.images import ImageContext
from newGeYi.imagegen import quota
from newGeYi.imagegen.client import MODEL_V45_FULL, build_body
from newGeYi.presentation.renderer import op_codes_to_plain
from newGeYi.routing.commands import CommandRouter
from newGeYi.runtime import image_service
from newGeYi.tests.test_image_service import NOW, UID, make_service, png, say


class OutfitAttachmentTest(TestCase):
    def setUp(self):
        self.service, self.runtime, self.client = make_service()
        self.runtime.image_service = self.service
        self.runtime.images = ImageContext(self.runtime.config)
        self.router = CommandRouter(self.runtime)
        self.enterContext(patch.object(image_service.time, 'time', return_value=NOW))
        self.attachment = f'[CQ:image,file=base64://{base64.b64encode(png()).decode()}]'

    def send(self, raw):
        msg = replace(say(op_codes_to_plain(raw)), raw_text=raw)
        self.assertTrue(self.router.try_handle(msg), msg.text)
        return '\n'.join(self.runtime.replies)

    def test_command_prompts_and_next_picture_preserves_scene(self):
        self.assertIn('请发一张', self.send('歌伊换装 坐在草地上，微笑着看向镜头比耶'))
        self.assertEqual(0, quota.used_this_week(self.runtime.store, UID, NOW))
        self.assertEqual([], self.client.requests)
        self.send(self.attachment)
        req, = self.client.requests
        self.assertEqual([1.5, 4.0], build_body(req, 42)['parameters']['director_reference_strength_values'])
        llm, _ = self.runtime.gateway.requests[0]
        self.assertIn('坐在草地上', llm.messages[-1]['content'])
        self.assertEqual(2, quota.used_this_week(self.runtime.store, UID, NOW))

    def test_followup_accepts_only_one_picture_from_same_sender_and_session(self):
        self.send('歌伊换装')
        msg = replace(say('【图片】'), raw_text=self.attachment)
        self.assertFalse(self.router.try_handle(replace(msg, sender_id='1000000099')))
        other = replace(msg.session, target_id='2000000099')
        self.assertFalse(self.router.try_handle(replace(msg, session=other)))
        self.assertFalse(self.router.try_handle(say('闲聊文字')))
        self.assertEqual([], self.client.requests)
        self.assertTrue(self.router.try_handle(msg))
        self.assertFalse(self.router.try_handle(msg))
        self.assertEqual(1, len(self.client.requests))

    def test_expired_followup_is_not_a_request(self):
        with patch.object(image_service.time, 'monotonic', return_value=100):
            self.send('歌伊换装')
        with patch.object(image_service.time, 'monotonic', return_value=221):
            self.assertFalse(self.router.try_handle(replace(say('【图片】'), raw_text=self.attachment)))
        self.assertEqual([], self.client.requests)
        self.assertEqual(0, quota.used_this_week(self.runtime.store, UID, NOW))

    def test_direct_attachment_and_command_without_separator(self):
        self.send('歌伊换装' + self.attachment)
        req, = self.client.requests
        self.assertEqual(['character', 'outfit'], [r['type'] for r in req.references])
        self.assertEqual(png(), req.references[-1]['image'])
        body = build_body(req, 42)['parameters']
        self.assertEqual(
            ['character', 'costume'],
            [entry['caption']['base_caption'] for entry in body['director_reference_descriptions']],
        )
        self.assertEqual([0.0, 0.0], body['director_reference_secondary_strength_values'])
        llm, _ = self.runtime.gateway.requests[0]
        self.assertNotIn('【图片】', llm.messages[-1]['content'])
        self.assertNotIn('base64', llm.messages[-1]['content'])
        self.assertEqual(2, quota.used_this_week(self.runtime.store, UID, NOW))

    def test_adjacent_op_image_does_not_replace_scene(self):
        raw = '歌伊换装' + self.attachment.replace('CQ:', 'OP:') + '在湖边散步'
        self.send(raw)
        llm, _ = self.runtime.gateway.requests[0]
        self.assertIn('在湖边散步', llm.messages[-1]['content'])
        self.assertNotIn('【图片】', llm.messages[-1]['content'])

    def test_bad_or_multiple_never_falls_back_to_configured(self):
        with patch('newGeYi.imagegen.portraits.load_optional_reference', return_value=png()) as configured:
            self.assertIn('一次只能带一张', self.send('歌伊换装' + self.attachment * 2))
            self.assertIn('服装图没读到', self.send('歌伊换装[CQ:image,file=missing.image]'))
            self.assertIn('服装图没读到', self.send('歌伊换装[CQ:image,file=base64://Z2FyYmFnZQ==]'))
        configured.assert_not_called()
        self.assertEqual([], self.client.requests)
        self.assertEqual([], self.runtime.gateway.requests)
        self.assertEqual(0, quota.used_this_week(self.runtime.store, UID, NOW))

    def test_plain_url_is_never_used_as_attachment(self):
        with patch.object(self.runtime.images, '_fetch') as fetch:
            self.assertIn('请发一张', self.send('歌伊换装 https://example.invalid/garment.png'))
        fetch.assert_not_called()
        self.assertEqual(0, quota.used_this_week(self.runtime.store, UID, NOW))

    def test_direct_jpeg_without_treating_base64_slash_as_file_path(self):
        output = io.BytesIO()
        Image.new('RGB', (8, 8)).save(output, 'JPEG')
        garment = output.getvalue()
        encoded = base64.b64encode(garment).decode()
        self.assertTrue(encoded.startswith('/9'))
        self.send(f'歌伊换装[CQ:image,file=base64://{encoded}]')
        req, = self.client.requests
        self.assertEqual(garment, req.references[-1]['image'])

    def test_v45_has_no_download_or_generation(self):
        self.runtime.config['image_gen_model'] = MODEL_V45_FULL
        with patch.object(self.runtime.images, '_fetch') as fetch:
            self.assertIn('当前生图模型不支持', self.send('歌伊换装' + self.attachment))
        fetch.assert_not_called()
        self.assertEqual([], self.client.requests)
        self.assertEqual(0, quota.used_this_week(self.runtime.store, UID, NOW))
