"""模型请求按每次实际网络尝试预占，异常退出保留估算。"""
import time

import requests

from ..models import ModelResult
from . import usage_probe
from .fault_policy import RETRYABLE_STATUS
from .usage_probe import response_usage, usage_reports_cache


def _request_provider(self, provider, url: str, body: dict, retries: int,
                      deadline: float, start: float, request_id: str = '',
                      key: str = '', kind: str = 'chat') -> ModelResult:
    safety = getattr(self.store, 'safety', None)
    session = self._get_session()
    last_error = 'unknown'
    for attempt in range(retries + 1):
        remaining = deadline - time.monotonic() if deadline else None
        if remaining is not None and remaining <= 0:
            last_error = 'budget_exhausted'
            break
        denial = []
        ticket = safety.reserve(key, kind, provider.model, body, denial=denial) if safety else None
        if safety and not ticket:
            return ModelResult(ok=False, model=provider.model, error_code='safety_limit',
                               error_message=denial[0] if denial else '')
        usage, last_error = None, 'unknown'
        timeout = provider.timeout
        if remaining is not None:
            phase = min(provider.timeout, remaining / 2.0)
            timeout = (phase, phase)
        delay = 0.0
        resp = None
        try:
            if deadline and time.monotonic() >= deadline:
                last_error = 'budget_exhausted'
                break
            resp = session.post(url, headers=self._headers(provider), json=body, timeout=timeout)
            if deadline and time.monotonic() >= deadline:
                last_error = 'budget_exhausted'
                break
            if resp.status_code == 200:
                data = resp.json()
                ok, content, ins, outs, cached, message = self._parse_response(provider, data)
                usage = (ins, outs, cached)
                last_error = 'ok' if ok else 'empty_content'
                if deadline and time.monotonic() >= deadline:
                    last_error = 'budget_exhausted'
                    break
                return ModelResult(
                    ok=ok, text=content if ok else '', model=provider.model,
                    input_tokens=ins, output_tokens=outs, cached_tokens=cached,
                    cache_reported=usage_reports_cache(response_usage(data)),
                    latency_ms=int((time.monotonic() - start) * 1000),
                    error_code='' if ok else 'empty_content', error_message=message,
                    request_id=request_id,
                    usage_obs=usage_probe.describe(provider, provider.protocol, data))
            last_error = f'http_{resp.status_code}'
            if resp.status_code not in RETRYABLE_STATUS or attempt >= retries:
                break
            delay = min(2 ** attempt, 4) + 0.1 * attempt
        except requests.Timeout:
            last_error = 'timeout'
            delay = 0.5 + 0.5 * attempt
        except requests.ConnectionError:
            last_error = 'connection_error'
            delay = 0.5 + 0.5 * attempt
        except Exception as exc:  # noqa: BLE001
            last_error = type(exc).__name__
            break
        finally:
            if safety and ticket:
                safety.settle(ticket, last_error, usage)
            close = getattr(resp, 'close', None)
            if close is not None:
                close()
        if deadline and time.monotonic() >= deadline:
            last_error = 'budget_exhausted'
            break
        if attempt >= retries:
            break
        if deadline:
            delay = min(delay, max(0.0, deadline - time.monotonic()))
        time.sleep(delay)
    if deadline and time.monotonic() >= deadline:
        last_error = 'budget_exhausted'
    return ModelResult(ok=False, model=provider.model,
                       latency_ms=int((time.monotonic() - start) * 1000),
                       error_code=last_error, error_message=last_error)
