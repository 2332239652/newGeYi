"""只发一次投递失败提醒，不重跑生成，不写成功记忆。"""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from newGeYi.imagegen import quota
from newGeYi.runtime import image_service
from newGeYi.tests.test_image_service import NOW, UID, make_msg, make_service


class ImageDeliveryWarningTest(unittest.TestCase):
    def setUp(self):
        self.service, self.runtime, self.client = make_service(
            image_proactive_enabled=True, image_proactive_chance=1.0,
        )
        self.runtime.reply = self.reject_picture

    def reject_picture(self, msg, text):
        self.runtime.replies.append(text)
        rejected = '[CQ:image,' in text
        return SimpleNamespace(accepted=not rejected, error='mock rejected' if rejected else '')

    def test_manual_rejection_notifies_once_refunds_and_does_not_retry(self):
        for group in (False, True):
            with self.subTest(group=group):
                with patch.object(image_service.time, 'time', return_value=NOW):
                    ack = self.service.request(make_msg(group=group), '')
                self.assertTrue(ack)
                self.assertEqual(2, len(self.runtime.replies))
                picture, notice = self.runtime.replies
                self.assertIn('[CQ:image,', picture)
                self.assertIn('这张图没发出去，次数没扣', notice)
                self.assertNotIn('[CQ:image,', notice)
                self.assertEqual(group, '[CQ:at,' in notice)
                self.assertEqual(1, len(self.client.requests))
                self.assertEqual([], self.runtime.tracked)
                self.assertEqual(0, quota.used_this_week(self.runtime.store, UID, NOW))
                self.runtime.replies.clear()
                self.client.requests.clear()
                self.service._last_at.clear()

    def test_proactive_rejection_stays_silent_and_refunds(self):
        self.assertTrue(self.service.maybe_proactive(make_msg(), '你好', 3, now=NOW))
        self.assertEqual(1, len(self.client.requests))
        self.assertEqual(1, len(self.runtime.replies))
        self.assertIn('[CQ:image,', self.runtime.replies[0])
        self.assertEqual([], self.runtime.tracked)
        self.assertEqual(0, quota.proactive_used(self.runtime.store, UID, NOW))
