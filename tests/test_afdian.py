import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault('GEYI_DATA_DIR', tempfile.mkdtemp(prefix='geyi_afdian_'))

from newGeYi.runtime import afdian  # noqa: E402


def order(number, product=0, status=2):
    return {'out_trade_no': str(number), 'product_type': product, 'status': status,
                'remark': '[OP:at,id=all]\n[CQ:image,file=x]', 'total_amount': '5.00'}


class AfdianTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.notify = Mock(return_value=True)
        self.worker = self.create()

    def create(self):
        worker = afdian.Afdian(self.root, 'creator', 'example', self.notify)
        worker.stopped.wait = Mock(return_value=False)
        return worker

    @patch.object(afdian, 'query')
    def test_baseline_restart_and_pages(self, query):
        query.side_effect = [([order(1)], 3), ([order(4, 1), order(3, status=0)], 3),
                             ([order(2), order(1)], 3), ([order(4, 1)], 3)]
        self.worker.poll()
        self.notify.assert_not_called()
        self.create().poll()
        self.create().poll()
        self.notify.assert_called_once()
        text = self.notify.call_args.args[0]
        self.assertIn('订单号：2', text)
        self.assertNotIn('[', text)
        self.assertNotIn('remark', self.worker.path.read_text())

    @patch.object(afdian, 'query')
    def test_retry(self, query):
        query.side_effect = [([], 0), OSError(), ([order(2), order(1)], 1), ([order(2), order(1)], 1)]
        self.worker.poll()
        with self.assertRaises(OSError):
            self.worker.poll()
        self.notify.side_effect = [True, False, True]
        self.worker.poll()
        self.assertEqual(json.loads(self.worker.path.read_text()), ['1'])
        self.create().poll()
        self.assertEqual(json.loads(self.worker.path.read_text()), ['1', '2'])

    @patch.object(afdian.requests, 'post')
    def test_query(self, post):
        post.return_value.json.return_value = {'ec': 200, 'data': {'list': [], 'total_page': 0}}
        self.assertEqual(afdian.query('creator', 'example', 1), ([], 0))
        payload = post.call_args.kwargs['json']
        self.assertNotIn('example', str(payload))
        self.assertEqual(payload['params'], '{"page":1}')
        self.assertFalse(post.call_args.kwargs['allow_redirects'])

    def test_off_by_default(self):
        with patch.object(afdian.config, 'get_state_dir', return_value=self.root):
            self.assertIsNone(afdian.start(self.notify))
