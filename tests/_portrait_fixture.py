# -*- encoding: utf-8 -*-
"""测试用立绘夹具：开源仓库不附带角色立绘（data/portraits/ 只有说明文件），缺立绘时生成三张噪声 JPEG 顶上。

用法：测试模块在 import 完 `newGeYi.imagegen.portraits` 之后 `import newGeYi.tests._portrait_fixture`（import 即生效，幂等）。
有真立绘时（线上仓库）什么都不做。
"""

import io
import random
import tempfile
from pathlib import Path

from newGeYi.imagegen import portraits


def ensure() -> None:
    if portraits.has_portraits():
        return
    from PIL import Image
    folder = Path(tempfile.mkdtemp(prefix='geyi_portraits_'))
    rng = random.Random(7)
    for index, (key, (filename, _desc)) in enumerate(portraits.PORTRAITS.items()):
        im = Image.new('RGB', (512, 768))
        im.putdata([(rng.randrange(256), rng.randrange(256), (index * 80 + rng.randrange(40)) % 256)
                    for _ in range(512 * 768)])
        buf = io.BytesIO()
        im.save(buf, 'JPEG', quality=95)
        (folder / filename).write_bytes(buf.getvalue())
    portraits.PORTRAIT_DIR = folder


ensure()
