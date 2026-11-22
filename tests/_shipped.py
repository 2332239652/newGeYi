# -*- encoding: utf-8 -*-
"""出厂资源探测：公开仓库只附最小示例世界书（角色人设与完整世界书是作者的产品内容，不随仓库发布）。

依赖「完整出厂世界书」的断言（具体条目 id、关键词命中、阶段门槛下的具体内容）用 `@requires_full_worldbook` 标注，
在只有示例世界书的环境里跳过；框架行为本身的测试用例照常运行。
"""

import json
import unittest
from pathlib import Path

_PATH = Path(__file__).resolve().parent.parent / 'data' / 'worldbook.json'


def worldbook_is_full() -> bool:
    try:
        data = json.loads(_PATH.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    entries = data.get('entries') if isinstance(data, dict) else data
    return isinstance(entries, list) and len(entries) >= 40


requires_full_worldbook = unittest.skipUnless(worldbook_is_full(), '需要完整出厂世界书（公开仓库只附最小示例）')
