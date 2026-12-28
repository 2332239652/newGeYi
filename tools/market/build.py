"""Build only from an audited public checkout. No network or publishing credentials."""
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(sys.argv[1]).resolve()
OUT.mkdir(exist_ok=True, parents=True)
REPO = 'https://github.com/2332239652/newGeYi'
NS = 'newGeYi'


def save(path, obj):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + '\n', encoding='utf8', newline='\n')


def build():
    app = json.loads((ROOT / 'app.json').read_bytes())
    manifest = json.loads((ROOT / 'olivos-plugin.json').read_bytes())
    version, svn = app['version'], app['svn']
    tag = 'v' + version
    asset = NS + '.opk'
    if (app['namespace'] != NS or manifest['namespace'] != NS or manifest['repository'] != REPO
            or manifest['release']['asset_name'] != asset or app['author'] != NS
            or os.getenv('RELEASE_TAG', tag) != tag or (ROOT / 'AGENTS.md').exists()):
        raise SystemExit('Not a matching public snapshot')
    if type(svn) is not int or svn < 22802 or version not in (ROOT / 'README.md').read_text('utf8').splitlines()[0]:
        raise ValueError('Invalid release version')
    prior = subprocess.check_output(['git', '-C', str(ROOT), 'log', '-2', '--format=%H', '--', 'app.json'],
                                    text=True).strip().splitlines()
    prior = prior[1] if len(prior) > 1 else None
    if prior and os.getenv('RELEASE_TAG'):
        old = json.loads(subprocess.check_output(['git', '-C', str(ROOT), 'show', prior + ':app.json']))
        if old['version'] != version and svn <= old['svn']:
            raise ValueError('SVN must increase')
    files = subprocess.check_output(['git', '-C', str(ROOT), 'ls-files', '-z']).decode().split('\0')
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp) / NS
        for name in sorted(filter(None, files)):
            path = Path(name)
            folder = path.parts[0]
            module = (folder in 'context imagegen memory presentation providers relationship routing runtime storage voice'.split()
                      or len(path.parts) == 1)
            if not (module and path.suffix == '.py' or folder in ('webui', 'data') or name in {
                    'imagegen/tag_dictionary.json', 'app.json', 'LICENSE', 'config.example.json'}):
                continue
            src = ROOT / path
            if (src.is_symlink() or ROOT not in src.resolve().parents or
                    name.startswith('data/portraits/') and name != 'data/portraits/README.md'
                    or path.name == 'config.json' or path.suffix in {'.db', '.sqlite3', '.log', '.env'}):
                raise ValueError(name)
            if folder == 'data' and not (name in {'data/role_prompt.txt', 'data/worldbook.json',
                    'data/emotes.json', 'data/quick_draw.json', 'data/quick_draw.CREDITS.txt', 'data/portraits/README.md'}
                    or (path.parent.as_posix() == 'data/emote' and path.suffix in {'.jpg', '.webp', '.gif', '.png'})):
                raise ValueError('Unreviewed resource: ' + name)
            if folder == 'webui' and name not in {'webui/index.html', 'webui/assets/geyi-avatar.webp',
                                                   'webui/assets/geyi-portrait.webp'}:
                raise ValueError('Unreviewed panel asset: ' + name)
            if path.suffix in {'.py', '.json', '.txt', '.html'}:
                content = src.read_text('utf8')
                if re.search(r'github_pat_[a-zA-Z0-9_]{25,}|gh[pousr]_[a-zA-Z0-9]{30,}|-----BEGIN (?:RSA |EC )?PRIVATE KEY-----', content):
                    raise ValueError('Possible private credential in ' + name)
            dest = stage / path
            dest.parent.mkdir(exist_ok=True, parents=True)
            dest.write_bytes(src.read_bytes())
            os.utime(dest, (time.mktime((2026, 1, 1, 0, 0, 0, 0, 0, -1)),) * 2)
        subprocess.run([sys.executable, str(Path(__file__).with_name('package_opk.py')),
                        str(stage), '-o', str(OUT), '--sha256', '--force'], check=True)
    payload = (OUT / asset).read_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    save(OUT / 'manifests' / (NS + '.json'), manifest)
    log = (ROOT / 'CHANGELOG.md').read_text('utf8').split('## ')[1].strip()
    if not log.startswith(tag + '（'):
        raise ValueError('missing changelog')
    (OUT / 'release.md').write_text(log + '\n\nSHA-256: ' + digest + '\n', encoding='utf8')
    entry = dict(schema_version=1, namespace=NS, repository=REPO, manifest_path='olivos-plugin.json',
                 manifest_ref=tag, trust_tier='community', sync_policy='pinned', status='active',
                 default_channel='stable', releases=[dict(channel='stable', tag=tag, version=version,
                 svn=svn, asset_name=asset, download_url=f'{REPO}/releases/download/{tag}/{asset}',
                 size=len(payload), sha256=digest, changelog=log.splitlines()[0])])
    save(OUT / 'plugins' / NS / 'entry.json', {'$schema': '../../schemas/registry-entry.schema.json', **entry})


if __name__ == '__main__':
    build()
