"""Text-to-speech adapters."""

from __future__ import annotations

import time
from typing import Any

from .base import AdapterError, BaseAdapter, HealthResult, OptionField, TTSResult, _short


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
                        "sample_rate",
                        "device",
                        "gpu",
                        "voices",
                        "streaming",
                        "formats",
                        "offload",
                    )
                }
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

    async def synth(self, text: str) -> TTSResult:
        voice = str(self.options.get("voice") or "").strip()
        if not voice:
            available = await self.voices()
            if not available:
                raise AdapterError("CosyVoice has no saved voice. Save one in the CosyVoice WebUI first.")
            voice = available[0]
        payload = {
            "text": text,
            "spk": voice,
            "speed": float(self.options.get("speed") or 1.0),
            "format": "wav",
            "stream": False,
        }
        response = await self._request(
            "POST", "/api/tts", json=payload, timeout=self._timeout(180.0)
        )
        content_type = response.headers.get("content-type", "audio/wav").split(";")[0]
        _ensure_wav(response.content, content_type)
        return TTSResult(audio=response.content, content_type="audio/wav")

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

    async def synth(self, text: str) -> TTSResult:
        options = self.options
        payload = {
            "model": str(options.get("model") or "tts-1"),
            "input": text,
            "voice": str(options.get("voice") or "alloy"),
            "response_format": "wav",
            "speed": float(options.get("speed") or 1.0),
        }
        response = await self._request(
            "POST", "/audio/speech", json=payload, timeout=self._timeout(180.0)
        )
        content_type = response.headers.get("content-type", "audio/wav").split(";")[0]
        _ensure_wav(response.content, content_type)
        return TTSResult(audio=response.content, content_type="audio/wav")
