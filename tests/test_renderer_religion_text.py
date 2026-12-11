# -*- encoding: utf-8 -*-
"""普通角色扮演文本在渲染层原样通过；其它回复审计照旧生效。"""

from __future__ import annotations

import os
import tempfile
import unittest

os.environ.setdefault('GEYI_DATA_DIR', tempfile.mkdtemp(prefix='geyi_religion_text_tests_'))

from newGeYi.models import IncomingMessage, SessionKey  # noqa: E402
from newGeYi.presentation.renderer import Renderer  # noqa: E402

SESSION = SessionKey(bot_hash='hash', platform='qq', sdk='onebot',
                     session_type='group', host_id='-', target_id='2000000001')

SELF_TITLE = '本大主教今天要巡视街区，晚点再来找你们'


def fake_msg() -> IncomingMessage:
    return IncomingMessage(
        session=SESSION, message_id='1', sender_id='1000000001', sender_name='小特派员',
        text='今晚赏我块蛋糕吧', raw_text='', is_group=True, mentioned_bot=False,
        event=None, proc=None, arrival_seq=1, sender_is_bot=False,
    )


def render(text: str, config=None):
    return Renderer(config or {}).render(text, fake_msg())


class TitlePassthroughTest(unittest.TestCase):
    def test_self_title_kept(self):
        reply = render(SELF_TITLE)
        self.assertIsNotNone(reply)
        self.assertEqual(SELF_TITLE, reply.text)

    def test_address_title_kept(self):
        reply = render('大主教大人晚安啦')
        self.assertIsNotNone(reply)
        self.assertIn('大主教大人', reply.text)

    def test_legacy_switch_has_no_effect(self):
        legacy = render(SELF_TITLE, {'religion_guard_enabled': True})
        self.assertIsNotNone(legacy)
        self.assertEqual(SELF_TITLE, legacy.text)


class WorldviewKeptTest(unittest.TestCase):
    def test_church_vocabulary_survives(self):
        for text in ('我在清泉镇的教会当修女，每天清晨要祈祷，',
                     '礼拜堂的彩绘玻璃是我擦的，',
                     '治愈粒子和净化术都会一点，圣职也算干过'):
            reply = render(text)
            self.assertIsNotNone(reply, text)
            self.assertEqual(text, reply.text)

    def test_plain_text_unchanged(self):
        reply = render('今天天气真好呀，要不要去泉边走走')
        self.assertIsNotNone(reply)
        self.assertEqual('今天天气真好呀，要不要去泉边走走', reply.text)


class OtherSafetyStillWorksTest(unittest.TestCase):
    def test_audit_still_drops_local_path(self):
        self.assertIsNone(render('文件在 C:\\Users\\admin\\secret.txt 里。'))

    def test_ordinary_reply_not_dropped(self):
        self.assertIsNotNone(render(SELF_TITLE))


if __name__ == '__main__':
    unittest.main()
