"""在临时目录内用两个源码版本检验旧库加载、原地续接、重启和旧版回读。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def check(base, work, step):
    import types
    os.environ['GEYI_DATA_DIR'] = str(work / 'empty')
    package = types.ModuleType('newGeYi')
    package.__path__ = [str(base)]
    sys.modules['newGeYi'] = package

    def deny(event, args):
        if event in ('socket.connect', 'socket.getaddrinfo', 'subprocess.Popen', 'os.system'):
            raise PermissionError(event)

    sys.addaudithook(deny)
    from newGeYi.memory import immersion, spaces, story_ledger
    from newGeYi.storage.database import SQLiteStore
    db = SQLiteStore(str(work / 'fixture.sqlite3'))
    original = work / 'expected.json'
    expected = {} if step == 'old' else json.loads(original.read_text(encoding='utf8'))
    counts = dict.fromkeys(('people', 'stories', 'facts', 'cards', 'ledgers', 'original_lines'), 0)
    for n in range(10):
        uid = str(1000000001 + n)
        key = 'fixture-bot:qq:onebot:private:-:' + uid
        count = 3 if n < 7 else 2
        if step == 'old':
            spaces.set_exploration(db, key, bool(n % 2))
            db.set_setting('privactive.consent:' + key, '0')
            for i in range(20):
                db.add_user_fact(key, uid, f'编号{n}-{i}的旧资料')
            for i in range(count):
                sid = spaces.new_story(db, key, '同名旧档')
                if i != 1:
                    immersion.create_card(db, key, sid)
                    immersion.set_field(db, key, sid, 'role', f'角色{n}-{i}')
                    ledger = story_ledger.blank_ledger()
                    ledger.update(summary=f'信物{n}-{i}', covered_seq=0)
                    story_ledger.save_ledger(db, key, sid, ledger)
                if i != 2:
                    db.add_turn(key, 'user', f'原话{n}-{i}', sender_id=uid, metadata={'space_id': sid})
                spaces.pause_story(db, key)
            expected[key] = spaces.list_stories(db, key)
        stories = spaces.list_stories(db, key)
        assert stories == expected[key] and len(stories) == count
        assert db.get_setting('privactive.consent:' + key) == '0'
        assert spaces.exploration_enabled(db, key) == bool(n % 2)
        counts['people'] += 1
        facts = {r['fact'] for r in db.list_user_facts(key, uid, limit=50)}
        assert facts == {f'编号{n}-{i}的旧资料' for i in range(20)}
        counts['facts'] += 20
        for i, saved in enumerate(stories):
            sid = saved['space_id']
            counts['stories'] += 1
            if step == 'upgrade':
                assert spaces.resume_story(db, key, str(i + 1)) == sid
                immersion.create_card(db, key, sid)
                spaces.pause_story(db, key)
            card = immersion.get_card(db, key, sid)
            if card is not None:
                counts['cards'] += 1
            if i != 1:
                assert immersion.fields_of(card)['role'] == f'角色{n}-{i}'
                assert story_ledger.get_ledger(db, key, sid)['summary'] == f'信物{n}-{i}'
                counts['ledgers'] += 1
            elif step != 'old':
                assert card is not None
            if i != 2:
                assert [r['content'] for r in story_ledger.turns_in_space(db, key, sid)] == [f'原话{n}-{i}']
                counts['original_lines'] += 1
    if step == 'old':
        original.write_text(json.dumps(expected), encoding='utf8')
    assert db._conn().execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    db.close()
    print(json.dumps({'phase': step, **counts, 'integrity': 'ok'}))


def main():
    if len(sys.argv) != 2 or not __debug__:
        raise SystemExit('用法：python tests/check_memory_upgrade.py <旧版 newGeYi 源码目录>，不接受 -O')
    old = Path(sys.argv[1]).resolve(strict=True)
    if not (old / 'storage' / 'database.py').is_file() or (old / 'config.json').exists() or old == ROOT:
        raise SystemExit('需要不含运行配置的独立旧版源码。')
    with tempfile.TemporaryDirectory(prefix='geyi_upgrade_') as tmp:
        for step, base in [('old', old), ('upgrade', ROOT), ('restart', ROOT), ('rollback', old)]:
            code = ('import runpy,sys,pathlib; runpy.run_path(sys.argv[1])["check"]'
                    '(pathlib.Path(sys.argv[2]),pathlib.Path.cwd(),sys.argv[3])')
            subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', '-c', code, str(Path(__file__).resolve()),
                            str(base), step], cwd=tmp, check=True)


if __name__ == '__main__':
    main()
