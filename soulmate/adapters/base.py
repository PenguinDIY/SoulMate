"""Shared adapter primitives: option schemas, results and HTTP helpers."""

from __future__ import annotations

import copy
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

logger = logging.getLogger("soulmate.adapters")


class AdapterError(RuntimeError):
    """A downstream service failed or returned unusable data."""


@dataclass(slots=True)
class OptionField:
    """One configurable adapter option, also used to render the admin form."""

    key: str
    label: str
    type: str = "text"
    default: Any = ""
    help: str = ""
    placeholder: str = ""
    choices: list[dict[str, str]] | None = None
    min: float | None = None
    max: float | None = None
    step: float | None = None
    integer: bool = False

    def to_public(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "key": self.key,
            "label": self.label,
            "type": self.type,
            "default": copy.deepcopy(self.default),
            "help": self.help,
            "placeholder": self.placeholder,
        }
        if self.choices:
            data["choices"] = self.choices
        if self.min is not None:
            data["min"] = self.min
        if self.max is not None:
            data["max"] = self.max
        if self.step is not None:
            data["step"] = self.step
        if self.integer:
            data["integer"] = True
        return data


@dataclass(slots=True)
class HealthResult:
    ok: bool
    status: str
    detail: str = ""
    info: dict[str, Any] = field(default_factory=dict)
    latency_ms: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "detail": self.detail,
            "info": self.info,
            "latency_ms": None if self.latency_ms is None else round(self.latency_ms, 1),
        }


@dataclass(slots=True)
class ASRResult:
    text: str
    language: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class LLMResult:
    content: str
    reasoning: str = ""
    model: str = ""
    provider: str = ""
    session_id: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)
    avatar: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class TTSResult:
    audio: bytes
    content_type: str = "audio/wav"


@dataclass(slots=True)
class TTSChunk:
    """One raw PCM chunk yielded by a streaming TTS adapter."""

    audio: bytes
    sample_rate: int = 24000
    content_type: str = "audio/pcm"


class BaseAdapter:
    """Base class for stateless HTTP service adapters."""

    role = ""
    kind = ""
    label = ""
    description = ""
    default_base_url = ""
    supports_remote = False

    @classmethod
    def option_fields(cls) -> list[OptionField]:
        return []

    def __init__(self, settings: dict[str, Any]) -> None:
        self.settings = settings
        self.options: dict[str, Any] = dict(settings.get("options") or {})
        self.base_url = str(settings.get("base_url") or "").strip().rstrip("/")
        self.api_key = str(settings.get("api_key") or "").strip()
        self._http: httpx.AsyncClient | None = None
        self._closed = False

    def client(self) -> httpx.AsyncClient:
        if self._closed:
            raise AdapterError("Adapter is closed")
        if self._http is None:
            # Local service traffic must not go through a system HTTP proxy.
            self._http = httpx.AsyncClient(trust_env=False)
        return self._http

    async def aclose(self) -> None:
        self._closed = True
        if self._http is not None:
            try:
                await self._http.aclose()
            finally:
                self._http = None

    def _url(self, path: str) -> str:
        if not self.base_url:
            raise AdapterError("Service base URL is not configured")
        if not path:
            return self.base_url
        return f"{self.base_url}/{path.lstrip('/')}"

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = dict(extra or {})
        if self.api_key:
            headers.setdefault("Authorization", f"Bearer {self.api_key}")
        return headers

    def _timeout(self, fallback: float = 30.0) -> httpx.Timeout:
        try:
            read = float(self.options.get("timeout_seconds", fallback) or fallback)
        except (TypeError, ValueError):
            read = fallback
        read = max(1.0, read)
        connect = min(5.0, read)
        return httpx.Timeout(connect=connect, read=read, write=min(30.0, read), pool=connect)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        timeout: float | httpx.Timeout | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        url = self._url(path)
        headers = self._headers(kwargs.pop("headers", None))
        if timeout is None:
            timeout = self._timeout()
        elif isinstance(timeout, (int, float)):
            timeout = httpx.Timeout(float(timeout))
        try:
            response = await self.client().request(
                method, url, headers=headers, timeout=timeout, **kwargs
            )
            if response.status_code >= 400:
                raise AdapterError(
                    f"Service returned {response.status_code}: {_response_detail(response)}"
                )
            return response
        except httpx.TimeoutException as exc:
            raise AdapterError(f"Request timed out: {url}") from exc
        except httpx.ConnectError as exc:
            raise AdapterError(f"Cannot connect to {self.base_url}: {_short(str(exc))}") from exc
        except httpx.HTTPError as exc:
            raise AdapterError(f"HTTP request failed: {type(exc).__name__}: {_short(str(exc))}") from exc

    async def _get_json(
        self,
        path: str,
        *,
        timeout: float | None = 8.0,
        params: dict[str, Any] | None = None,
    ) -> Any:
        response = await self._request("GET", path, timeout=timeout, params=params)
        try:
            return response.json()
        except ValueError as exc:
            raise AdapterError(f"Service returned invalid JSON: {_short(response.text)}") from exc

    async def _get_bytes(
        self,
        path: str,
        *,
        timeout: float | None = None,
        params: dict[str, Any] | None = None,
    ) -> tuple[bytes, httpx.Headers]:
        response = await self._request("GET", path, timeout=timeout, params=params)
        return response.content, response.headers

    async def health(self) -> HealthResult:
        """Default health check. Subclasses override it with service-specific logic."""
        started = time.perf_counter()
        try:
            await self._request("GET", "/", timeout=3.0)
            return self._health(True, "ready", "Service is reachable", {}, started)
        except Exception as exc:  # noqa: BLE001 - health checks must never raise
            return self._health(False, "offline", _short(str(exc)), {}, started)

    def _health(
        self,
        ok: bool,
        status: str,
        detail: str,
        info: dict[str, Any] | None,
        started: float,
    ) -> HealthResult:
        return HealthResult(
            ok=ok,
            status=status,
            detail=detail,
            info=info or {},
            latency_ms=(time.perf_counter() - started) * 1000.0,
        )

    async def remote_state(self) -> dict[str, Any]:
        health = await self.health()
        return {
            "capabilities": {},
            "health": health.as_dict(),
            "note": "This adapter has no custom remote settings.",
        }


def _short(value: Any, limit: int = 320) -> str:
    text = " ".join(str(value).split())
    return text[:limit]


def _response_detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except Exception:  # noqa: BLE001
        return _short(response.text) or response.reason_phrase
    if isinstance(payload, dict):
        detail = payload.get("detail", payload.get("error", payload.get("message", payload)))
    else:
        detail = payload
    if isinstance(detail, (dict, list)):
        return _short(json.dumps(detail, ensure_ascii=False))
    return _short(detail)


