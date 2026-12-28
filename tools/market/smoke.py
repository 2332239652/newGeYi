"""Smoke test the actual release archive in a disposable OlivOS directory."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from types import SimpleNamespace
from urllib.request import ProxyHandler, build_opener


def probe(root, mode):
    os.chdir(root)
    os.environ.pop('GEYI_DATA_DIR', None)
    for k in list(os.environ):
        if k.startswith('GEYI_'):
            del os.environ[k]
    plugin = root / 'plugin'
    sys.path.insert(0, str(plugin / 'tmp'))
    from newGeYi import main, config

    assert not main._load_error
    assert config.get_state_dir().resolve() == plugin / 'data/newGeYi'
    main.Event.init(None, SimpleNamespace(log=lambda *a, **kw: None))
    assert main._panel is not None
    folder = plugin / 'tmp/newGeYi'
    released = config.get_data_dir()
    if mode == 'released':
        shutil.copytree(folder / 'data', released, dirs_exist_ok=True)
    elif released.exists():
        shutil.rmtree(released)
    released.mkdir(exist_ok=True, parents=True)
    (released / 'role_prompt.txt').write_text('user override', encoding='utf8')
    folder.rename(root / 'unloaded')
    assert not folder.exists()
    main._runtime.init_after = lambda proc: None
    main.afdian.start = lambda notify: None
    main._start_panel_server = lambda: None
    main.Event.init_after(None, None)
    assert config.get_data_dir() == released
    assert (released / 'role_prompt.txt').read_text('utf8') == 'user override'
    from newGeYi.imagegen import tag_lookup, portraits
    from newGeYi.routing.commands_play import _deck
    from newGeYi.presentation import card_sender, cards, card_renderer
    from newGeYi.panel_server import LocalPanelServer, _web_bytes
    from newGeYi.memory import immersion

    assert immersion.CARD_PREFIX
    result = tag_lookup.lookup_tags(['rain'])
    assert result['scanned_rows'] == 5481 and result['queries'][0]['matches']
    assert _deck() and json.loads(config.get_resource_path('worldbook.json').read_bytes())
    assert config.get_resource_path('role_prompt.txt').stat().st_size > 0
    for parent in [released, config.get_state_dir()]:
        location = parent / 'portraits'
        location.mkdir(exist_ok=True)
        (location / 'standard.jpg').write_bytes(parent.name.encode())
        assert portraits.has_portraits() and portraits.load_portrait('travel') == parent.name.encode()
        assert portraits.load_optional_reference('standard.jpg') == parent.name.encode()
    delivered = []
    mock = SimpleNamespace(config={}, reply=lambda msg, text: delivered.append(text) or True)
    assert card_sender.send_card(mock, None, cards.Card('歌伊菜单')) == card_renderer.available()
    assert delivered
    server = LocalPanelServer(main._panel, {'panel_local_port': 0})
    try:
        url = server.start()
        assert url and _web_bytes(server.web_root, '../app.json') is None
        client = build_opener(ProxyHandler({}))
        for route in ['page', 'assets/geyi-avatar.webp', 'assets/geyi-portrait.webp']:
            with client.open(url + route, timeout=5) as response:
                assert response.status == 200 and len(response.read()) > 1000
    finally:
        server.stop()
    print(mode, 'OPK OK: tags=5481, drawings=', len(_deck()), 'card_image=', card_renderer.available(),
          'panel=3, portrait_paths=2, role/worldbook=OK')


def run(archive, mode):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        (root / 'plugin/app').mkdir(parents=True)
        with zipfile.ZipFile(archive) as z:
            assert z.testzip() is None
            assert {'main.py', '__init__.py', 'app.json'} <= set(z.namelist())
            z.extractall(root / 'plugin/tmp/newGeYi')
        subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', str(Path(__file__).resolve()),
                        '--probe', str(root), mode], check=True, timeout=60)


if __name__ == '__main__':
    if not __debug__:
        raise RuntimeError('assertions required')
    if sys.argv[1] == '--probe':
        probe(Path(sys.argv[2]), sys.argv[3])
    else:
        for case in ('released', 'missing'):
            run(sys.argv[1], case)
