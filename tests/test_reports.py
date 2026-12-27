"""Exercise external reports through HTTP and the real queue with local adapter doubles."""

import json

import pytest
from fastapi.testclient import TestClient

from test_core import FakeASR, FakeAvatar, FakeLLM, FakeTTS, make_app, make_store, make_wav, wait_for_run

ACCESS = "/api/report-access"
API = "/api/reports/v1"
LOCAL = {"base_url": "http://127.0.0.1:50050", "client": ("127.0.0.1", 1234)}


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.delenv("SOULMATE_ACCESS_TOKEN", raising=False)
    return make_store(tmp_path, pipeline={"auto_launch_modules": False, "tts_playback": "browser"})


def enable(client):
    res = client.put(ACCESS, json={"enabled": True})
    assert res.status_code == 200, res.text
    assert set(res.json()) == {"enabled", "counts", "recent"}
    assert res.json()["enabled"] is True


def test_report_gate_persistence_and_scope(store):
    app = make_app(store)
    with TestClient(app, **LOCAL) as client:
        assert client.get(ACCESS).json()["enabled"] is False
        assert client.post(API + "/audio").status_code == 403
        assert client.put(ACCESS, json={"enabled": "false"}).status_code == 422
        assert client.put(ACCESS, json={"enabled": True}, headers={"Origin": "http://other"}).status_code == 403
        assert client.post(ACCESS + "/rotate").status_code == 404
        enable(client)
        assert "security" not in app.openapi()["paths"][API + "/text"]["post"]
        for headers in ({"Host": "other"}, {"Origin": "https://other"}, {"Origin": "null"}):
            assert client.post(API + "/text", headers=headers, json={"text": "test"}).status_code == 403
        queued = client.post(API + "/text", json={"text": "早上好"}).json()
        run = wait_for_run(client, queued["id"])
        assert run["report"] == {"client": "127.0.0.1"}
        assert client.get(queued["status_url"]).json()["status"] == "succeeded"
        client.put(ACCESS, json={"enabled": False})
        assert client.get(queued["status_url"]).status_code == 403
        assert client.get(queued["status_url"] + "/audio").status_code == 403
        assert client.post(API + "/text", json={"text": "test"}).status_code == 403
        assert client.get(ACCESS).json()["counts"]["text"] == 1
    with TestClient(make_app(store), **LOCAL) as client:
        assert not client.get(ACCESS).json()["enabled"]
        enable(client)
        assert client.get(queued["status_url"]).status_code == 200
        assert client.get(ACCESS).json()["recent"][0]["id"] == queued["id"]
    with TestClient(make_app(store), **LOCAL) as client:
        assert client.get(ACCESS).json()["enabled"]


def test_legacy_access_settings_only_keep_switch(store):
    path = store.data_dir / "report-access.json"
    path.write_text(json.dumps({"enabled": True, "digest": "ab" * 32, "preview": "old"}))
    with TestClient(make_app(store), **LOCAL) as client:
        assert client.get(ACCESS).json() == {
            "enabled": True, "counts": {"audio": 0, "text": 0, "performance": 0}, "recent": []}
        client.put(ACCESS, json={"enabled": False})
        assert json.loads(path.read_text()) == {"enabled": False}


@pytest.mark.parametrize("token", ["", "panel-token"])
def test_reports_are_local_and_independent_of_panel_token(store, monkeypatch, token):
    monkeypatch.setenv("SOULMATE_ACCESS_TOKEN", token)
    app = make_app(store)
    panel = {"X-SoulMate-Token": token}
    with TestClient(app, **LOCAL) as client:
        if token:
            assert client.get(ACCESS).status_code == 401
        assert client.put(ACCESS, headers=panel, json={"enabled": True}).status_code == 200
        response = client.post(API + "/text", json={"text": "hello"})
        assert response.status_code == 202
        url = response.json()["status_url"]
        assert client.get(url).status_code == 200
        with TestClient(app, base_url=LOCAL["base_url"], client=("192.0.2.10", 321)) as remote:
            assert remote.get(ACCESS, headers=panel).status_code == 403
            assert remote.post(API + "/text", headers=panel, json={"text": "hello"}).status_code == 403
            assert remote.get(url).status_code == 403
            assert remote.get(url + "/audio").status_code == 403
            assert remote.get("/api/config").status_code in (401, 403)
            assert remote.post("/api/pipeline/text", json={"text": "hello"}).status_code in (401, 403)
        assert client.get(ACCESS, headers=panel).json()["counts"]["text"] == 1


def test_all_report_routes_share_output_and_history(store):
    asr, llm, tts, avatar = FakeASR(text="语音输入"), FakeLLM(content="回复"), FakeTTS(), FakeAvatar(ready=True)
    app = make_app(store, {"asr": asr, "llm": llm, "tts": tts, "avatar": avatar})
    with TestClient(app, **LOCAL) as client:
        enable(client)
        wave = make_wav()
        cue = {"type": "motion", "name": "wave"}
        requests = {
            "audio": {"files": {"file": ("input.wav", wave, "audio/wav")}},
            "text": {"json": {"text": "文本输入"}},
            "performance": {"json": {"segments": [
                {"text": "开始", "actions": [cue], "voice": "voiceB", "speed": 1.25},
                {"text": "完成", "actions": [{"type": "expression", "name": "unknown"}]},
            ]}},
        }
        for kind, kwargs in requests.items():
            response = client.post(API + "/" + kind, **kwargs)
            assert response.status_code == 202, response.text
            job = response.json()
            assert job["status"] == "queued"
            run = wait_for_run(client, job["id"])
            assert run["origin"] == "api_" + kind
            result = client.get(job["status_url"]).json()
            assert result["status"] == "succeeded", run
            assert result["audio_output"] == "avatar" and result["avatar_active"]
            assert result["stages"]["asr"] == ("done" if kind == "audio" else "skipped")
            assert result["stages"]["llm"] == ("skipped" if kind == "performance" else "done")
            assert not {"session_id", "usage", "report", "provider", "error"}.intersection(result)
            assert client.get(result["audio_url"]).content.startswith(b"RIFF")
        assert len(asr.calls) == 1 and asr.calls[0][-1] == len(wave)
        assert llm.messages == ["语音输入", "文本输入"]
        assert tts.texts == ["回复", "回复", "开始", "完成"]
        assert tts.voice_calls[-2:] == ["voiceB", None] and tts.speed_calls[-2:] == [1.25, None]
        assert avatar.commands[-2]["actions"] == [cue] and "actions" not in avatar.commands[-1]
        assert result["segments"][1]["start_ms"] == 200
        panel_id = client.post("/api/pipeline/text", json={"text": "面板输入"}).json()["run"]["id"]
        wait_for_run(client, panel_id)
        assert client.get(f"{API}/runs/{panel_id}").status_code == 404
        assert client.get(f"{API}/runs/{panel_id}/audio").status_code == 404
        activity = client.get(ACCESS).json()
        assert activity["counts"] == {"audio": 1, "text": 1, "performance": 1}
        assert [r["kind"] for r in activity["recent"]] == ["performance", "text", "audio"]
        assert "文本输入" not in str(activity)


def test_direct_performance_respects_output_preferences_without_asr_or_llm(store):
    store.update({"modules": {"asr": {"enabled": False}, "llm": {"enabled": False}},
                  "pipeline": {"tts_playback": "manual", "tts_live": True, "tts_timeline": False,
                               "tts_dynamic_voice": False, "tts_dynamic_speed": False}})
    tts, avatar = FakeTTS(), FakeAvatar(ready=True)
    with TestClient(make_app(store, {"tts": tts, "avatar": avatar}), **LOCAL) as client:
        enable(client)
        segments = [{"text": "**测试**", "speed": 1.1, "voice": "voiceA",
                     "actions": [{"type": "motion", "name": "wave"}]}]
        job = client.post(API + "/performance", json={"segments": segments}).json()
        run = wait_for_run(client, job["id"])
        assert run["status"] == "succeeded" and run["audio_output"] == "manual"
        assert tts.texts == ["测试"] and tts.voice_calls == tts.speed_calls == [None]
        assert not avatar.commands
        failed = client.post(API + "/text", json={"text": "test"}).json()
        assert wait_for_run(client, failed["id"])["status"] == "failed"
        assert client.get(failed["status_url"]).json()["stages"]["llm"] == "failed"
        assert client.get(ACCESS).json()["recent"][0]["status"] == "failed"


def test_reject_invalid_reports_before_enqueue(store):
    store.update({"pipeline": {"max_text_chars": 100, "max_audio_mb": 1}})
    with TestClient(make_app(store), **LOCAL) as client:
        enable(client)
        for bad in (None, [], [{}], [{"text": "  "}], [{"text": "ok"}] * 33,
                    [{"text": "ok", "speed": True}], [{"text": "ok", "speed": 3}],
                    [{"text": "ok", "actions": [{"type": "stop", "name": "stop"}]}],
                    [{"text": "ok", "audio": "fake"}]):
            response = client.post(API + "/performance", json={"segments": bad})
            assert response.status_code == 422, response.text
        assert client.post(API + "/performance",
                           json={"segments": [{"text": "长" * 55}] * 2}).status_code == 400
        assert client.post(API + "/text", json={"text": 1}).status_code == 422
        assert client.post(API + "/text", json={"text": " "}).status_code == 422
        assert client.post(API + "/text", json={"text": "x" * 101}).status_code == 400
        for data, code in [(b"", 400), (b"a" * (1024 * 1024 + 1), 413)]:
            response = client.post(API + "/audio", files={"file": ("a.wav", data, "audio/wav")})
            assert response.status_code == code
        assert not client.get(ACCESS).json()["recent"]
