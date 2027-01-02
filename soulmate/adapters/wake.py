"""Wake-word adapters."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

from .base import AdapterError, BaseAdapter, HealthResult, OptionField, _short

logger = logging.getLogger("soulmate.adapters.wake")


@dataclass(slots=True)
class WakeRecording:
    id: str
    audio: bytes
    filename: str = "audio.wav"
    content_type: str = "audio/wav"
    metadata: dict[str, Any] | None = None


@dataclass(slots=True)
class PollResult:
    cursor: int
    recordings: list[WakeRecording]
    errors: list[str] | None = None


class ManualWakeAdapter(BaseAdapter):
    role = "wake"
    kind = "manual"
    label = "Manual input"
    description = "No wake-word service. Record or type text in the panel."
    default_base_url = ""
    supports_watch = False
    supports_remote = False

    async def health(self) -> HealthResult:
        started = time.perf_counter()
        return self._health(True, "local", "Input is provided directly by the panel", {}, started)


class KWSWakeAdapter(BaseAdapter):
    role = "wake"
    kind = "kws"
    label = "KWS / PenguinDIY"
    description = "Always-on wake word, speaker verification and recording."
    default_base_url = "http://127.0.0.1:50020"
    supports_watch = True
    supports_remote = True

    @classmethod
    def option_fields(cls) -> list[OptionField]:
        return [
            OptionField(
                key="poll_interval",
                label="Event poll interval (s)",
                type="number",
                default=1.2,
                min=0.5,
                max=10.0,
                step=0.1,
                help="How often SoulMate reads new KWS events.",
            ),
            OptionField(
                key="strip_wake_word",
                label="Strip wake word from transcript",
                type="boolean",
                default=True,
                help="Remove a configured wake word when ASR text starts with it.",
            ),
        ]

    async def health(self) -> HealthResult:
        started = time.perf_counter()
        try:
            data = await self._get_json("/health", timeout=3.0)
            ready = bool(data.get("ready")) or data.get("status") == "ok"
            status = "ready" if ready else str(data.get("status") or "loading")
            detail = "" if ready else _short(data.get("error") or data.get("state") or "Kernel is starting")
            info = {k: data.get(k) for k in ("version", "state", "error") if k in data}
            return self._health(ready, status, detail, info, started)
        except Exception as exc:
            return self._health(False, "offline", _short(str(exc)), {}, started)

    async def baseline_cursor(self) -> int:
        data = await self._get_json(
            "/api/events", timeout=8.0, params={"after": 0, "limit": 1}
        )
        events = data.get("events") or []
        if events:
            return int(events[-1]["id"])
        return int(data.get("last_id") or 0)

    async def poll(self, cursor: int) -> PollResult:
        data = await self._get_json(
            "/api/events", timeout=10.0, params={"after": cursor, "limit": 200}
        )
        events = data.get("events") or []
        last_id = int(data.get("last_id") or cursor)
        if last_id < cursor:
            cursor = 0
            data = await self._get_json(
                "/api/events", timeout=10.0, params={"after": 0, "limit": 200}
            )
            events = data.get("events") or []
            last_id = int(data.get("last_id") or 0)
        if not events:
            return PollResult(cursor=last_id, recordings=[])
        next_cursor = int(events[-1].get("id", last_id))
        recordings: list[WakeRecording] = []
        errors: list[str] = []
        for event in events:
            if event.get("type") not in ("recording_saved", "direct_ready"):
                continue
            payload = event.get("data") or {}
            if payload.get("accepted") is False:
                continue
            record = payload.get("recording") or {}
            # Direct mode publishes one final event after KWS has attempted ASR.
            if record.get("mode") == "direct" and event.get("type") != "direct_ready":
                continue
            record_id = str(record.get("id") or "")
            if not record_id:
                continue
            try:
                audio, headers = await self._get_bytes(
                    f"/api/recordings/{record_id}/audio", timeout=20.0
                )
            except AdapterError as exc:
                errors.append(f"{record_id}: {exc}")
                continue
            if not audio:
                errors.append(f"{record_id}: empty audio")
                continue
            recordings.append(
                WakeRecording(
                    id=record_id,
                    audio=audio,
                    filename=f"{record_id}.wav",
                    content_type=headers.get("content-type", "audio/wav").split(";")[0],
                    metadata=record,
                )
            )
        return PollResult(cursor=next_cursor, recordings=recordings, errors=errors)

    async def remote_state(self) -> dict[str, Any]:
        health = await self.health()
        state: dict[str, Any] = {}
        if health.ok:
            try:
                state = await self._get_json("/api/state", timeout=5.0)
            except AdapterError as exc:
                health.detail = _short(str(exc))
        kernel = state.get("kernel") or {}
        return {
            "capabilities": {"settings": True, "actions": True},
            "health": health.as_dict(),
            "kernel": {
                key: kernel.get(key)
                for key in ("running", "enabled", "state", "error", "wake_words", "speaker", "models_loaded",
                            "mode", "transmitter", "session")
            },
            "asr": state.get("asr") or {},
            "settings": state.get("settings") or {},
            "recordings_count": state.get("recordings_count", 0),
            "speakers": state.get("speakers") or [],
        }

    async def remote_update(self, payload: dict[str, Any]) -> dict[str, Any]:
        allowed = {"mode", "speaker_threshold", "wake_threshold", "auto_transcribe"}
        unknown = set(payload) - allowed
        if unknown:
            raise ValueError("Unknown settings: " + ", ".join(sorted(unknown)))
        response = await self._request("POST", "/api/settings", json=payload, timeout=8.0)
        return response.json()

    async def remote_action(self, payload: dict[str, Any]) -> dict[str, Any]:
        action = str(payload.get("action") or "")
        if action == "restart":
            response = await self._request("POST", "/api/kernel/restart", timeout=15.0)
        elif action in ("enable", "disable"):
            response = await self._request(
                "POST", "/api/kernel/enabled", json={"enabled": action == "enable"}, timeout=8.0
            )
        else:
            raise ValueError("Unsupported KWS action")
        return response.json()

