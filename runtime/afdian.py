"""爱发电只读查单。只向骰主发提醒，不接触赞助名单。"""

import hashlib
import json
import logging
import threading
import time
from pathlib import Path

import requests

from .. import config

logger = logging.getLogger(__name__)


def query(user_id, token, page):
    params = json.dumps({'page': page}, separators=(',', ':'))
    ts = int(time.time())
    raw = f'{token}params{params}ts{ts}user_id{user_id}'
    payload = {'user_id': user_id, 'params': params, 'ts': ts,
               'sign': hashlib.md5(raw.encode()).hexdigest()}
    response = requests.post('https://afdian.com/api/open/query-order', json=payload,
                             timeout=(5, 12), allow_redirects=False)
    response.raise_for_status()
    result = response.json()
    data = result['data']
    if result.get('ec') != 200 or not isinstance(data.get('list'), list):
        raise ValueError('查单失败')
    return data['list'], int(data['total_page'])


def clean(value, limit=60):
    text = ' '.join(str(value or '').split()).replace('[', '［').replace(']', '］')
    return text[:limit] or '无'


def notice(order):
    return (
        '【爱发电】新赞助，待手动登记\n'
        f'赞助者：{clean(order.get("user_name") or order.get("user_id"))}\n'
        f'方案：{clean(order.get("plan_title"))} · {clean(order.get("month"))} 个月\n'
        f'金额：{clean(order.get("total_amount"))} 元\n'
        f'订单号：{clean(order["out_trade_no"])}\n'
        f'留言（用户填写）：{clean(order.get("remark"), 150)}\n'
        '核对后可用「赞助加 <QQ> <档位> <月数>」或「赞助续 <QQ> <月数>」。'
    )


class Afdian:
    def __init__(self, directory: Path, user_id, token, notify):
        self.path = directory / f'afdian-{hashlib.sha256(user_id.encode()).hexdigest()[:16]}.json'
        self.user_id = user_id
        self.token = token
        self.notify = notify
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.run, name='GeYi-Afdian', daemon=True)

    def record(self, seen):
        tmp = self.path.with_suffix('.tmp')
        tmp.write_text(json.dumps(seen[-500:]), encoding='utf-8')
        tmp.replace(self.path)

    def poll(self):
        first = not self.path.exists()
        seen = [] if first else json.loads(self.path.read_text(encoding='utf-8'))
        if not isinstance(seen, list):
            raise ValueError('订单记录异常')
        known = set(seen)
        pending = {}
        page = 1
        while not self.stopped.is_set():
            orders, pages = query(self.user_id, self.token, page)
            reached = False
            for order in orders:
                number = order['out_trade_no']
                if not isinstance(number, str) or not number:
                    raise ValueError('无效订单号')
                if number in known:
                    reached = True
                    break
                pending[number] = order
            if reached or page >= pages or first:
                break
            page += 1
        if self.stopped.is_set():
            return
        if first:
            self.record(list(reversed(pending)))
            logger.info('爱发电首次查单完成，已跳过历史订单')
            return
        for number, order in reversed(pending.items()):
            if self.stopped.is_set():
                return
            if int(order['status']) == 2 and int(order['product_type']) == 0:
                if not self.notify(notice(order)):
                    return
            seen.append(number)
            self.record(seen)
            if self.stopped.wait(2):
                return

    def run(self):
        while not self.stopped.is_set():
            try:
                self.poll()
            except Exception as exc:  # noqa: BLE001 - 后台任务隔离，不打印订单或签名
                logger.warning('爱发电查单异常（%s），稍后重试', type(exc).__name__)
            self.stopped.wait(120)

    def stop(self):
        self.stopped.set()
        self.thread.join(timeout=0.05)


def start(notify):
    try:
        directory = config.get_state_dir()
        path = directory / 'afdian.json'
        if not path.exists():
            return None
        settings = json.loads(path.read_text(encoding='utf-8-sig'))
        if settings.get('enabled') is not True:
            return None
        user_id, token = settings['user_id'].strip(), settings['token'].strip()
        if not user_id or not token:
            raise ValueError('缺少凭据')
        worker = Afdian(directory, user_id, token, notify)
        worker.thread.start()
        return worker
    except (OSError, KeyError, ValueError, TypeError, AttributeError, RuntimeError) as exc:
        logger.warning('爱发电提醒启动失败，请检查 afdian.json（%s）', type(exc).__name__)
        return None
