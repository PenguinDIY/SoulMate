"""Tests for configuration, audio helpers, the HTTP API and the pipeline."""

from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import threading
import time
import wave
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from soulmate.adapters.base import ASRResult, AdapterError, HealthResult, LLMResult, TTSChunk, TTSResult
from soulmate.adapters.tts import CosyVoiceAdapter
from soulmate.adapters.llm import AnimusAdapter
from soulmate.adapters.wake import KWSWakeAdapter, ManualWakeAdapter, PollResult, WakeRecording
from soulmate.playback import PlaybackError
from soulmate.app import create_app
from soulmate.audio import (
    audio_extension,
    clean_for_speech,
    split_speech_segments,
    strip_wake_prefix,
    wav_duration,
    wav_to_pcm,
)
from soulmate.config import (
    DEFAULT_PIPELINE,
    SettingsStore,
    avatar_display_url,
    default_config,
    normalize_config,
)
from soulmate.keywords import KeywordSyncError, keyword_lines, sync_kws_keywords
import soulmate.keywords as keywords_module
from soulmate.launcher import (
    LaunchCommand,
    LaunchError,
    build_launch_command,
    launch_module,
)
import soulmate.launcher as launcher_module
import soulmate.pipeline as pipeline_module

ROLES = ("wake", "asr", "llm", "tts", "avatar")


@pytest.fixture(autouse=True)
def clean_soulmate_env(monkeypatch):
    monkeypatch.setattr(pipeline_module, "play_wav_file", lambda *args, **kwargs: None)
    for name in (
        "SOULMATE_ACCESS_TOKEN",
        "SOULMATE_KWS_URL",
        "SOULMATE_ASR_URL",
        "SOULMATE_LLM_URL",
        "SOULMATE_TTS_URL",
        "SOULMATE_AVATAR_URL",
    ):
        monkeypatch.delenv(name, raising=False)


def make_wav(seconds: float = 0.2, rate: int = 16000) -> bytes:
    frames = int(seconds * rate)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(rate)
        writer.writeframes(b"\x00\x00" * frames)
    return buffer.getvalue()


def make_store(tmp_path, *, wake_kind: str = "manual", wake_enabled: bool = False, pipeline=None):
    store = SettingsStore(tmp_path / "data")
    wake = {"kind": wake_kind, "enabled": wake_enabled}
    if wake_kind == "kws":
        wake["base_url"] = "http://127.0.0.1:50020"
        wake["options"] = {"poll_interval": 0.5}
    store.update({"modules": {"wake": wake}})
    if pipeline:
        store.update({"pipeline": pipeline})
    return store


class FakeAdapter:
    role = ""
    kind = "fake"
    label = "Fake adapter"
    base_url = "http://fake.local"
    supports_watch = False

    def __init__(self, **kwargs):
        self.options = {}
        self.closed = False

    async def health(self):
        return HealthResult(True, "ready", "fake ready", {"fake": True}, 1.0)

    async def remote_state(self):
        health = await self.health()
        return {"capabilities": {}, "health": health.as_dict()}

    async def aclose(self):
        self.closed = True


class FakeASR(FakeAdapter):
    role = "asr"
    kind = "asr"
    label = "Fake ASR"

    def __init__(self, text: str = "你好，小智！今天天气怎么样？", language: str = "zh", error=None):
        super().__init__()
        self.text = text
        self.language = language
        self.error = error
        self.calls = []

    async def transcribe(self, audio, filename, content_type):
        self.calls.append((filename, content_type, len(audio)))
        if self.error:
            raise self.error
        return ASRResult(text=self.text, language=self.language)

    async def remote_state(self):
        health = await self.health()
        return {
            "capabilities": {"transcribe": True},
            "health": health.as_dict(),
            "note": "fake ASR remote state",
        }


class FakeLLM(FakeAdapter):
    role = "llm"
    kind = "animus"
    label = "Fake LLM"

    def __init__(
        self,
        content: str = "**Hello** [there](https://example.com) 👋",
        error=None,
    ):
        super().__init__()
        self.content = content
        self.error = error
        self.messages = []

    async def chat(self, message, *, on_delta=None):
        self.messages.append(message)
        if self.error:
            raise self.error
        if on_delta:
            on_delta("Hel")
            on_delta("lo")
        return LLMResult(
            content=self.content,
            model="fake-model",
            provider="fake-provider",
            session_id="sess-1",
            usage={"total_tokens": 7},
        )


class AvatarLLM(FakeLLM):
    """Fake avatar-aware LLM that records the capability payload it received."""

    supports_avatar_control = True

    def __init__(self, content: str = "好的", avatar: dict | None = None):
        super().__init__(content=content)
        self.avatar_plan = avatar or {}
        self.avatar_contexts = []

    async def chat(self, message, *, on_delta=None, avatar=None):
        self.messages.append(message)
        self.avatar_contexts.append(avatar)
        if self.error:
            raise self.error
        if on_delta:
            on_delta(self.content)
        return LLMResult(
            content=self.content,
            model="fake-model",
            provider="fake-provider",
            session_id="sess-1",
            usage={"total_tokens": 7},
            avatar=dict(self.avatar_plan),
        )


class SerialLLM(FakeLLM):
    """Records the maximum number of chats that ran at the same time."""

    def __init__(self):
        super().__init__(content="ok")
        self.active = 0
        self.max_active = 0

    async def chat(self, message, *, on_delta=None):
        self.messages.append(message)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(0.25)
            if on_delta:
                on_delta("ok")
            return LLMResult(content="ok", model="serial-model", provider="fake")
        finally:
            self.active -= 1


class FakeTTS(FakeAdapter):
    role = "tts"
    kind = "cosyvoice"
    label = "Fake TTS"

    def __init__(self, audio: bytes | None = None, error=None):
        super().__init__()
        self.audio = audio or make_wav()
        self.error = error
        self.texts = []
        self.voice_choices = ["voiceA", "voiceB"]
        self.voice_calls = []
        self.speed_calls = []

    async def voices(self):
        return list(self.voice_choices)

    async def synth(self, text, *, voice=None, speed=None):
        self.texts.append(text)
        self.voice_calls.append(voice)
        self.speed_calls.append(speed)
        if self.error:
            raise self.error
        return TTSResult(audio=self.audio)


class FakeOffloadTTS(FakeTTS):
    """CosyVoice double with VRAM-offload state and remote actions."""

    def __init__(self):
        super().__init__()
        self.loaded = True
        self.text_states = []
        self.actions = []

    async def health(self):
        return HealthResult(
            True,
            "ready",
            "",
            {
                "offload": {
                    "state": "loaded" if self.loaded else "offloaded",
                    "loaded": self.loaded,
                    "paused": False,
                    "active_requests": 0,
                }
            },
            1.0,
        )

    async def synth(self, text, *, voice=None, speed=None):
        self.text_states.append((text, self.loaded))
        if not self.loaded:
            # CosyVoice loads the model on demand for any TTS request.
            self.loaded = True
        return await super().synth(text, voice=voice, speed=speed)

    async def remote_action(self, payload):
        action = str(payload.get("action") or "")
        self.actions.append(action)
        changed = False
        if action == "offload" and self.loaded:
            self.loaded = False
            changed = True
        elif action == "load" and not self.loaded:
            self.loaded = True
            changed = True
        elif action not in ("offload", "load"):
            raise ValueError("Unsupported CosyVoice action")
        return {"ok": True, "changed": changed, "action": action}


class FakeStreamingTTS(FakeTTS):
    def __init__(self, chunks=None, stream_error=None):
        super().__init__()
        self.chunks = chunks or [b"\x00\x00" * 1200, b"\x00\x00" * 1200]
        self.stream_error = stream_error
        self.streamed = False

    async def synth_stream(self, text):
        self.streamed = True
        self.texts.append(text)
        for index, chunk in enumerate(self.chunks):
            yield TTSChunk(audio=chunk, sample_rate=24000)
            if self.stream_error is not None and index == len(self.chunks) - 1:
                raise self.stream_error


class GateSecondSegmentTTS(FakeTTS):
    """Blocks on the second call until a test releases it."""

    def __init__(self, release: threading.Event):
        super().__init__()
        self.release = release
        self.second_started = threading.Event()
        self._calls = 0

    async def synth(self, text, *, voice=None, speed=None):
        self._calls += 1
        self.texts.append(text)
        self.voice_calls.append(voice)
        self.speed_calls.append(speed)
        if self._calls == 2:
            self.second_started.set()
            await asyncio.to_thread(self.release.wait, 3.0)
        return TTSResult(audio=self.audio)


class FlakyFirstSegmentTTS(FakeTTS):
    """Fails the first sentence request but succeeds on retry."""

    async def synth(self, text, *, voice=None, speed=None):
        self.texts.append(text)
        self.voice_calls.append(voice)
        self.speed_calls.append(speed)
        if len(self.texts) == 1:
            raise AdapterError("first segment broke")
        return TTSResult(audio=self.audio)


class FlakySecondSegmentTTS(FakeTTS):
    """Fails a follow-up sentence, then succeeds when that segment is retried."""

    async def synth(self, text, *, voice=None, speed=None):
        self.texts.append(text)
        self.voice_calls.append(voice)
        self.speed_calls.append(speed)
        if len(self.texts) == 2:
            raise AdapterError("second segment broke")
        return TTSResult(audio=self.audio)


class FakeStreamPlayer:
    def __init__(self, sample_rate, channels=1, sample_width=2):
        self.sample_rate = sample_rate
        self.channels = channels
        self.sample_width = sample_width
        self.chunks = []
        self.finished = False
        self.aborted = False

    def write(self, data):
        self.chunks.append(bytes(data))

    def finish(self, timeout=None):
        self.finished = True
        return True

    def abort(self):
        self.aborted = True


class FakeAvatar(FakeAdapter):
    role = "avatar"
    kind = "avatar"
    label = "Fake Avatar"
    base_url = "http://127.0.0.1:50030"

    def __init__(self, ready: bool = False, ok: bool = True, actions=None):
        super().__init__()
        self.options = {"timeout_seconds": 5.0}
        self.ready = ready
        self.ok = ok
        self.actions = actions if actions is not None else [
            {"name": "smile", "type": "expression", "description": "微笑"},
            {"name": "wave", "type": "motion", "description": "挥手"},
        ]
        self.commands = []
        self.remote_actions = []

    async def health(self):
        return HealthResult(
            self.ok,
            "ready" if self.ok else "offline",
            "",
            {
                "model": "FakeAvatar",
                "clients": 1 if self.ready else 0,
                "ready_clients": 1 if self.ready else 0,
            },
            1.0,
        )

    async def display_ready(self):
        return self.ready

    async def capabilities(self):
        return {"actions": [dict(item) for item in self.actions], "model": {"name": "FakeAvatar"}}

    async def command(self, payload, *, wait=False, timeout=None):
        self.commands.append(dict(payload))
        if not self.ok or not self.ready:
            return {"ok": False, "id": len(self.commands), "status": "timeout"}
        return {
            "ok": True,
            "id": len(self.commands),
            "status": "completed",
            "action": payload.get("type"),
        }

    async def remote_action(self, payload):
        self.remote_actions.append(dict(payload))
        return {"ok": True, "action": payload.get("action")}


class DelayedAvatar(FakeAvatar):
    """Display readiness appears after the first startup poll."""

    def __init__(self):
        super().__init__(ready=False)
        self.display_checks = 0

    async def display_ready(self):
        self.display_checks += 1
        if self.display_checks >= 2:
            self.ready = True
        return self.ready


class FakeWake(FakeAdapter):
    role = "wake"
    kind = "kws"
    label = "Fake KWS"
    base_url = "http://127.0.0.1:50020"
    supports_watch = True

    def __init__(self, recording=None):
        super().__init__()
        self.options = {"poll_interval": 0.2}
        self.baseline_calls = 0
        self.poll_cursors = []
        self._polls = 0
        self.recording = recording or WakeRecording(
            id="rec-1",
            audio=make_wav(),
            filename="rec-1.wav",
            content_type="audio/wav",
            metadata={"id": "rec-1"},
        )

    async def baseline_cursor(self):
        self.baseline_calls += 1
        return 5

    async def poll(self, cursor):
        self.poll_cursors.append(cursor)
        self._polls += 1
        if self._polls == 1:
            return PollResult(cursor=7, recordings=[self.recording], errors=[])
        return PollResult(cursor=cursor, recordings=[], errors=[])


def make_app(store, fakes=None):
    app = create_app(store)
    manager = app.state.manager
    manager._adapters["wake"] = ManualWakeAdapter(manager._config["modules"]["wake"])
    manager._adapters["asr"] = FakeASR()
    manager._adapters["llm"] = FakeLLM()
    manager._adapters["tts"] = FakeTTS()
    manager._adapters["avatar"] = FakeAvatar()
    if fakes:
        manager._adapters.update(fakes)
    return app


def wait_for_run(client, run_id, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = client.get(f"/api/runs/{run_id}")
        assert response.status_code == 200, response.text
        run = response.json()["run"]
        if run["status"] in ("succeeded", "failed"):
            return run
        time.sleep(0.02)
    raise AssertionError(f"run {run_id} did not finish within {timeout}s")


# ---------- audio helpers ----------


def test_strip_wake_prefix_only_matches_the_beginning():
    words = ["你好小智"]
    assert strip_wake_prefix("你好，小智！今天天气怎么样？", words) == "今天天气怎么样？"
    assert strip_wake_prefix("你好 小智 今天", words) == "今天"
    assert strip_wake_prefix("我觉得你好小智不错", words) == "我觉得你好小智不错"
    assert strip_wake_prefix("小志今天天气怎么样", words) == "小志今天天气怎么样"
    assert strip_wake_prefix("随便说点什么", words) == "随便说点什么"


def test_strip_wake_prefix_prefers_the_longest_phrase():
    words = ["你好", "你好小智"]
    assert strip_wake_prefix("你好小智，走吧", words) == "走吧"
    assert strip_wake_prefix("HELLO WORLD", ["hello"]) == "WORLD"


def test_clean_for_speech_removes_markdown_and_emoji():
    text = "**Hello** [there](https://example.com) 👋\n\n```python\nprint(1)\n```"
    assert clean_for_speech(text) == "Hello there"


def test_split_speech_segments_prefers_sentence_endings():
    assert split_speech_segments("好的。我现在开始。你也可以试试！") == [
        "好的。",
        "我现在开始。",
        "你也可以试试！",
    ]
    assert split_speech_segments("Version 3.14 is out. Mr. Smith is here.") == [
        "Version 3.14 is out.",
        "Mr. Smith is here.",
    ]
    assert split_speech_segments("“你好。”然后离开。") == ["“你好。”", "然后离开。"]
    assert split_speech_segments("   ") == []


def test_split_speech_segments_wraps_long_clauses():
    text = "第一段内容" * 16 + "，" + "第二段内容" * 16 + "。"
    segments = split_speech_segments(text)
    assert len(segments) > 1
    assert all(len(segment) <= 60 for segment in segments)
    assert "".join(segments).replace(" ", "") == text.replace(" ", "")


def test_wav_to_pcm_round_trips_audio_metadata():
    pcm, sample_rate, channels, sample_width = wav_to_pcm(make_wav(0.25, 24000))
    assert sample_rate == 24000
    assert channels == 1
    assert sample_width == 2
    assert len(pcm) == 24000 * 2 // 4
    with pytest.raises(ValueError):
        wav_to_pcm(b"not a wav file")


def test_audio_extension_and_wav_duration():
    assert audio_extension("clip.WAV", "application/octet-stream") == ".wav"
    assert audio_extension("clip.bin", "audio/mpeg; charset=utf-8") == ".mp3"
    assert audio_extension("clip.bin", "audio/webm") == ".webm"
    assert audio_extension("clip.bin", "audio/x-custom") == ".wav"
    with pytest.raises(ValueError):
        audio_extension("clip.bin", "application/octet-stream")
    assert wav_duration(make_wav(0.25)) == pytest.approx(0.25, abs=0.01)
    assert wav_duration(b"not a wav file") is None


# ---------- configuration ----------


def test_avatar_display_url_requires_enabled_module():
    config = default_config()
    assert avatar_display_url(config) == "http://127.0.0.1:50030/"
    config["modules"]["avatar"]["enabled"] = False
    assert avatar_display_url(config) is None
    config["modules"]["avatar"]["enabled"] = True
    config["modules"]["avatar"]["base_url"] = "ftp://127.0.0.1:50030"
    assert avatar_display_url(config) is None


def test_default_and_environment_configuration(monkeypatch, tmp_path):
    monkeypatch.setenv("SOULMATE_LLM_URL", "http://127.0.0.1:17788")
    store = SettingsStore(tmp_path / "data")
    config = store.config
    assert config["version"] == 1
    assert {role: config["modules"][role]["kind"] for role in ROLES} == {
        "wake": "kws",
        "asr": "asr",
        "llm": "animus",
        "tts": "cosyvoice",
        "avatar": "avatar",
    }
    assert config["modules"]["llm"]["base_url"] == "http://127.0.0.1:17788"
    assert config["pipeline"] == DEFAULT_PIPELINE
    assert (tmp_path / "data" / "config.json").is_file()

    with pytest.raises(ValueError):
        store.update({"pipeline": {"tts_playback": "speakers"}})
    updated = store.update(
        {
            "pipeline": {
                "tts_streaming": False,
                "tts_playback": "browser",
                "auto_launch_modules": False,
            }
        }
    )
    assert updated["pipeline"]["tts_streaming"] is False
    assert updated["pipeline"]["tts_playback"] == "browser"
    assert updated["pipeline"]["auto_launch_modules"] is False


def test_wake_word_lexicon_is_top_level_and_migrates_legacy_options(tmp_path):
    store = SettingsStore(tmp_path / "data")
    assert store.config["wake_words"] == ["你好小智"]
    assert store.config["event_phrases"] == []

    legacy = default_config()
    legacy.pop("wake_words", None)
    legacy["modules"]["wake"]["options"]["wake_words"] = ["奶糖", "小智"]
    migrated = normalize_config(legacy)
    assert migrated["wake_words"] == ["奶糖", "小智"]

    with pytest.raises(ValueError):
        store.update({"wake_words": ["bad@word"]})
    with pytest.raises(ValueError):
        store.update({"wake_words": ["a", "a" * 65]})
    updated = store.update({"wake_words": "甲\n乙\n甲"})
    assert updated["wake_words"] == ["甲", "乙"]
    assert store.config["wake_words"] == ["甲", "乙"]


def test_event_phrase_config_validation(tmp_path):
    store = SettingsStore(tmp_path / "data")
    before = store.config
    with pytest.raises(ValueError):
        store.update({"event_phrases": "not a list"})
    with pytest.raises(ValueError):
        store.update({"event_phrases": [{"event": "unknown", "text": "x"}]})
    with pytest.raises(ValueError):
        store.update({"event_phrases": [{"event": "module_launch", "text": "x"}]})
    with pytest.raises(ValueError):
        store.update({"event_phrases": [{"event": "service_start", "text": "  "}]})
    assert store.config == before

    updated = store.update(
        {
            "event_phrases": [
                {"event": "service_start", "text": " 你好 ", "enabled": False},
                {"event": "service_stop", "text": "下次见"},
                {"event": "tts_offload", "text": "显存已释放"},
                {"event": "tts_load", "text": "显存已恢复"},
            ]
        }
    )
    assert updated["event_phrases"] == [
        {"event": "service_start", "text": "你好", "enabled": False},
        {"event": "service_stop", "text": "下次见", "enabled": True},
        {"event": "tts_offload", "text": "显存已释放", "enabled": True},
        {"event": "tts_load", "text": "显存已恢复", "enabled": True},
    ]

    # Older configs may contain events that were removed; they are dropped on load.
    legacy = default_config()
    legacy["event_phrases"] = [
        {"event": "module_launch", "module": "wake", "text": "x"},
        {"event": "service_start", "text": "你好"},
    ]
    migrated = normalize_config(legacy)
    assert migrated["event_phrases"] == [
        {"event": "service_start", "text": "你好", "enabled": True}
    ]


def test_keyword_lines_and_kws_sync(tmp_path, monkeypatch):
    assert keyword_lines(["你好小智", "奶糖"]) == "你好小智 @你好小智\n奶糖 @奶糖\n"
    with pytest.raises(KeywordSyncError):
        keyword_lines(["bad@word"])
    with pytest.raises(KeywordSyncError):
        keyword_lines([])

    project = tmp_path / "KWS"
    (project / "config").mkdir(parents=True)
    (project / "scripts").mkdir()
    raw_file = project / "config" / "keywords_raw.txt"
    generated = project / "config" / "keywords.txt"
    raw_file.write_text("old @old\n", encoding="utf-8")
    generated.write_text("old tokens\n", encoding="utf-8")
    script = project / "scripts" / "build-keywords.ps1"
    script.write_text("", encoding="utf-8")
    module = {"kind": "kws", "launch": {"project_path": str(project)}}

    monkeypatch.setattr(keywords_module, "_find_powershell", lambda: "powershell.exe")
    commands = []

    def success_run(command, **kwargs):
        commands.append(command)
        generated.write_text("new tokens\n", encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout=b"generated 2 keywords")

    monkeypatch.setattr(keywords_module.subprocess, "run", success_run)
    result = sync_kws_keywords(module, ["你好", "奶糖"])
    assert raw_file.read_text(encoding="utf-8") == "你好 @你好\n奶糖 @奶糖\n"
    assert generated.read_text(encoding="utf-8") == "new tokens\n"
    assert result["wake_words"] == ["你好", "奶糖"]
    assert str(script) in commands[0]
    assert commands[0][0] == "powershell.exe"

    def failing_run(command, **kwargs):
        return SimpleNamespace(returncode=1, stdout=b"text2token failed")

    previous_raw = raw_file.read_bytes()
    previous_generated = generated.read_bytes()
    monkeypatch.setattr(keywords_module.subprocess, "run", failing_run)
    with pytest.raises(KeywordSyncError):
        sync_kws_keywords(module, ["新词"])
    assert raw_file.read_bytes() == previous_raw
    assert generated.read_bytes() == previous_generated


def test_wake_word_sync_restarts_the_kws_service_process(tmp_path, monkeypatch):
    store = make_store(tmp_path, wake_kind="kws", wake_enabled=False)
    store.update({"wake_words": ["奶糖", "糖糖"]})
    app = make_app(store)

    monkeypatch.setattr(
        pipeline_module,
        "sync_kws_keywords",
        lambda module, words: {
            "project_path": str(tmp_path),
            "raw_file": "keywords_raw.txt",
            "keywords_file": "keywords.txt",
            "wake_words": list(words),
            "output": "",
        },
    )
    discovery = {"calls": 0}

    def fake_find(port):
        discovery["calls"] += 1
        return [111, 222] if discovery["calls"] == 1 else []

    stopped = []
    monkeypatch.setattr(pipeline_module, "find_kws_processes", fake_find)
    monkeypatch.setattr(
        pipeline_module,
        "stop_local_processes",
        lambda pids: stopped.extend(pids) or [],
    )
    launched = {}
    monkeypatch.setattr(
        pipeline_module,
        "launch_module",
        lambda role, module, log_dir, **kwargs: launched.update(
            {"role": role, "log_dir": str(log_dir)}
        )
        or {"state": "running", "pid": 333, "log_path": "logs/wake.log"},
    )

    with TestClient(app) as client:
        response = client.post("/api/wake-words/sync")
        assert response.status_code == 200, response.text
        sync = response.json()["sync"]
        assert sync["restarted"] is True
        assert sync["pids"] == [111, 222]
        assert sync["wake_words"] == ["奶糖", "糖糖"]
        assert stopped == [111, 222]
        assert launched == {"role": "wake", "log_dir": str(tmp_path / "data" / "logs")}


def test_wake_word_sync_returns_warning_when_kws_is_not_running(tmp_path, monkeypatch):
    store = make_store(tmp_path, wake_kind="kws", wake_enabled=False)
    app = make_app(store)
    monkeypatch.setattr(
        pipeline_module,
        "sync_kws_keywords",
        lambda module, words: {
            "project_path": str(tmp_path),
            "raw_file": "keywords_raw.txt",
            "keywords_file": "keywords.txt",
            "wake_words": list(words),
            "output": "",
        },
    )
    monkeypatch.setattr(pipeline_module, "find_kws_processes", lambda port: [])
    with TestClient(app) as client:
        response = client.post("/api/wake-words/sync")
        assert response.status_code == 200, response.text
        sync = response.json()["sync"]
        assert sync["restarted"] is False
        assert "not" in sync["warning"].lower() or "No KWS service" in sync["warning"]
        assert sync["pids"] == []


def test_config_update_validation_and_ignored_unknown_options(tmp_path):
    store = SettingsStore(tmp_path / "data")
    before = store.config

    with pytest.raises(ValueError):
        store.update({"modules": {"bogus": {}}})
    with pytest.raises(ValueError):
        store.update({"modules": {"asr": {"base_url": "ftp://example.com"}}})
    with pytest.raises(ValueError):
        store.update({"modules": {"wake": {"options": {"poll_interval": 99}}}})
    with pytest.raises(ValueError):
        store.update({"modules": {"asr": {"enabled": "maybe"}}})
    with pytest.raises(ValueError):
        store.update({"pipeline": {"retain_runs": 0}})
    assert store.config == before

    updated = store.update(
        {"modules": {"asr": {"options": {"language": "zh", "unknown_option": 1}}}}
    )
    options = updated["modules"]["asr"]["options"]
    assert options["language"] == "zh"
    assert "unknown_option" not in options
    assert store.config["modules"]["asr"]["options"]["language"] == "zh"


def test_secret_masking_kind_switch_and_clear(tmp_path):
    store = SettingsStore(tmp_path / "data")
    secret = "sk-abcdefghijklmnop"
    store.update(
        {
            "modules": {
                "asr": {
                    "kind": "openai_asr",
                    "base_url": "https://api.example.com/v1",
                    "api_key": secret,
                }
            }
        }
    )
    public = store.public_config()["modules"]["asr"]
    assert "api_key" not in public
    assert public["has_api_key"] is True
    assert public["api_key_preview"] == "sk-a…mnop"
    assert store.config["modules"]["asr"]["api_key"] == secret
    assert store.config["modules"]["asr"]["options"]["model"] == "whisper-1"

    switched = store.update(
        {"modules": {"asr": {"kind": "asr", "base_url": "http://127.0.0.1:50010"}}}
    )
    assert switched["modules"]["asr"]["api_key"] == secret
    assert switched["modules"]["asr"]["options"]["model"] == "sensevoice"

    cleared = store.update({"modules": {"asr": {"clear_api_key": True}}})
    assert cleared["modules"]["asr"]["api_key"] == ""

    store.update({"modules": {"asr": {"api_key": "abc"}}})
    assert store.public_config()["modules"]["asr"]["api_key_preview"] == "•••"


def test_broken_config_is_backed_up_and_replaced(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "config.json").write_text("{broken", encoding="utf-8")
    store = SettingsStore(data_dir)
    assert store.config["modules"]["wake"]["kind"] == "kws"
    backups = list(data_dir.glob("config.broken-*.json"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "{broken"
    assert (data_dir / "config.json").is_file()


# ---------- HTTP API and pipeline ----------


def test_metadata_health_and_remote_endpoints(tmp_path):
    store = make_store(tmp_path)
    app = make_app(store)
    with TestClient(app) as client:
        health = client.get("/api/health").json()
        assert health["ok"] is True and health["name"] == "SoulMate"

        roles = client.get("/api/adapters").json()["roles"]
        by_role = {item["role"]: item for item in roles}
        assert set(by_role) == set(ROLES)
        assert {"asr", "openai_asr"} <= {kind["kind"] for kind in by_role["asr"]["kinds"]}
        language = next(
            field
            for kind in by_role["asr"]["kinds"]
            if kind["kind"] == "asr"
            for field in kind["option_fields"]
            if field["key"] == "language"
        )
        assert language["type"] == "select"
        assert {choice["value"] for choice in language["choices"]} >= {"auto", "zh"}
        asr_kind = next(kind for kind in by_role["asr"]["kinds"] if kind["kind"] == "asr")
        assert asr_kind["launch"]["supported"] is True
        assert "start-asr.ps1" in asr_kind["launch"]["project_hint"]
        openai_asr = next(kind for kind in by_role["asr"]["kinds"] if kind["kind"] == "openai_asr")
        assert openai_asr["launch"]["supported"] is False
        cosyvoice = next(kind for kind in by_role["tts"]["kinds"] if kind["kind"] == "cosyvoice")
        assert cosyvoice["launch"]["supported"] is True
        assert cosyvoice["launch"]["host_supported"] is False
        animus = next(kind for kind in by_role["llm"]["kinds"] if kind["kind"] == "animus")
        assert animus["launch"]["supported"] is True
        avatar_kind = next(kind for kind in by_role["avatar"]["kinds"] if kind["kind"] == "avatar")
        assert avatar_kind["launch"]["supported"] is True
        assert "src/server.js" in avatar_kind["launch"]["project_hint"]

        config = client.get("/api/config").json()
        assert config["auth_required"] is False
        assert "api_key" not in config["config"]["modules"]["asr"]
        assert config["config"]["wake_words"] == ["你好小智"]
        assert {item["key"] for item in config["event_options"]} == {
            "service_start",
            "service_stop",
            "tts_offload",
            "tts_load",
        }

        status = client.get("/api/status").json()
        modules = {module["role"]: module for module in status["modules"]}
        assert set(modules) == set(ROLES)
        assert modules["wake"]["enabled"] is False
        assert modules["wake"]["status"] == "disabled"
        assert all(module["ok"] for module in modules.values() if module["enabled"])
        assert status["watcher"]["state"] == "disabled"

        tested = client.post("/api/modules/asr/test").json()["module"]
        assert tested["ok"] is True and tested["kind"] == "asr"
        remote = client.get("/api/modules/asr/remote").json()
        assert remote["role"] == "asr" and remote["capabilities"] == {"transcribe": True}
        assert client.post("/api/modules/nope/test").status_code == 404
        assert (
            client.put("/api/modules/wake/remote", json={"speaker_threshold": 0.5}).status_code
            == 400
        )
        assert (
            client.post("/api/modules/asr/actions", json={"action": "x"}).status_code == 400
        )


def test_cosyvoice_offload_state_and_actions(monkeypatch):
    adapter = CosyVoiceAdapter({"base_url": "http://127.0.0.1:50000", "options": {}})
    offload = {
        "state": "loaded",
        "loaded": True,
        "idle_seconds": 3.5,
        "idle_timeout_seconds": 60.0,
        "gaming_guard": True,
        "paused": False,
        "active_requests": 0,
        "torch_vram_allocated_mb": 1650.0,
        "process_vram_mb": None,
    }

    async def fake_get_json(path, *, timeout=None, params=None):
        if path == "/api/health":
            return {"status": "ok", "device": "cuda", "offload": offload}
        if path == "/api/voices":
            return {"voices": ["alice"]}
        raise AssertionError(path)

    calls = []

    class FakeResponse:
        def __init__(self, payload):
            self.payload = payload

        def json(self):
            return self.payload

    async def fake_request(method, path, *, timeout=None, **kwargs):
        calls.append((method, path, kwargs, timeout))
        return FakeResponse({"ok": True, "changed": True, "offload": {"state": "offloaded"}})

    monkeypatch.setattr(adapter, "_get_json", fake_get_json)
    monkeypatch.setattr(adapter, "_request", fake_request)

    state = asyncio.run(adapter.remote_state())
    assert state["voices"] == ["alice"]
    assert state["offload"]["state"] == "loaded"
    assert state["capabilities"]["actions"] is True
    assert state["capabilities"]["offload"] is True

    result = asyncio.run(adapter.remote_action({"action": "offload"}))
    assert result["ok"] is True and result["action"] == "offload"
    assert calls[-1][:2] == ("POST", "/api/offload")
    assert calls[-1][2]["params"] == {"wait": "true", "timeout": "30"}
    assert calls[-1][3] == 90.0

    asyncio.run(adapter.remote_action({"action": "load", "force": True}))
    assert calls[-1][:2] == ("POST", "/api/load")
    assert calls[-1][2]["params"] == {"force": "true"}

    with pytest.raises(ValueError):
        asyncio.run(adapter.remote_action({"action": "bogus"}))


def test_cosyvoice_stream_yields_pcm_chunks():
    adapter = CosyVoiceAdapter({"base_url": "http://cosy.local", "options": {"voice": "alice"}})
    seen = {}

    def handler(request):
        seen["payload"] = json.loads(request.content.decode("utf-8"))
        seen["path"] = request.url.path
        return httpx.Response(
            200,
            headers={"content-type": "audio/L16", "x-sample-rate": "24000"},
            content=b"\x00\x01\x02\x03",
        )

    async def collect():
        adapter._http = httpx.AsyncClient(
            transport=httpx.MockTransport(handler), trust_env=False
        )
        try:
            return [chunk async for chunk in adapter.synth_stream("你好")]
        finally:
            await adapter.aclose()

    chunks = asyncio.run(collect())
    assert seen["path"] == "/api/tts"
    assert seen["payload"]["stream"] is True
    assert seen["payload"]["format"] == "pcm"
    assert b"".join(chunk.audio for chunk in chunks) == b"\x00\x01\x02\x03"
    assert all(chunk.sample_rate == 24000 for chunk in chunks)


def test_text_pipeline_success(tmp_path):
    store = make_store(tmp_path)
    llm = FakeLLM()
    tts = FakeTTS()
    app = make_app(store, {"llm": llm, "tts": tts})
    with TestClient(app) as client:
        response = client.post("/api/pipeline/text", json={"text": "你好"})
        assert response.status_code == 200, response.text
        queued = response.json()["run"]
        assert queued["status"] == "queued"
        run = wait_for_run(client, queued["id"])
        assert run["status"] == "succeeded", run
        assert run["origin"] == "panel_text"
        assert run["transcript"] == "你好"
        assert run["reply"] == "**Hello** [there](https://example.com) 👋"
        assert run["reply_for_speech"] == "Hello there"
        assert run["model"] == "fake-model"
        assert run["provider"] == "fake-provider"
        assert run["session_id"] == "sess-1"
        assert run["usage"] == {"total_tokens": 7}
        assert {stage["key"]: stage["status"] for stage in run["stages"]} == {
            "input": "done",
            "asr": "skipped",
            "llm": "done",
            "tts": "done",
        }
        assert "output_file" not in run
        assert tts.texts == ["Hello there"]
        audio = client.get(run["output_audio_url"])
        assert audio.status_code == 200 and audio.content.startswith(b"RIFF")
        assert client.get(f"/api/runs/{queued['id']}/input").status_code == 404

        listing = client.get("/api/runs").json()
        assert listing["runs"][0]["id"] == queued["id"]
        assert listing["summary"]["total"] == 1
        assert listing["summary"]["succeeded"] == 1


def test_pipeline_streams_pcm_to_system_player(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    store.update({"pipeline": {"tts_streaming": True, "tts_playback": "system"}})
    tts = FakeStreamingTTS()
    players = []

    def fake_open(sample_rate, channels=1, sample_width=2):
        player = FakeStreamPlayer(sample_rate, channels, sample_width)
        players.append(player)
        return player

    full_playback = []
    monkeypatch.setattr(pipeline_module, "open_stream_player", fake_open)
    monkeypatch.setattr(
        pipeline_module,
        "play_wav_file",
        lambda *args, **kwargs: full_playback.append("wav"),
    )
    app = make_app(store, {"llm": FakeLLM(content="你好"), "tts": tts})
    with TestClient(app) as client:
        response = client.post("/api/pipeline/text", json={"text": "你好"})
        assert response.status_code == 200, response.text
        run = wait_for_run(client, response.json()["run"]["id"])
        assert run["status"] == "succeeded", run
        assert run["audio_output"] == "system"
        assert run["tts_streaming"] is True
        assert tts.streamed is True and tts.texts == ["你好"]
        assert full_playback == []
        assert players and players[0].finished is True
        assert players[0].sample_rate == 24000
        assert b"".join(players[0].chunks) == tts.chunks[0] + tts.chunks[1]
        audio = client.get(run["output_audio_url"])
        assert audio.status_code == 200 and audio.content.startswith(b"RIFF")
        with wave.open(io.BytesIO(audio.content), "rb") as reader:
            assert reader.getframerate() == 24000
            assert reader.getnframes() == 2400


def test_streaming_falls_back_to_browser_without_system_player(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    tts = FakeStreamingTTS()

    def unavailable(*args, **kwargs):
        raise PlaybackError("no audio device")

    monkeypatch.setattr(pipeline_module, "open_stream_player", unavailable)
    app = make_app(store, {"llm": FakeLLM(content="你好"), "tts": tts})
    with TestClient(app) as client:
        response = client.post("/api/pipeline/text", json={"text": "你好"})
        run = wait_for_run(client, response.json()["run"]["id"])
        assert run["status"] == "succeeded", run
        assert run["tts_streaming"] is True
        assert run["audio_output"] == "browser"
        assert run["playback_error"] == "no audio device"
        assert tts.streamed is True
        audio = client.get(run["output_audio_url"])
        assert audio.status_code == 200 and audio.content.startswith(b"RIFF")


def test_streaming_failure_falls_back_to_full_synthesis(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    store.update({"pipeline": {"tts_streaming": True, "tts_playback": "system"}})
    tts = FakeStreamingTTS(stream_error=AdapterError("stream broke"))
    players = []

    def fake_open(sample_rate, channels=1, sample_width=2):
        player = FakeStreamPlayer(sample_rate, channels, sample_width)
        players.append(player)
        return player

    monkeypatch.setattr(pipeline_module, "open_stream_player", fake_open)
    app = make_app(store, {"llm": FakeLLM(content="你好"), "tts": tts})
    with TestClient(app) as client:
        response = client.post("/api/pipeline/text", json={"text": "你好"})
        run = wait_for_run(client, response.json()["run"]["id"])
        assert run["status"] == "succeeded", run
        assert "tts_streaming" not in run
        assert run["audio_output"] == "system"
        assert tts.streamed is True
        assert tts.texts == ["你好", "你好"]
        assert players and players[0].aborted is True
        audio = client.get(run["output_audio_url"])
        assert audio.status_code == 200 and audio.content.startswith(b"RIFF")


def test_audio_pipeline_strips_wake_word(tmp_path):
    store = make_store(tmp_path, wake_kind="kws", wake_enabled=False)
    asr = FakeASR(text="你好，小智！今天天气真好。")
    tts = FakeTTS()
    app = make_app(store, {"asr": asr, "llm": FakeLLM(content="好的"), "tts": tts})
    with TestClient(app) as client:
        audio = make_wav(0.25)
        response = client.post(
            "/api/pipeline/audio", files={"file": ("clip.wav", audio, "audio/wav")}
        )
        assert response.status_code == 200, response.text
        run = wait_for_run(client, response.json()["run"]["id"])
        assert run["status"] == "succeeded", run
        assert run["origin"] == "panel_audio"
        assert run["transcript"] == "今天天气真好。"
        assert run["input"]["duration_s"] == pytest.approx(0.25, abs=0.01)
        assert run["input"]["size_bytes"] == len(audio)
        fetched = client.get(run["input"]["audio_url"])
        assert fetched.status_code == 200 and fetched.content == audio
        assert tts.texts == ["好的"]


def test_custom_wake_word_lexicon_is_used_for_stripping(tmp_path):
    store = make_store(tmp_path, wake_kind="kws", wake_enabled=False)
    store.update({"wake_words": ["奶糖"]})
    asr = FakeASR(text="奶糖，今天天气真好。")
    app = make_app(store, {"asr": asr, "llm": FakeLLM(content="好的"), "tts": FakeTTS()})
    with TestClient(app) as client:
        response = client.post(
            "/api/pipeline/audio",
            files={"file": ("clip.wav", make_wav(0.25), "audio/wav")},
        )
        assert response.status_code == 200, response.text
        run = wait_for_run(client, response.json()["run"]["id"])
        assert run["status"] == "succeeded", run
        assert run["transcript"] == "今天天气真好。"


def test_startup_announcement_waits_for_cosyvoice_without_blocking(tmp_path, monkeypatch):
    store = make_store(tmp_path, pipeline={"tts_playback": "browser", "tts_avatar": False})
    store.update({"event_phrases": [{"event": "service_start", "text": "欢迎回来"}]})
    monkeypatch.setattr(pipeline_module, "_STARTUP_TTS_POLL", 0.01)
    tts = CosyVoiceAdapter({"base_url": "http://tts.test", "options": {"voice": "test"}})
    calls = []
    loading, ready = threading.Event(), threading.Event()

    def respond(request):
        calls.append(request.url.path)
        if request.url.path == "/api/health":
            if len(calls) == 1:
                raise httpx.ConnectError("not listening", request=request)
            if not ready.is_set():
                loading.set()
                return httpx.Response(200, json={"status": "loading"})
            return httpx.Response(200, json={"status": "ok"})
        assert request.url.path == "/api/tts" and ready.is_set()
        return httpx.Response(200, content=make_wav())

    tts._http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    app = make_app(store, {"tts": tts})
    with TestClient(app) as client:
        assert loading.wait(2)
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/announcements").json()["events"] == []
        assert not app.state.manager._speech_lock.locked()
        assert set(calls) == {"/api/health"}
        ready.set()
        item = wait_for_announcement(client)
        assert item["audio_url"] and not item["error"]
        assert calls.count("/api/tts") == 1
        assert client.get("/api/announcements").json()["events"] == []


def test_startup_announcement_timeout_reported_once(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    store.update({"event_phrases": [{"event": "service_start", "text": "欢迎回来"}]})
    monkeypatch.setattr(pipeline_module, "_STARTUP_TTS_WAIT", 0.05)
    tts = FakeTTS()

    async def stalled():
        await asyncio.Event().wait()

    monkeypatch.setattr(tts, "health", stalled)
    with TestClient(make_app(store, {"tts": tts})) as client:
        event = wait_for_announcement(client)
        assert "等待 CosyVoice 就绪超时" in event["error"]
        assert not event["audio_url"] and not tts.texts
        assert client.get("/api/announcements").json()["events"] == []


def test_startup_announcement_cancelled_on_shutdown(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    store.update({"event_phrases": [{"event": "service_start", "text": "欢迎回来"}]})
    tts = FakeTTS()
    probing, cancelled = threading.Event(), threading.Event()

    async def wait_until_cancelled():
        probing.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(tts, "health", wait_until_cancelled)
    with TestClient(make_app(store, {"tts": tts})) as client:
        assert probing.wait(2)
        assert client.get("/api/announcements").json()["events"] == []
    assert cancelled.is_set() and not tts.texts


def test_startup_announcement_reports_failed_launch(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    store.update({"event_phrases": [{"event": "service_start", "text": "欢迎回来"}]})
    tts = FakeTTS()
    manager = make_app(store, {"tts": tts}).state.manager
    manager._auto_launch_results = [{"role": "tts", "state": "failed", "message": "进程已退出"}]

    async def offline():
        return HealthResult(False, "offline")

    monkeypatch.setattr(tts, "health", offline)

    async def check():
        manager.trigger_event("service_start")
        await asyncio.wait_for(asyncio.gather(*manager._tasks), timeout=1)
        events = await manager.pending_announcements()
        assert len(events) == 1 and "进程已退出" in events[0]["error"]
        assert not tts.texts

    asyncio.run(check())


def test_event_announcements_play_on_the_local_system(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    store.update(
        {
            "event_phrases": [
                {"event": "service_start", "text": "欢迎回来"},
                {"event": "service_start", "text": "停用的欢迎语", "enabled": False},
            ]
        }
    )
    tts = FakeTTS()
    played = []
    monkeypatch.setattr(
        pipeline_module,
        "play_wav_file",
        lambda path, wait=True: played.append((Path(path), wait)),
    )
    app = make_app(store, {"tts": tts})
    with TestClient(app) as client:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not played:
            time.sleep(0.02)
        assert played, "startup phrase was not played locally"
        path, wait = played[0]
        assert wait is True
        assert path.name.startswith("announce-") and path.is_file()
        assert tts.texts == ["欢迎回来"]
        assert client.get("/api/announcements").json()["events"] == []

        preview = client.post("/api/announcements/preview", json={"text": "试听一句"})
        assert preview.status_code == 200
        assert preview.content.startswith(b"RIFF")
        assert tts.texts == ["欢迎回来", "试听一句"]
        assert client.get("/api/announcements/999/audio").status_code == 404
        assert client.post("/api/announcements/999/ack").status_code == 404


def test_announcements_fall_back_to_browser_when_local_playback_fails(
    tmp_path, monkeypatch
):
    store = make_store(tmp_path)
    store.update(
        {
            "event_phrases": [
                {"event": "service_start", "text": "欢迎回来"},
            ]
        }
    )
    tts = FakeTTS()
    monkeypatch.setattr(
        pipeline_module,
        "play_wav_file",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("no audio device")),
    )
    app = make_app(store, {"tts": tts})
    with TestClient(app) as client:
        deadline = time.monotonic() + 5.0
        events = []
        while time.monotonic() < deadline:
            events = client.get("/api/announcements").json()["events"]
            if events:
                break
            time.sleep(0.02)
        assert len(events) == 1
        started = events[0]
        assert started["event"] == "service_start"
        assert started["text"] == "欢迎回来"
        assert started["audio_url"] == f"/api/announcements/{started['id']}/audio"
        audio = client.get(started["audio_url"])
        assert audio.status_code == 200 and audio.content.startswith(b"RIFF")
        assert client.post(f"/api/announcements/{started['id']}/ack").status_code == 200
        assert tts.texts == ["欢迎回来"]


@pytest.mark.parametrize("mode", ["desktop", "web"])
@pytest.mark.parametrize("multiline", [False, True])
def test_startup_parks_avatar_until_first_audio(tmp_path, monkeypatch, mode, multiline):
    store = make_store(tmp_path)
    store.update({"modules": {"avatar": {"display_mode": mode}}, "event_phrases": [
        {"event": "service_start", "text": "欢迎回来！" + ("\n今天好吗？" if multiline else "")},
    ]})
    rendering, release = threading.Event(), threading.Event()
    order, opened = [], []

    class Display(FakeAvatar):
        async def select_display(self, selected, info, *, standby=False):
            assert selected == mode and standby
            order.append("standby")
            return {"web_ready": 0, "desktop_ready": selected == "desktop"}

        async def command(self, payload, **kwargs):
            order.append(payload["type"])
            return await super().command(payload, **kwargs)

    class GatedTTS(FakeTTS):
        async def synth(self, text, **kwargs):
            rendering.set()
            assert await asyncio.to_thread(release.wait, 3)
            order.append("audio")
            return await super().synth(text, **kwargs)

    monkeypatch.setattr(pipeline_module.webbrowser, "open_new_tab", lambda url: opened.append(url) or True)
    avatar = Display(ready=True)
    app = make_app(store, {"tts": GatedTTS(), "avatar": avatar})
    app.state.manager.avatar_display_expected = True
    with TestClient(app) as client:
        try:
            assert rendering.wait(2)
            assert order == ["standby"] and not avatar.commands
            assert opened == (["http://127.0.0.1:50030/?standby=1"] if mode == "web" else [])
        finally:
            release.set()
        deadline = time.monotonic() + 2
        while order.count("speak") < 1 + multiline and time.monotonic() < deadline:
            time.sleep(0.01)
        assert order[:3] == ["standby", "audio", "enter"]
        assert order.count("enter") == 1 and order.count("speak") == 1 + multiline
        assert client.get("/api/announcements").json()["events"] == []


def test_startup_synthesis_failure_releases_parked_avatar(tmp_path, monkeypatch):
    store = make_store(tmp_path, pipeline={"tts_playback": "browser"})
    store.update({"modules": {"avatar": {"display_mode": "desktop"}},
                  "event_phrases": [{"event": "service_start", "text": "欢迎回来"}]})
    avatar = FakeAvatar(ready=True)

    async def select(mode, info, *, standby=False):
        assert standby
        return {"desktop_ready": True}

    monkeypatch.setattr(avatar, "select_display", select, raising=False)
    monkeypatch.setattr(pipeline_module, "_ANNOUNCEMENT_MAX_ATTEMPTS", 1)
    app = make_app(store, {"tts": FakeTTS(error=AdapterError("bad voice")), "avatar": avatar})
    app.state.manager.avatar_display_expected = True
    with TestClient(app) as client:
        assert "bad voice" in wait_for_announcement(client)["error"]
        assert [cmd["type"] for cmd in avatar.commands] == ["enter"]


def test_avatar_service_start_and_stop_route_through_avatar(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    store.update(
        {
            "event_phrases": [
                {"event": "service_start", "text": "欢迎回来"},
                {"event": "service_stop", "text": "下次见"},
            ]
        }
    )
    tts = FakeTTS()
    avatar = FakeAvatar(ready=True)
    played = []
    monkeypatch.setattr(
        pipeline_module,
        "play_wav_file",
        lambda path, wait=True: played.append(Path(path)),
    )
    app = make_app(store, {"tts": tts, "avatar": avatar})
    with TestClient(app) as client:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            commands = [command.get("type") for command in avatar.commands]
            if "enter" in commands and "speak" in commands and played:
                break
            time.sleep(0.02)
        commands = [command.get("type") for command in avatar.commands]
        assert commands[:2] == ["enter", "speak"], avatar.commands
        enter = avatar.commands[0]
        assert enter["force"] is False and enter["type"] == "enter"
        speak = avatar.commands[1]
        assert speak["text"] == "欢迎回来"
        assert speak["muted"] is True
        assert speak["audio"]
        assert client.get("/api/announcements").json()["events"] == []
    assert "leave" in [command.get("type") for command in avatar.commands]
    leave = next(command for command in avatar.commands if command.get("type") == "leave")
    assert leave["text"] == "下次见"
    assert leave["muted"] is True
    assert len(played) == 2
    assert tts.texts == ["欢迎回来", "下次见"]


def test_avatar_startup_falls_back_without_display(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    store.update(
        {
            "event_phrases": [
                {"event": "service_start", "text": "欢迎回来"},
                {"event": "service_stop", "text": "下次见"},
            ]
        }
    )
    tts = FakeTTS()
    avatar = FakeAvatar(ready=False)
    played = []
    monkeypatch.setattr(
        pipeline_module,
        "play_wav_file",
        lambda path, wait=True: played.append(Path(path)),
    )
    app = make_app(store, {"tts": tts, "avatar": avatar})
    with TestClient(app) as client:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not tts.texts:
            time.sleep(0.02)
        assert tts.texts == ["欢迎回来"]
        assert avatar.commands == []
        assert client.get("/api/announcements").json()["events"] == []
    assert avatar.commands == []
    assert tts.texts == ["欢迎回来", "下次见"]
    assert len(played) == 2


def test_avatar_startup_waits_for_auto_opened_display(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    store.update({"event_phrases": [{"event": "service_start", "text": "欢迎回来"}]})
    tts = FakeTTS()
    avatar = DelayedAvatar()
    played = []
    monkeypatch.setattr(
        pipeline_module,
        "play_wav_file",
        lambda path, wait=True: played.append(Path(path)),
    )
    app = make_app(store, {"tts": tts, "avatar": avatar})
    manager = app.state.manager
    manager.avatar_display_expected = True
    manager._avatar_display_wait = 2.0
    with TestClient(app) as client:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            commands = [command.get("type") for command in avatar.commands]
            if "enter" in commands and "speak" in commands and played:
                break
            time.sleep(0.02)
        commands = [command.get("type") for command in avatar.commands]
        assert commands[:2] == ["enter", "speak"], avatar.commands
        assert avatar.commands[0]["force"] is False
        assert avatar.commands[1]["text"] == "欢迎回来"
        assert avatar.commands[1]["muted"] is True
        assert client.get("/api/announcements").json()["events"] == []
    assert tts.texts == ["欢迎回来"]
    assert len(played) == 1


def test_avatar_reply_controls_speech_and_actions(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    llm = AvatarLLM(
        content="我在这里。",
        avatar={
            "speech": {"text": "我在这里呀。", "voice": "voiceA", "speed": 1.25},
            "actions": [
                {"type": "expression", "name": "smile"},
                {"type": "motion", "name": "wave"},
            ],
        },
    )
    tts = FakeTTS()
    avatar = FakeAvatar(ready=True)
    played = []
    monkeypatch.setattr(
        pipeline_module,
        "play_wav_file",
        lambda path, wait=True: played.append(Path(path)),
    )
    app = make_app(store, {"llm": llm, "tts": tts, "avatar": avatar})
    with TestClient(app) as client:
        response = client.post("/api/pipeline/text", json={"text": "你好"})
        assert response.status_code == 200, response.text
        run = wait_for_run(client, response.json()["run"]["id"])
        assert run["status"] == "succeeded", run
        assert run["reply"] == "我在这里。"
        assert run["reply_for_speech"] == "我在这里呀。"
        assert run["audio_output"] == "system"
        assert run["avatar_active"] is True
        assert run["avatar"]["speech_text"] == "我在这里呀。"
        assert run["avatar"]["voice"] == "voiceA"
        assert run["avatar"]["speed"] == 1.25
        assert run["avatar"]["actions"] == [
            {"type": "expression", "name": "smile"},
            {"type": "motion", "name": "wave"},
        ]
        assert llm.avatar_contexts and llm.avatar_contexts[0] == {
            "timeline": True,
            "actions": [
                {"name": "smile", "type": "expression", "description": "微笑"},
                {"name": "wave", "type": "motion", "description": "挥手"},
            ],
            "voices": ["voiceA", "voiceB"],
        }
        assert tts.texts == ["我在这里呀。"]
        assert tts.voice_calls == ["voiceA"]
        assert tts.speed_calls == [1.25]
        speak_commands = [command for command in avatar.commands if command.get("type") == "speak"]
        assert len(speak_commands) == 1
        speak = speak_commands[0]
        assert speak["text"] == "我在这里呀。"
        assert speak["muted"] is True
        assert speak["actions"] == [
            {"type": "expression", "name": "smile"},
            {"type": "motion", "name": "wave"},
        ]
        assert len(played) == 1


def test_segmented_avatar_speech_starts_before_all_segments_are_synthesized(
    tmp_path, monkeypatch
):
    store = make_store(tmp_path)
    release = threading.Event()
    tts = GateSecondSegmentTTS(release)
    llm = FakeLLM(content="第一句。第二句！")
    avatar = FakeAvatar(ready=True)
    played: list[bytes] = []

    def record(path, wait=True):
        played.append(Path(path).read_bytes())

    monkeypatch.setattr(pipeline_module, "play_wav_file", record)
    app = make_app(store, {"llm": llm, "tts": tts, "avatar": avatar})
    with TestClient(app) as client:
        response = client.post("/api/pipeline/text", json={"text": "你好"})
        assert response.status_code == 200, response.text
        deadline = time.monotonic() + 3.0
        first_speak = None
        try:
            while time.monotonic() < deadline:
                speaks = [command for command in avatar.commands if command.get("type") == "speak"]
                if speaks and played and tts.second_started.is_set():
                    first_speak = speaks[0]
                    break
                time.sleep(0.02)
            assert tts.second_started.is_set()
            assert first_speak is not None, (
                "speech did not start while the next segment was still synthesizing"
            )
            assert first_speak["text"] == "第一句。"
            assert first_speak["audio"]
            assert first_speak["muted"] is True
            assert len(played) == 1
            with wave.open(io.BytesIO(played[0]), "rb") as reader:
                assert reader.getframerate() == 16000
                assert reader.getnframes() == 3200
        finally:
            release.set()

        run = wait_for_run(client, response.json()["run"]["id"])
        assert run["status"] == "succeeded", run
        assert tts.texts == ["第一句。", "第二句！"]
        assert run["tts_segmented"] is True
        assert run["tts_segments"] == 2
        assert "tts_streaming" not in run
        assert run["audio_output"] == "system"
        assert len(played) == 2
        speaks = [command for command in avatar.commands if command.get("type") == "speak"]
        assert [command["text"] for command in speaks] == [
            "第一句。",
            "第二句！",
        ]
        audio = client.get(run["output_audio_url"]).content
        with wave.open(io.BytesIO(audio), "rb") as reader:
            assert reader.getnframes() == 6400


def test_segmented_avatar_speech_retries_first_clip(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    tts = FlakyFirstSegmentTTS()
    llm = FakeLLM(content="第一句。第二句！")
    avatar = FakeAvatar(ready=True)
    played = []
    monkeypatch.setattr(
        pipeline_module,
        "play_wav_file",
        lambda path, wait=True: played.append(Path(path)),
    )
    app = make_app(store, {"llm": llm, "tts": tts, "avatar": avatar})
    with TestClient(app) as client:
        response = client.post("/api/pipeline/text", json={"text": "你好"})
        assert response.status_code == 200, response.text
        run = wait_for_run(client, response.json()["run"]["id"])
        assert run["status"] == "succeeded", run
        assert tts.texts == ["第一句。", "第一句。", "第二句！"]
        assert run["tts_segment_retries"] == [1]
        assert run["tts_segmented"] is True
        assert run["audio_output"] == "system"
        speaks = [command for command in avatar.commands if command.get("type") == "speak"]
        assert [s["text"] for s in speaks] == ["第一句。", "第二句！"]
        assert len(played) == 2


def test_segmented_avatar_speech_plays_in_browser_mode(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    store.update({"pipeline": {"tts_playback": "browser"}})
    tts = FakeTTS()
    llm = FakeLLM(content="第一句。第二句！")
    avatar = FakeAvatar(ready=True)

    def unexpected_playback(*args, **kwargs):
        raise AssertionError("browser playback should not use the system player")

    monkeypatch.setattr(pipeline_module, "play_wav_file", unexpected_playback)
    app = make_app(store, {"llm": llm, "tts": tts, "avatar": avatar})
    with TestClient(app) as client:
        response = client.post("/api/pipeline/text", json={"text": "你好"})
        assert response.status_code == 200, response.text
        run = wait_for_run(client, response.json()["run"]["id"])
        assert run["status"] == "succeeded", run
        assert tts.texts == ["第一句。", "第二句！"]
        assert run["tts_segmented"] is True
        assert run["tts_segments"] == 2
        assert run["audio_output"] == "avatar"
        speaks = [command for command in avatar.commands if command.get("type") == "speak"]
        assert len(speaks) == 2
        assert all(command["muted"] is False for command in speaks)


def test_avatar_uses_full_synthesis_when_tts_streaming_is_disabled(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    store.update({"pipeline": {"tts_streaming": False}})
    tts = FakeTTS()
    llm = FakeLLM(content="第一句。第二句！")
    avatar = FakeAvatar(ready=True)
    played = []
    monkeypatch.setattr(
        pipeline_module,
        "play_wav_file",
        lambda path, wait=True: played.append(Path(path)),
    )
    app = make_app(store, {"llm": llm, "tts": tts, "avatar": avatar})
    with TestClient(app) as client:
        response = client.post("/api/pipeline/text", json={"text": "你好"})
        assert response.status_code == 200, response.text
        run = wait_for_run(client, response.json()["run"]["id"])
        assert run["status"] == "succeeded", run
        assert tts.texts == ["第一句。第二句！"]
        assert "tts_segmented" not in run
        speaks = [command for command in avatar.commands if command.get("type") == "speak"]
        assert len(speaks) == 1
        assert len(played) == 1


def test_segmented_avatar_speech_retries_only_failed_clip(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    tts = FlakySecondSegmentTTS()
    llm = FakeLLM(content="第一句。第二句！")
    avatar = FakeAvatar(ready=True)
    played = []
    monkeypatch.setattr(
        pipeline_module,
        "play_wav_file",
        lambda path, wait=True: played.append(Path(path)),
    )
    app = make_app(store, {"llm": llm, "tts": tts, "avatar": avatar})
    with TestClient(app) as client:
        response = client.post("/api/pipeline/text", json={"text": "你好"})
        assert response.status_code == 200, response.text
        run = wait_for_run(client, response.json()["run"]["id"])
        assert run["status"] == "succeeded", run
        assert tts.texts == ["第一句。", "第二句！", "第二句！"]
        assert run["tts_segment_retries"] == [2]
        assert run["tts_segmented"] is True
        assert run["audio_output"] == "system"
        speaks = [command for command in avatar.commands if command.get("type") == "speak"]
        assert [command["text"] for command in speaks] == [
            "第一句。",
            "第二句！",
        ]
        assert len(played) == 2


def test_tts_offload_and_load_event_phrases(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    store.update(
        {
            "event_phrases": [
                {"event": "tts_offload", "text": "显存已释放"},
                {"event": "tts_load", "text": "显存已恢复"},
            ]
        }
    )
    tts = FakeOffloadTTS()
    played = []
    monkeypatch.setattr(
        pipeline_module,
        "play_wav_file",
        lambda path, wait=True: played.append(Path(path)),
    )
    app = make_app(store, {"tts": tts})
    with TestClient(app) as client:
        response = client.post("/api/modules/tts/actions", json={"action": "offload"})
        assert response.status_code == 200, response.text
        assert response.json()["remote"]["changed"] is True
        assert tts.loaded is False
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and len(played) < 1:
            time.sleep(0.02)
        assert len(played) == 1
        # The offload phrase must be synthesized while the model is still loaded;
        # playing it must not trigger another TTS request after the move.
        assert tts.text_states == [("显存已释放", True)]
        assert tts.texts == ["显存已释放"]

        response = client.post("/api/modules/tts/actions", json={"action": "load"})
        assert response.status_code == 200, response.text
        assert tts.loaded is True
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and len(played) < 2:
            time.sleep(0.02)
        assert len(played) == 2
        assert tts.text_states == [("显存已释放", True), ("显存已恢复", True)]

        # Repeating a no-op action must not play the phrase a second time.
        response = client.post("/api/modules/tts/actions", json={"action": "load"})
        assert response.status_code == 200
        assert response.json()["remote"]["changed"] is False
        time.sleep(0.05)
        assert tts.texts == ["显存已释放", "显存已恢复"]


def test_input_validation(tmp_path):
    store = make_store(tmp_path)
    app = make_app(store)
    with TestClient(app) as client:
        assert client.post("/api/pipeline/text", json={"text": "   "}).status_code == 400
        assert client.post("/api/pipeline/text", json={}).status_code == 400
        assert (
            client.post(
                "/api/pipeline/audio", files={"file": ("empty.wav", b"", "audio/wav")}
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/pipeline/audio",
                files={"file": ("clip.bin", b"data", "application/octet-stream")},
            ).status_code
            == 400
        )

        too_long = store.update({"pipeline": {"max_text_chars": 100}})
        app.state.manager._config = too_long
        response = client.post("/api/pipeline/text", json={"text": "x" * 101})
        assert response.status_code == 400


def test_failure_is_attributed_to_its_stage(tmp_path):
    store = make_store(tmp_path)
    app = make_app(store, {"llm": FakeLLM(error=AdapterError("LLM exploded"))})
    with TestClient(app) as client:
        queued = client.post("/api/pipeline/text", json={"text": "hi"}).json()["run"]
        run = wait_for_run(client, queued["id"])
        assert run["status"] == "failed"
        assert "LLM exploded" in run["error"]
        stages = {stage["key"]: stage for stage in run["stages"]}
        assert stages["asr"]["status"] == "skipped"
        assert stages["llm"]["status"] == "failed"
        assert "LLM exploded" in stages["llm"]["error"]
        assert stages["tts"]["status"] == "pending"
        assert run["output_audio_url"] is None
        assert client.get(f"/api/runs/{queued['id']}/audio").status_code == 404


def test_disabled_module_fails_at_its_stage(tmp_path):
    store = make_store(tmp_path)
    app = make_app(store)
    app.state.manager._config["modules"]["tts"]["enabled"] = False
    with TestClient(app) as client:
        queued = client.post("/api/pipeline/text", json={"text": "hi"}).json()["run"]
        run = wait_for_run(client, queued["id"])
        assert run["status"] == "failed"
        assert run["error"] == "TTS module is disabled"
        stages = {stage["key"]: stage["status"] for stage in run["stages"]}
        assert stages["llm"] == "done"
        assert stages["tts"] == "failed"


def test_runs_are_serialized(tmp_path):
    store = make_store(tmp_path)
    llm = SerialLLM()
    app = make_app(store, {"llm": llm})
    with TestClient(app) as client:
        first = client.post("/api/pipeline/text", json={"text": "one"}).json()["run"]
        second = client.post("/api/pipeline/text", json={"text": "two"}).json()["run"]
        assert wait_for_run(client, first["id"])["status"] == "succeeded"
        assert wait_for_run(client, second["id"])["status"] == "succeeded"
        assert llm.max_active == 1


def test_run_retention_prunes_older_runs(tmp_path):
    store = make_store(tmp_path, pipeline={"retain_runs": 1})
    app = make_app(store, {"llm": FakeLLM(content="ok")})
    with TestClient(app) as client:
        first = client.post("/api/pipeline/text", json={"text": "one"}).json()["run"]["id"]
        second = client.post("/api/pipeline/text", json={"text": "two"}).json()["run"]["id"]
        deadline = time.monotonic() + 5.0
        listing = None
        while time.monotonic() < deadline:
            listing = client.get("/api/runs").json()
            if listing["summary"]["active"] == 0 and len(listing["runs"]) == 1:
                break
            time.sleep(0.02)
        assert listing is not None
        assert [run["id"] for run in listing["runs"]] == [second]
        assert listing["summary"]["total"] == 1
        assert client.get(f"/api/runs/{first}").status_code == 404


def test_direct_events_submit_once(tmp_path):
    from unittest.mock import AsyncMock
    store = make_store(tmp_path, wake_kind="kws")
    adapter = KWSWakeAdapter(store.config["modules"]["wake"])
    record = {"mode": "direct", "id": "rec-1"}
    adapter._get_json = AsyncMock(return_value={"last_id": 3, "events": [
        {"id": 2, "type": "recording_saved", "data": {"recording": record}},
        {"id": 3, "type": "direct_ready", "data": {"recording": dict(record, transcript="ok")}},
    ]})
    adapter._get_bytes = AsyncMock(return_value=(make_wav(), {}))
    result = asyncio.run(adapter.poll(1))
    assert result.cursor == 3
    assert [r.metadata["transcript"] for r in result.recordings] == ["ok"]
    adapter._get_bytes.assert_awaited_once()


@pytest.mark.parametrize("direct", [False, True])
def test_watcher_receives_and_enqueues_recordings(tmp_path, direct):
    store = make_store(tmp_path, wake_kind="kws", wake_enabled=True)
    wake = FakeWake()
    if direct:
        wake.recording.metadata.update(mode="direct", transcript="你好小智，保留前缀")
    asr = FakeASR(text="你好小智，测试开始")
    tts = FakeTTS()
    app = make_app(
        store,
        {"wake": wake, "asr": asr, "llm": FakeLLM(content="收到"), "tts": tts},
    )
    with TestClient(app) as client:
        deadline = time.monotonic() + 5.0
        run = None
        while time.monotonic() < deadline:
            runs = client.get("/api/runs").json()["runs"]
            if runs:
                run = wait_for_run(client, runs[0]["id"])
                break
            time.sleep(0.05)
        assert run is not None, "watcher did not enqueue a recording"
        assert run["status"] == "succeeded", run
        assert run["origin"] == "kws"
        assert run["input"]["recording"] == wake.recording.metadata
        assert run["transcript"] == ("你好小智，保留前缀" if direct else "测试开始")
        assert wake.baseline_calls == 1
        assert wake.poll_cursors[0] == 5

        watcher = client.get("/api/status").json()["watcher"]
        assert watcher["state"] == "watching"
        assert watcher["cursor"] == 7
        assert watcher["triggered"] == 1
        assert watcher["last_error"] is None
        assert watcher["last_poll_at"] is not None


def test_access_token_guard(monkeypatch, tmp_path):
    monkeypatch.setenv("SOULMATE_ACCESS_TOKEN", "secret-token")
    store = make_store(tmp_path)
    app = make_app(store)
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/config").status_code == 401
        assert client.get("/api/config", headers={"X-SoulMate-Token": "wrong"}).status_code == 401
        authorized = client.get("/api/config", headers={"X-SoulMate-Token": "secret-token"})
        assert authorized.status_code == 200
        assert authorized.json()["auth_required"] is True
        assert client.get("/").status_code == 200
        assert client.get("/static/app.js").status_code == 200


def test_sidebar_has_single_offload_toggle(tmp_path):
    app = make_app(make_store(tmp_path))
    with TestClient(app) as client:
        html = client.get("/").text
        script = client.get("/static/app.js").text
        assert 'id="sidebar-offload-toggle"' in html
        assert 'data-offload-action' not in html
        assert "data-offload-action" not in script
        assert "sidebar-offload-toggle" in script
        assert "toggleOffload" in script
        assert "四个独立项目" not in html
        assert 'id="bulk-module-result"' not in html
        assert 'id="bulk-result-modal"' not in html
        assert 'id="bulk-notice"' in html
        assert "hideBulkNotice" in script
        assert "bulkNoticeTimer = setTimeout(hideBulkNotice, 3000)" in script


def test_config_hot_switch_through_api(tmp_path):
    store = make_store(tmp_path)
    app = make_app(store)
    with TestClient(app) as client:
        response = client.put("/api/config", json={"pipeline": {"retain_runs": 7}})
        assert response.status_code == 200, response.text
        assert store.config["pipeline"]["retain_runs"] == 7
        assert app.state.manager._config["pipeline"]["retain_runs"] == 7

        response = client.put(
            "/api/config",
            json={
                "modules": {
                    "asr": {
                        "kind": "openai_asr",
                        "base_url": "http://127.0.0.1:9999/v1",
                    }
                }
            },
        )
        assert response.status_code == 200, response.text
        assert store.config["modules"]["asr"]["kind"] == "openai_asr"
        assert app.state.manager.adapter("asr").kind == "openai_asr"

        assert client.put("/api/config", json={"modules": {"nope": {}}}).status_code == 400
        assert store.config["modules"]["asr"]["kind"] == "openai_asr"


# ---------- local project launching ----------


def test_stop_local_module_discovers_and_stops_the_configured_port(tmp_path, monkeypatch):
    store = make_store(tmp_path, wake_kind="kws", wake_enabled=False)
    app = make_app(store)
    manager = app.state.manager
    found = []
    stopped = []

    def fake_find(port, pattern, project_path=""):
        found.append((port, pattern, project_path))
        return [123] if len(found) == 1 else []

    def fake_stop(pids):
        stopped.extend(pids)
        return []

    monkeypatch.setattr(pipeline_module, "find_service_processes", fake_find)
    monkeypatch.setattr(pipeline_module, "stop_local_processes", fake_stop)
    result = manager.stop_local_module("wake")
    assert result["ok"] is True
    assert result["state"] == "stopped"
    assert result["pids"] == [123]
    assert stopped == [123]
    assert found[0][0] == 50020
    assert "kws" in found[0][1]

    missing = manager.stop_local_module("wake")
    assert missing["ok"] is True and missing["state"] == "not_running"


def test_bulk_module_start_and_stop_endpoints(tmp_path, monkeypatch):
    store = make_store(tmp_path, wake_kind="kws", wake_enabled=False)
    app = make_app(store)
    manager = app.state.manager
    started = []
    stopped = []
    monkeypatch.setattr(
        manager,
        "launch_local_module",
        lambda role: started.append(role)
        or {"role": role, "state": "running", "pid": 100 + len(started)},
    )
    monkeypatch.setattr(
        manager,
        "stop_local_module",
        lambda role: stopped.append(role)
        or {
            "role": role,
            "ok": True,
            "state": "stopped",
            "pids": [200 + len(stopped)],
            "message": "stopped",
        },
    )
    with TestClient(app) as client:
        started_response = client.post("/api/modules/start-all")
        assert started_response.status_code == 200, started_response.text
        data = started_response.json()
        assert data["ok"] is True
        assert [item["role"] for item in data["results"]] == list(ROLES)
        assert sorted(started) == sorted(ROLES)

        stopped_response = client.post("/api/modules/stop-all")
        assert stopped_response.status_code == 200, stopped_response.text
        data = stopped_response.json()
        assert data["ok"] is True
        assert stopped == list(ROLES)


def test_auto_launch_starts_only_missing_local_modules(tmp_path, monkeypatch):
    store = make_store(tmp_path, wake_kind="kws", wake_enabled=True)
    kws = tmp_path / "KWS"
    asr = tmp_path / "ASR"
    kws.mkdir()
    asr.mkdir()
    store.update(
        {
            "modules": {
                "wake": {
                    "kind": "kws",
                    "enabled": True,
                    "launch": {
                        "project_path": str(kws),
                        "host": "0.0.0.0",
                        "port": 50020,
                    },
                },
                "asr": {
                    "kind": "asr",
                    "enabled": True,
                    "launch": {
                        "project_path": str(asr),
                        "host": "127.0.0.1",
                        "port": 50010,
                    },
                },
            }
        }
    )
    app = make_app(store)
    manager = app.state.manager
    checks = []
    launched = []

    def fake_tcp(host, port, timeout=0.4):
        checks.append((host, port))
        return port == 50020

    def fake_launch(role):
        launched.append(role)
        return {"role": role, "state": "running", "pid": 4242, "exit_code": None}

    monkeypatch.setattr(pipeline_module, "_tcp_listening", fake_tcp)
    monkeypatch.setattr(manager, "launch_local_module", fake_launch)

    results = asyncio.run(manager.auto_launch_local_modules())
    by_role = {item["role"]: item for item in results}
    assert sorted(checks) == [("127.0.0.1", 50010), ("127.0.0.1", 50020)]
    assert launched == ["asr"]
    assert by_role["wake"]["state"] == "already_running"
    assert by_role["wake"]["skipped"] is True
    assert by_role["asr"]["state"] == "launched"
    assert by_role["asr"]["ok"] is True
    assert by_role["asr"]["launch"]["pid"] == 4242
    assert by_role["llm"]["skipped"] is True
    assert by_role["tts"]["skipped"] is True
    assert manager.auto_launch_status() == results


def test_speech_modules_launch_in_parallel_and_record_readiness(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    store.update({"modules": {role: {"launch": {"project_path": str(tmp_path)}} for role in ("asr", "tts")}})
    manager = make_app(store).state.manager
    both = threading.Barrier(2, timeout=3)

    def launch(role):
        both.wait()  # A serial launcher would time out here.
        return {"state": "running", "pid": 42}

    async def probe():
        return HealthResult(False, "offline")

    async def ready():
        return HealthResult(True, "ready", info={"startup_ms": {"total": 1234}})

    monkeypatch.setattr(pipeline_module, "_tcp_listening", lambda *_: False)
    monkeypatch.setattr(manager, "launch_local_module", launch)
    monkeypatch.setattr(manager.adapter("tts"), "health", probe)

    async def check():
        results = await manager.auto_launch_local_modules()
        assert [row["role"] for row in results] == list(ROLES)
        cold = next(row for row in await manager.module_health() if row["role"] == "tts")
        assert cold["status"] == "starting" and not cold["ok"] and cold["waiting_ms"] >= 0
        monkeypatch.setattr(manager.adapter("tts"), "health", ready)
        hot = next(row for row in await manager.module_health() if row["role"] == "tts")
        assert hot["launch_ms"] >= 0 and hot["info"]["startup_ms"]["total"] == 1234
        monkeypatch.setattr(manager.adapter("tts"), "health", probe)
        offline = next(row for row in await manager.module_health() if row["role"] == "tts")
        assert offline["status"] == "offline"

    asyncio.run(check())


def test_startup_runs_auto_launch_when_enabled(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    app = make_app(store)
    manager = app.state.manager
    called = []

    async def fake_auto_launch():
        called.append(True)
        return []

    monkeypatch.setattr(manager, "auto_launch_local_modules", fake_auto_launch)
    with TestClient(app) as client:
        assert client.get("/api/status").json()["auto_launch"] == []
    assert called == [True]


def test_auto_launch_can_be_disabled(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    store.update({"pipeline": {"auto_launch_modules": False}})
    app = make_app(store)
    manager = app.state.manager
    launched = []

    monkeypatch.setattr(
        pipeline_module,
        "_tcp_listening",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not probe")),
    )
    monkeypatch.setattr(
        manager,
        "launch_local_module",
        lambda role: launched.append(role) or {"state": "running"},
    )
    assert asyncio.run(manager.auto_launch_local_modules()) == []
    assert launched == []
    assert manager.auto_launch_status() == []


def test_shutdown_endpoint_uses_the_host_callback(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    app = make_app(store)
    calls = []
    with TestClient(app) as client:
        response = client.post("/api/shutdown")
        assert response.status_code == 400
        app.state.request_shutdown = lambda: calls.append("shutdown")
        response = client.post("/api/shutdown")
        assert response.status_code == 200, response.text
        assert response.json()["ok"] is True
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not calls:
            time.sleep(0.02)
        assert calls == ["shutdown"]


def test_launch_config_defaults_migration_and_validation(tmp_path):
    raw = default_config()
    for module in raw["modules"].values():
        module.pop("launch", None)
    raw["modules"]["llm"]["base_url"] = "http://127.0.0.1:17788"

    migrated = normalize_config(raw)
    llm_launch = migrated["modules"]["llm"]["launch"]
    assert llm_launch == {
        "project_path": "",
        "host": "127.0.0.1",
        "port": 17788,
        "runtime_path": "",
    }
    assert migrated["modules"]["wake"]["launch"]["port"] == 50020
    assert migrated["modules"]["asr"]["launch"]["port"] == 50010
    assert migrated["modules"]["tts"]["launch"]["port"] == 50000
    assert migrated["modules"]["avatar"]["launch"]["port"] == 50030

    store = SettingsStore(tmp_path / "data")
    before = store.config
    with pytest.raises(ValueError):
        store.update({"modules": {"asr": {"launch": {"host": "bad host"}}}})
    with pytest.raises(ValueError):
        store.update({"modules": {"asr": {"launch": {"port": 70000}}}})
    with pytest.raises(ValueError):
        store.update({"modules": {"asr": {"launch": "not an object"}}})
    assert store.config == before

    updated = store.update(
        {
            "modules": {
                "asr": {
                    "launch": {
                        "project_path": r" C:\projects\voice\ASR ",
                        "host": "0.0.0.0",
                        "port": 50011,
                        "runtime_path": " node.exe ",
                    }
                }
            }
        }
    )
    launch = updated["modules"]["asr"]["launch"]
    assert launch == {
        "project_path": r"C:\projects\voice\ASR",
        "host": "0.0.0.0",
        "port": 50011,
        "runtime_path": "node.exe",
    }
    unchanged = store.update({"modules": {"asr": {"enabled": False}}})
    assert unchanged["modules"]["asr"]["launch"] == launch
    assert unchanged["modules"]["asr"]["enabled"] is False


def test_launch_command_construction(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher_module, "_find_powershell", lambda: "powershell.exe")
    monkeypatch.setattr(launcher_module, "_find_node", lambda runtime: "node.exe")

    kws = tmp_path / "KWS"
    (kws / "scripts").mkdir(parents=True)
    (kws / "scripts" / "start-kws.ps1").write_text("", encoding="utf-8")
    kws_marker = str((kws / "scripts" / "start-kws.ps1").resolve())
    cmd = build_launch_command(
        "wake",
        {
            "kind": "kws",
            "launch": {
                "project_path": str(kws),
                "host": "0.0.0.0",
                "port": 50120,
                "runtime_path": "",
            },
        },
    )
    assert cmd.command[0] == "powershell.exe"
    assert kws_marker in cmd.command
    assert cmd.command[cmd.command.index("-HostAddress") + 1] == "0.0.0.0"
    assert cmd.command[cmd.command.index("-Port") + 1] == "50120"
    assert "-NoBrowser" in cmd.command
    assert cmd.cwd == str(kws.resolve())
    assert cmd.host_supported is True

    asr = tmp_path / "ASR"
    (asr / "scripts").mkdir(parents=True)
    (asr / "scripts" / "start-asr.ps1").write_text("", encoding="utf-8")
    cmd = build_launch_command(
        "asr",
        {
            "kind": "asr",
            "launch": {
                "project_path": str(asr),
                "host": "127.0.0.1",
                "port": 50011,
                "runtime_path": "",
            },
        },
    )
    assert "start-asr.ps1" in " ".join(cmd.command)
    assert cmd.command[cmd.command.index("-Port") + 1] == "50011"

    cosy = tmp_path / "CosyVoice"
    (cosy / "local").mkdir(parents=True)
    (cosy / "local" / "start-webui.ps1").write_text("", encoding="utf-8")
    cmd = build_launch_command(
        "tts",
        {
            "kind": "cosyvoice",
            "launch": {
                "project_path": str(cosy),
                "host": "127.0.0.1",
                "port": 50012,
                "runtime_path": "",
            },
        },
    )
    assert cmd.host_supported is False
    assert "-HostAddress" not in cmd.command
    assert cmd.command[cmd.command.index("-Port") + 1] == "50012"

    animus = tmp_path / "Animus"
    (animus / "src").mkdir(parents=True)
    (animus / "src" / "server.js").write_text("", encoding="utf-8")
    cmd = build_launch_command(
        "llm",
        {
            "kind": "animus",
            "launch": {
                "project_path": str(animus),
                "host": "0.0.0.0",
                "port": 17788,
                "runtime_path": "C:\\tools\\node.exe",
            },
        },
    )
    assert cmd.command == ["node.exe", str((animus / "src" / "server.js").resolve())]
    assert cmd.env["ANIMUS_HOST"] == "0.0.0.0"
    assert cmd.env["ANIMUS_PORT"] == "17788"
    assert cmd.host_supported is True

    avatar = tmp_path / "Avatar"
    (avatar / "src").mkdir(parents=True)
    (avatar / "src" / "server.js").write_text("", encoding="utf-8")
    cmd = build_launch_command(
        "avatar",
        {
            "kind": "avatar",
            "launch": {
                "project_path": str(avatar),
                "host": "127.0.0.1",
                "port": 50030,
                "runtime_path": "C:\\tools\\node.exe",
            },
        },
    )
    assert cmd.command == ["node.exe", str((avatar / "src" / "server.js").resolve())]
    assert cmd.env["AVATAR_HOST"] == "127.0.0.1"
    assert cmd.env["AVATAR_PORT"] == "50030"
    assert cmd.env.get("ANIMUS_HOST") is None

    with pytest.raises(LaunchError):
        build_launch_command(
            "wake",
            {"kind": "manual", "launch": {"project_path": str(tmp_path)}},
        )
    with pytest.raises(LaunchError):
        build_launch_command(
            "asr",
            {
                "kind": "asr",
                "launch": {
                    "project_path": str(tmp_path),
                    "host": "127.0.0.1",
                    "port": 50010,
                    "runtime_path": "",
                },
            },
        )
    with pytest.raises(LaunchError):
        build_launch_command(
            "asr",
            {
                "kind": "asr",
                "launch": {
                    "project_path": "",
                    "host": "127.0.0.1",
                    "port": 50010,
                    "runtime_path": "",
                },
            },
        )


def test_launch_module_is_detached_and_writes_a_log(tmp_path):
    def fake_builder(role, module):
        return LaunchCommand(
            command=[sys.executable, "-c", "print('detached hello')"],
            cwd=str(tmp_path),
            env=os.environ.copy(),
            host_supported=True,
        )

    result = launch_module(
        "asr",
        {"kind": "asr", "launch": {}},
        tmp_path / "logs",
        builder=fake_builder,
        settle_seconds=1.0,
    )
    assert result["detached"] is True
    assert result["pid"] > 0
    assert result["state"] == "exited"
    assert result["exit_code"] == 0
    log_path = Path(result["log_path"])
    assert log_path.is_file()
    log_text = log_path.read_text(encoding="utf-8", errors="replace")
    assert "detached hello" in log_text or any(
        "detached hello" in line for line in result["log"]
    )
    assert result["command"] == [sys.executable, "-c", "print('detached hello')"]


def test_launch_endpoint_validates_and_returns_launch_info(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    app = make_app(store)
    manager = app.state.manager
    with TestClient(app) as client:
        response = client.post("/api/modules/wake/launch")
        assert response.status_code == 400
        assert "does not support" in response.json()["detail"]

        response = client.post("/api/modules/asr/launch")
        assert response.status_code == 400
        assert "Project path" in response.json()["detail"]

        assert client.post("/api/modules/nope/launch").status_code == 404

        def fake_launch(role):
            return {
                "role": role,
                "pid": 4242,
                "state": "running",
                "exit_code": None,
                "started_at": "2026-12-17T00:00:00+08:00",
                "log_path": "logs/asr.log",
                "command": ["fake"],
                "log": [],
                "host_supported": True,
                "detached": True,
            }

        monkeypatch.setattr(manager, "launch_local_module", fake_launch)
        response = client.post("/api/modules/asr/launch")
        assert response.status_code == 200, response.text
        launched = response.json()["launch"]
        assert launched["pid"] == 4242
        assert launched["detached"] is True
        assert launched["state"] == "running"



@pytest.mark.parametrize("playback", ["system", "browser"])
def test_performance_timeline_preserves_beats_and_cues(tmp_path, playback):
    store = make_store(tmp_path)
    store.update({"pipeline": {"tts_playback": playback}})
    smile = {"type": "expression", "name": "smile"}
    wave = {"type": "motion", "name": "wave"}
    lines = ["回来啦！今天还好吗？", "先别忙，坐一会儿，", "我陪你。"]
    llm = AvatarLLM(content="".join(lines), avatar={"segments": [
        {"text": lines[0], "voice": "voiceA", "speed": 1.1, "actions": [smile, wave]},
        {"text": lines[1], "voice": "voiceB", "speed": 0.9, "actions": [smile]},
        {"text": lines[2], "voice": "unknown", "speed": 3, "actions": [{"type": "motion", "name": "bad"}]},
    ]})
    tts, avatar = FakeTTS(), FakeAvatar(ready=True)
    with TestClient(make_app(store, {"llm": llm, "tts": tts, "avatar": avatar})) as client:
        result = client.post("/api/pipeline/text", json={"text": "我回来啦"})
        run = wait_for_run(client, result.json()["run"]["id"])
        assert run["status"] == "succeeded", run
        assert tts.texts == lines
        assert tts.speed_calls == [1.1, 0.9, 2.0]
        assert tts.voice_calls == ["voiceA", "voiceB", None]
        commands = [c for c in avatar.commands if c["type"] == "speak"]
        assert [c["text"] for c in commands] == lines
        assert [c.get("actions", []) for c in commands] == [[smile, wave], [smile], []]
        assert all(c["muted"] == (playback == "system") for c in commands)
        assert [s["start_ms"] for s in run["avatar"]["segments"]] == [0, 200, 400]
        assert run["tts_segments"] == 3
        assert wav_duration(client.get(run["output_audio_url"]).content) == pytest.approx(0.6)


def test_timeline_without_avatar_and_without_visible_body(tmp_path):
    store = make_store(tmp_path)
    store.update({"modules": {"avatar": {"enabled": False}}})
    llm = AvatarLLM(content="", avatar={"segments": [{"text": "慢一点，"}, {"text": "不着急。"}]})
    tts = FakeTTS()
    with TestClient(make_app(store, {"llm": llm, "tts": tts})) as client:
        response = client.post("/api/pipeline/text", json={"text": "你好"})
        run = wait_for_run(client, response.json()["run"]["id"])
        assert llm.avatar_contexts[0]["actions"] == []
        assert run["reply"] == "慢一点，不着急。"
        assert tts.texts == ["慢一点，", "不着急。"]
        assert run["audio_output"] == "system"


@pytest.mark.parametrize("segments", [[], [{"text": "漏掉了后文"}, {}], [{"text": "x"}] * 33])
def test_bad_or_missing_timeline_does_not_hard_cut_animus_reply(tmp_path, segments):
    store = make_store(tmp_path)
    body = "第一句。" + "长段落" * 30 + "！"
    llm = AvatarLLM(content=body, avatar={"segments": segments})
    tts = FakeTTS()
    with TestClient(make_app(store, {"llm": llm, "tts": tts, "avatar": FakeAvatar(ready=True)})) as client:
        response = client.post("/api/pipeline/text", json={"text": "你好"})
        run = wait_for_run(client, response.json()["run"]["id"])
        assert run["status"] == "succeeded"
        assert tts.texts == [body]


@pytest.mark.parametrize("with_done_plan", [False, True])
def test_animus_sse_timeline_not_duplicated(with_done_plan):
    segments = [{"text": "Hello, "}, {"text": "world!"}]
    def respond(request):
        assert json.loads(request.content)["avatar"]["timeline"]
        events = [("avatar", {"segments": [segment]}) for segment in segments]
        done = {"content": "Hello, world!"}
        if with_done_plan:
            done["avatar"] = {"segments": segments}
        events.append(("done", done))
        return httpx.Response(200, text="".join(
            f"event: {kind}\ndata: {json.dumps(value)}\n\n" for kind, value in events
        ))
    async def chat():
        adapter = AnimusAdapter({"base_url": "http://animus.test", "options": {"session_mode": "new"}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            adapter._http = http
            return await adapter.chat("Hi", avatar={"timeline": True})
    result = asyncio.run(chat())
    assert result.avatar["segments"] == segments


def test_timeline_does_not_restart_when_playback_falls_back(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    lines = ["别急，", "深呼吸。", "慢慢来。"]
    llm = AvatarLLM(content="".join(lines), avatar={"segments": [{"text": line} for line in lines]})
    attempts = []

    def play(path, wait=True):
        attempts.append(path)
        if len(attempts) == 2:
            raise PlaybackError("device lost")

    monkeypatch.setattr(pipeline_module, "play_wav_file", play)
    tts = FakeTTS()
    with TestClient(make_app(store, {"llm": llm, "tts": tts, "avatar": FakeAvatar(ready=False)})) as client:
        response = client.post("/api/pipeline/text", json={"text": "你好"})
        run = wait_for_run(client, response.json()["run"]["id"])
        assert run["audio_output"] == "browser"
        assert run["playback_resume_seconds"] == pytest.approx(0.2)
        assert len(attempts) == 2
        assert tts.texts == lines


def test_timeline_disabled_keeps_full_reply(tmp_path):
    store = make_store(tmp_path)
    store.update({"pipeline": {"tts_streaming": False}})
    llm = AvatarLLM(content="早安！吃早餐了吗？", avatar={"segments": [{"text": "早安！"}, {"text": "吃早餐了吗？"}]})
    tts = FakeTTS()
    with TestClient(make_app(store, {"llm": llm, "tts": tts, "avatar": FakeAvatar(ready=True)})) as client:
        response = client.post("/api/pipeline/text", json={"text": "早"})
        run = wait_for_run(client, response.json()["run"]["id"])
        assert not llm.avatar_contexts[0].get("timeline")
        assert "tts_segmented" not in run
        assert tts.texts == [llm.content]


def test_permanent_timeline_failure_stops_at_bad_segment(tmp_path):
    class BrokenTTS(FakeTTS):
        async def synth(self, text, **kwargs):
            result = await super().synth(text, **kwargs)
            if text == "第二段":
                raise AdapterError("bad clip")
            return result

    lines = ["第一段", "第二段", "第三段"]
    llm = AvatarLLM(content="".join(lines), avatar={"segments": [{"text": line} for line in lines]})
    tts, avatar = BrokenTTS(), FakeAvatar(ready=True)
    with TestClient(make_app(make_store(tmp_path), {"llm": llm, "tts": tts, "avatar": avatar})) as client:
        response = client.post("/api/pipeline/text", json={"text": "你好"})
        run = wait_for_run(client, response.json()["run"]["id"])
        assert run["status"] == "failed"
        assert "2/3" in run["error"]
        assert tts.texts == ["第一段", "第二段", "第二段"]
        assert [c["text"] for c in avatar.commands if c["type"] == "speak"] == ["第一段"]


@pytest.mark.parametrize("role", ROLES)
def test_single_module_stop_restart_routes(tmp_path, monkeypatch, role):
    store = make_store(tmp_path, wake_kind="kws", pipeline={"auto_launch_modules": False})
    app = make_app(store)
    port = store.config["modules"][role]["launch"]["port"]
    calls = []
    command = object()

    def build(selected, config):
        assert selected == role
        calls.append("validate")
        return command

    def launch(selected, config, log_dir, *, builder, on_started):
        assert selected == role and builder(selected, config) is command
        calls.append("launch")
        return {"role": selected, "pid": 678, "state": "running"}

    monkeypatch.setattr(pipeline_module, "build_launch_command", build)
    monkeypatch.setattr(pipeline_module, "launch_module", launch)
    monkeypatch.setattr(pipeline_module, "find_service_processes", lambda p, *_: calls.append(p) or [123])
    monkeypatch.setattr(pipeline_module, "stop_local_processes", lambda ids: calls.append(ids) or [])
    monkeypatch.setattr(pipeline_module, "_tcp_listening", lambda *_: False)
    with TestClient(app) as client:
        response = client.post(f"/api/modules/{role}/stop")
        assert response.json()["state"] == "stopped"
        assert calls == [port, [123]]
        calls.clear()
        response = client.post(f"/api/modules/{role}/restart")
        assert response.json()["launch"]["pid"] == 678
        assert calls == ["validate", port, [123], "launch"]
        monkeypatch.setattr(pipeline_module, "find_service_processes", lambda *_: [])
        assert client.post(f"/api/modules/{role}/stop").json()["state"] == "not_running"
        restarted = client.post(f"/api/modules/{role}/restart").json()
        assert restarted["ok"] and restarted["stop"]["state"] == "not_running"


def test_single_module_control_guards(tmp_path, monkeypatch):
    store = make_store(tmp_path, pipeline={"auto_launch_modules": False})
    store.update({"modules": {"tts": {"launch": {"host": "192.0.2.1"}}}})
    app = make_app(store)
    monkeypatch.setattr(pipeline_module, "launch_module", lambda *a, **kw: pytest.fail("unexpected launch"))
    monkeypatch.setattr(pipeline_module, "find_service_processes", lambda *_: pytest.fail("unexpected stop"))
    with TestClient(app) as client:
        for action in ("stop", "restart"):
            assert client.post(f"/api/modules/unknown/{action}").status_code == 404
            assert client.post(f"/api/modules/wake/{action}").status_code == 400
        assert client.post("/api/modules/asr/restart").status_code == 400  # no project
        monkeypatch.setattr(pipeline_module, "build_launch_command", lambda *_: object())
        for action in ("stop", "restart"):
            assert client.post(f"/api/modules/tts/{action}").status_code == 400
        with app.state.manager._process_operation("asr"):
            assert client.post("/api/modules/asr/restart").status_code == 400
        monkeypatch.setattr(pipeline_module, "find_service_processes", lambda *_: [987])
        monkeypatch.setattr(pipeline_module, "stop_local_processes", lambda ids: ids)
        assert not client.post("/api/modules/asr/stop").json()["ok"]
        assert client.post("/api/modules/asr/restart").status_code == 400
        monkeypatch.setattr(pipeline_module, "find_service_processes", lambda *_: [])
        monkeypatch.setattr(pipeline_module, "_tcp_listening", lambda *_: True)
        assert client.post("/api/modules/asr/restart").status_code == 400


# ---------- voice output preferences ----------


def test_output_preferences_migrate_and_preserve_module_options(tmp_path):
    legacy = normalize_config({"pipeline": {"tts_streaming": False}})
    assert legacy["pipeline"]["tts_timeline"] is False
    store = make_store(tmp_path)
    store.update({"modules": {"tts": {"options": {"timeout_seconds": 240}}}})
    store.update({
        "pipeline": {"tts_timeline": True, "tts_streaming": False, "tts_prefetch": False},
        "modules": {"tts": {"options": {"voice": "voiceB", "speed": 0.95}}},
    })
    store.update({"pipeline": {"retain_runs": 50}})
    saved = SettingsStore(store.data_dir).config
    assert saved["pipeline"]["tts_timeline"] is True
    assert saved["pipeline"]["tts_streaming"] is False
    assert saved["pipeline"]["tts_prefetch"] is False
    assert saved["modules"]["tts"]["options"] == {
        "voice": "voiceB", "speed": 0.95, "timeout_seconds": 240,
    }
    with pytest.raises(ValueError):
        store.update({"pipeline": {"tts_actions": "invalid"}})


@pytest.mark.parametrize("mode", ["system", "browser", "manual"])
def test_output_rules_limit_overrides_and_playback(tmp_path, monkeypatch, mode):
    store = make_store(tmp_path, pipeline={
        "tts_timeline": True, "tts_streaming": False, "tts_playback": mode,
        "tts_dynamic_voice": False, "tts_dynamic_speed": False, "tts_actions": False,
    })
    cue = {"type": "motion", "name": "wave"}
    llm = AvatarLLM(content="你好！慢慢说。", avatar={"segments": [
        {"text": "你好！", "voice": "voiceA", "actions": [cue], "speed": 1.25},
        {"text": "慢慢说。", "voice": "voiceB", "speed": 0.85},
    ]})
    avatar, tts = FakeAvatar(ready=True), FakeTTS()
    played = []
    monkeypatch.setattr(pipeline_module, "play_wav_file", lambda path, wait: played.append(path))
    with TestClient(make_app(store, {"llm": llm, "tts": tts, "avatar": avatar})) as client:
        response = client.post("/api/pipeline/text", json={"text": "你好"})
        run = wait_for_run(client, response.json()["run"]["id"])
        assert run["status"] == "succeeded", run
        assert llm.avatar_contexts == [{"timeline": True, "actions": [], "voices": []}]
        assert tts.texts == ["你好！", "慢慢说。"]
        assert tts.voice_calls == tts.speed_calls == [None, None]
        commands = [c for c in avatar.commands if c["type"] == "speak"]
        assert len(commands) == (0 if mode == "manual" else 2)
        assert all("actions" not in command for command in commands)
        assert len(played) == (2 if mode == "system" else 0)
        assert run["audio_output"] == ("avatar" if mode == "browser" else mode)
        assert wav_duration(client.get(run["output_audio_url"]).content) == pytest.approx(0.4)


def test_output_pcm_without_timeline_or_avatar(tmp_path, monkeypatch):
    store = make_store(tmp_path, pipeline={"tts_streaming": True, "tts_timeline": False, "tts_avatar": False})
    llm = AvatarLLM(content="你好。", avatar={"segments": [{"text": "不应朗读"}]})
    tts, avatar = FakeStreamingTTS(), FakeAvatar(ready=True)
    monkeypatch.setattr(pipeline_module, "open_stream_player", FakeStreamPlayer)
    with TestClient(make_app(store, {"llm": llm, "tts": tts, "avatar": avatar})) as client:
        response = client.post("/api/pipeline/text", json={"text": "你好"})
        run = wait_for_run(client, response.json()["run"]["id"])
        assert llm.avatar_contexts == [None]
        assert run["tts_streaming"] is True and tts.texts == ["你好。"]
        assert not any(c["type"] == "speak" for c in avatar.commands)


def test_output_disabled_prefetch_waits_for_previous_ack(tmp_path):
    store = make_store(tmp_path, pipeline={"tts_prefetch": False, "tts_playback": "browser"})
    tts = FakeTTS()
    events = []

    class TrackingAvatar(FakeAvatar):
        async def command(self, payload, **kwargs):
            if payload["type"] == "speak":
                await asyncio.sleep(0)
                events.append(list(tts.texts))
            return await super().command(payload, **kwargs)

    llm = AvatarLLM(content="一。二。", avatar={"segments": [{"text": "一。"}, {"text": "二。"}]})
    app = make_app(store, {"llm": llm, "tts": tts, "avatar": TrackingAvatar(ready=True)})
    with TestClient(app) as client:
        response = client.post("/api/pipeline/text", json={"text": "你好"})
        run = wait_for_run(client, response.json()["run"]["id"])
        assert run["status"] == "succeeded", run
        assert events == [["一。"], ["一。", "二。"]]


# ---------- event phrases share the speech output stage ----------


def wait_for_announcement(client):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        items = client.get("/api/announcements").json()["events"]
        if items:
            assert len(items) == 1
            return items[0]
        time.sleep(0.02)
    pytest.fail("announcement not delivered")


def test_event_manual_persists_for_replay_across_shutdown(tmp_path, monkeypatch):
    store = make_store(tmp_path, pipeline={"tts_playback": "manual"})
    store.update({"event_phrases": [
        {"event": "service_start", "text": "**你好**！\n今天好吗？"},
        {"event": "service_stop", "text": "下次见。"},
    ]})
    llm, tts, avatar = FakeLLM(), FakeTTS(), FakeAvatar(ready=True)
    monkeypatch.setattr(pipeline_module, "play_wav_file", lambda *a, **kw: pytest.fail("manual output played"))
    with TestClient(make_app(store, {"llm": llm, "tts": tts, "avatar": avatar})) as client:
        event = wait_for_announcement(client)
        assert event["output"] == "manual"
        assert wav_duration(client.get(event["audio_url"]).content) == pytest.approx(0.4)
        assert client.get("/api/announcements").json()["events"] == []
    assert not llm.messages and not avatar.commands
    assert tts.texts == ["你好！", "今天好吗？", "下次见。"]
    store.update({"event_phrases": []})
    with TestClient(make_app(store)) as client:
        runs = client.get("/api/runs").json()["runs"]
        assert {r["event"] for r in runs} == {"service_start", "service_stop"}
        for run in runs:
            assert run["origin"] == "announcement" and run["audio_output"] == "manual"
            assert client.get(run["output_audio_url"]).content.startswith(b"RIFF")


@pytest.mark.parametrize("actions", [True, False])
def test_event_browser_avatar_multiline_enters_once_and_leaves_last(tmp_path, monkeypatch, actions):
    store = make_store(tmp_path, pipeline={"tts_playback": "browser", "tts_actions": actions})
    store.update({"event_phrases": [
        {"event": "service_start", "text": "回来啦！\n今天好吗？"},
        {"event": "service_stop", "text": "再见！\n晚安。"},
    ]})
    avatar = FakeAvatar(ready=True)
    monkeypatch.setattr(pipeline_module, "play_wav_file", lambda *a, **kw: pytest.fail("unexpected playback"))
    with TestClient(make_app(store, {"avatar": avatar})) as client:
        deadline = time.monotonic() + 3
        while sum(cmd["type"] == "speak" for cmd in avatar.commands) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert client.get("/api/announcements").json()["events"] == []
    types = [cmd["type"] for cmd in avatar.commands]
    assert types == (["enter", "speak", "speak", "speak", "leave"] if actions else ["speak"] * 4)
    spoken = [cmd for cmd in avatar.commands if "audio" in cmd]
    assert [cmd["text"] for cmd in spoken] == ["回来啦！", "今天好吗？", "再见！", "晚安。"]
    assert all(not cmd["muted"] for cmd in spoken)


def test_event_browser_without_sync_delivers_once_without_local_audio(tmp_path, monkeypatch):
    store = make_store(tmp_path, pipeline={"tts_playback": "browser", "tts_avatar": False,
                                          "tts_timeline": False, "clean_tts_text": False})
    store.update({"event_phrases": [{"event": "service_start", "text": "**你好**！\n欢迎回来"}]})
    avatar, tts = FakeAvatar(ready=True), FakeStreamingTTS()
    monkeypatch.setattr(pipeline_module, "play_wav_file", lambda *a, **kw: pytest.fail("unexpected playback"))
    with TestClient(make_app(store, {"avatar": avatar, "tts": tts})) as client:
        item = wait_for_announcement(client)
        assert item["output"] == "browser" and item["audio_url"]
        assert not avatar.commands and not tts.streamed
        assert tts.texts == ["**你好**！\n欢迎回来"]
        assert client.get("/api/announcements").json()["events"] == []


def test_event_streams_pcm_without_avatar(tmp_path, monkeypatch):
    store = make_store(tmp_path, pipeline={"tts_avatar": False})
    store.update({"event_phrases": [{"event": "service_start", "text": "开机成功"}]})
    avatar, tts = FakeAvatar(ready=True), FakeStreamingTTS()
    player = FakeStreamPlayer(24000)
    monkeypatch.setattr(pipeline_module, "open_stream_player", lambda *_: player)
    monkeypatch.setattr(pipeline_module, "play_wav_file", lambda *a, **kw: pytest.fail("duplicate WAV playback"))
    with TestClient(make_app(store, {"tts": tts, "avatar": avatar})) as client:
        deadline = time.monotonic() + 3
        while not player.finished and time.monotonic() < deadline:
            time.sleep(0.02)
        assert player.finished and tts.streamed and tts.texts == ["开机成功"]
        assert not avatar.commands and not client.get("/api/announcements").json()["events"]


def test_offload_prepares_all_beats_before_switch_and_never_resynthesizes(tmp_path):
    store = make_store(tmp_path, pipeline={"tts_playback": "browser"})
    store.update({"event_phrases": [
        {"event": "tts_offload", "text": "好了，\n已释放显存。"},
        {"event": "tts_load", "text": "加载完成。"},
    ]})
    tts, avatar = FakeOffloadTTS(), FakeAvatar(ready=True)
    with TestClient(make_app(store, {"tts": tts, "avatar": avatar})) as client:
        for action, count in [("offload", 2), ("load", 3)]:
            response = client.post("/api/modules/tts/actions", json={"action": action})
            assert response.json()["remote"]["changed"] is True
            deadline = time.monotonic() + 3
            while len(avatar.commands) < count and time.monotonic() < deadline:
                time.sleep(0.02)
            assert len(avatar.commands) == count
            assert tts.loaded == (action == "load")
            assert not client.get("/api/announcements").json()["events"]
    assert tts.text_states == [("好了，", True), ("已释放显存。", True), ("加载完成。", True)]
    assert all(c["type"] == "speak" and not c["muted"] for c in avatar.commands)


def test_preview_uses_phrase_boundaries_without_triggering_output(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    tts, avatar = FakeTTS(), FakeAvatar(ready=True)
    monkeypatch.setattr(pipeline_module, "play_wav_file", lambda *a, **kw: pytest.fail("preview played locally"))
    with TestClient(make_app(store, {"tts": tts, "avatar": avatar})) as client:
        response = client.post("/api/announcements/preview", json={"text": "你好！今天好吗？\n**欢迎回来**"})
        assert response.status_code == 200
        assert wav_duration(response.content) == pytest.approx(0.4)
        assert tts.texts == ["你好！今天好吗？", "欢迎回来"]
        assert not avatar.commands and not client.get("/api/announcements").json()["events"]


def test_farewell_browser_fallback_waits_for_ack(tmp_path):
    store = make_store(tmp_path, pipeline={"tts_playback": "browser"})
    store.update({"event_phrases": [{"event": "service_stop", "text": "明天见！"}]})

    class FailingAvatar(FakeAvatar):
        async def command(self, payload, **kwargs):
            self.commands.append(payload)
            return {"ok": False, "status": "failed"}

    avatar = FailingAvatar(ready=True)
    manager = make_app(store, {"avatar": avatar}).state.manager

    async def shutdown():
        task = asyncio.create_task(manager.announce_service_stop(timeout=2.0))
        while not task.done():
            events = await manager.pending_announcements()
            if events:
                break
            await asyncio.sleep(0.01)
        assert not task.done()
        assert events[0]["output"] == "browser"
        assert manager.announcement_audio_path(events[0]["id"]).is_file()
        assert manager.ack_announcement(events[0]["id"])
        await asyncio.wait_for(task, timeout=0.5)
        await manager.announce_service_stop()
        assert [c["type"] for c in avatar.commands] == ["leave"]

    asyncio.run(shutdown())


@pytest.mark.parametrize("sync", [False, True])
@pytest.mark.parametrize("prefetch", [False, True])
def test_live_sentence_played_before_llm_finishes(tmp_path, monkeypatch, sync, prefetch):
    store = make_store(tmp_path, pipeline={"tts_live": True, "tts_prefetch": prefetch})
    tts, avatar = FakeStreamingTTS(), FakeAvatar(ready=sync)
    tts.audio = make_wav(rate=24000)
    player = FakeStreamPlayer(24000)
    monkeypatch.setattr(pipeline_module, "open_stream_player", lambda rate: player)
    heard = threading.Event()
    monkeypatch.setattr(pipeline_module, "play_wav_file", lambda *a, **kw: heard.set())

    class Producer(FakeLLM):
        supports_avatar_control = True

        async def chat(self, message, *, on_delta, avatar=None):
            assert avatar is None
            on_delta("你好")
            on_delta("！")
            for _ in range(100):
                if heard.is_set() or player.finished:
                    break
                await asyncio.sleep(0.01)
            assert heard.is_set() if sync else player.finished
            on_delta("你好！今天")
            return LLMResult(content="你好！你好！今天真好")

    with TestClient(make_app(store, {"llm": Producer(), "tts": tts, "avatar": avatar})) as client:
        run = wait_for_run(client, client.post("/api/pipeline/text", json={"text": "嗨"}).json()["run"]["id"])
        assert run["status"] == "succeeded", run
        assert run["tts_live"] and run["tts_segments"] == 3
        assert tts.texts == ["你好！", "你好！", "今天真好"]
        assert run["reply_for_speech"] == run["reply"] == "你好！你好！今天真好"
        assert wav_duration(client.get(run["output_audio_url"]).content) == pytest.approx(.6 if sync else .5)
        if sync:
            commands = [c for c in avatar.commands if c["type"] == "speak"]
            assert [c["text"] for c in commands] == tts.texts
            assert all(c["muted"] and c["audio"] for c in commands)
            assert not tts.streamed
        else:
            assert run["tts_streaming"] and run["tts_buffer_ms"] == 120
            assert run["tts_first_write_ms"] >= run["tts_first_pcm_ms"]


def test_live_clean_controls_and_limit():
    from soulmate.live import LiveLines
    lines = LiveLines(True)
    lines.update("价格是3.")
    assert not lines.parts
    lines.update("价格是3.5元。<avatar>秘密！")
    assert [s["text"] for s in lines.parts] == ["价格是3.5元。"]
    lines.update("价格是3.5元。<avatar>秘密！</avatar>好。" + "继续。" * 40, final=True)
    assert len(lines.parts) == 32
    assert "秘密" not in str(lines.parts)
    assert sum(x["text"].count("继续") for x in lines.parts) == 40


def test_live_changed_prefix_does_not_replay(tmp_path):
    store = make_store(tmp_path, pipeline={"tts_live": True})
    tts = FakeTTS()

    class Revised(FakeLLM):
        async def chat(self, message, *, on_delta):
            on_delta("先说这句。")
            await asyncio.sleep(.05)
            return LLMResult(content="不一样的回复。")

    with TestClient(make_app(store, {"llm": Revised(), "tts": tts})) as client:
        run = wait_for_run(client, client.post("/api/pipeline/text", json={"text": "嗨"}).json()["run"]["id"])
        assert run["status"] == "failed" and "revised" in run["error"]
        assert not any(s["status"] == "running" for s in run["stages"])
        assert tts.texts == ["先说这句。"]


def test_animus_done_releases_tts_before_memory_eof():
    async def check():
        speech = asyncio.Event()
        drained = asyncio.Event()

        class Events(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'event: delta\ndata: {"text":"draft"}\n\nevent: avatar\ndata: {"speech":{"text":"old"}}\n\n'
                yield b'event: done\ndata: {"content":"verified","avatar":null}\n\n'
                await asyncio.wait_for(speech.wait(), 1)
                yield b'event: memory\ndata: {"saved":true}\n\n'
                drained.set()

        adapter = AnimusAdapter({"base_url": "http://animus.test", "options": {"session_mode": "new"}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=Events()))) as http:
            adapter._http = http
            async with pipeline_module._chat_result(adapter, "go", {}) as result:
                assert result.content == "verified" and not result.avatar
                assert not drained.is_set()
                speech.set()
            assert drained.is_set()
    asyncio.run(check())


def test_live_synthesis_failure_stops_pending_sse(tmp_path):
    store = make_store(tmp_path, pipeline={"tts_live": True})
    closed = threading.Event()

    class Pending(FakeLLM):
        async def chat(self, message, *, on_delta):
            try:
                on_delta("这句合成失败。")
                await asyncio.Event().wait()
            finally:
                closed.set()

    tts = FakeTTS(error=AdapterError("voice unavailable"))
    with TestClient(make_app(store, {"llm": Pending(), "tts": tts})) as client:
        run = wait_for_run(client, client.post("/api/pipeline/text", json={"text": "嗨"}).json()["run"]["id"])
        assert closed.is_set() and run["status"] == "failed"
        assert "voice unavailable" in run["error"]
        assert len(tts.texts) == 2 and not any(s["status"] == "running" for s in run["stages"])


def test_adaptive_startup_buffer_and_short_final_flush(tmp_path, monkeypatch):
    manager = pipeline_module.PipelineManager(make_store(tmp_path))
    player = FakeStreamPlayer(24000)
    monkeypatch.setattr(pipeline_module, "open_stream_player", lambda rate: player)
    clock = iter([0, .1, 1.2, 1.2, 2, 2.1, 2.1])
    monkeypatch.setattr(pipeline_module, "time", SimpleNamespace(perf_counter=lambda: next(clock)))

    async def check():
        tts = FakeStreamingTTS(chunks=[b"\x00" * 1001, b"\x00" * 5001])
        await manager._stream_tts(tts, "慢速供音", run={})
        assert manager._pcm_buffer_ms == 600
        await manager._stream_tts(FakeStreamingTTS(chunks=[b"\x00" * 800]), "短句", run={})
        assert manager._pcm_buffer_ms == 480
        assert [len(chunk) for chunk in player.chunks] == [6002, 800]
    asyncio.run(check())


def test_stream_interrupted_after_first_write_never_replays(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    tts = FakeStreamingTTS(chunks=[b"\x00\x00" * 4800], stream_error=AdapterError("disconnected"))
    player = FakeStreamPlayer(24000)
    monkeypatch.setattr(pipeline_module, "open_stream_player", lambda rate: player)
    with TestClient(make_app(store, {"llm": FakeLLM(content="一次"), "tts": tts})) as client:
        run = wait_for_run(client, client.post("/api/pipeline/text", json={"text": "嗨"}).json()["run"]["id"])
        assert run["status"] == "failed" and "disconnected" in run["error"]
        assert player.aborted and player.chunks and tts.texts == ["一次"]


@pytest.mark.parametrize("speed", [1.0, 1.2])
def test_timeline_pcm_only_at_unit_speed(tmp_path, monkeypatch, speed):
    store = make_store(tmp_path)
    llm = AvatarLLM(content="你好呀！", avatar={"segments": [{"text": "你好呀！", "speed": speed}]})
    tts = FakeStreamingTTS()
    monkeypatch.setattr(pipeline_module, "open_stream_player", FakeStreamPlayer)
    with TestClient(make_app(store, {"llm": llm, "tts": tts})) as client:
        run = wait_for_run(client, client.post("/api/pipeline/text", json={"text": "嗨"}).json()["run"]["id"])
        assert run["status"] == "succeeded", run
        assert tts.streamed == (speed == 1.0)
        assert tts.texts == ["你好呀！"]
        assert run["avatar"]["segments"][0]["duration_ms"] == (100 if speed == 1 else 200)
