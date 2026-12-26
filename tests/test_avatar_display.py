import asyncio
import json
import threading
import webbrowser

import httpx
import pytest
from fastapi.testclient import TestClient

from soulmate.app import create_app
from soulmate.config import SettingsStore


@pytest.fixture
def display(tmp_path, monkeypatch):
    monkeypatch.delenv('SOULMATE_ACCESS_TOKEN', raising=False)
    store = SettingsStore(tmp_path)
    store.update({'pipeline': {'auto_launch_modules': False}, 'modules': {
        'wake': {'enabled': False}, 'avatar': {'base_url': 'http://127.0.0.1:50030'},
    }})
    app = create_app(store)
    manager = app.state.manager
    state = dict(ok=True, display_mode='web', desktop_ready=False, web_ready=0)
    calls, opened = [], []

    def handler(request):
        calls.append(request.url.path)
        if state.get('offline'):
            raise httpx.ConnectError('offline')
        if request.url.path == '/api/display':
            assert request.method == 'POST' and request.headers['X-Avatar-Control'] == '1'
            assert request.extensions['timeout']['read'] == 20
            if 'error' in state:
                return httpx.Response(409, json={'error': state['error']})
            mode = json.loads(request.content)['mode']
            state.update(display_mode=mode, desktop_ready=mode == 'desktop' and not state.get('fail', False))
        else:
            assert request.url.path == '/api/health'
        return httpx.Response(200, json=state)

    manager.adapter('avatar')._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(webbrowser, 'open_new_tab', lambda url: opened.append(url) or True)
    return app, manager, state, calls, opened


URL = '/api/modules/avatar/display'


def test_switch_and_reuse_web(display, tmp_path):
    app, manager, state, calls, opened = display
    with TestClient(app) as client:
        assert not calls  # no --open
        assert client.post(URL, json={'mode': 'other'}).status_code == 400
        assert client.post(URL, json={'mode': 'desktop'}).json()['applied']
        assert SettingsStore(tmp_path).config['modules']['avatar']['display_mode'] == 'desktop'
        state['web_ready'] = 1
        assert client.post(URL, json={'mode': 'web'}).json()['applied']
        assert not opened and calls.count('/api/display') == 2
        state['web_ready'] = 0
        assert client.post(URL, json={'mode': 'web'}).json()['ok']
        assert client.post(URL, json={'mode': 'web'}).json()['ok']
        assert opened == ['http://127.0.0.1:50030/']


def test_offline_and_disabled(display):
    app, manager, state, calls, opened = display
    state['offline'] = True
    with TestClient(app) as client:
        assert client.post(URL, json={'mode': 'desktop'}).json()['applied'] is False
        assert manager.store.config['modules']['avatar']['display_mode'] == 'desktop'
        manager._config['modules']['avatar']['enabled'] = False
        assert not client.post(URL, json={'mode': 'web'}).json()['applied']
        assert calls == ['/api/health'] and not opened


@pytest.mark.parametrize('failure', ['error', 'fail', 'remote', 'legacy'])
def test_failed_switch_preserves_preference(display, failure):
    app, manager, state, calls, opened = display
    if failure == 'legacy':
        state.clear()
        state.update(ok=True, ready_clients=0)
    elif failure == 'remote':
        manager.adapter('avatar').base_url = 'http://example.org'
    else:
        state[failure] = 'busy'
    with TestClient(app) as client:
        response = client.post(URL, json={'mode': 'desktop'})
        assert response.status_code == 502 and not opened
        assert manager.store.config['modules']['avatar']['display_mode'] == 'web'
        if failure == 'error':
            assert 'busy' in response.json()['detail']
        if failure in ('legacy', 'remote'):
            assert client.post(URL, json={'mode': 'web'}).json()['ok']
            assert '/api/display' not in calls and len(opened) == 1


def test_concurrent_web_launch(display):
    _, manager, state, calls, opened = display

    async def check():
        await asyncio.gather(manager.open_avatar_display(), manager.open_avatar_display('web'))
        await manager.stop()

    asyncio.run(check())
    assert len(opened) == 1


@pytest.mark.parametrize('action', ['launch', 'restart', 'start-all', 'startup'])
def test_launch_saved_mode(display, monkeypatch, action):
    app, manager, state, calls, opened = display
    manager._config['modules']['avatar']['display_mode'] = 'desktop'
    manager.avatar_display_expected = action == 'startup'
    monkeypatch.setattr(manager, 'launch_local_module', lambda role: {'state': 'running'})
    monkeypatch.setattr(manager, 'restart_local_module', lambda role: {'launch': {'state': 'running'}})
    done = threading.Event()
    original = manager.open_avatar_display

    async def notify():
        result = await original()
        done.set()
        return result

    monkeypatch.setattr(manager, 'open_avatar_display', notify)
    with TestClient(app) as client:
        if action != 'startup':
            path = '/api/modules/start-all' if action == 'start-all' else f'/api/modules/avatar/{action}'
            assert client.post(path).status_code == 200
        assert done.wait(2)
        assert state['desktop_ready'] and not opened and calls.count('/api/display') == 1


def test_browser_failure_and_disabled_bulk(display, monkeypatch):
    app, manager, state, calls, opened = display
    monkeypatch.setattr(webbrowser, 'open_new_tab', lambda url: False)
    launched = []
    monkeypatch.setattr(manager, 'launch_local_module', lambda role: launched.append(role) or {'state': 'running'})
    with TestClient(app) as client:
        response = client.post(URL, json={'mode': 'web'})
        assert response.status_code == 502 and '手动打开' in response.json()['detail']
        manager._config['modules']['avatar']['enabled'] = False
        results = client.post('/api/modules/start-all').json()['results']
        assert results[-1]['skipped'] and 'avatar' not in launched
