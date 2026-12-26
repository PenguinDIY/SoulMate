"""Speech-to-text adapters."""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import urlsplit

from .base import ASRResult, AdapterError, BaseAdapter, HealthResult, OptionField, _short


LANGUAGE_CHOICES = [
    {"value": "auto", "label": "自动检测"},
    {"value": "zh", "label": "中文"},
    {"value": "en", "label": "English"},
    {"value": "yue", "label": "粤语"},
    {"value": "ja", "label": "日本語"},
    {"value": "ko", "label": "한국어"},
]


def _fields(default_model: str) -> list[OptionField]:
    return [
        OptionField("model", "ASR model", "text", default_model),
        OptionField("language", "Language", "select", "auto", choices=LANGUAGE_CHOICES),
        OptionField("response_format", "Response format", "select", "verbose_json", choices=[
            {"value": "verbose_json", "label": "verbose_json"},
            {"value": "json", "label": "json"},
        ]),
        OptionField("timeout_seconds", "Timeout (s)", "number", 120.0, min=10.0, max=600.0, step=10.0),
    ]


async def _transcribe(
    adapter: BaseAdapter, audio: bytes, filename: str, content_type: str
) -> ASRResult:
    options = adapter.options
    response_format = str(options.get("response_format") or "verbose_json")
    form: dict[str, str] = {
        "model": str(options.get("model") or "sensevoice"),
        "response_format": response_format,
    }
    language = str(options.get("language") or "auto")
    if language and language != "auto":
        form["language"] = language
    path = "/audio/transcriptions" if adapter.kind == "openai_asr" else "/v1/audio/transcriptions"
    response = await adapter._request(
        "POST",
        path,
        data=form,
        files={"file": (filename, audio, content_type or "application/octet-stream")},
        timeout=adapter._timeout(120.0),
    )
    if response_format == "text":
        text = response.text.strip()
        return ASRResult(text=text, raw={"text": text})
    try:
        payload = response.json()
    except ValueError as exc:
        raise AdapterError(f"ASR returned invalid JSON: {_short(response.text)}") from exc
    if not isinstance(payload, dict):
        raise AdapterError("ASR returned an unexpected response")
    return ASRResult(
        text=str(payload.get("text") or "").strip(),
        language=str(payload.get("language") or ""),
        raw=payload,
    )


class ASRAdapter(BaseAdapter):
    role = "asr"
    kind = "asr"
    label = "ASR / PenguinDIY"
    description = "Local SenseVoiceSmall service with an OpenAI-compatible transcription endpoint."
    default_base_url = "http://127.0.0.1:50010"
    supports_remote = True

    @classmethod
    def option_fields(cls) -> list[OptionField]:
        return [*_fields("sensevoice"), OptionField(
            "backend", "本地推理后端（重启 ASR 生效）", "select", "funasr", choices=[
                {"value": "funasr", "label": "FunASR · 默认"},
                {"value": "onnx_cpu", "label": "ONNX · CPU"},
                {"value": "onnx_cuda", "label": "ONNX · CUDA"},
                {"value": "onnx_int8", "label": "ONNX · CPU INT8（实验）"},
            ], help="ONNX 需先在本地导出模型。以远端状态中实际使用的后端为准。",
        )]

    async def transcribe(self, audio: bytes, filename: str, content_type: str) -> ASRResult:
        return await _transcribe(self, audio, filename, content_type)

    async def health(self) -> HealthResult:
        started = time.perf_counter()
        try:
            data = await self._get_json("/health", timeout=3.0)
            ready = bool(data.get("ready")) or data.get("status") == "ok"
            status = "ready" if ready else str(data.get("status") or "loading")
            detail = "" if ready else _short(data.get("error") or "Model is loading")
            info = {
                "model": data.get("model"),
                "device": data.get("device"),
                "version": data.get("version"),
                "uptime_s": data.get("uptime_s"),
                "startup_ms": data.get("startup_ms"),
                "backend": data.get("backend"),
                "backend_error": data.get("backend_error"),
                "offload": data.get("offload"),
            }
            return self._health(ready, status, detail, info, started)
        except Exception as exc:
            return self._health(False, "offline", _short(str(exc)), {}, started)

    async def remote_state(self) -> dict[str, Any]:
        health = await self.health()
        offload = health.info.get("offload")
        return {
            "capabilities": {"offload": isinstance(offload, dict)},
            "health": health.as_dict(), "offload": offload,
        }

    async def remote_action(self, payload: dict[str, Any]) -> dict[str, Any]:
        action = payload.get("action")
        if action not in ("offload", "load"):
            raise ValueError("Unsupported ASR action")
        if urlsplit(self.base_url).hostname not in ("localhost", "127.0.0.1", "::1"):
            raise AdapterError("只允许管理本机 ASR 显存")
        response = await self._request(
            "POST", f"/api/{action}", headers={"X-SoulMate-Control": "1"}, timeout=30,
            params={"hold": "true" if payload.get("hold") is True else "false"} if action == "offload" else None,
        )
        result = response.json()
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise AdapterError("ASR 未确认显存操作")
        return result


class OpenAIASRAdapter(BaseAdapter):
    role = "asr"
    kind = "openai_asr"
    label = "OpenAI-compatible ASR"
    description = "Any service that implements POST /audio/transcriptions under a /v1 base URL."
    default_base_url = "https://api.openai.com/v1"

    @classmethod
    def option_fields(cls) -> list[OptionField]:
        return _fields("whisper-1")

    async def transcribe(self, audio: bytes, filename: str, content_type: str) -> ASRResult:
        return await _transcribe(self, audio, filename, content_type)

    async def health(self) -> HealthResult:
        started = time.perf_counter()
        try:
            data = await self._get_json("/models", timeout=4.0)
            models = data.get("data") if isinstance(data, dict) else []
            info = {"models_count": len(models) if isinstance(models, list) else 0}
            return self._health(True, "ready", "Service is reachable", info, started)
        except Exception as exc:
            return self._health(False, "offline", _short(str(exc)), {}, started)
