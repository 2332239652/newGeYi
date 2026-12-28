"""Keep a short-lived fallback for hosts which clear data but fail to release OPK resources."""
import logging
from pathlib import Path

_log = logging.getLogger('newGeYi.opk')
_pending = {}


def capture(base: Path):
    if base.parent.name.lower() != 'tmp':
        return
    source = base / 'data'
    for path in source.rglob('*'):
        if not path.is_file() or path.is_symlink() or source not in path.resolve().parents:
            continue
        rel = path.relative_to(source)
        if rel.parts[0] not in {'emote', 'emotes.json', 'worldbook.json', 'role_prompt.txt',
                                'quick_draw.json', 'quick_draw.CREDITS.txt', 'portraits'}:
            continue
        try:
            _pending[rel] = path.read_bytes()
        except OSError:
            _log.warning('无法缓存 OPK 资源 %s', rel)


def restore(target: Path):
    """Never replace host-released or user-supplied files."""
    try:
        for rel, data in _pending.items():
            path = target / rel
            if path.exists() or target.resolve() not in path.resolve().parents:
                continue
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open('xb') as stream:
                    stream.write(data)
            except OSError:
                _log.warning('无法恢复 OPK 资源 %s', rel)
    finally:
        _pending.clear()
