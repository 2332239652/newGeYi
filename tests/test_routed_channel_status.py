from __future__ import annotations

import unittest
from types import SimpleNamespace

from newGeYi.routing.commands import CommandRouter


class _Lane:
    def __init__(self, text):
        self.text = text
        self.switched = []

    def status_text(self):
        return self.text

    def switch_to(self, value):
        self.switched.append(value)
        return 'switched ' + value


class RoutedChannelStatusTests(unittest.TestCase):
    def test_status_separates_foreground_and_background(self):
        front, back = _Lane('1. 前台渠道'), _Lane('1. 后台模型')
        router = CommandRouter(SimpleNamespace(gateway=SimpleNamespace(
            foreground=front, background=back,
        )))
        text = router._cmd_channels(None)
        self.assertLess(text.index('【前台对话渠道】'), text.index('【后台任务渠道】'))
        self.assertLess(text.index('1. 前台渠道'), text.index('1. 后台模型'))

    def test_switch_channel_uses_foreground_facade(self):
        front, back = _Lane('front'), _Lane('back')
        facade = SimpleNamespace(foreground=front, background=back,
                                 switch_to=lambda value: front.switch_to(value))
        router = CommandRouter(SimpleNamespace(gateway=facade))
        self.assertEqual(router._cmd_switch_channel(None, '2'), 'switched 2')
        self.assertEqual(front.switched, ['2'])
        self.assertEqual(back.switched, [])

    def test_legacy_gateway_status_is_preserved(self):
        legacy = SimpleNamespace(status_text=lambda: 'legacy status')
        router = CommandRouter(SimpleNamespace(gateway=legacy))
        self.assertEqual(router._cmd_channels(None), 'legacy status')


if __name__ == '__main__':
    unittest.main()
