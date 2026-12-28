from __future__ import annotations

import sys
import types
import unittest
from unittest.mock import patch

from newGeYi.main import _has_native_webui


class HostWebUITest(unittest.TestCase):
    def test_native_webui_is_detected_from_host_version(self):
        for version, expected in (('0.11.92', False), ('1.0.0', True), ('1.0.9', True),
                                  ('2.1.0', True), ('unknown', False)):
            module = types.SimpleNamespace(infoAPI=types.SimpleNamespace(OlivOS_Version=version))
            with self.subTest(version=version), patch.dict(sys.modules, {'OlivOS': module}):
                self.assertEqual(_has_native_webui(), expected)


if __name__ == '__main__':
    unittest.main(verbosity=2)
