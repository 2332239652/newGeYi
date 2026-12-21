# -*- encoding: utf-8 -*-
"""质量护栏工具（tools/ratchet.py、tools/docs_index.py）自己的测试：离线、全在临时目录里。

护栏本身出 bug 比没有护栏更糟（会误报挡住所有人，或漏报让屎山继续长），所以把关键判定钉在这里。
这些工具只在内部仓库里（公开导出不含它们），公开环境下整个模块跳过。
"""

from __future__ import annotations

import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault('GEYI_DATA_DIR', tempfile.mkdtemp(prefix='geyi_guard_tests_'))

TOOLS = Path(__file__).resolve().parent.parent / 'tools'
if not (TOOLS / 'ratchet.py').is_file() or not (TOOLS / 'docs_index.py').is_file():
    raise unittest.SkipTest('护栏工具不在公开仓库里')
sys.path.insert(0, str(TOOLS))
ratchet = importlib.import_module('ratchet')
docs_index = importlib.import_module('docs_index')


def empty_metrics(**over):
    base = {'file_lines': {}, 'func_lines': {}, 'import_edges': [], 'ruff': {}}
    base.update(over)
    return base


class CheckSummaryTest(unittest.TestCase):
    def check_result(self, output):
        check = importlib.import_module('check')
        proc = SimpleNamespace(stdout='', stderr=output, returncode=0)
        with patch.object(check.subprocess, 'run', return_value=proc), patch('builtins.print') as report:
            problems = check.check_tests(SimpleNamespace(pattern='test_fixture*.py'))
        return problems, str(report.call_args_list)

    def test_no_matching_tests_cannot_pass(self):
        self.assertTrue(self.check_result('Ran 0 tests in 0.000s\n\nOK')[0])
        self.assertTrue(self.check_result('')[0])

    def test_summary_keeps_skip_count(self):
        problems, output = self.check_result('Ran 3 tests in 0.010s\n\nOK (skipped=1)')
        self.assertFalse(problems)
        self.assertIn('skipped=1', output)
        self.assertFalse(self.check_result('Ran 1 test in 0.001s\n\nOK')[0])


class RatchetCompareTest(unittest.TestCase):
    def test_old_file_may_not_grow_but_may_stay(self):
        baseline = empty_metrics(file_lines={'a.py': 1000})
        bad, _ = ratchet.compare(empty_metrics(file_lines={'a.py': 1000}), baseline)
        self.assertEqual([], bad)
        bad, _ = ratchet.compare(empty_metrics(file_lines={'a.py': 1001}), baseline)
        self.assertEqual(1, len(bad))
        self.assertIn('不许继续变长', bad[0])

    def test_new_file_over_limit_fails_and_tests_get_a_looser_limit(self):
        bad, _ = ratchet.compare(empty_metrics(file_lines={'new.py': ratchet.FILE_LIMIT + 1}), empty_metrics())
        self.assertEqual(1, len(bad))
        # tests/ 目录的上限更宽：这个行数放在 tests/ 下仍然超限，才会被报
        bad, _ = ratchet.compare(empty_metrics(file_lines={'tests/t.py': ratchet.TEST_FILE_LIMIT + 1}), empty_metrics())
        self.assertEqual(1, len(bad))

    def test_function_budget(self):
        baseline = empty_metrics(func_lines={'a.py::f': 200})
        bad, _ = ratchet.compare(empty_metrics(func_lines={'a.py::f': 201}), baseline)
        self.assertEqual(1, len(bad))
        bad, _ = ratchet.compare(empty_metrics(func_lines={'b.py::g': ratchet.FUNC_LIMIT + 1}), baseline)
        self.assertEqual(1, len(bad))

    def test_new_import_edge_fails_known_edge_passes(self):
        baseline = empty_metrics(import_edges=['routing->runtime'])
        bad, _ = ratchet.compare(empty_metrics(import_edges=['routing->runtime']), baseline)
        self.assertEqual([], bad)
        bad, _ = ratchet.compare(empty_metrics(import_edges=['routing->runtime', 'storage->routing']), baseline)
        self.assertEqual(1, len(bad))
        self.assertIn('storage->routing', bad[0])

    def test_ruff_counts_ratchet_per_file_and_rule(self):
        baseline = empty_metrics(ruff={'a.py': {'E501': 3}})
        bad, _ = ratchet.compare(empty_metrics(ruff={'a.py': {'E501': 3}}), baseline)
        self.assertEqual([], bad)
        bad, _ = ratchet.compare(empty_metrics(ruff={'a.py': {'E501': 4}}), baseline)
        self.assertEqual(1, len(bad))
        bad, _ = ratchet.compare(empty_metrics(ruff={'a.py': {'E501': 3, 'F401': 1}}), baseline)
        self.assertEqual(1, len(bad))                                   # 同一文件新增规则也算恶化
        bad, _ = ratchet.compare(empty_metrics(ruff={'new.py': {'B904': 1}}), baseline)
        self.assertEqual(1, len(bad))                                   # 新文件必须零违规

    def test_missing_ruff_skips_only_the_ruff_part(self):
        current = empty_metrics(ruff=None, file_lines={'a.py': 5000})
        bad, _ = ratchet.compare(current, empty_metrics(file_lines={'a.py': 5000}, ruff={'a.py': {'E501': 3}}))
        self.assertEqual([], bad)

    def test_improvement_is_reported_as_tightenable(self):
        baseline = empty_metrics(file_lines={'a.py': 1000}, import_edges=['a->b'])
        bad, better = ratchet.compare(empty_metrics(file_lines={'a.py': 900}), baseline)
        self.assertEqual([], bad)
        self.assertEqual(2, len(better))


class RatchetLoweredTest(unittest.TestCase):
    def test_update_only_lowers_never_raises_or_adds(self):
        baseline = empty_metrics(file_lines={'a.py': 1000, 'gone.py': 900}, func_lines={'a.py::f': 150},
                                 import_edges=['a->b', 'c->d'], ruff={'a.py': {'E501': 5, 'F401': 2}})
        current = empty_metrics(file_lines={'a.py': 1200, 'new.py': 2000}, func_lines={'a.py::f': 120, 'n.py::g': 99},
                                import_edges=['a->b', 'x->y'], ruff={'a.py': {'E501': 2, 'F401': 9}, 'new.py': {'E501': 1}})
        new = ratchet.lowered(current, baseline)
        self.assertEqual({'a.py': 1000}, new['file_lines'])              # 不会因为变长而调高；已不存在的文件被移出；新文件不新增
        self.assertEqual({'a.py::f': 120}, new['func_lines'])            # 调低
        self.assertEqual(['a->b'], new['import_edges'])                  # 消失的依赖被移出；新依赖不会被自动豁免
        self.assertEqual({'a.py': {'E501': 2, 'F401': 2}}, new['ruff'])  # 调低；F401 变多不会被调高；新文件不新增

    def test_update_keeps_ruff_section_when_ruff_missing(self):
        baseline = empty_metrics(ruff={'a.py': {'E501': 5}})
        new = ratchet.lowered(empty_metrics(ruff=None), baseline)
        self.assertEqual({'a.py': {'E501': 5}}, new['ruff'])


class RatchetCollectTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='geyi_ratchet_'))
        self.old_root = ratchet.ROOT
        ratchet.ROOT = self.tmp
        for pkg in ('routing', 'storage'):
            (self.tmp / pkg).mkdir()
            (self.tmp / pkg / '__init__.py').write_text('', encoding='utf-8')
        (self.tmp / 'config.py').write_text('X = 1\n', encoding='utf-8')

    def tearDown(self):
        ratchet.ROOT = self.old_root

    def write(self, rel, text):
        (self.tmp / rel).write_text(text, encoding='utf-8')

    def test_import_edges_relative_absolute_and_lazy(self):
        self.write('routing/a.py', 'from ..storage import db\nfrom .. import config\n')
        self.write('storage/b.py', 'def f():\n    from ..routing.a import x\n    return x\n')
        self.write('routing/c.py', 'from . import a\nfrom .a import y\n')      # 同包内不算边
        edges = ratchet.collect_import_edges(['routing/a.py', 'storage/b.py', 'routing/c.py'])
        self.assertEqual(['routing->(root)', 'routing->storage', 'storage->routing'], edges)

    def test_function_lengths_and_qualified_names(self):
        body = '\n'.join('        x = %d' % i for i in range(ratchet.FUNC_LIMIT + 5))
        self.write('routing/big.py', 'class K:\n    def long(self):\n%s\n\ndef short():\n    return 1\n' % body)
        found = ratchet.collect_func_lines(['routing/big.py'])
        self.assertEqual(['routing/big.py::K.long'], list(found))

    def test_cycles_are_detected(self):
        self.assertEqual([['a', 'b']], ratchet._cycles(['a->b', 'b->a', 'b->c']))
        self.assertEqual([], ratchet._cycles(['a->b', 'b->c']))


class DocsIndexTest(unittest.TestCase):
    def test_front_matter_parse_strip_and_bom(self):
        text = '\ufeff---\nkind: feature\nstatus: current\npublic: true   # 公开\n---\n\n# 标题\n正文'
        meta, body = docs_index.parse_front_matter(text)
        self.assertEqual({'kind': 'feature', 'status': 'current', 'public': 'true'}, meta)
        self.assertTrue(body.lstrip().startswith('# 标题'))
        stripped = docs_index.strip_front_matter(text)
        self.assertNotIn('kind:', stripped)
        self.assertTrue(stripped.startswith('# 标题'))             # 导出的公开文档仍以标题开头

    def test_public_is_deny_by_default(self):
        self.assertFalse(docs_index.is_public('# 没有元数据的文档'))
        self.assertFalse(docs_index.is_public('---\nkind: feature\nstatus: current\npublic: false\n---\n# x'))
        self.assertFalse(docs_index.is_public('---\nkind: feature\nstatus: current\npublic: yes\n---\n# x'))
        self.assertTrue(docs_index.is_public('---\nkind: feature\nstatus: current\npublic: true\n---\n# x'))

    def test_check_flags_missing_invalid_and_unsafe_public_docs(self):
        tmp = Path(tempfile.mkdtemp(prefix='geyi_docs_'))
        old = (docs_index.ROOT, docs_index.DOCS, docs_index.INDEX)
        docs_index.ROOT, docs_index.DOCS, docs_index.INDEX = tmp, tmp / 'docs', tmp / 'docs' / 'INDEX.md'
        try:
            (tmp / 'docs' / 'process').mkdir(parents=True)

            def doc(rel, front):
                (tmp / 'docs' / rel).write_text(front + '\n# 标题\n', encoding='utf-8')

            doc('ok.md', '---\nkind: feature\nstatus: current\npublic: false\n---\n')
            doc('none.md', '')
            doc('badkind.md', '---\nkind: nonsense\nstatus: current\npublic: false\n---\n')
            doc('ops_pub.md', '---\nkind: ops\nstatus: current\npublic: true\n---\n')
            doc('stale_pub.md', '---\nkind: feature\nstatus: stale\npublic: true\n---\n')
            doc('process/sub_pub.md', '---\nkind: feature\nstatus: current\npublic: true\n---\n')
            problems = '\n'.join(docs_index.check())
            self.assertIn('none.md 缺少文档元数据', problems)
            self.assertIn('kind 必须是', problems)
            self.assertIn('内部文档，不能 public', problems)
            self.assertIn('stale 的文档不能公开', problems)
            self.assertIn('子目录里的文档不会被导出', problems)
            self.assertNotIn('ok.md', problems)
        finally:
            docs_index.ROOT, docs_index.DOCS, docs_index.INDEX = old

    def test_index_must_be_current(self):
        tmp = Path(tempfile.mkdtemp(prefix='geyi_docs_'))
        old = (docs_index.ROOT, docs_index.DOCS, docs_index.INDEX)
        docs_index.ROOT, docs_index.DOCS, docs_index.INDEX = tmp, tmp / 'docs', tmp / 'docs' / 'INDEX.md'
        try:
            (tmp / 'docs').mkdir()
            (tmp / 'docs' / 'a.md').write_text('---\nkind: feature\nstatus: current\npublic: false\n---\n# 甲\n',
                                               encoding='utf-8')
            self.assertTrue(any('INDEX.md 不是最新' in p for p in docs_index.check()))
            docs_index.INDEX.write_text(docs_index.build_index(), encoding='utf-8')
            self.assertEqual([], docs_index.check())
            self.assertIn('[a.md](a.md) | 甲', docs_index.build_index())
        finally:
            docs_index.ROOT, docs_index.DOCS, docs_index.INDEX = old


if __name__ == '__main__':
    unittest.main()
