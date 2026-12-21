"""仅在本机试玩。用临时目录里的真实 Runtime 处理合成事件，不启动 OlivOS、模型或适配器。"""
from __future__ import annotations

import base64
import json
import os
import secrets
import sys
import tempfile
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
NAMES = ('阿青', '小满', '薯条')


class Sandbox:
    def __init__(self, folder):
        os.environ['GEYI_DATA_DIR'] = folder
        os.environ['GEYI_OWNER_IDS'] = ''
        sys.path.insert(0, str(ROOT.parent))
        from newGeYi.main import _runtime
        from newGeYi.routing.command_registry import Registry
        from newGeYi.routing.command_table import COMMANDS

        rt = self.runtime = _runtime
        self.folder = Path(folder)
        self.seq = 0
        # 只让两种互动及其后续动作通过，普通文字仍可供稍后的 QQ 回复引用。
        play = Registry([c for c in COMMANDS if c.id.startswith('play.')])
        rt.commands._dispatch = lambda msg: play.dispatch(rt.commands, msg, msg.text.strip())
        rt.router.route = lambda msg: None
        rt.group_profile.refresh_async = lambda *args: None
        rt.config.update(memory_curator_enabled=False, image_enabled=False)
        rt.store.safety = None  # 试玩连续点按不受真实群每分钟发送上限限制

    def message(self, text, who=0, reply=0):
        if not isinstance(text, str) or not text.strip() or len(text) > 150 or '[' in text or ']' in text:
            raise ValueError('请发一条短文字，不支持消息码。')
        if who not in range(len(NAMES)) or reply not in range(self.seq + 1):
            raise ValueError('无效的消息或群友。')
        self.seq += 1
        parts = [{'type': 'text', 'data': {'text': text}}]
        if reply:
            parts.insert(0, {'type': 'reply', 'data': {'id': reply}})
            text = f'[OP:reply,id={reply}]' + text
        output = {'id': self.seq}
        event = SimpleNamespace(
            data=SimpleNamespace(message=text, message_id=self.seq, user_id=str(1000000001 + who),
                                 group_id='2000000001', sender={'name': NAMES[who]}),
            sdk_event=SimpleNamespace(json={'message': parts}),
            platform={'platform': 'qq', 'sdk': 'onebot'}, base_info={'self_id': '1000000009'},
            bot_info=SimpleNamespace(hash='fixture-bot'),
            send=lambda kind, target, content: self.capture(output, content))
        self.runtime.handle_message(event, None)
        return output

    def capture(self, output, text):
        if text.startswith('[CQ:image,file=file:///'):
            name = Path(text.removesuffix(']')).name
            path = self.folder / 'cards_out' / name
            if not name.startswith('card_') or path.suffix not in ('.png', '.gif'):
                raise ValueError('图片不可用')
            output['picture'] = 'data:image/' + path.suffix[1:] + ';base64,' + base64.b64encode(
                path.read_bytes()).decode('ascii')
        else:
            output['text'] = text


def handler(sandbox, route):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def send_bytes(self, body, mime):
            self.send_response(200)
            self.send_header('Content-Type', mime + '; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('X-Frame-Options', 'DENY')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path != route:
                return self.send_error(404)
            self.send_bytes(Path(__file__).with_suffix('.html').read_bytes(), 'text/html')

        def do_POST(self):
            origin = f'http://127.0.0.1:{self.server.server_port}'
            if self.path != route or self.headers.get('Origin') != origin:
                return self.send_error(403)
            try:
                length = int(self.headers['Content-Length'])
                if not 0 < length < 4096:
                    return self.send_error(400)
                data = json.loads(self.rfile.read(length))
                result = sandbox.message(data['text'], int(data['who']), int(data['reply']))
            except (TypeError, KeyError, ValueError, OverflowError):
                result = {'error': '请发 1 到 150 字的普通消息，不支持方括号。'}
            self.send_bytes(json.dumps(result).encode(), 'application/json')

    return Handler


def main():
    with tempfile.TemporaryDirectory(prefix='geyi-play-') as folder:
        demo = Sandbox(folder)
        route = '/' + secrets.token_urlsafe(18)
        try:
            with HTTPServer(('127.0.0.1', 0), handler(demo, route)) as http:
                url = f'http://127.0.0.1:{http.server_port}{route}'
                print('歌伊 · 试玩群  |  关闭本窗口或按 Ctrl+C 退出，闲置 30 分钟后自动退出。')
                print(url, flush=True)
                if '--no-browser' not in sys.argv:
                    webbrowser.open(url)
                http.timeout = 1800
                while True:
                    start = time.monotonic()
                    http.handle_request()
                    if time.monotonic() - start >= http.timeout:
                        break
        except KeyboardInterrupt:
            return
        finally:
            demo.runtime.store.close()


if __name__ == '__main__':
    main()
