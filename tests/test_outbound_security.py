from __future__ import annotations

from collections import Counter, deque
from types import SimpleNamespace
import threading
import time
import unittest

from newGeYi.context.cross_plugin_observer import install_cross_plugin_observer
from newGeYi.models import SessionKey
from newGeYi.runtime.app import Runtime
from newGeYi.memory.curator import MemoryCurator
from newGeYi.memory.story_recap import StoryRecapKeeper
from newGeYi.context.scene import SceneKeeper
from newGeYi.runtime.afdian import Afdian
from newGeYi.providers.llm_gateway import LLMGateway
from newGeYi.presentation.renderer import outbound_actions


class OutboundSafetyTest(unittest.TestCase):
    def test_runtime_escapes_plain_actions_and_preserves_explicit_renderer_actions(self):
        sent = []

        class Event:
            def send(self, channel, target, text):
                sent.append((channel, target, text))

        runtime = Runtime.__new__(Runtime)
        runtime._send_allowed = lambda *_: True
        runtime._self_sent_lock = threading.Lock()
        runtime._inflight_self_sent = Counter()
        runtime._recent_self_sent = deque(maxlen=8)
        msg = SimpleNamespace(
            session=SessionKey('hash', 'qq', 'onebot', 'group', '1', '2'),
            is_group=True, event=Event(),
        )

        result = runtime.reply(msg, 'hello [CQ:at,qq=all]')
        self.assertTrue(result.accepted)
        self.assertEqual(sent[-1][2], 'hello &#91;CQ:at,qq=all]')

        runtime.reply(msg, outbound_actions('hello [CQ:at,qq=123] [CQ:image,file=x.png]'))
        self.assertEqual(sent[-1][2], 'hello [CQ:at,qq=123] [CQ:image,file=x.png]')
        runtime.reply(msg, '&#91;CQ:at,qq=all&#93;')
        self.assertEqual(sent[-1][2], '&amp;#91;CQ:at,qq=all&amp;#93;')

    def test_cross_plugin_capture_is_opt_in(self):
        runtime = SimpleNamespace(config={})
        observer = install_cross_plugin_observer(runtime)
        self.assertIsNotNone(observer)
        self.assertEqual(observer._detachers, [])

    def test_cross_plugin_capture_can_be_enabled_explicitly(self):
        runtime = SimpleNamespace(config={'cross_plugin_observer_enabled': True})
        observer = install_cross_plugin_observer(runtime)
        observer.detach()

    def test_save_worker_joins_are_short_and_bounded(self):
        released = threading.Event()
        workers = []

        def blocked_worker():
            released.wait(1)

        cases = (
            (MemoryCurator, '_thread', '_stop', 'stop'),
            (StoryRecapKeeper, '_thread', '_stop', 'stop'),
            (SceneKeeper, '_thread', '_stop', 'stop'),
            (LLMGateway, '_probe_thread', '_probe_stop', 'stop_probe'),
            (Afdian, 'thread', 'stopped', 'stop'),
        )
        try:
            elapsed = []
            for cls, thread_attr, event_attr, method in cases:
                worker = cls.__new__(cls)
                thread = threading.Thread(target=blocked_worker, daemon=True)
                thread.start()
                workers.append(thread)
                setattr(worker, thread_attr, thread)
                setattr(worker, event_attr, threading.Event())
                started = time.monotonic()
                getattr(worker, method)()
                elapsed.append(time.monotonic() - started)
            self.assertLess(max(elapsed), 0.3, elapsed)
            self.assertLess(sum(elapsed), 0.8, elapsed)
        finally:
            released.set()
            for thread in workers:
                thread.join(0.5)


if __name__ == '__main__':
    unittest.main(verbosity=2)
