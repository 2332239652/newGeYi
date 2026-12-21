"""歌伊安全账本。只存数字、任务分类和标识，不记录对话。"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path

from .request_meter import estimate_request

OWNER = ContextVar('safety_owner', default='')
ZONE = timezone(timedelta(hours=8))
LIMITS = {
    'paused': 0, 'allow_only': 0, 'trial_hours': 72,
    'user_minute': 3, 'group_minute': 6, 'user_day': 40, 'member_day': 20,
    'group_day': 80, 'trial_day': 12, 'trial_pool': 120, 'trial_member': 4,
    'group_tokens': 1500000, 'trial_tokens': 150000, 'user_tokens': 600000,
    'day_tokens': 1000000, 'day_output': 800000, 'day_calls': 2000,
    'background_tokens': 20000000, 'send_minute': 25, 'group_send_minute': 8,
    'active_day': 6, 'active_interval': 600, 'request_tokens': 100000,
    'background_calls': 5000, 'background_output': 1500000,
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS policy(k TEXT PRIMARY KEY,v INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS groups(g TEXT PRIMARY KEY,first REAL,mode TEXT DEFAULT 'normal');
CREATE TABLE IF NOT EXISTS ledger(
 id INTEGER PRIMARY KEY,day TEXT,t REAL,g TEXT,u TEXT,kind TEXT,model TEXT,trial INTEGER,
 status TEXT,charge INTEGER,outbound INTEGER,actual_in INTEGER,actual_out INTEGER,cached INTEGER,
 background INTEGER);
CREATE INDEX IF NOT EXISTS by_day ON ledger(day);
CREATE INDEX IF NOT EXISTS by_group ON ledger(g,day);
CREATE INDEX IF NOT EXISTS by_user ON ledger(u,day);
CREATE INDEX IF NOT EXISTS recent ON ledger(t);
CREATE TABLE IF NOT EXISTS denied(day TEXT,g TEXT,u TEXT,reason TEXT,n INTEGER,last REAL,
 PRIMARY KEY(day,g,u,reason));
CREATE TABLE IF NOT EXISTS group_quota_notices(day TEXT,g TEXT,PRIMARY KEY(day,g));
CREATE TABLE IF NOT EXISTS events(g TEXT,u TEXT,mid TEXT,t REAL,PRIMARY KEY(g,u,mid));
CREATE INDEX IF NOT EXISTS event_time ON events(t);
CREATE TABLE IF NOT EXISTS changes(t REAL,k TEXT,old TEXT,new TEXT);
"""
LOG = logging.getLogger(__name__)
ORDINARY_BUDGET = "background=0 AND g!='' AND g NOT IN (SELECT g FROM groups WHERE mode='allow')"


def day_at(now):
    return datetime.fromtimestamp(now, ZONE).date().isoformat()


def attributed(fn):
    @wraps(fn)
    def wrapper(self, msg, *args, **kwargs):
        source = msg['msg'] if isinstance(msg, dict) else msg
        token = OWNER.set(str(getattr(source, 'sender_id', '') or ''))
        try:
            return fn(self, msg, *args, **kwargs)
        finally:
            OWNER.reset(token)
    return wrapper


def group_id(value):
    if not (value.isascii() and value.isdigit() and 1 <= len(value) <= 24 and value[0] != '0'):
        raise ValueError('需要有效的数字群号')
    return value


def identities(key):
    parts = key.split(':')
    if len(parts) == 6:
        if parts[3] == 'group':
            return parts[-1], OWNER.get()
        if parts[3] == 'private':
            return '', parts[-1]
    return '', ''


def guard_blocked(path, g, u):
    # 在实际发送或请求前重查，覆盖已排队任务及手工增补的名单。
    try:
        raw = (path.parent.parent / 'BotGuard' / 'blacklist.json').read_text(encoding='utf-8-sig')
    except FileNotFoundError:
        return False
    lists = json.loads(raw)
    if not isinstance(lists, dict) or not all(isinstance(lists.get(k, {}), dict) for k in ('users', 'groups')):
        raise ValueError('守卫名单格式错误')
    return (g and g in lists.get('groups', {})) or (u and u in lists.get('users', {}))


def held(path, g):
    if not g or not g.isdigit():
        return False
    try:
        return int((path.parent.parent / 'BotGuard' / 'holds' / group_id(g)).read_text('ascii')) > time.time()
    except FileNotFoundError:
        return False


class Safety:
    def __init__(self, folder, config=None):
        self.path = Path(folder).resolve() / 'safety.sqlite3'
        self.config = config if config is not None else {}
        self.last_clean = 0
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript(SCHEMA)
        self.seed()

    def seed(self):
        # 仅首次安装从已有助手对话识别老群，不查询正文。
        main = self.path.with_name('geyi.sqlite3')
        with self.transaction() as db:
            if db.execute("SELECT 1 FROM policy WHERE k='seeded'").fetchone():
                return
            if main.is_file():
                with closing(sqlite3.connect(main.as_uri() + '?mode=ro', uri=True)) as old:
                    if old.execute("SELECT 1 FROM sqlite_master WHERE name='turns'").fetchone():
                        rows = old.execute("SELECT session_key,min(created_at) FROM turns "
                                           "WHERE role='assistant' GROUP BY session_key")
                        for key, first in rows:
                            g, _ = identities(key)
                            if g:
                                db.execute('INSERT OR IGNORE INTO groups(g,first) VALUES(?,?)', (g, first))
            db.execute("INSERT INTO policy VALUES('seeded',1)")

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            yield db

    def change(self, key, value):
        with self.transaction() as db:
            if key in LIMITS:
                maximum = 1 if key in ('paused', 'allow_only') else 10**12
                if type(value) is not int or not 0 <= value <= maximum:
                    raise ValueError('限额超出范围')
                old = self.settings(db)[key]
                db.execute('INSERT OR REPLACE INTO policy VALUES(?,?)', (key, value))
            else:
                group_id(key)
                if value not in ('normal', 'allow', 'deny'):
                    raise ValueError('群模式错误')
                row = db.execute('SELECT mode FROM groups WHERE g=?', (key,)).fetchone()
                old = row[0] if row else 'unseen'
                db.execute('INSERT INTO groups(g,first,mode) VALUES(?,NULL,?) '
                           'ON CONFLICT(g) DO UPDATE SET mode=excluded.mode', (key, value))
            db.execute('INSERT INTO changes VALUES(?,?,?,?)', (time.time(), key, old, value))

    @staticmethod
    def settings(db):
        return {**LIMITS, **dict(db.execute("SELECT k,v FROM policy WHERE k!='seeded'"))}

    def _admit(self, db, g, now, cfg):
        if cfg['paused']:
            return '紧急暂停', False, False
        if not g:
            return '', False, False
        row = db.execute('SELECT first,mode FROM groups WHERE g=?', (g,)).fetchone()
        first, mode = row or (None, 'normal')
        if mode == 'deny' or (cfg['allow_only'] and mode != 'allow') or held(self.path, g):
            return '群暂停或未获准', False, False
        if first is None:
            db.execute('INSERT INTO groups(g,first) VALUES(?,?) ON CONFLICT(g) DO UPDATE SET '
                       'first=excluded.first', (g, now))
            first = now
        return '', mode != 'allow' and now - first < cfg['trial_hours'] * 3600, mode == 'allow'

    def _clean(self, db, now):
        if now - self.last_clean < 60:
            return
        db.execute('DELETE FROM events WHERE t<=?', (now - 180,))
        for table in ('ledger', 'denied', 'group_quota_notices'):
            db.execute(f'DELETE FROM {table} WHERE day<?', (day_at(now - 90 * 86400),))
        self.last_clean = now

    def enter(self, msg):
        return self.check(msg.session.target_id if msg.is_group else '', msg.sender_id,
                          'event', mid=msg.message_id)

    def send(self, channel, target):
        return self.check(str(target) if channel == 'group' else '',
                          OWNER.get() if channel == 'group' else str(target), 'send')

    def reserve(self, key, kind, model, body, *, denial=None):
        g, u = identities(key)
        size, oversized = estimate_request(body)
        output = int(body.get('max_completion_tokens') or body.get('max_tokens') or 4096)
        return self.check(g, u, kind, model=model, amount=size + max(output, 1),
                          out=max(output, 1), denial=denial, oversized=oversized)

    def claim_group_quota_notice(self, g):
        try:
            with self.transaction() as db:
                now = time.time()
                day = day_at(now)
                cfg = self.settings(db)
                reason, trial, allow = self._admit(db, g, now, cfg)
                if reason or trial or allow:
                    return '', 0
                used = db.execute("SELECT count(*) FROM ledger WHERE day=? AND g=? "
                                  "AND background=0 AND kind!='send'", (day, g)).fetchone()[0]
                if used < cfg['group_day']:
                    return '', 0
                claimed = db.execute('INSERT OR IGNORE INTO group_quota_notices VALUES(?,?)',
                                     (day, g)).rowcount
                return (day, cfg['group_day']) if claimed else ('', 0)
        except (sqlite3.Error, ValueError, OSError):
            LOG.exception('group quota notice claim failed')
            return '', 0

    def release_group_quota_notice(self, g, day):
        try:
            with self.transaction() as db:
                db.execute('DELETE FROM group_quota_notices WHERE day=? AND g=?', (day, g))
        except sqlite3.Error:
            LOG.exception('group quota notice release failed')

    def check(self, g, u, kind, *, mid='', model='', amount=0, out=0, denial=None, oversized=False):
        try:
            with self.transaction() as db:
                now = time.time()
                day = day_at(now)
                self._clean(db, now)
                cfg = self.settings(db)
                reason, trial, allow = self._admit(db, g, now, cfg)
                bg = kind in ('memory_curate', 'scene', 'affection', 'gate', 'image_prompt', 'probe')
                if not reason and kind != 'event' and guard_blocked(self.path, g, u):
                    reason = '守卫黑名单'
                if not reason and kind == 'event':
                    if not mid or mid in ('0', '-1'):
                        return True
                    if db.execute('INSERT OR IGNORE INTO events VALUES(?,?,?,?)',
                                  (g, u, mid, now)).rowcount:
                        return True
                    reason = '重复事件'
                if not reason and kind == 'send':
                    reason = send_limit(db, g, now, cfg)
                elif not reason:
                    reason = '单次图片过大' if oversized else self.limit(
                        db, day, now, g, u, kind, trial, bg, allow, amount, out, cfg)
                if reason:
                    if denial is not None:
                        denial.append(reason)
                    db.execute('INSERT INTO denied VALUES(?,?,?,?,1,?) ON CONFLICT(day,g,u,reason) '
                               'DO UPDATE SET n=n+1,last=excluded.last', (day, g, u, reason, now))
                    return 0
                state = 'pending' if amount else 'attempt'
                return db.execute('INSERT INTO ledger(day,t,g,u,kind,model,trial,status,charge,'
                                  'outbound,background) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                                  (day, now, g, u, kind, model, trial, state, amount, out, bg)).lastrowid
        except (sqlite3.Error, ValueError, OSError):
            LOG.exception('安全账本不可用，拒绝本次操作')
            return 0

    def limit(self, db, day, now, g, u, kind, trial, bg, allow, amount, out, cfg):
        def total(where, *params, field='charge'):
            return db.execute(f'SELECT COALESCE(sum({field}),0) FROM ledger WHERE day=? '
                              f"AND kind!='send' AND {where}", (day, *params)).fetchone()[0]

        if amount > cfg['request_tokens']:
            return '单次过长'
        if kind == 'image_prompt':
            return ''  # 记录流水，但不占前台或后台共享用量。
        if bg:
            return background_limit(total, amount, out, cfg)
        if allow or not g:
            return ''
        reason = ordinary_budget_limit(total, kind, amount, out, cfg, self.config)
        if reason:
            return reason
        ordinary_user = f'u=? AND {ORDINARY_BUDGET}'
        if u and total(ordinary_user, u) + amount > cfg['user_tokens']:
            return '个人 Token'
        if not g:
            return ''
        if total('g=? AND background=0', g) + amount > cfg['group_tokens']:
            return '群 Token'
        if trial and total('g=? AND background=0', g) + amount > cfg['trial_tokens']:
            return '新群 Token'
        if trial and total('trial=1 AND background=0', field='1') >= cfg['trial_pool']:
            return '全部新群共享次数'
        if trial and total('g=? AND background=0', g, field='1') >= cfg['trial_day']:
            return '新群次数'
        if total('g=? AND background=0', g, field='1') >= cfg['group_day']:
            return '群次数'
        if kind == 'active':
            if trial or total("g=? AND kind='active'", g, field='1') >= cfg['active_day']:
                return '主动次数'
            if db.execute("SELECT 1 FROM ledger WHERE g=? AND kind='active' AND t>? LIMIT 1",
                          (g, now - cfg['active_interval'])).fetchone():
                return '主动间隔'
        if u and total("g!='' AND " + ordinary_user, u, field='1') >= cfg['user_day']:
            return '个人跨群次数'
        member = min(cfg['trial_member'], cfg['member_day']) if trial else cfg['member_day']
        if u and total('g=? AND u=? AND background=0', g, u, field='1') >= member:
            return '个人群内次数'
        if recent(db, now, 'g=?', g) >= cfg['group_minute']:
            return '群频率'
        if u and recent(db, now, "g!='' AND " + ordinary_user, u) >= cfg['user_minute']:
            return '个人频率'
        return ''

    def settle(self, ticket, status, usage=None):
        try:
            with self.transaction() as db:
                if usage and usage[0] > 0 and min(usage) >= 0:
                    ins, outs, cached = usage
                    db.execute("UPDATE ledger SET status=?,actual_in=?,actual_out=?,cached=?,"
                               "charge=?,outbound=? WHERE id=? AND status='pending'",
                               (status, ins, outs, cached, ins + outs, outs, ticket))
                else:
                    db.execute("UPDATE ledger SET status=? WHERE id=? AND status='pending'",
                               ('estimated:' + status, ticket))
        except (sqlite3.Error, OverflowError):
            LOG.exception('结算失败，保留预占')


def background_limit(total, amount, out, cfg):
    scope = "background=1 AND kind!='image_prompt'"
    if total(scope, field='1') >= cfg['background_calls']:
        return '后台调用上限'
    if total(scope, field='outbound') + out > cfg['background_output']:
        return '后台输出上限'
    if total(scope) + amount > cfg['background_tokens']:
        return '后台 Token'
    return ''


def ordinary_budget_limit(total, kind, amount, out, cfg, config):
    calls = total(ORDINARY_BUDGET, field='1')
    output = total(ORDINARY_BUDGET, field='outbound') + out
    if calls >= cfg['day_calls']:
        return '前台调用上限'
    if output > cfg['day_output']:
        return '前台输出上限'
    if calls >= int(config.get('daily_call_budget', 999999)) or output > int(
        config.get('daily_output_token_budget', 99999999)
    ):
        return '全局调用或输出上限'
    used = total(ORDINARY_BUDGET)
    if used + amount > cfg['day_tokens']:
        return '全局 Token'
    if used * 100 >= cfg['day_tokens'] * 95 and kind not in ('passive', 'chat'):
        return '保留对话预算'
    if used * 100 >= cfg['day_tokens'] * 85 and kind == 'active':
        return '暂停主动聊天'
    return ''


def recent(db, now, where, value):
    return db.execute(f"SELECT count(*) FROM ledger WHERE t>? AND kind!='send' AND background=0 AND {where}",
                      (now - 60, value)).fetchone()[0]


def send_limit(db, g, now, cfg):
    rows = db.execute("SELECT count(*),coalesce(sum(g=?),0) FROM ledger "
                      "WHERE t>? AND kind='send'", (g, now - 60)).fetchone()
    if rows[0] >= cfg['send_minute'] or (g and rows[1] >= cfg['group_send_minute']):
        return '发送频率'
    return ''
