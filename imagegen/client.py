# -*- encoding: utf-8 -*-
"""NovelAI 积分站（novelai.me / api.huamio.vip，同一平台）开放接口客户端：文生图 + 精确参考。

移植自 NovelAIPainterV8 v8.1.0 的 `_guided_via_api` / `_api_call` 路径（那边是骰主验收过的），只留 newGeYi 要用的部分：
- 鉴权：Authorization: Bearer <uai_ token>；
- 精确参考走官方字段 `director_reference_*`，参考图要先贴到黑底画布（1024×1536 / 1536×1024 / 1472×1472），否则上游报错且会预扣积分；
- 积分站支持 V5 和 V4.5 Full 精确参考，两者的强度上限不同；
- POST 不重放（生图会扣积分），域名只在「连接层失败」时才换备用域名，读超时不换；
- 响应可能是 zip（内含 png）/ 裸 PNG / JSON{images:[b64]}。

只用标准库 + Pillow（预处理参考图）。token 由调用方传入，本模块不读写任何密钥文件。
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import random
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass, field

logger = logging.getLogger('newGeYi.imagegen.client')

NAI_HOSTS = ('https://api.novelai.me', 'https://api.huamio.vip')
MODEL_V45_FULL = 'nai-diffusion-4-5-full'
MODEL_V5_FULL = 'nai-diffusion-5-full'
MODEL_V5_CURATED = 'nai-diffusion-5-curated'
MODELS = (MODEL_V5_FULL, MODEL_V5_CURATED, MODEL_V45_FULL)
DEFAULT_MODEL = MODEL_V5_FULL
MAX_V5_REFERENCE_STRENGTH = 5.0
SIZES = {'portrait': (832, 1216), 'landscape': (1216, 832), 'square': (1024, 1024)}   # 都在免费包络内（≤1MP）


def normalize_model(value) -> str:
    model = str(value or '').strip().lower()
    return model if model in MODELS else DEFAULT_MODEL


class NaiError(RuntimeError):
    """生图失败（积分不足/限流/上游错误/响应异常）。消息可以直接写日志。"""


class NaiUnavailable(NaiError):
    """开放接口不能完成这类请求（鉴权失败/字段不支持）：重试没有意义。"""


@dataclass
class ImageRequest:
    prompt: str
    negative: str = ''
    width: int = 832
    height: int = 1216
    seed: int | None = None
    model: str = DEFAULT_MODEL
    # 精确参考列表（None 或空 = 不带参考）；兼容旧的 reference 单图字段
    references: list[dict] = field(default_factory=list)
    reference: bytes | None = None
    ref_type: str = 'character'        # character / style / character&style / outfit
    ref_strength: float = 1.0
    ref_fidelity: float = 1.0
    steps: int = 28
    scale: float = 6.0                 # 与 NovelAIPainterV8 对 V4.5 的默认一致（骰主验收过的组合）
    sampler: str = 'k_dpmpp_2m'
    extra: dict = field(default_factory=dict)
    role_caption: str = ''
    role_position: str = ''


@dataclass
class ImageResult:
    png: bytes
    seed: int
    host: str
    elapsed_ms: int = 0


def _unit(value, default=1.0) -> float:
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return default


def pad_reference(image: bytes) -> str:
    """精确参考的参考图预处理：等比缩放后居中贴到黑底画布，返回裸 base64 PNG。"""
    try:
        from PIL import Image
    except ImportError as exc:  # pragma: no cover - 运行环境缺 Pillow
        raise NaiUnavailable('缺少 Pillow，无法预处理精确参考的参考图') from exc
    try:
        im = Image.open(io.BytesIO(image))
        if im.mode in ('RGBA', 'LA', 'P'):
            im = im.convert('RGBA')
            flat = Image.new('RGB', im.size, (255, 255, 255))
            flat.paste(im, mask=im.split()[-1])
            im = flat
        else:
            im = im.convert('RGB')
    except Exception as exc:  # noqa: BLE001
        raise NaiError(f'参考图无法解析：{exc}') from exc
    w, h = im.size
    ratio = w / float(h)
    cw, ch = (1024, 1536) if ratio < 0.8 else ((1536, 1024) if ratio > 1.25 else (1472, 1472))
    scale = min(cw / float(w), ch / float(h))
    nw, nh = max(1, int(w * scale)), max(1, int(h * scale))
    canvas = Image.new('RGB', (cw, ch), (0, 0, 0))
    canvas.paste(im.resize((nw, nh), Image.LANCZOS), ((cw - nw) // 2, (ch - nh) // 2))
    out = io.BytesIO()
    canvas.save(out, 'PNG')
    return base64.b64encode(out.getvalue()).decode('ascii')


def _references(req: ImageRequest) -> list[dict]:
    refs = list(req.references or [])
    if req.reference:
        refs.insert(0, {'image': req.reference, 'type': req.ref_type,
                        'strength': req.ref_strength, 'fidelity': req.ref_fidelity})
    return [item for item in refs if isinstance(item, dict) and item.get('image')]


def _reference_kind(value) -> str:
    kind = str(value or 'character').strip().lower()
    if kind == 'outfit':
        kind = 'costume'
    return kind if kind in ('character', 'style', 'character&style', 'costume') else 'character'


def _reference_strength(item: dict, is_v5: bool) -> tuple[float, float]:
    if is_v5:
        try:
            strength = max(0.0, min(MAX_V5_REFERENCE_STRENGTH, float(item.get('strength', 1.0))))
        except (TypeError, ValueError):
            strength = 1.0
        return strength, 0.0
    strength = _unit(item.get('strength', 1.0), 1.0)
    fidelity = _unit(item.get('fidelity', 1.0), 1.0)
    return strength, round(1.0 - fidelity, 4)


def build_body(req: ImageRequest, seed: int) -> dict:
    """组装 /v1/ai/generate-image 的请求体（纯函数，方便单测）。"""
    params = {
        'width': int(req.width), 'height': int(req.height), 'steps': int(req.steps), 'scale': float(req.scale),
        'sampler': req.sampler, 'seed': int(seed), 'n_samples': 1, 'uc': req.negative or '',
        'qualityToggle': False, 'deliberate_euler_ancestral_bug': True, 'prefer_brownian': True,
    }
    refs = _references(req)
    if refs:
        is_v5 = str(req.model).startswith('nai-diffusion-5-')
        kinds, strengths, secondary = [], [], []
        for item in refs:
            strength, second = _reference_strength(item, is_v5)
            kinds.append({'caption': {'base_caption': _reference_kind(item.get('type')), 'char_captions': []},
                          'legacy_uc': False})
            strengths.append(strength)
            secondary.append(second)
        params['director_reference_images'] = [pad_reference(item['image']) for item in refs]
        params['director_reference_descriptions'] = kinds
        params['director_reference_information_extracted'] = [1] * len(refs)
        params['director_reference_strength_values'] = strengths
        params['director_reference_secondary_strength_values'] = secondary
    if req.model in (MODEL_V5_FULL, MODEL_V5_CURATED) and (req.role_caption or req.role_position):
        # The upstream calls the shared V4+ structured caption schema v4_prompt even for V5.
        x = {'left': 0.3, 'center': 0.5, 'right': 0.7}.get(req.role_position)
        centers = [{'x': x if x is not None else 0.5, 'y': 0.5}]
        for field_name, base, caption in (
            ('v4_prompt', req.prompt, req.role_caption or 'woman'),
            ('v4_negative_prompt', req.negative, ''),
        ):
            params[field_name] = {
                'caption': {'base_caption': base, 'char_captions': [{'char_caption': caption, 'centers': centers}]},
                'use_coords': x is not None,
                'use_order': True,
                'legacy_uc': False,
            }
    params.update(req.extra or {})
    return {'input': req.prompt, 'model': req.model, 'action': 'generate', 'parameters': params}


def png_from_response(body: bytes) -> bytes | None:
    """成功响应统一成 PNG 字节：zip / 裸 PNG / JSON{images:[b64]}。"""
    if body.startswith(b'PK\x03\x04'):
        zf = zipfile.ZipFile(io.BytesIO(body))
        name = next((n for n in zf.namelist() if n.endswith('.png')), None)
        return zf.read(name) if name else None
    if body[:8] == b'\x89PNG\r\n\x1a\n':
        return body
    try:
        data = json.loads(body.decode('utf-8'))
        images = data.get('images') or data.get('data')
        if isinstance(images, list) and images:
            images = images[0]
        if isinstance(images, str) and images:
            return base64.b64decode(images.split(',', 1)[-1])
    except Exception:  # noqa: BLE001
        pass
    return None


def _api_message(body: bytes) -> str:
    try:
        data = json.loads(body.decode('utf-8', 'replace'))
        if isinstance(data, dict):
            return str(data.get('message') or data.get('detail') or data.get('error') or '')[:200]
    except Exception:  # noqa: BLE001
        pass
    return body[:160].decode('utf-8', 'replace').strip()


def raise_for_status(status: int, body: bytes) -> None:
    msg = _api_message(body)
    if status in (400, 401, 403, 404, 405, 422, 501):
        raise NaiUnavailable(f'HTTP {status}：{msg}')
    if status == 402:
        raise NaiError(f'积分不足或计费失败：{msg}')
    if status == 429:
        raise NaiError(f'站点正忙（并发/限流）：{msg}')
    raise NaiError(f'开放接口返回 HTTP {status}：{msg}')


class NaiClient:
    def __init__(self, token: str, hosts=NAI_HOSTS, timeout: float = 300, opener=None):
        token = str(token or '').strip()
        if not token:
            raise NaiUnavailable('没有配置 NovelAI 积分站的开放接口 token（uai_ 开头）')
        self._auth = token if token.lower().startswith('bearer ') else 'Bearer ' + token
        self.hosts = tuple(hosts)
        self.timeout = timeout
        # 直连（忽略系统代理）：与 NovelAIPainterV8、前台模型网关一致，宿主系统代理可能指向失效的本地代理
        self._opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _call(self, method: str, path: str, payload=None, timeout=None):
        """返回 (状态码, 响应体, 实际用的域名)；HTTP 错误也返回而不抛。只有连接层失败才换备用域名。"""
        data = json.dumps(payload).encode('utf-8') if payload is not None else None
        last = None
        for base in self.hosts:
            req = urllib.request.Request(base + path, data=data, method=method, headers={
                'Authorization': self._auth, 'Content-Type': 'application/json', 'User-Agent': 'Mozilla/5.0'})
            try:
                with self._opener.open(req, timeout=timeout or self.timeout) as resp:
                    return resp.status, resp.read(), base
            except urllib.error.HTTPError as exc:
                try:
                    body = exc.read()
                except Exception:  # noqa: BLE001
                    body = b''
                return exc.code, body, base
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last = exc
                if isinstance(exc, TimeoutError) or 'timed out' in str(exc).lower():
                    break                      # 读超时：请求可能已被处理，不换域名重发
                logger.warning('NAI 域名 %s 连接失败：%s', base, exc)
        raise NaiError(f'开放接口连不上：{last}')

    def generate(self, req: ImageRequest) -> ImageResult:
        import time
        seed = req.seed if req.seed is not None else random.randint(1, 4294967295)
        body = build_body(req, seed)
        started = time.monotonic()
        status, raw, host = self._call('POST', '/v1/ai/generate-image', body)
        if status != 200:
            raise_for_status(status, raw)
        png = png_from_response(raw)
        if not png:
            raise NaiError('开放接口没有返回合法图片数据')
        return ImageResult(png=png, seed=seed, host=host, elapsed_ms=int((time.monotonic() - started) * 1000))

    def subscription(self) -> dict:
        """账户信息（含积分/能量余额，字段以站点为准）；失败返回 {}，不影响主流程。"""
        try:
            status, raw, _host = self._call('GET', '/v1/user/subscription', timeout=15)
            if status == 200:
                data = json.loads(raw.decode('utf-8'))
                return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            logger.debug('查询积分站账户信息失败', exc_info=True)
        return {}


def reference_fingerprint(image: bytes) -> str:
    return hashlib.sha1(image).hexdigest()[:10]
