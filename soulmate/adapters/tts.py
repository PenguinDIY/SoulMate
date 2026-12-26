"""Text-to-speech adapters."""

from __future__ import annotations

import time
from typing import Any, AsyncIterator

import httpx

from .base import (
    AdapterError,
    BaseAdapter,
    HealthResult,
    OptionField,
    TTSChunk,
    TTSResult,
    _response_detail,
    _short,
)


def _fields(voice: str) -> list[OptionField]:
    return [
        OptionField(
            "voice",
            "Voice",
            "text",
            voice,
            placeholder="",
            help="Name of a saved voice. Leave empty to use the first available voice.",
        ),
        OptionField("speed", "Speed", "number", 1.0, min=0.5, max=2.0, step=0.05),
        OptionField("timeout_seconds", "Timeout (s)", "number", 180.0, min=10.0, max=900.0, step=10.0),
    ]


def _ensure_wav(data: bytes, content_type: str) -> None:
    if not data:
        raise AdapterError("TTS service returned an empty audio response")
    if not data.startswith(b"RIFF"):
        raise AdapterError(
            "TTS service did not return WAV audio; check the voice and model settings"
        )


class CosyVoiceAdapter(BaseAdapter):
    role = "tts"
    kind = "cosyvoice"
    label = "CosyVoice / PenguinDIY"
    description = "CosyVoice WAV synthesis with saved voices, exposed at /api/tts."
    default_base_url = "http://127.0.0.1:50000"
    supports_remote = True

    @classmethod
    def option_fields(cls) -> list[OptionField]:
        return _fields("")

    async def health(self) -> HealthResult:
        started = time.perf_counter()
        try:
            data = await self._get_json("/api/health", timeout=4.0)
            info: dict[str, Any] = {}
            if isinstance(data, dict):
                info = {
                    key: data.get(key)
                    for key in (
                        "mode",
                        "sample_rate",
                        "startup_ms",
                        "device",
                        "gpu",
                        "voices",
                        "streaming",
                        "formats",
                        "offload",
                    )
                }
                if data.get("mode") not in (None, "full", "runtime"):
                    return self._health(False, "error", "不是 CosyVoice 合成服务，请检查端口", info, started)
                status = str(data.get("status") or "").strip().lower()
                if data.get("ready") is False or status in (
                    "starting", "loading", "warming_up", "initializing", "error", "failed"
                ):
                    return self._health(False, status or "starting", str(data.get("detail") or status), info, started)
            return self._health(True, "ready", "", info, started)
        except Exception as exc:
            return self._health(False, "offline", _short(str(exc)), {}, started)

    async def voices(self) -> list[str]:
        data = await self._get_json("/api/voices", timeout=8.0)
        voices = data.get("voices") if isinstance(data, dict) else data
        if not isinstance(voices, list):
            return []
        result: list[str] = []
        for item in voices:
            if isinstance(item, str) and item:
                result.append(item)
        return result

    async def _resolve_voice(self, override: str | None = None) -> str:
        voice = str(override or self.options.get("voice") or "").strip()
        if not voice:
            available = await self.voices()
            if not available:
                raise AdapterError("CosyVoice has no saved voice. Save one in the CosyVoice WebUI first.")
            voice = available[0]
        return voice

    def _tts_payload(
        self, text: str, voice: str, *, stream: bool, fmt: str, speed: float | None = None
    ) -> dict[str, Any]:
        raw_speed = speed if speed is not None else self.options.get("speed")
        try:
            speed_value = float(raw_speed if raw_speed is not None else 1.0)
        except (TypeError, ValueError):
            speed_value = 1.0
        return {
            "text": text,
            "spk": voice,
            "speed": max(0.5, min(2.0, speed_value)),
            "format": fmt,
            "stream": stream,
        }

    async def synth(self, text: str, *, voice: str | None = None, speed: float | None = None) -> TTSResult:
        resolved_voice = await self._resolve_voice(voice)
        payload = self._tts_payload(text, resolved_voice, stream=False, fmt="wav", speed=speed)
        response = await self._request(
            "POST", "/api/tts", json=payload, timeout=self._timeout(180.0)
        )
        content_type = response.headers.get("content-type", "audio/wav").split(";")[0]
        _ensure_wav(response.content, content_type)
        return TTSResult(audio=response.content, content_type="audio/wav")

    async def synth_stream(
        self, text: str, *, voice: str | None = None, speed: float | None = None
    ) -> AsyncIterator[TTSChunk]:
        """Yield raw PCM chunks from `/api/tts` with `stream: true`."""
        resolved_voice = await self._resolve_voice(voice)
        payload = self._tts_payload(text, resolved_voice, stream=True, fmt="pcm", speed=speed)
        url = self._url("/api/tts")
        emitted = False
        try:
            async with self.client().stream(
                "POST",
                url,
                headers=self._headers(
                    {"Content-Type": "application/json", "Accept": "audio/L16"}
                ),
                json=payload,
                timeout=self._timeout(180.0),
            ) as response:
                if response.status_code >= 400:
                    await response.aread()
                    raise AdapterError(
                        f"Service returned {response.status_code}: {_response_detail(response)}"
                    )
                try:
                    sample_rate = int(response.headers.get("x-sample-rate") or 24000)
                except (TypeError, ValueError):
                    sample_rate = 24000
                async for chunk in response.aiter_bytes():
                    if chunk:
                        emitted = True
                        yield TTSChunk(audio=chunk, sample_rate=sample_rate)
            if not emitted:
                raise AdapterError("TTS stream ended without audio")
        except httpx.TimeoutException as exc:
            raise AdapterError(f"TTS stream timed out: {url}") from exc
        except httpx.ConnectError as exc:
            raise AdapterError(
                f"Cannot connect to {self.base_url}: {_short(str(exc))}"
            ) from exc
        except httpx.HTTPError as exc:
            raise AdapterError(
                f"TTS stream request failed: {type(exc).__name__}: {_short(str(exc))}"
            ) from exc

    async def remote_state(self) -> dict[str, Any]:
        health = await self.health()
        voices: list[str] = []
        errors: list[str] = []
        offload = health.info.get("offload") if health.ok else None
        if health.ok:
            try:
                voices = await self.voices()
            except AdapterError as exc:
                errors.append(str(exc))
        return {
            "capabilities": {
                "voices": True,
                "actions": True,
                "offload": isinstance(offload, dict),
            },
            "health": health.as_dict(),
            "voices": voices,
            "offload": offload if isinstance(offload, dict) else None,
            "errors": errors,
        }

    async def remote_action(self, payload: dict[str, Any]) -> dict[str, Any]:
        action = str(payload.get("action") or "")
        if action == "offload":
            params = {
                "wait": "true" if payload.get("wait", True) else "false",
                "timeout": str(payload.get("timeout", 30)),
            }
            response = await self._request(
                "POST", "/api/offload", params=params, timeout=90.0
            )
        elif action == "load":
            force = bool(payload.get("force"))
            response = await self._request(
                "POST",
                "/api/load",
                params={"force": "true" if force else "false"},
                timeout=90.0,
            )
        else:
            raise ValueError("Unsupported CosyVoice action")
        try:
            data = response.json()
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {"result": data}
        result = dict(data)
        result["action"] = action
        return result


class OpenAITTSAdapter(BaseAdapter):
    role = "tts"
    kind = "openai_tts"
    label = "OpenAI-compatible TTS"
    description = "Any OpenAI-compatible /audio/speech endpoint. Base URL should include /v1."
    default_base_url = "https://api.openai.com/v1"

    @classmethod
    def option_fields(cls) -> list[OptionField]:
        return [
            OptionField("model", "Model", "text", "tts-1"),
            *_fields("alloy"),
        ]

    async def health(self) -> HealthResult:
        started = time.perf_counter()
        try:
            data = await self._get_json("/models", timeout=4.0)
            models = data.get("data") if isinstance(data, dict) else None
            info = {"models_count": len(models) if isinstance(models, list) else 0}
            return self._health(True, "ready", "Service is reachable", info, started)
        except Exception as exc:
            return self._health(False, "offline", _short(str(exc)), {}, started)

    async def synth(self, text: str, *, voice: str | None = None, speed: float | None = None) -> TTSResult:
        options = self.options
        try:
            raw_speed = speed if speed is not None else options.get("speed")
            speed_value = max(0.5, min(2.0, float(raw_speed if raw_speed is not None else 1.0)))
        except (TypeError, ValueError):
            speed_value = 1.0
        payload = {
            "model": str(options.get("model") or "tts-1"),
            "input": text,
            "voice": str(voice or options.get("voice") or "alloy"),
            "response_format": "wav",
            "speed": speed_value,
        }
        response = await self._request(
            "POST", "/audio/speech", json=payload, timeout=self._timeout(180.0)
        )
        content_type = response.headers.get("content-type", "audio/wav").split(";")[0]
        _ensure_wav(response.content, content_type)
        return TTSResult(audio=response.content, content_type="audio/wav")
