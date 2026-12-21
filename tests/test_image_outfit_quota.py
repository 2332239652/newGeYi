"""显式换装的双额度事务与生图队列回归。"""

import base64
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from newGeYi.context.images import ImageContext
from newGeYi.imagegen import portraits, quota
from newGeYi.imagegen.client import NaiError
from newGeYi.presentation.renderer import op_codes_to_plain
from newGeYi.routing.commands import CommandRouter
from newGeYi.runtime import image_service
from newGeYi.storage.database import SQLiteStore
from newGeYi.tests.test_image_service import MASTER, NOW, UID, FakeClient, make_service, png, say


def with_garment(text='', **kw):
    raw = text + f'[CQ:image,file=base64://{base64.b64encode(png()).decode()}]'
    return replace(say(op_codes_to_plain(raw), **kw), raw_text=raw)


class OutfitQuotaTest(TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(folder)
        (root / 'standard.jpg').write_bytes(png())
        (root / 'garment.png').write_bytes(png())
        self.enterContext(patch.object(portraits, 'PORTRAIT_DIR', root))
        self.enterContext(patch.object(image_service.time, 'time', return_value=NOW))
        self.db = str(root / 'quota.sqlite3')
        self.store = SQLiteStore(self.db)
        self.addCleanup(self.store.close)

    def service(self, limit=4, **kwargs):
        svc, runtime, client = make_service(**kwargs, image_weekly_quota_tier1=limit,
                                            image_outfit_reference='garment.png')
        runtime.image_service = svc
        runtime.images = ImageContext(runtime.config)
        runtime.store = self.store
        return svc, runtime, client

    def test_two_units_are_atomic_on_distinct_connections(self):
        barrier = Barrier(2)

        def take():
            store = SQLiteStore(self.db)
            try:
                barrier.wait(timeout=5)
                return quota.reserve(store, UID, 3, NOW, units=2)
            finally:
                store.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: take(), range(2)))
        self.assertCountEqual([True, False], results)
        self.assertEqual(2, quota.used_this_week(self.store, UID, NOW))

    def test_old_day_cannot_overwrite_new_proactive_usage(self):
        tomorrow = NOW + 86400
        self.assertTrue(quota.reserve_proactive(self.store, UID, 1, NOW))
        self.assertTrue(quota.reserve_proactive(self.store, UID, 1, tomorrow))
        quota.release_proactive(self.store, UID, NOW)
        self.assertEqual(1, quota.proactive_used(self.store, UID, tomorrow))
        self.assertFalse(quota.reserve_proactive(self.store, UID, 1, NOW))
        self.assertFalse(quota.reserve_proactive(self.store, UID, 1, tomorrow))

    def test_old_week_refund_keeps_new_week_usage(self):
        new_week = NOW + 86400
        self.assertTrue(quota.reserve(self.store, UID, 40, NOW, units=2))
        self.assertTrue(quota.reserve(self.store, UID, 40, new_week))
        quota.release(self.store, UID, NOW, units=2)
        self.assertEqual(1, quota.used_this_week(self.store, UID, new_week))

    def test_insufficient_does_not_queue_and_ack_has_correct_remainder(self):
        svc, runtime, client = self.service(limit=4, sync=False)
        self.assertTrue(quota.reserve(self.store, UID, 4, NOW))
        router = CommandRouter(runtime)
        self.assertTrue(router.try_handle(with_garment('歌伊换装')))
        self.assertIn('这周还剩 1 张', runtime.replies[-1])
        self.assertEqual(3, quota.used_this_week(self.store, UID, NOW))
        svc._finish(svc._executor.jobs[0][1][0], refund=False)
        svc._last_at.clear()
        self.assertTrue(router.try_handle(with_garment('歌伊换装')))
        self.assertIn('剩余次数不足', runtime.replies[-1])
        self.assertEqual(1, len(svc._executor.jobs))
        self.assertEqual([], runtime.gateway.requests)
        self.assertEqual([], client.requests)

    def test_provider_failure_refunds_two_without_touching_existing_unit(self):
        svc, _, _ = self.service(client=FakeClient(error=NaiError('fixture error')))
        self.assertTrue(quota.reserve(self.store, UID, 4, NOW))
        svc.request(with_garment(), '', change_outfit=True)
        self.assertEqual(1, quota.used_this_week(self.store, UID, NOW))

    def test_qq_rejection_refunds_both_units_and_notifies_once(self):
        svc, runtime, client = self.service()
        runtime.reply = lambda _, text: (
            runtime.replies.append(text) or SimpleNamespace(accepted='[CQ:image,' not in text, error='fixture')
        )
        svc.request(with_garment(), '', change_outfit=True)
        self.assertEqual(0, quota.used_this_week(self.store, UID, NOW))
        self.assertEqual(1, len(client.requests))
        self.assertEqual(2, len(runtime.replies))
        self.assertIn('没发出去，次数没扣', runtime.replies[-1])
        self.assertEqual([], runtime.tracked)

    def test_maintainer_remains_unlimited_with_normal_accounting(self):
        svc, _, _ = self.service(limit=1)
        ack = svc.request(with_garment(uid=MASTER), '', change_outfit=True)
        self.assertNotIn('还剩', ack)
        self.assertEqual(2, quota.used_this_week(self.store, MASTER, NOW))
