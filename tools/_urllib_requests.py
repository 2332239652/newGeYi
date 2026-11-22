# -*- encoding: utf-8 -*-
"""没装 requests 的开发机上，给 probe_private_active 用的最小替身（基于 urllib，只支持网关用到的 Session.post）。"""
# 临时 shim：只给「真模型试生成」脚本用，基于 urllib，支持网关用到的 Session.post/Timeout/ConnectionError
import json as _json
import socket
import urllib.error
import urllib.request


class RequestException(Exception):
    pass


class Timeout(RequestException):
    pass


class ConnectionError(RequestException):
    pass


class HTTPError(RequestException):
    pass


class _Resp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.text = body.decode('utf-8', 'replace')

    def json(self):
        return _json.loads(self.text)

    def close(self):
        pass


class Session:
    def __init__(self):
        self.headers = {}
        self.trust_env = False

    def mount(self, *a, **k):
        pass

    def close(self):
        pass

    def post(self, url, headers=None, json=None, timeout=30, **kw):
        h = dict(self.headers)
        h.update(headers or {})
        data = _json.dumps(json).encode('utf-8')
        req = urllib.request.Request(url, data=data, headers=h, method='POST')
        t = timeout[1] if isinstance(timeout, tuple) else timeout
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=t) as r:
                return _Resp(r.status, r.read())
        except urllib.error.HTTPError as e:
            return _Resp(e.code, e.read())
        except (socket.timeout, TimeoutError):
            raise Timeout('timeout')
        except urllib.error.URLError as e:
            if isinstance(e.reason, (socket.timeout, TimeoutError)):
                raise Timeout('timeout')
            raise ConnectionError(str(e.reason))

    get = post
