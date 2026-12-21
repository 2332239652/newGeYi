"""Regression coverage for multimodal request reservations."""
import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault('GEYI_DATA_DIR', tempfile.mkdtemp(prefix='geyi_request_meter_'))

from newGeYi.storage.safety import Safety

KEY = 'fixture-bot:qq:onebot:group:-:2000000001'


def body_with(block):
    return {'messages': [{'role': 'user', 'content': [block]}], 'max_tokens': 128}


class RequestMeterTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name) / 'newGeYi'
        folder.mkdir()
        self.safety = Safety(folder)
        self.safety.change('2000000001', 'allow')

    def test_openai_image_encoding_is_not_charged_as_text(self):
        body = body_with({'type': 'image_url',
                          'image_url': {'url': 'data:image/png;base64,' + 'A' * 160_000}})
        self.assertTrue(self.safety.reserve(KEY, 'passive', 'fixture', body))
        self.assertGreater(len(body['messages'][0]['content'][0]['image_url']['url']), 160_000)

    def test_anthropic_image_encoding_is_not_charged_as_text(self):
        body = body_with({'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/jpeg',
                                                      'data': 'A' * 160_000}})
        self.assertTrue(self.safety.reserve(KEY, 'passive', 'fixture', body))

    def test_text_cannot_look_like_an_image_to_avoid_limit(self):
        body = body_with({'type': 'text', 'text': 'data:image/png;base64,' + 'A' * 160_000})
        denial = []
        self.assertFalse(self.safety.reserve(KEY, 'passive', 'fixture', body, denial=denial))
        self.assertEqual(denial, ['单次过长'])

    def test_images_have_separate_payload_limit(self):
        body = body_with({'type': 'image_url',
                          'image_url': {'url': 'data:image/png;base64,' + 'A' * (16 * 1024 * 1024 + 4)}})
        denial = []
        self.assertFalse(self.safety.reserve(KEY, 'passive', 'fixture', body, denial=denial))
        self.assertEqual(denial, ['单次图片过大'])

    def test_images_still_reserve_tokens_in_addition_to_text(self):
        self.safety.change('request_tokens', 1000)
        body = body_with({'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,AAAA'}})
        denial = []
        self.assertFalse(self.safety.reserve(KEY, 'passive', 'fixture', body, denial=denial))
        self.assertEqual(denial, ['单次过长'])
