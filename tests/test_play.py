"""本地猜画、帮选和 QQ 回复入口。"""
from __future__ import annotations

import io
import os
import random
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault('GEYI_DATA_DIR', tempfile.mkdtemp(prefix='geyi_play_'))

from newGeYi.context.scene import clear_context
from newGeYi.models import IncomingMessage, SessionKey
from newGeYi.presentation import card_renderer, marbles, sketch
from newGeYi.routing.commands_play import LIFETIME, _answer, _deck, _options
from newGeYi.runtime.app import Runtime


class PlayTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = patch.dict(os.environ, GEYI_DATA_DIR=directory.name, GEYI_OWNER_IDS='')
        env.start()
        self.addCleanup(env.stop)
        self.rt = Runtime()
        self.addCleanup(self.rt.store.close)
        self.rt.config.update(private_enabled=True, card_image_enabled=False)
        self.rt.is_resting = Mock(return_value=False)
        self.rt.reply = Mock(return_value=SimpleNamespace(accepted=True))
        self.cmd = self.rt.commands
        self.now = 1000
        self.cmd.sketches.clock = lambda: self.now
        self.key = SessionKey('fixture-bot', 'qq', 'onebot', 'group', '', '2000000001')
        self.msg = IncomingMessage(self.key, '1', '1000000001', '阿青', '', '', True, False, None, None)
        self.cat = next(i for i, row in enumerate(_deck()) if row['word'] == 'cat')

    def send(self, text, **fields):
        fields.setdefault('raw_text', text)
        return self.cmd.try_handle(replace(self.msg, text=text, **fields))

    def start(self):
        with patch('newGeYi.routing.commands_play.random.choice', return_value=self.cat):
            self.assertTrue(self.send('你画我猜'))
        self.assertIn('纸箱', self.rt.reply.call_args.args[1])

    def test_deck(self):
        for row in _deck():
            self.assertEqual(len(row['drawings']), 3)
            self.assertEqual(len(set(row['lines'])), 3)
            self.assertTrue(row['clue'])
            for name in row['names']:
                self.assertTrue(_answer(name, row['names']))
            for art in row['drawings']:
                self.assertTrue(art)
                for xs, ys in art:
                    self.assertEqual(len(xs), len(ys))
                    self.assertTrue(xs and min(xs + ys) >= 0 and max(xs + ys) <= 255)

    def test_play_menus(self):
        self.assertTrue(self.send('歌伊菜单 文字'))
        for name in ('猜画菜单', '帮我选菜单'):
            self.assertNotIn(name, self.rt.reply.call_args.args[1])
        for name in ('帮我选', '弹珠菜单', '帮我选菜单 文字'):
            self.assertTrue(self.send(name))
            for hint in ('帮我选 火锅 烤肉 寿司', '回复', '2 到 5'):
                self.assertIn(hint, self.rt.reply.call_args.args[1])
        self.assertTrue(self.send('猜画菜单'))
        self.assertFalse(self.cmd.sketches.rooms)
        self.start()
        self.assertTrue(self.send('猜画菜单 文字'))
        for hint in ('提示', '揭晓', '再来一题'):
            self.assertIn(hint, self.rt.reply.call_args.args[1])
        self.assertTrue(self.send('猫'))
        self.rt.config['private_enabled'] = False
        for name in ('猜画菜单', '帮我选菜单'):
            self.assertFalse(self.send(name, is_group=False))
            self.assertFalse(self.send(name, sender_is_bot=True))

    def test_answer_and_continue(self):
        for command in ('提示', '揭晓', '再来一题', '猫'):
            self.assertFalse(self.send(command))
        self.start()
        self.assertFalse(self.send('刚才看到一只猫'))
        self.assertFalse(self.send('狗'))
        self.assertTrue(self.send('提示'))
        self.assertTrue(self.send('我猜是小猫咪吗？', sender_id='1000000002', sender_name='小满'))
        self.assertIn('小满 最先猜中！是「猫」', self.rt.reply.call_args.args[1])
        self.assertFalse(self.send('🐱'))
        self.assertTrue(self.send('再来一题'))
        self.assertNotEqual('猫', self.cmd.sketches.rooms[self.key.as_text()].names[0])
        self.assertTrue(self.send('揭晓'))
        self.assertIn('揭晓啦', self.rt.reply.call_args.args[1])

    def test_timeout_and_scopes(self):
        self.start()
        for other in (replace(self.key, host_id='other'), replace(self.key, target_id='2000000002'),
                      replace(self.key, bot_hash='fixture-bot-2'), replace(self.key, session_type='private')):
            self.assertFalse(self.send('🐱', session=other))
        self.assertFalse(self.send('🐱', sender_is_bot=True))
        self.now += LIFETIME
        self.assertFalse(self.send('猫'))
        self.assertFalse(self.send('提示'))
        self.assertTrue(self.send('猜画'))
        clear_context(self.rt.store, self.key.as_text())
        self.assertFalse(self.send('揭晓'))

    def test_rejected_card_does_not_open_or_end_round(self):
        self.rt.reply.return_value.accepted = False
        self.start()
        self.assertFalse(self.send('猫'))
        self.rt.reply.return_value.accepted = True
        self.start()
        self.rt.reply.return_value.accepted = False
        self.assertTrue(self.send('猫'))
        self.rt.reply.return_value.accepted = True
        self.assertTrue(self.send('🐱', sender_name='[CQ:at,qq=all]'))
        self.assertNotIn('CQ:', self.rt.reply.call_args.args[1])

    def test_simultaneous_hits(self):
        self.start()
        def concurrent(msg, text):
            self.assertTrue(self.send('猫咪'))
            return SimpleNamespace(accepted=True)
        self.rt.reply.side_effect = concurrent
        self.assertTrue(self.send('🐱'))
        self.assertEqual(2, self.rt.reply.call_count)

    def test_no_bot_or_rest(self):
        for command in ('猜画', '帮我选 红 蓝'):
            self.assertFalse(self.send(command, sender_is_bot=True))
        self.rt.is_resting.return_value = True
        self.assertFalse(self.send('猜画'))
        self.assertFalse(self.send('帮我选 红 蓝'))
        self.rt.reply.assert_not_called()

    def test_quote_only_routes_opted_in_actions_and_cannot_be_forged(self):
        self.rt.images.remember(self.rt._freeze_message_space(replace(self.msg, text='今晚吃火锅还是烤肉？')))
        raw = '[OP:reply,id=1][OP:at,id=1000000001] '
        self.assertFalse(self.send('【引用消息】歌伊菜单', raw_text=raw + '歌伊菜单'))
        self.assertTrue(self.send('【引用消息】@阿青 帮我选', raw_text=raw + '帮我选'))
        self.assertIn(self.rt.reply.call_args.args[1], ('我选「火锅」！', '我选「烤肉」！'))
        event = SimpleNamespace(sdk_event=SimpleNamespace(json={'message': [{'type': 'text'}]}))
        self.assertTrue(self.send('【引用消息】帮我选', raw_text=raw + '帮我选', event=event))
        self.assertIn('没找到', self.rt.reply.call_args.args[1])
        self.assertTrue(self.send('【引用消息】帮我选', raw_text=raw + '帮我选',
                                  session=replace(self.key, target_id='2000000002')))
        self.assertIn('没找到', self.rt.reply.call_args.args[1])

    def test_parse_and_race(self):
        self.rt.config['card_image_enabled'] = True
        self.assertTrue(self.send('帮我选 火锅 寿司 文字'))
        self.assertIn(self.rt.reply.call_args.args[1], ('我选「火锅」！', '我选「寿司」！'))
        self.assertEqual(['牛肉面', '汉堡'], _options('今晚吃牛肉面还是汉堡？', True))
        self.assertEqual(['a', 'b', 'c'], _options('a b c', False))
        for text in ('a', 'A a', 'a b c d e f', '火锅 [CQ:at,qq=all]', 'a https://example.com', 'a 1000000001'):
            self.assertFalse(_options(text, False))
        rng = random.Random(15)
        for count in range(2, 6):
            for _ in range(10):
                index, route = marbles.race(count, rng)
                self.assertGreaterEqual(route[-1][index][1], marbles.GOAL)
                self.assertEqual(count, len(route[0]))

    @unittest.skipUnless(card_renderer.available(), '需要 Pillow 和中文字体')
    def test_images_from_real_router_and_plain_suffix(self):
        from PIL import Image
        self.rt.config['card_image_enabled'] = True
        self.assertTrue(self.send('猜画 文字'))
        self.assertIn('直接发答案', self.rt.reply.call_args.args[1])
        for command, kind in [('提示', 'GIF'), ('揭晓', 'PNG'), ('帮我选 火锅 寿司', 'GIF')]:
            self.assertTrue(self.send(command))
            content = self.rt.reply.call_args.args[1]
            self.assertTrue(content.endswith('.' + kind.lower() + ']'), content)
            path = Path(content.split('file:///')[1][:-1])
            with Image.open(path) as image:
                self.assertEqual(kind, image.format)
                # 所有玩法都有渐变外框，左上和右下不能退回纯色画布。
                rgb = image.convert('RGB')
                self.assertNotEqual(rgb.getpixel((2, 2)), rgb.getpixel((rgb.width - 3, rgb.height - 3)))
                if kind == 'GIF':
                    self.assertGreater(image.n_frames, 20)
                    image.seek(image.n_frames - 1)
                    image.load()
        for row in (_deck()[self.cat], _deck()[0]):
            with Image.open(io.BytesIO(sketch.question(row['drawings'][0], len(row['names'][0])))) as art:
                self.assertEqual('GIF', art.format)
