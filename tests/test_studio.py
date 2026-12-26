"""CosyVoice Runtime and editor regression tests. Never spawn or stop a real service."""

import asyncio
import re
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from soulmate import launcher, studio
from soulmate.adapters.base import TTSResult
from soulmate.app import create_app
from soulmate.config import SettingsStore

API = "/api/modules/tts/studio"
RUNTIME = "http://127.0.0.1:50123"
PANEL = "http://127.0.0.1:50050"
HEADERS = {"X-SoulMate-Token": "panel-token", "Origin": PANEL}


@pytest.fixture
def env(tmp_path, monkeypatch):
    project = tmp_path / "Cosy (test)"
    local = project / "local"
    local.mkdir(parents=True)
    for name in ("start-studio.ps1", "start-runtime.ps1", "start-webui.ps1"):
        (local / name).touch()
    monkeypatch.setattr(launcher, "_find_powershell", lambda: "pwsh")
    monkeypatch.setenv("SOULMATE_ACCESS_TOKEN", "panel-token")
    store = SettingsStore(tmp_path / "data")
    store.update({"pipeline": {"auto_launch_modules": False}, "modules": {
        "wake": {"enabled": False}, "tts": {"base_url": "http://localhost:50123",
        "launch": {"project_path": str(project), "host": "localhost", "port": 50123}}}})
    app = create_app(store)
    e = SimpleNamespace(app=app, store=store, project=project, module=store.config["modules"]["tts"],
                        process=SimpleNamespace(returncode=None), launches=[], requests=[], pids=[77],
                        health={"mode": "runtime", "status": "ok"}, editor=None, shutdown=200)
    e.process.poll = lambda: e.process.returncode

    def launch(role, module, log_dir, *, builder, on_started):
        assert role == "studio" and log_dir == store.data_dir / "logs"
        e.launches.append(builder(role, module))
        on_started(e.process)
        return {"state": "running"}

    def handle(request):
        e.requests.append(request)
        assert "origin" not in request.headers and "x-soulmate-token" not in request.headers
        if request.method == "POST":
            assert str(request.url) == studio.STUDIO_URL + "/api/shutdown"
            assert request.headers["x-soulmate-control"] == "1"
            return httpx.Response(e.shutdown, json={})
        if str(request.url) == RUNTIME + "/api/health":
            return httpx.Response(200, json=e.health)
        assert str(request.url) == studio.STUDIO_URL + "/api/health"
        return httpx.Response(200, json=e.editor)

    def find(port, pattern, *, listeners_only):
        assert listeners_only
        entry = "studio.py" if port == 50060 else "runtime.py"
        assert re.search(pattern, f'python "{local / entry}" --port {port}')
        return e.pids

    client_factory = httpx.AsyncClient
    monkeypatch.setattr(studio.httpx, "AsyncClient", lambda **kw: client_factory(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(studio, "_port_free", lambda: e.editor is None)
    monkeypatch.setattr(studio, "find_service_processes", find)
    monkeypatch.setattr(studio, "launch_module", launch)
    with TestClient(app, base_url=PANEL, client=("127.0.0.1", 1234), headers=HEADERS) as client:
        e.client = client
        yield e


def ready(**changes):
    return {"status": "ok", "mode": "studio", "runtime_url": RUNTIME,
            "busy": False, "idle_seconds": 600, **changes}


def test_runtime_launch_and_process_identity(env):
    command = launcher.build_launch_command("tts", env.module).command
    assert command[-3:] == [str(env.project / "local/start-runtime.ps1"), "-Port", "50123"]
    pattern = launcher.cosyvoice_process_pattern(str(env.project))
    spec = launcher.launch_spec("tts", "cosyvoice")
    for entry in ("webui.py", "local/runtime.py"):
        args = f'python "{env.project / entry}" --port 50123'
        assert spec.matches(args) and re.search(pattern, args)
    assert not re.search(pattern, f'python "{env.project}/local/studio.py" --port 50123')
    assert not re.search(pattern, 'python "D:/Other/local/runtime.py" --port 50123')
    assert not spec.matches("python local/studio.py --port 50060")
    assert "studio" not in env.store.config["modules"]
    assert not env.requests and not env.launches


@pytest.mark.parametrize("idle", [0, 600])
def test_start_once_and_reuse(env, idle):
    client = env.client
    assert client.get(API).json()["state"] == "stopped"
    assert client.post(API + "/open", json={"idle_seconds": idle}).json()["state"] == "starting"
    assert client.post(API + "/open").json()["state"] == "starting"
    launch, = env.launches
    assert launch.cwd == str(env.project)
    assert launch.command[-7:] == [str(env.project / "local/start-studio.ps1"), "-Port", "50060",
                                  "-RuntimeUrl", RUNTIME, "-IdleSeconds", str(idle)]
    env.editor = ready(idle_seconds=idle)
    assert client.get(API).json()["state"] == "ready"
    result = client.post(API + "/open").json()
    assert result["idle_seconds"] == idle and result["url"] == studio.STUDIO_URL + "/"
    assert len(env.launches) == 1


def test_stop_only_matching_idle_editor(env):
    env.editor = ready(busy=True)
    assert env.client.post(API + "/stop").status_code == 409
    env.editor = ready()
    env.pids = []
    assert env.client.post(API + "/stop").status_code == 409
    assert all(r.method == "GET" for r in env.requests)
    env.pids = [123]
    env.shutdown = 409
    assert env.client.post(API + "/stop").status_code == 409
    env.shutdown = 200
    for _ in range(2):
        assert env.client.post(API + "/stop").json()["state"] == "stopping"
    assert sum(r.method == "POST" for r in env.requests) == 2
    env.editor = None
    assert env.client.post(API + "/stop").json()["state"] == "stopped"


@pytest.mark.parametrize("other", [{}, ready(mode="runtime"), ready(runtime_url="http://127.0.0.1:50000"),
                                    ready(busy=None), ready(status="failed")])
def test_dont_touch_foreign_listener(env, other):
    env.editor = other
    for action in ("open", "stop"):
        assert env.client.post(API + "/" + action).status_code == 409
    assert not env.launches and all(r.method == "GET" for r in env.requests)


def test_auth_origin_and_input_restrictions(env):
    client = env.client
    assert client.get(API, headers={"X-SoulMate-Token": "wrong"}).status_code == 401
    assert client.post(API + "/stop", headers={"Origin": "http://other.test"}).status_code == 403
    assert client.get(API, headers={"Host": "other.test"}).status_code == 403
    remote = TestClient(env.app, base_url=PANEL, client=("192.0.2.1", 123), headers=HEADERS)
    assert remote.get(API).status_code == 403
    for payload in ({"idle_seconds": False}, {"idle_seconds": 999}, {"port": 80},
                    {"runtime_url": "http://other.test"}, {"project_path": "E:/other"}):
        assert client.post(API + "/open", json=payload).status_code == 400
    env.store.update({"modules": {"tts": {"base_url": "http://example.com:50123"}}})
    assert client.post(API + "/open").status_code == 400
    assert not env.requests and not env.launches


def test_full_and_runtime_failures(env):
    for health in ({"status": "ok", "mode": "full"}, {"status": "ok", "sample_rate": 24000, "voices": []}):
        env.health = health
        assert env.client.post(API + "/open").json() == {"state": "full", "url": RUNTIME + "/"}
    for health in ({"status": "ok"}, {"status": "ok", "mode": "other"}, {"status": "starting"}):
        env.health = health
        assert env.client.post(API + "/open").status_code == 409
    assert not env.launches
    env.health = {"status": "ok", "mode": "runtime"}
    assert env.client.post(API + "/open").json()["state"] == "starting"
    env.process.returncode = 1
    failed = env.client.get(API).json()
    assert failed["state"] == "failed" and "studio.log" in failed["message"]


def test_studio_start_rejects_mismatch_and_immediate_exit(env, monkeypatch):
    env.pids = []
    assert env.client.post(API + "/open").status_code == 409
    assert not env.launches
    env.pids = [42]
    monkeypatch.setattr(studio, "launch_module", lambda *a, **kw: {"state": "exited", "exit_code": 2})
    failure = env.client.post(API + "/open")
    assert failure.status_code == 502 and "studio.log" in failure.json()["detail"]
    assert env.client.get(API).json()["state"] == "failed"


def test_tts_launch_guard_does_not_spawn_on_occupied_port(env, monkeypatch):
    from soulmate import pipeline

    monkeypatch.setattr(pipeline, "_tcp_listening", lambda host, port: port == 50123)
    monkeypatch.setattr(pipeline, "launch_module", lambda *a, **kw: pytest.fail("duplicate launch"))
    response = env.client.post("/api/modules/tts/launch")
    assert response.status_code == 400 and "50123" in response.json()["detail"]


def test_mode_and_preview_voice_are_transient(env, monkeypatch):
    adapter = env.app.state.manager.adapter("tts")
    calls = []

    async def synth(text, *, voice=None, speed=None):
        calls.append(voice)
        return TTSResult(audio=b"RIFFpreview")

    async def get_health(*args, **kwargs):
        return env.health

    monkeypatch.setattr(adapter, "synth", synth)
    monkeypatch.setattr(adapter, "_get_json", get_health)
    assert asyncio.run(adapter.health()).info["mode"] == "runtime"
    env.health = ready()
    assert not asyncio.run(adapter.health()).ok
    for payload in ({"text": "你好", "voice": "Alice"}, {"text": "你好"}):
        assert env.client.post("/api/announcements/preview", json=payload).content == b"RIFFpreview"
    assert calls == ["Alice", None]
    assert env.store.config["modules"]["tts"] == env.module
