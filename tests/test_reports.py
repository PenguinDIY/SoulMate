"""Exercise external reports through HTTP and the real queue with local adapter doubles."""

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
    return {"Authorization": "Bearer " + res.json()["key"]}


def test_report_gate_rotation_persistence_and_scope(store):
    app = make_app(store)
    with TestClient(app, **LOCAL) as client:
        assert client.get(ACCESS).json()["enabled"] is False
        assert client.post(API + "/audio").status_code == 403
        assert client.put(ACCESS, json={"enabled": "false"}).status_code == 422
        assert client.put(ACCESS, json={"enabled": True}, headers={"Origin": "http://other"}).status_code == 403
        assert client.post(ACCESS + "/rotate", headers={"Host": "other"}).status_code == 403
        key = enable(client)
        secret = key["Authorization"].split()[1]
        assert secret not in client.get(ACCESS).text
        assert secret not in client.get("/api/config").text
        assert secret not in (store.data_dir / "report-access.json").read_text()
        assert client.post(API + "/text", json={}).status_code == 401
        assert client.get(API + "/runs/x", headers={"Authorization": "Bearer wrong"}).status_code == 401
        queued = client.post(API + "/text", headers=key, json={"text": "早上好"}).json()
        run = wait_for_run(client, queued["id"])
        assert secret not in str(run)
        assert client.get(queued["status_url"], headers=key).json()["status"] == "succeeded"
        client.put(ACCESS, json={"enabled": False})
        assert client.get(queued["status_url"], headers=key).status_code == 403
        assert client.post(API + "/text", headers=key, json={"text": "test"}).status_code == 403
        assert client.get(ACCESS).json()["counts"]["text"] == 1
    with TestClient(make_app(store), **LOCAL) as client:
        assert not client.get(ACCESS).json()["enabled"]
        assert "key" not in client.put(ACCESS, json={"enabled": True}).json()
        assert client.get(queued["status_url"], headers=key).status_code == 200
        new = {"Authorization": "Bearer " + client.post(ACCESS + "/rotate").json()["key"]}
        assert client.get(queued["status_url"], headers=key).status_code == 401
        assert client.get(queued["status_url"], headers=new).status_code == 404
        assert client.get(queued["status_url"] + "/audio", headers=new).status_code == 404
        assert client.get(ACCESS).json()["recent"][0]["id"] == queued["id"]
    with TestClient(make_app(store), **LOCAL) as client:
        assert client.get(ACCESS).json()["enabled"]
        assert client.post(API + "/text", headers=new, json={"text": "again"}).status_code == 202


@pytest.mark.parametrize("token", ["", "panel-token"])
def test_remote_reports_do_not_open_panel(store, monkeypatch, token):
    monkeypatch.setenv("SOULMATE_ACCESS_TOKEN", token)
    app = make_app(store)
    panel = {"X-SoulMate-Token": token}
    with TestClient(app, **LOCAL, headers=panel) as client:
        key = enable(client)
        with TestClient(app, base_url="http://127.0.0.1:50050", client=("192.0.2.10", 321)) as remote:
            assert remote.get(ACCESS, headers=panel).status_code == 403
            assert remote.post(ACCESS + "/rotate", headers=panel).status_code == 403
            assert remote.post(API + "/text", headers=panel, json={"text": "hello"}).status_code == 401
            assert remote.get("/api/config", headers=key).status_code in (401, 403)
            assert remote.post("/api/pipeline/text", headers=key, json={"text": "hello"}).status_code in (401, 403)
            assert remote.post(API + "/text", headers=key, json={"text": "hello"}).status_code == 202
            assert client.get(ACCESS).json()["recent"][0]["client"] == "192.0.2.10"


def test_all_report_routes_share_output_and_history(store):
    asr, llm, tts, avatar = FakeASR(text="语音输入"), FakeLLM(content="回复"), FakeTTS(), FakeAvatar(ready=True)
    app = make_app(store, {"asr": asr, "llm": llm, "tts": tts, "avatar": avatar})
    with TestClient(app, **LOCAL) as client:
        key = enable(client)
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
            response = client.post(API + "/" + kind, headers=key, **kwargs)
            assert response.status_code == 202, response.text
            job = response.json()
            assert job["status"] == "queued"
            run = wait_for_run(client, job["id"])
            assert run["origin"] == "api_" + kind
            result = client.get(job["status_url"], headers=key).json()
            assert result["status"] == "succeeded", run
            assert result["audio_output"] == "avatar" and result["avatar_active"]
            assert result["stages"]["asr"] == ("done" if kind == "audio" else "skipped")
            assert result["stages"]["llm"] == ("skipped" if kind == "performance" else "done")
            assert not {"session_id", "usage", "report", "provider", "error"}.intersection(result)
            assert client.get(result["audio_url"]).status_code == 401
            assert client.get(result["audio_url"], headers=key).content.startswith(b"RIFF")
        assert len(asr.calls) == 1 and asr.calls[0][-1] == len(wave)
        assert llm.messages == ["语音输入", "文本输入"]
        assert tts.texts == ["回复", "回复", "开始", "完成"]
        assert tts.voice_calls[-2:] == ["voiceB", None] and tts.speed_calls[-2:] == [1.25, None]
        assert avatar.commands[-2]["actions"] == [cue] and "actions" not in avatar.commands[-1]
        assert result["segments"][1]["start_ms"] == 200
        panel_id = client.post("/api/pipeline/text", json={"text": "面板输入"}).json()["run"]["id"]
        wait_for_run(client, panel_id)
        assert client.get(f"{API}/runs/{panel_id}", headers=key).status_code == 404
        assert client.get(f"{API}/runs/{panel_id}/audio", headers=key).status_code == 404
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
        key = enable(client)
        segments = [{"text": "**测试**", "speed": 1.1, "voice": "voiceA",
                     "actions": [{"type": "motion", "name": "wave"}]}]
        job = client.post(API + "/performance", headers=key, json={"segments": segments}).json()
        run = wait_for_run(client, job["id"])
        assert run["status"] == "succeeded" and run["audio_output"] == "manual"
        assert tts.texts == ["测试"] and tts.voice_calls == tts.speed_calls == [None]
        assert not avatar.commands
        failed = client.post(API + "/text", headers=key, json={"text": "test"}).json()
        assert wait_for_run(client, failed["id"])["status"] == "failed"
        assert client.get(failed["status_url"], headers=key).json()["stages"]["llm"] == "failed"
        assert client.get(ACCESS).json()["recent"][0]["status"] == "failed"


def test_reject_invalid_reports_before_enqueue(store):
    store.update({"pipeline": {"max_text_chars": 100, "max_audio_mb": 1}})
    with TestClient(make_app(store), **LOCAL) as client:
        key = enable(client)
        for bad in (None, [], [{}], [{"text": "  "}], [{"text": "ok"}] * 33,
                    [{"text": "ok", "speed": True}], [{"text": "ok", "speed": 3}],
                    [{"text": "ok", "actions": [{"type": "stop", "name": "stop"}]}],
                    [{"text": "ok", "audio": "fake"}]):
            response = client.post(API + "/performance", headers=key, json={"segments": bad})
            assert response.status_code == 422, response.text
        assert client.post(API + "/performance", headers=key,
                           json={"segments": [{"text": "长" * 55}] * 2}).status_code == 400
        assert client.post(API + "/text", headers=key, json={"text": 1}).status_code == 422
        assert client.post(API + "/text", headers=key, json={"text": " "}).status_code == 422
        assert client.post(API + "/text", headers=key, json={"text": "x" * 101}).status_code == 400
        for data, code in [(b"", 400), (b"a" * (1024 * 1024 + 1), 413)]:
            response = client.post(API + "/audio", headers=key, files={"file": ("a.wav", data, "audio/wav")})
            assert response.status_code == code
        assert not client.get(ACCESS).json()["recent"]
