"""Optional lifecycle and VRAM operations must never take over unrelated processes."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from soulmate import launcher, resources
from soulmate.adapters.asr import ASRAdapter
from soulmate.adapters.base import AdapterError, HealthResult
from soulmate.app import create_app
from soulmate.config import SettingsStore
from soulmate.pipeline import PipelineManager


def store_for(tmp_path):
    store = SettingsStore(tmp_path)
    store.update({'pipeline': {'auto_launch_modules': False}, 'modules': {
        'wake': {'enabled': False}, 'asr': {'base_url': 'http://127.0.0.1:50010'},
        'tts': {'base_url': 'http://127.0.0.1:50000'},
    }})
    return store


def voice(loaded=True, **changes):
    off = {'enabled': True, 'loaded': loaded, **changes}
    return SimpleNamespace(base_url='http://localhost', health=AsyncMock(return_value=HealthResult(
        True, 'ready', info={'offload': off})), remote_action=AsyncMock(return_value={'changed': True}),
        aclose=AsyncMock())


def test_settings_and_backend_launch(tmp_path, monkeypatch):
    store = store_for(tmp_path)
    assert store.config['pipeline']['residency'] == 'keep'
    for patch in [{'residency': 'force'}, {'exit_actions': {'wake': 'offload'}}, {'exit_actions': {'xxx': 'stop'}}]:
        with pytest.raises(ValueError):
            store.update({'pipeline': patch})
    (tmp_path / 'scripts').mkdir()
    (tmp_path / 'scripts/start-asr.ps1').touch()
    monkeypatch.setattr(launcher, '_find_powershell', lambda: 'pwsh')
    store.update({'modules': {'asr': {'options': {'backend': 'onnx_int8'}, 'launch': {'project_path': str(tmp_path)}}},
                  'pipeline': {'residency': 'custom', 'exit_actions': {'asr': 'offload'}}})
    cfg = SettingsStore(tmp_path).config
    assert cfg['pipeline']['exit_actions']['asr'] == 'offload'
    assert cfg['pipeline']['exit_actions']['tts'] == 'keep'
    assert launcher.build_launch_command('asr', cfg['modules']['asr']).env['ASR_BACKEND'] == 'onnx_int8'


def test_bulk_memory_serial_skips_busy_and_remote(tmp_path, monkeypatch):
    monkeypatch.delenv('SOULMATE_ACCESS_TOKEN', raising=False)
    app = create_app(store_for(tmp_path))
    manager = app.state.manager
    calls = []
    active = False

    def action(role):
        async def run(payload):
            nonlocal active
            assert not active
            active = True
            await asyncio.sleep(0)
            calls.append((role, payload['action']))
            active = False
            return {'changed': True}
        return run

    for role in ('asr', 'tts'):
        model = manager._adapters[role] = voice()
        model.remote_action = action(role)
    with TestClient(app) as client:
        assert client.post('/api/voice/memory', json={'action': 'unknown'}).status_code == 400
        assert client.post('/api/voice/memory', json={'action': 'offload'}).json()['ok']
        assert calls == [('asr', 'offload'), ('tts', 'offload')]
        manager._config['modules']['tts']['base_url'] = 'https://remote.invalid'
        manager._adapters['asr'] = voice(active_requests=1)
        result = client.post('/api/voice/memory', json={'action': 'load'}).json()
        assert not result['ok'] and result['results'][1]['skipped']
        assert not manager.adapter('asr').remote_action.called and len(calls) == 2


def test_eco_resume_and_shutdown_only_own_processes(tmp_path, monkeypatch):
    store = store_for(tmp_path)
    store.update({'pipeline': {'residency': 'eco'}})
    manager = PipelineManager(store)
    asr, tts = voice(), voice()
    manager._adapters.update(asr=asr, tts=tts)
    stop = Mock()
    monkeypatch.setattr(resources, '_stop_owned', stop)
    manager.resources.remember('avatar', 'owned-avatar')
    manager.resources.remember('llm', 'owned-llm')

    async def check():
        await manager.resources.resume([{'role': 'asr', 'state': 'already_running'}, {'role': 'tts', 'state': 'launched'}])
        assert asr.remote_action.await_args.args[0]['action'] == 'load'
        tts.remote_action.assert_not_called()
        await manager.stop()
        await manager.stop()
        assert asr.remote_action.await_args.args[0]['action'] == 'offload'
        assert tts.remote_action.await_args.args[0]['action'] == 'offload'
        stop.assert_called_once_with('owned-avatar')
    asyncio.run(check())


def test_shutdown_does_not_stop_external_or_reuse_dead_pid(tmp_path, monkeypatch):
    store = store_for(tmp_path)
    store.update({'pipeline': {'residency': 'stop'}})
    manager = PipelineManager(store)
    manager.resources.remember('asr', SimpleNamespace(pid=23, poll=lambda: 0))
    monkeypatch.setattr(resources, 'stop_local_processes', lambda *_: pytest.fail('dead process'))
    monkeypatch.setattr(manager, 'stop_local_module', lambda *_: pytest.fail('external service'))
    asyncio.run(manager.stop())


def test_guard_resumes_only_its_own_hold(tmp_path):
    store = store_for(tmp_path)
    store.update({'pipeline': {'asr_game_guard': True}})
    manager = PipelineManager(store)
    asr, tts = voice(loaded=False), voice(paused=True)
    manager._adapters.update(asr=asr, tts=tts)
    control = manager.resources

    async def check():
        await control.sync_game_guard()
        asr.remote_action.assert_not_called()
        asr.health.return_value.info['offload']['loaded'] = True
        await control.sync_game_guard()
        await control.sync_game_guard()
        asr.remote_action.assert_awaited_once()
        assert asr.remote_action.await_args.args[0]['hold']
        assert not (await control.move(['asr'], 'load'))[0]['ok']
        tts.health.return_value.info['offload']['paused'] = False
        await control.sync_game_guard()
        assert asr.remote_action.await_args.args[0]['action'] == 'load'
        assert control.held_url is None
    asyncio.run(check())


def test_asr_requires_loopback_and_control_header():
    async def check():
        adapter = ASRAdapter({'base_url': 'https://example.org'})
        with pytest.raises(AdapterError):
            await adapter.remote_action({'action': 'load'})
        adapter.base_url = 'http://127.0.0.1:50010'
        def handler(request):
            assert request.headers['X-SoulMate-Control'] == '1'
            assert request.url.path == '/api/offload' and request.url.params['hold'] == 'true'
            return httpx.Response(200, json={'ok': True, 'changed': True})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            adapter._http = http
            assert (await adapter.remote_action({'action': 'offload', 'hold': True}))['changed']
    asyncio.run(check())
