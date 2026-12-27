import os
import tempfile
import threading
import unittest

os.environ.setdefault('GEYI_DATA_DIR', tempfile.mkdtemp(prefix='geyi_slots_'))

from newGeYi.providers.lane_slots import LaneSlots


class SlotsTests(unittest.TestCase):
    def order(self, clock, older):
        lane = LaneSlots(1, clock=lambda: clock[0])
        self.assertTrue(lane.acquire())
        self.assertFalse(lane.acquire(timeout=0))
        self.assertEqual(lane.snapshot()['waiting'], 0)
        order = []

        def work(kind):
            if lane.acquire(kind=kind, timeout=600):
                order.append(kind)
                lane.release()

        workers = []
        try:
            for i, kind in enumerate(('memory_curate', 'scene', 'gate')):
                if i == 1 and older:
                    clock[0] += 121
                worker = threading.Thread(target=work, args=(kind,), daemon=True)
                worker.start()
                workers.append(worker)
                with lane._condition:
                    self.assertTrue(lane._condition.wait_for(lambda i=i: len(lane._pending) == i + 1, timeout=2))
        finally:
            lane.release()
        for w in workers:
            w.join(2)
        self.assertEqual(lane.snapshot()['active'], 0)
        return order

    def test_priority_when_busy(self):
        self.assertEqual(self.order([0], False), ['gate', 'scene', 'memory_curate'])

    def test_oldest_cannot_starve(self):
        self.assertEqual(self.order([0], True), ['memory_curate', 'gate', 'scene'])
