"""LLM adapters: Animus (SSE + memory) and generic OpenAI-compatible chat."""

from __future__ import annotations

import json
import logging
import time
from typing import Any, AsyncIterator, Callable

import httpx

from .base import LLMResult, AdapterError, BaseAdapter, HealthResult, OptionField, _response_detail, _short

logger = logging.getLogger("soulmate.adapters.llm")


async def _iter_sse(response: httpx.Response) -> AsyncIterator[tuple[str, str]]:
    """Yield (event, data) pairs from an SSE response."""
    event = "message"
    data_lines: list[str] = []
    async for line in response.aiter_lines():
        if line == "":
            if data_lines:
                yield event, "\n".join(data_lines)
            event = "message"
            data_lines = []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event = line[6:].strip() or "message"
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    if data_lines:
        yield event, "\n".join(data_lines)


def _safe_delta(callback: Callable[[str], None] | None, text: str) -> None:
    if callback and text:
        try:
            callback(text)
        except Exception:  # noqa: BLE001
            logger.exception("LLM delta callback failed")


class AnimusAdapter(BaseAdapter):
    role = "llm"
    kind = "animus"
    label = "Animus / PenguinDIY"
    description = "Animus kernel HTTP API with SSE streaming, personas and long-term memory."
    default_base_url = "http://127.0.0.1:50040"
    supports_remote = True
    supports_avatar_control = True

    @classmethod
    def option_fields(cls) -> list[OptionField]:
        return [
            OptionField(
                "session_mode",
                "Session selection",
                "select",
                "latest",
                choices=[
                    {"value": "latest", "label": "Continue the latest session"},
                    {"value": "new", "label": "Start a new session each turn"},
                ],
                help="Latest mode resumes the most recently updated Animus session.",
            ),
            OptionField("timeout_seconds", "Timeout (s)", "number", 180.0, min=10.0, max=900.0, step=10.0),
        ]

    async def health(self) -> HealthResult:
        started = time.perf_counter()
        try:
            data = await self._get_json("/api/health", timeout=3.0)
            if isinstance(data, dict) and data.get("ok") is False:
                return self._health(False, "error", _short(data.get("error") or "Animus is not healthy"), {}, started)
            info = {}
            if isinstance(data, dict):
                keys = ("name", "version", "provider", "providerName", "model", "hasKey", "reflection", "memories", "turns", "personaId")
                info = {key: data.get(key) for key in keys if key in data}
            return self._health(True, "ready", "", info, started)
        except Exception as exc:
            return self._health(False, "offline", _short(str(exc)), {}, started)

    async def _latest_session_id(self) -> str:
        try:
            data = await self._get_json("/api/sessions", timeout=8.0)
        except AdapterError:
            return ""
        sessions = data.get("sessions") if isinstance(data, dict) else None
        if isinstance(sessions, list) and sessions and isinstance(sessions[0], dict):
            return str(sessions[0].get("id") or "")
        return ""

    async def chat(
        self,
        message: str,
        *,
        on_delta: Callable[[str], None] | None = None,
        avatar: dict[str, Any] | None = None,
        on_done: Callable[[LLMResult], None] | None = None,
    ) -> LLMResult:
        session_id = ""
        if str(self.options.get("session_mode") or "latest") == "latest":
            session_id = await self._latest_session_id()
        payload: dict[str, Any] = {"message": message}
        if session_id:
            payload["sessionId"] = session_id
        if avatar:
            payload["avatar"] = avatar
        content = ""
        reasoning = ""
        meta: dict[str, Any] = {}
        done: dict[str, Any] = {}
        avatar_events: list[dict[str, Any]] = []
        snapshot: LLMResult | None = None

        def result() -> LLMResult:
            final_content = str(done.get("content") or content)
            usage = done.get("usage") if isinstance(done.get("usage"), dict) else {}
            avatar_plan: dict[str, Any] = {}
            if isinstance(done.get("avatar"), dict):
                avatar_plan = dict(done["avatar"])
            elif "avatar" not in done and avatar_events:
                speech: dict[str, Any] = {}
                actions: list[Any] = []
                segments: list[Any] = []
                for event in avatar_events:
                    if isinstance(event.get("segments"), list):
                        segments.extend(event["segments"])
                    if isinstance(event.get("speech"), dict):
                        speech.update(event["speech"])
                    if isinstance(event.get("actions"), list):
                        actions.extend(event["actions"])
                if segments:
                    avatar_plan["segments"] = segments
                if speech:
                    avatar_plan["speech"] = speech
                if actions:
                    avatar_plan["actions"] = actions
            return LLMResult(
                content=final_content,
                model=str(done.get("model") or meta.get("model") or ""),
                provider=str(meta.get("providerName") or meta.get("providerId") or ""),
                session_id=str(meta.get("sessionId") or session_id or ""),
                reasoning=reasoning,
                usage=usage or {},
                meta=meta,
                avatar=avatar_plan,
            )

        try:
            async with self.client().stream(
                "POST",
                self._url("/api/chat"),
                json=payload,
                headers=self._headers({"Accept": "text/event-stream", "Content-Type": "application/json"}),
                timeout=self._timeout(180.0),
            ) as response:
                if response.status_code >= 400:
                    await response.aread()
                    raise AdapterError(f"Service returned {response.status_code}: {_response_detail(response)}")
                async for event, data in _iter_sse(response):
                    try:
                        parsed = json.loads(data)
                    except ValueError:
                        continue
                    if not isinstance(parsed, dict):
                        continue
                    if snapshot is not None and event not in ("state", "memory"):
                        continue
                    if event == "meta":
                        meta.update(parsed)
                    elif event == "delta":
                        text = str(parsed.get("text") or "")
                        content += text
                        _safe_delta(on_delta, text)
                    elif event == "reasoning":
                        reasoning += str(parsed.get("text") or "")
                    elif event == "done":
                        done = parsed
                        snapshot = result()
                        if on_done is not None:
                            on_done(snapshot)
                    elif event == "avatar":
                        avatar_events.append(parsed)
                    elif event == "error":
                        raise AdapterError(str(parsed.get("message") or "Animus chat failed"))
                    elif event in ("state", "memory"):
                        meta[event] = parsed
        except AdapterError:
            raise
        except httpx.HTTPError as exc:
            raise AdapterError(f"Animus chat request failed: {type(exc).__name__}: {_short(str(exc))}") from exc
        return snapshot or result()

    async def remote_state(self) -> dict[str, Any]:
        health = await self.health()
        result: dict[str, Any] = {
            "capabilities": {"providers": True, "personas": True, "actions": True, "sessions": True},
            "health": health.as_dict(),
            "providers": [],
            "default": None,
            "protocols": [],
            "personas": [],
            "active_persona": "",
            "persona": {},
            "sessions": [],
            "latest_session": None,
            "errors": [],
        }
        if not health.ok:
            return result
        try:
            data = await self._get_json("/api/providers", timeout=8.0)
            result["providers"] = data.get("providers") or []
            result["default"] = data.get("default")
            result["protocols"] = data.get("protocols") or []
        except AdapterError as exc:
            result["errors"].append(f"providers: {exc}")
        try:
            data = await self._get_json("/api/personas", timeout=8.0)
            result["personas"] = data.get("presets") or []
            result["active_persona"] = data.get("active") or ""
        except AdapterError as exc:
            result["errors"].append(f"personas: {exc}")
        try:
            data = await self._get_json("/api/persona", timeout=8.0)
            result["persona"] = data.get("persona") or {}
            result["active_persona"] = result["active_persona"] or data.get("active") or ""
        except AdapterError as exc:
            result["errors"].append(f"persona: {exc}")
        try:
            data = await self._get_json("/api/sessions", timeout=8.0)
            sessions = data.get("sessions") or []
            result["sessions"] = sessions[:20]
            result["latest_session"] = sessions[0] if sessions else None
        except AdapterError as exc:
            result["errors"].append(f"sessions: {exc}")
        return result

    async def remote_action(self, payload: dict[str, Any]) -> dict[str, Any]:
        action = str(payload.get("action") or "")
        if action == "switch_persona":
            response = await self._request(
                "POST", "/api/personas/switch", json={"id": str(payload.get("id") or "")}, timeout=15.0
            )
        elif action == "set_default_model":
            body = {
                "providerId": str(payload.get("providerId") or ""),
                "modelId": str(payload.get("modelId") or ""),
            }
            if payload.get("reasoningEffort"):
                body["reasoningEffort"] = str(payload["reasoningEffort"])
            response = await self._request("POST", "/api/providers/default", json=body, timeout=15.0)
        elif action == "reset_latest_session":
            data = await self._get_json("/api/sessions", timeout=8.0)
            sessions = data.get("sessions") or []
            if not sessions:
                return {"ok": True, "action": action, "detail": "No session to reset"}
            response = await self._request(
                "POST", "/api/session/reset", json={"sessionId": sessions[0].get("id")}, timeout=15.0
            )
        else:
            raise ValueError("Unsupported Animus action")
        try:
            data = response.json()
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {"result": data}
        result = dict(data)
        result["action"] = action
        return result


class OpenAILLMAdapter(BaseAdapter):
    role = "llm"
    kind = "openai_llm"
    label = "OpenAI-compatible chat"
    description = "Any OpenAI-compatible /chat/completions endpoint. Base URL should include /v1."
    default_base_url = "https://api.openai.com/v1"

    @classmethod
    def option_fields(cls) -> list[OptionField]:
        return [
            OptionField("model", "Model", "text", "gpt-4o-mini"),
            OptionField("system_prompt", "System prompt", "textarea", "", placeholder="Optional"),
            OptionField("temperature", "Temperature", "number", 0.7, min=0.0, max=2.0, step=0.1),
            OptionField("timeout_seconds", "Timeout (s)", "number", 180.0, min=10.0, max=900.0, step=10.0),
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

    async def chat(self, message: str, *, on_delta: Callable[[str], None] | None = None) -> LLMResult:
        options = self.options
        messages: list[dict[str, str]] = []
        system_prompt = str(options.get("system_prompt") or "").strip()
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": message})
        payload: dict[str, Any] = {
            "model": str(options.get("model") or "gpt-4o-mini"),
            "messages": messages,
        }
        if options.get("temperature") is not None:
            payload["temperature"] = float(options["temperature"])
        response = await self._request(
            "POST", "/chat/completions", json=payload, timeout=self._timeout(180.0)
        )
        try:
            data = response.json()
        except ValueError as exc:
            raise AdapterError(f"LLM returned invalid JSON: {_short(response.text)}") from exc
        if not isinstance(data, dict):
            raise AdapterError("LLM returned an unexpected response")
        error = data.get("error")
        if error:
            raise AdapterError(f"LLM error: {_short(error)}")
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise AdapterError("LLM response did not contain any choices")
        first = choices[0] if isinstance(choices[0], dict) else {}
        message_data = first.get("message") if isinstance(first.get("message"), dict) else {}
        content = str(message_data.get("content") or "").strip()
        reasoning = str(message_data.get("reasoning_content") or message_data.get("reasoning") or "")
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        if content:
            _safe_delta(on_delta, content)
        return LLMResult(
            content=content,
            reasoning=reasoning,
            model=str(data.get("model") or payload["model"]),
            usage=usage or {},
        )
