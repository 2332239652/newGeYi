"""离线覆盖用户画风设置和有数量的生图指令。"""

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from newGeYi.routing.commands import CommandRouter
from newGeYi.storage.database import SQLiteStore
from newGeYi.tests.test_image_service import NOW, UID, make_service, say


class ImageStyleCommandTest(unittest.TestCase):
    def setUp(self):
        self.service, self.runtime, self.client = make_service(
            sync=False, image_artist='artist:fixture-default', image_user_cooldown_seconds=0,
        )
        self.runtime.image_service = self.service
        self.router = CommandRouter(self.runtime)

    def command(self, content, **context):
        self.assertTrue(self.router.try_handle(say(content, **context)))
        return self.runtime.replies[-1]

    def job(self):
        self.assertEqual(1, len(self.service._executor.jobs), self.runtime.replies)
        job = self.service._executor.jobs.pop()[1][0]
        self.service._finish(job, refund=True)
        return job

    def test_scene_counts_are_not_style_numbers(self):
        for scene in ('2 只猫围着歌伊', '4 只猫围着歌伊', '12 只猫围着歌伊', '２ 只猫围着歌伊'):
            with self.subTest(scene=scene):
                self.command('歌伊画图 ' + scene)
                job = self.job()
                self.assertEqual((scene, ''), (job['request'], job['style']))

    def test_personal_style_is_private_and_persistent(self):
        with tempfile.TemporaryDirectory() as folder:
            db_path = str(Path(folder) / 'style.sqlite3')
            store = SQLiteStore(db_path)
            try:
                self.runtime.store = store
                self.assertIn('跟随全局默认', self.command('歌伊画风'))
                self.assertIn('图鉴 09', self.command('歌伊画风２', group=True))
                self.assertIn('跟随全局默认', self.command('歌伊画风状态', uid='1000000100'))
                self.assertIn('请选择 1–7', self.command('歌伊画风 8'))
                self.assertFalse(self.router.try_handle(replace(say('歌伊画风 1'), sender_is_bot=True)))
                self.assertEqual([], self.client.requests)
                self.assertEqual([], self.service._executor.jobs)
            finally:
                store.close()
            store = SQLiteStore(db_path)
            try:
                self.runtime.store = store
                self.assertIn('图鉴 09', self.command('歌伊画风状态'))
                self.command('歌伊自拍')
                self.assertEqual('2', self.job()['style'])
                self.assertIn('恢复全局默认', self.command('歌伊画风重置'))
                self.command('歌伊自拍')
                self.assertEqual('', self.job()['style'])
                self.assertEqual('artist:fixture-default', self.runtime.config['image_artist'])
            finally:
                store.close()

    def test_one_shot_wins_over_default_without_changing_it(self):
        self.command('歌伊画风 3')
        for text, num, scene in (
            ('歌伊自拍1', '1', None),
            ('歌伊画图 2 在窗边喝茶', '2', '在窗边喝茶'),
            ('歌伊画图 画风２ 2 只猫围着歌伊', '2', '2 只猫围着歌伊'),
            ('歌伊画图 4 只猫围着歌伊', '3', '4 只猫围着歌伊'),
        ):
            with self.subTest(text=text):
                self.command(text)
                job = self.job()
                self.assertEqual(num, job['style'])
                if scene is not None:
                    self.assertEqual(scene, job['request'])
        self.assertIn('社区 A', self.command('歌伊画风'))
        self.assertIn('请选择 1–7', self.command('歌伊画图 画风8 在窗边喝茶'))
        self.assertEqual([], self.service._executor.jobs)

    def test_community_a_keeps_the_exact_selected_artist_tags(self):
        from newGeYi.imagegen.styles import STYLE_PRESETS

        self.assertEqual(
            '[[[artist:dishwasher1910]]], {{yd_(orange_maru)}}, [artist:ciloranko], '
            '[artist:sho_(sho_lwlw)], [ningen mame], year 2024',
            STYLE_PRESETS['3'],
        )

    def test_proactive_picture_keeps_global_default(self):
        self.runtime.config.update(image_proactive_enabled=True, image_proactive_chance=1.0)
        self.command('歌伊画风 2')
        self.assertTrue(self.service.maybe_proactive(say(''), '你好', 4, now=NOW))
        job = self.job()
        self.assertEqual(UID, job['uid'])
        self.assertEqual('proactive', job['mode'])
        self.assertNotIn('style', job)
