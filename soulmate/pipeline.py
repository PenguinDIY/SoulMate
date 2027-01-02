"""Run orchestration, KWS watching, persistence and pipeline execution."""

from __future__ import annotations

import asyncio
import base64
import copy
import inspect
import json
import logging
import random
import socket
import tempfile
import threading
import time
import webbrowser
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from .adapters import ROLE_ORDER, create_adapter
from .adapters.base import AdapterError, BaseAdapter, _short
from .audio import (
    audio_extension,
    clean_for_speech,
    split_speech_segments,
    strip_wake_prefix,
    wav_duration,
    wav_from_pcm,
    wav_to_pcm,
)
from .config import SettingsStore, avatar_display_url
from .keywords import sync_kws_keywords
from .live import LiveLines
from .timeline import MAX_SEGMENTS, joined_lines, performance_segments
from .playback import open_stream_player, play_wav_file
from .resources import ResourceManager
from .launcher import (
    LaunchError,
    build_launch_command,
    cosyvoice_process_pattern,
    find_kws_processes,
    find_service_processes,
    launch_module,
    launch_spec,
    stop_local_processes,
)

logger = logging.getLogger("soulmate.pipeline")

STAGE_KEYS = ("input", "asr", "llm", "tts")
TERMINAL_STATUSES = ("succeeded", "failed")
_ANNOUNCEMENT_TTS_TIMEOUT = 15.0
_STARTUP_TTS_WAIT = 120.0
_STARTUP_TTS_POLL = 1.0
_ANNOUNCEMENT_MAX_ATTEMPTS = 10
_ANNOUNCEMENT_RETENTION = 100
_AVATAR_STARTUP_WAIT = 10.0
_AVATAR_DISPLAY_WAIT = 10.0
_AVATAR_SERVICE_WAIT = 6.0
_AVATAR_COMMAND_GRACE = 20.0


def _call_kwargs(method: Any, **candidates: Any) -> dict[str, Any]:
    """Only pass optional TTS arguments to adapters whose methods declare them."""
    try:
        signature = inspect.signature(method)
    except (TypeError, ValueError):
        return {}
    parameters = signature.parameters
    accepts_kwargs = any(item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters.values())
    return {
        key: value
        for key, value in candidates.items()
        if value is not None and (accepts_kwargs or key in parameters)
    }


@asynccontextmanager
async def _chat_result(adapter: BaseAdapter, transcript: str, kwargs: dict[str, Any],
                       speaker: asyncio.Task | None = None):
    """Let speech overlap Animus's optional post-done memory summary."""
    done = asyncio.get_running_loop().create_future()

    def publish(value: Any) -> None:
        if not done.done():
            done.set_result(value)

    kwargs.update(_call_kwargs(adapter.chat, on_done=publish))
    reader = asyncio.create_task(adapter.chat(transcript, **kwargs))
    try:
        waiting = (reader, done, speaker) if speaker else (reader, done)
        await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
        if speaker is not None and speaker.done():
            # The live consumer waits for the final sentence, so an early
            # exit means synthesis failed. Do not wait for an idle SSE stream.
            speaker.result()
        try:
            result = done.result() if done.done() else reader.result()
        except Exception as exc:
            raise _StageFailure('llm', _error_text(exc)) from exc
        yield result
        if done.done() and not reader.done():
            await asyncio.wait((reader,), timeout=2.0)
    finally:
        if not reader.done():
            reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="microseconds")


def _prepare_tts_wav(audio: bytes) -> tuple[bytes, bytes, int, int, int]:
    """Return ``(wav, pcm, sample_rate, channels, sample_width)`` for one clip."""
    try:
        pcm, sample_rate, channels, sample_width = wav_to_pcm(audio)
    except ValueError as exc:
        raise _StageFailure("tts", _error_text(exc)) from exc
    return bytes(audio), pcm, sample_rate, channels, sample_width


_LOCAL_MODULE_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0", "::"})


def _connect_host(host: str) -> str:
    text = str(host or "").strip()
    if text in ("", "0.0.0.0"):
        return "127.0.0.1"
    if text == "::":
        return "::1"
    if text.lower() == "localhost":
        return "127.0.0.1"
    return text


def _tcp_listening(host: str, port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((_connect_host(host), int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _stage(key: str, status: str = "pending", detail: str = "") -> dict[str, Any]:
    return {
        "key": key,
        "status": status,
        "detail": detail,
        "started_at": None,
        "finished_at": None,
        "error": None,
    }


def _error_text(exc: BaseException) -> str:
    return _short(str(exc) or type(exc).__name__, 500)


def _result_field(result: Any, name: str, default: Any = None) -> Any:
    """Read a field from an adapter result, tolerating mapping-shaped test doubles."""
    if isinstance(result, dict):
        return result.get(name, default)
    return getattr(result, name, default)


class _StageFailure(Exception):
    """A pipeline failure that should be attributed to a particular stage."""

    __slots__ = ("stage", "message")

    def __init__(self, stage: str, message: str) -> None:
        super().__init__(message)
        self.stage = stage
        self.message = message


class PipelineManager:
    """Owns adapters, run history, the pipeline queue and the KWS watcher."""

    def __init__(self, store: SettingsStore) -> None:
        self.store = store
        self.data_dir = store.data_dir
        self.runs_dir = self.data_dir / "runs"
        self.audio_dir = self.data_dir / "audio"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.audio_dir.mkdir(parents=True, exist_ok=True)
        self._config = store.config
        self._adapters: dict[str, BaseAdapter] = {
            role: create_adapter(role, self._config["modules"][role]) for role in ROLE_ORDER
        }
        self._run_lock = asyncio.Lock()
        self._process_locks = {role: threading.Lock() for role in ROLE_ORDER}
        self._adapters_closed = False
        self._tasks: set[asyncio.Task[Any]] = set()
        self._watcher_task: asyncio.Task[Any] | None = None
        self._shutdown = False
        self._watcher_state = self._watcher_defaults("disabled")
        self._runs: dict[str, dict[str, Any]] = {}
        self._announcements: list[dict[str, Any]] = []
        self._announcement_next_id = 1
        self._speech_lock = asyncio.Lock()
        self.resources = ResourceManager(self)
        self._pcm_buffer_ms = 120
        self._service_stop_emitted = False
        self._auto_launch_results: list[dict[str, Any]] = []
        self._launch_times: dict[str, tuple[str, float, int | None]] = {}
        self._avatar_startup_wait = _AVATAR_STARTUP_WAIT
        self._avatar_service_wait = _AVATAR_SERVICE_WAIT
        self._avatar_display_wait = _AVATAR_DISPLAY_WAIT
        self.avatar_display_expected = False
        self._display_startup: asyncio.Task | None = None
        self.avatar_display_status: dict[str, Any] = {}
        self.display_lock = asyncio.Lock()
        self._web_pending = ("", 0.0)
        self._load_runs()
        for stale in self.audio_dir.glob("announce-*.wav"):
            stale.unlink(missing_ok=True)

    @staticmethod
    def _watcher_defaults(state: str) -> dict[str, Any]:
        return {
            "state": state,
            "cursor": None,
            "last_poll_at": None,
            "last_event_at": None,
            "last_error": None,
            "triggered": 0,
        }

    def _load_runs(self) -> None:
        for path in sorted(
            self.runs_dir.glob("*.json"), key=lambda item: item.stat().st_mtime, reverse=True
        ):
            try:
                run = json.loads(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                logger.warning("Skipping unreadable run file: %s", path)
                continue
            if not isinstance(run, dict) or not run.get("id"):
                continue
            if run.get("status") in ("queued", "running"):
                run["status"] = "failed"
                run["error"] = "The service restarted before this run completed."
                run["finished_at"] = _now()
                self._mark_active_stage_failed(run, run["error"])
                self._save_run(run)
            self._runs[run["id"]] = run
        self._prune_runs()

    def _save_run(self, run: dict[str, Any]) -> None:
        path = self.runs_dir / f"{run['id']}.json"
        temp = path.with_suffix(".json.tmp")
        temp.write_text(
            json.dumps(run, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        temp.replace(path)

    def _audio_path(self, name: str) -> Path:
        return self.audio_dir / Path(str(name)).name

    def _remove_run_files(self, run: dict[str, Any]) -> None:
        names = [run.get("output_file"), (run.get("input") or {}).get("file")]
        for name in names:
            if name:
                self._audio_path(str(name)).unlink(missing_ok=True)
        (self.runs_dir / f"{run.get('id')}.json").unlink(missing_ok=True)

    def _prune_runs(self) -> None:
        retain = int(self._config["pipeline"].get("retain_runs", 100))
        while len(self._runs) > retain:
            candidates = [
                run for run in self._runs.values() if run.get("status") in TERMINAL_STATUSES
            ]
            if not candidates:
                break
            oldest = min(candidates, key=lambda item: item.get("created_at") or "")
            self._remove_run_files(oldest)
            self._runs.pop(oldest["id"], None)

    def adapter(self, role: str) -> BaseAdapter:
        return self._adapters[role]

    def public_run(self, run: dict[str, Any]) -> dict[str, Any]:
        data = copy.deepcopy(run)
        input_data = data.get("input")
        if isinstance(input_data, dict):
            input_data.pop("file", None)
        data.pop("output_file", None)
        return data

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        run = self._runs.get(run_id)
        return self.public_run(run) if run else None

    def list_runs(self, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        ordered = sorted(
            self._runs.values(), key=lambda item: item.get("created_at") or "", reverse=True
        )
        return [self.public_run(run) for run in ordered[offset : offset + limit]]

    def report_activity(self) -> dict[str, Any]:
        """Summarize retained API submissions without copying transcripts or audio metadata."""
        counts = dict.fromkeys(("audio", "text", "performance"), 0)
        rows = []
        for run in self._runs.values():
            if not run.get("report"):
                continue
            kind = run["input"]["type"]
            counts[kind] += 1
            rows.append({"id": run["id"], "kind": kind, "client": run["report"]["client"],
                         "created_at": run["created_at"], "status": run["status"]})
        rows.sort(key=lambda row: row["created_at"], reverse=True)
        return {"counts": counts, "recent": rows[:50]}

    def summary(self) -> dict[str, Any]:
        active = [run for run in self._runs.values() if run.get("status") in ("queued", "running")]
        return {
            "total": len(self._runs),
            "active": len(active),
            "succeeded": sum(1 for run in self._runs.values() if run.get("status") == "succeeded"),
            "failed": sum(1 for run in self._runs.values() if run.get("status") == "failed"),
        }

    def output_path(self, run_id: str) -> Path | None:
        run = self._runs.get(run_id)
        name = run.get("output_file") if run else None
        return self._audio_path(str(name)) if name else None

    def input_path(self, run_id: str) -> Path | None:
        run = self._runs.get(run_id)
        name = (run.get("input") or {}).get("file") if run else None
        return self._audio_path(str(name)) if name else None

    def input_media_type(self, run_id: str) -> str:
        run = self._runs.get(run_id)
        value = (run.get("input") or {}).get("content_type") if run else None
        return str(value or "application/octet-stream")

    async def apply_config(self, config: dict[str, Any]) -> None:
        new_adapters = {
            role: create_adapter(role, config["modules"][role]) for role in ROLE_ORDER
        }
        await self._stop_watcher()
        await self.resources.stop_guard()
        async with self._run_lock, self._speech_lock, self.resources.lock:
            old_adapters = self._adapters
            self._config = config
            self._adapters = new_adapters
            self._adapters_closed = False
            for adapter in old_adapters.values():
                close = getattr(adapter, "aclose", None)
                if not callable(close):
                    continue
                try:
                    await close()
                except Exception:  # noqa: BLE001
                    logger.exception("Could not close a retired adapter")
        self._prune_runs()
        self._start_watcher()
        self.resources.start_guard()

    async def start(self) -> None:
        await self._stop_watcher()
        was_shutdown = self._shutdown
        self._shutdown = False
        self._service_stop_emitted = False
        if was_shutdown and self._adapters_closed:
            self._adapters = {
                role: create_adapter(role, self._config["modules"][role]) for role in ROLE_ORDER
            }
            self._adapters_closed = False
        self._start_watcher()
        self.resources.start_guard()

    async def stop(self) -> None:
        if self._adapters_closed:
            return
        self._shutdown = True
        await self._stop_watcher()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.resources.shutdown()
        for adapter in self._adapters.values():
            close = getattr(adapter, "aclose", None)
            if not callable(close):
                continue
            try:
                await close()
            except Exception:  # noqa: BLE001
                logger.exception("Could not close an adapter during shutdown")
        self._adapters_closed = True

    def watcher_status(self) -> dict[str, Any]:
        return copy.deepcopy(self._watcher_state)

    async def _stop_watcher(self) -> None:
        task = self._watcher_task
        self._watcher_task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001
                logger.exception("KWS watcher stopped with an error")
        self._watcher_state = self._watcher_defaults("stopped" if self._shutdown else "disabled")

    def _start_watcher(self) -> None:
        if self._shutdown:
            return
        wake = (self._config.get("modules") or {}).get("wake") or {}
        adapter = self._adapters.get("wake")
        if adapter is None or not wake.get("enabled") or not getattr(adapter, "supports_watch", False):
            self._watcher_state = self._watcher_defaults("disabled")
            return
        self._watcher_state = self._watcher_defaults("starting")
        self._watcher_task = asyncio.create_task(
            self._watch_loop(adapter), name="soulmate-kws-watch"
        )

    async def _watch_loop(self, adapter: BaseAdapter) -> None:
        cursor: int | None = None
        while True:
            try:
                if cursor is None:
                    cursor = await adapter.baseline_cursor()
                result = await adapter.poll(cursor)
                cursor = result.cursor
                self._watcher_state["cursor"] = cursor
                self._watcher_state["last_poll_at"] = _now()
                self._watcher_state["state"] = "watching"
                errors = result.errors or []
                self._watcher_state["last_error"] = (
                    _short("; ".join(errors), 500) if errors else None
                )
                interval = float(adapter.options.get("poll_interval") or 1.2)
                for recording in result.recordings:
                    self._watcher_state["last_event_at"] = _now()
                    self._watcher_state["triggered"] = int(
                        self._watcher_state.get("triggered") or 0
                    ) + 1
                    try:
                        self.submit_audio(
                            recording.audio,
                            recording.filename,
                            recording.content_type,
                            "kws",
                            recording=recording.metadata,
                            detail=f"KWS recording {recording.id}",
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.exception("Could not enqueue a KWS recording")
                        self._watcher_state["last_error"] = _error_text(exc)
                await asyncio.sleep(max(0.2, interval))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._watcher_state["state"] = "error"
                self._watcher_state["last_error"] = _error_text(exc)
                self._watcher_state["last_poll_at"] = _now()
                logger.warning("KWS watcher error: %s", exc)
                await asyncio.sleep(2.0 if cursor is None else 1.0)

    async def module_health(self) -> list[dict[str, Any]]:
        async def one(role: str) -> dict[str, Any]:
            cfg = self._config["modules"][role]
            adapter = self._adapters[role]
            base = {
                "role": role,
                "kind": adapter.kind,
                "label": adapter.label,
                "enabled": bool(cfg.get("enabled")),
            }
            if not cfg.get("enabled"):
                return {
                    **base,
                    "ok": False,
                    "status": "disabled",
                    "detail": "Module is disabled",
                    "info": {},
                    "latency_ms": None,
                }
            try:
                health = await adapter.health()
            except Exception as exc:  # noqa: BLE001
                return {
                    **base,
                    "ok": False,
                    "status": "offline",
                    "detail": _error_text(exc),
                    "info": {},
                    "latency_ms": None,
                }
            result = {**base, **health.as_dict()}
            attempt = self._launch_times.get(role)
            if attempt and attempt[0] == cfg["base_url"]:
                url, started, ready_ms = attempt
                elapsed = round((time.monotonic() - started) * 1000)
                if ready_ms is None and health.ok:
                    ready_ms = elapsed
                    self._launch_times[role] = (url, started, ready_ms)
                elif ready_ms is None and health.status == "offline" and elapsed < 120000:
                    result.update(status="starting", detail="进程已启动，等待服务就绪")
                result["launch_ms"] = ready_ms
                if ready_ms is None:
                    result["waiting_ms"] = elapsed
            return result

        return await asyncio.gather(*(one(role) for role in ROLE_ORDER))

    async def test_module(self, role: str) -> dict[str, Any]:
        adapter = self._adapters[role]
        health = await adapter.health()
        return {
            "role": role,
            "kind": adapter.kind,
            "label": adapter.label,
            "base_url": adapter.base_url,
            **health.as_dict(),
        }

    @contextmanager
    def _process_operation(self, role: str):
        # Reject overlapping requests rather than queueing a second restart.
        lock = self._process_locks[role]
        if not lock.acquire(blocking=False):
            raise LaunchError("该模块正在执行进程操作，请稍后再试")
        try:
            yield copy.deepcopy(self._config["modules"][role])
        finally:
            lock.release()

    def launch_local_module(self, role: str) -> dict[str, Any]:
        with self._process_operation(role) as module:
            if role == "tts" and module.get("kind") == "cosyvoice":
                port = module["launch"]["port"]
                if _tcp_listening("127.0.0.1", port):
                    raise LaunchError(f"本机端口 {port} 已占用，未重复启动 CosyVoice")
            return launch_module(role, module, self.data_dir / "logs",
                                 on_started=lambda proc: self.resources.remember(role, proc))

    def stop_local_module(self, role: str) -> dict[str, Any]:
        with self._process_operation(role) as module:
            result = self._stop_module_processes(role, module)
            if result["ok"]:
                self._launch_times.pop(role, None)
            return result

    def restart_local_module(self, role: str) -> dict[str, Any]:
        with self._process_operation(role) as module:
            # Validate the project and runtime before interrupting a working service.
            command = build_launch_command(role, module)
            stopped = self._stop_module_processes(role, module)
            if not stopped["ok"]:
                raise LaunchError(stopped["message"])
            launch = module["launch"]
            host, port = _connect_host(launch["host"]), int(launch["port"])
            if _tcp_listening(host, port):
                raise LaunchError(f"端口 {port} 仍被占用，未启动新进程")
            started = launch_module(role, module, self.data_dir / "logs", builder=lambda *_: command,
                                    on_started=lambda proc: self.resources.remember(role, proc))
            return {"ok": started["state"] == "running", "stop": stopped, "launch": started}

    def _stop_module_processes(self, role: str, module: dict[str, Any]) -> dict[str, Any]:
        """Stop only the local processes matching this saved configuration."""
        kind = str(module.get("kind") or "")
        spec = launch_spec(role, kind)
        if spec is None:
            raise LaunchError("This module kind does not support local launching")
        launch = module.get("launch") or {}
        host = str(launch.get("host") or "127.0.0.1").strip()
        if host not in ("127.0.0.1", "localhost", "::1", "0.0.0.0", "::"):
            raise LaunchError("This module is configured on a non-local host")
        port = int(launch.get("port") or 0)
        if port < 1 or port > 65535:
            raise LaunchError("Module launch port is not configured correctly")
        project = str(launch.get("project_path") or "")
        if role == "tts":
            # Studio shares the same checkout and interpreter. Never match on the directory alone.
            pids = find_service_processes(port, cosyvoice_process_pattern(project))
        else:
            pids = find_service_processes(port, spec.process_pattern, project)
        if not pids:
            return {
                "role": role,
                "ok": True,
                "state": "not_running",
                "pids": [],
                "message": f"没有发现监听 {port} 的本地模块进程",
            }
        remaining = stop_local_processes(pids)
        if remaining:
            return {
                "role": role,
                "ok": False,
                "state": "failed",
                "pids": pids,
                "remaining": remaining,
                "message": "无法结束进程: " + ", ".join(map(str, remaining)),
            }
        return {
            "role": role,
            "ok": True,
            "state": "stopped",
            "pids": pids,
            "message": f"已关闭监听 {port} 的进程: " + ", ".join(map(str, pids)),
        }

    def schedule_avatar_display(self) -> None:
        if not self.avatar_display_expected:
            return
        pipeline = self._config["pipeline"]
        standby = (
            pipeline["tts_avatar"] and pipeline["tts_actions"] and pipeline["tts_playback"] != "manual"
            and self._config["modules"]["tts"]["enabled"]
            and any(rule.get("enabled") and rule.get("event") == "service_start"
                    for rule in self._config.get("event_phrases", []))
        )
        display = self.open_avatar_display(standby=True) if standby else self.open_avatar_display()
        task = asyncio.create_task(display, name="avatar-display")
        self._display_startup = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def open_avatar_display(self, mode: str | None = None, *, standby: bool = False) -> dict[str, Any]:
        """Manual requests save preferences; launch requests wait for Node without blocking edits."""
        manual = mode is not None
        deadline = time.monotonic() + (0 if manual else 20)
        while True:
            async with self.display_lock:
                module = self._config["modules"]["avatar"]
                selected = mode if manual else module["display_mode"]
                url = avatar_display_url(self._config)
                adapter = self._adapters["avatar"]
                if not hasattr(adapter, "select_display"):
                    return {}
                try:
                    with self._process_operation("avatar"):
                        health = await adapter.health() if url else None
                        if health and health.ok:
                            info = await adapter.select_display(selected, health.info, standby=standby)
                            if standby and selected == "web":
                                url += "?standby=1"
                            message = await self._show_avatar(selected, url, info)
                            result = {"ok": True, "applied": True, "message": message, "standby": standby}
                        elif not url or manual:
                            reason = "模块已停用" if not url else f"服务不可用：{health.detail}"
                            result = {"ok": True, "applied": False, "message": f"{reason}。仅保存偏好，启用并启动时生效。"}
                        elif time.monotonic() >= deadline:
                            raise AdapterError(f"等待 Avatar 服务超时：{health.detail}")
                        else:
                            result = None
                        if manual and selected != module["display_mode"]:
                            self.store.update({"modules": {"avatar": {"display_mode": selected}}})
                            module["display_mode"] = selected
                except (AdapterError, LaunchError, OSError) as exc:
                    logger.warning("Avatar display: %s", exc)
                    result = {"ok": False, "applied": False, "message": str(exc)}
                if result is not None:
                    self.avatar_display_status = {**result, "mode": module["display_mode"]}
                    return self.avatar_display_status
            await asyncio.sleep(0.5)

    async def _show_avatar(self, mode: str, url: str, info: dict[str, Any]) -> str:
        if mode == "desktop":
            self._web_pending = ("", 0.0)
            return "桌面形象已就绪"
        if info.get("web_ready", info.get("ready_clients", 0)):
            self._web_pending = ("", 0.0)
            return "Web 显示页已就绪"
        pending_url, until = self._web_pending
        if pending_url == url and time.monotonic() < until:
            return "已请求打开 Web 页，请等待模型加载"
        try:
            opened = await asyncio.to_thread(webbrowser.open_new_tab, url)
        except Exception as exc:
            raise AdapterError(f"无法打开浏览器：{exc}") from exc
        if not opened:
            raise AdapterError(f"请手动打开 Avatar 页面：{url}")
        self._web_pending = (url, time.monotonic() + 5)
        return "已请求打开 Web 页，请等待模型加载"

    async def display_after_launch(self, role: str, launched: dict[str, Any]) -> dict[str, Any]:
        if role == "avatar" and launched.get("state") == "running" and self._avatar_module_active():
            return await self.open_avatar_display()
        return {}

    async def _launch_batch(self, *, automatic: bool) -> list[dict[str, Any]]:
        # Heavy services first. In particular never wait for the desktop's
        # renderer handshake before scheduling model loads. Preserve API order.
        priority = ("tts", "asr", "wake", "llm", "avatar")
        reserved: set[int] = set()

        async def launch_one(role: str) -> dict[str, Any]:
            module = self._config["modules"][role]
            launch = module.get("launch") or {}
            host = str(launch.get("host") or "127.0.0.1").strip()
            port = int(launch.get("port") or 0)
            project = str(launch.get("project_path") or "").strip()

            def skip(reason: str) -> dict[str, Any]:
                return dict(role=role, ok=automatic, skipped=True, state="skipped", message=reason)

            if not module.get("enabled") and (automatic or role == "avatar"):
                return skip("模块未启用")
            if not launch_spec(role, str(module.get("kind") or "")):
                return skip("当前适配器不支持本地启动")
            if automatic and host not in _LOCAL_MODULE_HOSTS:
                return skip("启动配置不是本机地址，跳过自动启动")
            if automatic and (not project or not Path(project).expanduser().exists()):
                return skip("未配置本地项目路径")
            try:
                if not 1 <= port <= 65535:
                    raise LaunchError("启动端口配置无效")
                if port in reserved:
                    raise LaunchError(f"多个模块配置了相同的端口 {port}")
                reserved.add(port)
                if automatic and await asyncio.to_thread(_tcp_listening, _connect_host(host), port):
                    return dict(role=role, ok=True, skipped=True, state="already_running",
                                message=f"检测到 {_connect_host(host)}:{port} 已在监听，无需启动")
                started = time.monotonic()
                launched = await asyncio.to_thread(self.launch_local_module, role)
            except (LaunchError, OSError, ValueError) as exc:
                return dict(role=role, ok=False, skipped=False, state="failed", message=str(exc))
            running = launched.get("state") == "running"
            if running:
                self.track_launch(role, launched, started)
            display = {} if automatic else await self.display_after_launch(role, launched)
            message = (f"已启动 PID {launched.get('pid')}" if running else
                       f"进程启动后立即退出（退出码 {launched.get('exit_code')}）")
            return dict(role=role, ok=running and display.get("ok", True), skipped=False,
                        state="launched" if running else "failed", launch=launched,
                        message=message + ("；" + display["message"] if display else ""))

        rows = await asyncio.gather(*(launch_one(role) for role in priority))
        by_role = {row["role"]: row for row in rows}
        return [by_role[role] for role in ROLE_ORDER]

    def track_launch(self, role: str, launch: dict[str, Any], started: float) -> None:
        if launch.get("state") == "running":
            self._launch_times[role] = (self._config["modules"][role]["base_url"], started, None)

    async def start_all_local_modules(self) -> list[dict[str, Any]]:
        return await self._launch_batch(automatic=False)

    async def auto_launch_local_modules(self) -> list[dict[str, Any]]:
        self._auto_launch_results = []
        if self._config["pipeline"].get("auto_launch_modules", True):
            self._auto_launch_results = await self._launch_batch(automatic=True)
            task = asyncio.create_task(self.resources.resume(self._auto_launch_results), name="voice-restore")
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            for item in self._auto_launch_results:
                logger.info("Startup auto-launch %s: %s (%s)", item["role"], item["state"], item["message"])
        return self.auto_launch_status()

    def auto_launch_status(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self._auto_launch_results)

    async def stop_all_local_modules(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for role in ROLE_ORDER:
            module = self._config["modules"][role]
            spec = launch_spec(role, str(module.get("kind") or ""))
            if spec is None:
                results.append(
                    {
                        "role": role,
                        "ok": False,
                        "skipped": True,
                        "message": "当前适配器不支持本地启动",
                    }
                )
                continue
            try:
                result = await asyncio.to_thread(self.stop_local_module, role)
            except (LaunchError, ValueError) as exc:
                results.append(
                    {"role": role, "ok": False, "skipped": False, "message": str(exc)}
                )
                continue
            results.append(result)
        return results

    def _restart_local_kws_service(self, module: dict[str, Any]) -> dict[str, Any]:
        """A kernel-only restart reuses the cached WakeWordDetector and old keywords."""
        with self._process_operation("wake"):
            return self._reload_kws_process(module)

    def _reload_kws_process(self, module: dict[str, Any]) -> dict[str, Any]:
        launch = module.get("launch") or {}
        host = str(launch.get("host") or "127.0.0.1").strip()
        port = int(launch.get("port") or 0)
        if host not in ("127.0.0.1", "localhost", "::1", "0.0.0.0", "::"):
            return {
                "restarted": False,
                "service_running": False,
                "pids": [],
                "warning": "KWS is configured on a non-local host; restart its service manually to reload keywords.",
            }
        if port < 1 or port > 65535:
            raise LaunchError("KWS launch port is not configured correctly")
        spec = launch_spec("wake", str(module.get("kind") or ""))
        if spec is None:
            return {
                "restarted": False,
                "service_running": False,
                "pids": [],
                "warning": "This wake adapter has no local KWS service to restart.",
            }
        pids = find_kws_processes(port)
        if not pids:
            return {
                "restarted": False,
                "service_running": False,
                "pids": [],
                "warning": f"No KWS service looks like it is running on port {port}; the files are updated and will take effect when KWS starts.",
            }
        remaining = stop_local_processes(pids)
        if remaining:
            return {
                "restarted": False,
                "service_running": False,
                "pids": pids,
                "warning": "Could not stop KWS process(es): " + ", ".join(map(str, remaining)),
            }
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if not find_kws_processes(port):
                break
            time.sleep(0.2)
        launched = launch_module("wake", module, self.data_dir / "logs",
                                 on_started=lambda proc: self.resources.remember("wake", proc))
        running = launched.get("state") == "running"
        warning = None
        if not running:
            warning = (
                "KWS was stopped but the restarted process exited immediately "
                f"with code {launched.get('exit_code')}; see {launched.get('log_path')}"
            )
        return {
            "restarted": running,
            "service_running": running,
            "pids": pids,
            "launched": launched,
            "warning": warning,
        }

    async def _wait_for_kws_ready(self, timeout: float = 30.0) -> bool:
        adapter = self._adapters.get("wake")
        if adapter is None:
            return False
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self._shutdown:
            try:
                health = await adapter.health()
            except Exception:  # noqa: BLE001
                health = None
            if health is not None and health.ok:
                return True
            await asyncio.sleep(0.5)
        return False

    async def sync_wake_words_to_kws(self) -> dict[str, Any]:
        """Write the wake-word lexicon into the local KWS project and reload it."""
        module = copy.deepcopy(self._config["modules"]["wake"])
        if str(module.get("kind") or "") != "kws":
            raise ValueError("Only the KWS wake adapter can sync wake words")
        words = list(self._config.get("wake_words") or [])
        result = await asyncio.to_thread(sync_kws_keywords, module, words)
        try:
            restart = await asyncio.to_thread(self._restart_local_kws_service, module)
        except Exception as exc:  # noqa: BLE001
            restart = {
                "restarted": False,
                "service_running": False,
                "pids": [],
                "warning": f"Keywords were updated but restarting the KWS service failed: {_error_text(exc)}",
            }
        if restart.get("restarted"):
            if not await self._wait_for_kws_ready():
                restart["warning"] = (
                    "KWS service was restarted, but it did not become ready within 30 seconds; "
                    "check the KWS log and /api/state."
                )
        return {**result, **restart}

    def _avatar_module_active(self) -> bool:
        module = (self._config.get("modules") or {}).get("avatar") or {}
        adapter = self._adapters.get("avatar")
        return bool(
            module.get("enabled")
            and adapter is not None
            and getattr(adapter, "kind", "") == "avatar"
        )

    async def _wait_for_avatar_service(self, *, startup: bool = False) -> bool:
        """Return True when the Avatar service is reachable.

        During service startup the local launcher may have just spawned the
        process, so give it a short grace period before falling back to the
        regular host-speaker announcement.
        """
        if not self._avatar_module_active():
            return False
        adapter = self._adapters.get("avatar")
        try:
            health = await adapter.health()
        except Exception:  # noqa: BLE001
            health = None
        if health is not None and health.ok:
            return True
        if not startup:
            return False
        launch = next(
            (item for item in self._auto_launch_results if item.get("role") == "avatar"),
            None,
        )
        if str((launch or {}).get("state") or "") not in ("launched", "already_running"):
            return False
        deadline = time.monotonic() + max(0.0, self._avatar_service_wait)
        while time.monotonic() < deadline and not self._shutdown:
            await asyncio.sleep(0.25)
            try:
                health = await adapter.health()
            except Exception:  # noqa: BLE001
                health = None
            if health is not None and health.ok:
                return True
        return False

    async def _avatar_display_ready(self) -> bool:
        if not self._avatar_module_active():
            return False
        adapter = self._adapters.get("avatar")
        check = getattr(adapter, "display_ready", None)
        if not callable(check):
            return False
        try:
            return bool(await check())
        except Exception:  # noqa: BLE001
            logger.exception("Could not check whether the Avatar display is ready")
            return False

    async def _wait_for_avatar_display(self) -> bool:
        """Do not issue enter to the old renderer while a mode switch is pending."""
        if self._display_startup and self._display_startup.done():
            result = self._display_startup.result()
            if result and not result.get("applied"):
                return False

        if await self._avatar_display_ready():
            return True
        if not self.avatar_display_expected:
            return False
        deadline = time.monotonic() + max(0.0, self._avatar_display_wait)
        while time.monotonic() < deadline:
            await asyncio.sleep(0.25)
            if await self._avatar_display_ready():
                return True
        return False

    async def _tts_voice_choices(self) -> list[str]:
        modules = self._config.get("modules") or {}
        tts = self._adapters.get("tts")
        if not (modules.get("tts") or {}).get("enabled") or tts is None:
            return []
        voices: list[str] = []
        list_voices = getattr(tts, "voices", None)
        if callable(list_voices):
            try:
                listed = await list_voices()
            except Exception:  # noqa: BLE001
                listed = []
            if isinstance(listed, list):
                voices = [str(item) for item in listed if str(item).strip()]
        options = getattr(tts, "options", None)
        configured = str(options.get("voice") or "").strip() if isinstance(options, dict) else ""
        if configured and configured not in voices:
            voices.append(configured)
        return voices

    async def _avatar_chat_context(self) -> dict[str, Any] | None:
        """Build the avatar capability object passed to avatar-aware LLM adapters."""
        if not self._avatar_module_active():
            return None
        adapter = self._adapters.get("avatar")
        try:
            health = await adapter.health()
            if not health.ok:
                return None
            capabilities = await adapter.capabilities()
        except Exception as exc:  # noqa: BLE001
            logger.debug("Avatar capabilities unavailable: %s", _error_text(exc))
            return None
        raw_actions = capabilities.get("actions") if isinstance(capabilities, dict) else None
        actions: list[dict[str, str]] = []
        if isinstance(raw_actions, list):
            for item in raw_actions:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "").strip()
                kind = str(item.get("type") or "").strip()
                if not name or kind not in ("expression", "motion"):
                    continue
                actions.append(
                    {
                        "name": name,
                        "type": kind,
                        "description": str(item.get("description") or ""),
                    }
                )
        return {"actions": actions, "voices": await self._tts_voice_choices()}

    async def _enter_for_announcement(self) -> bool:
        # An existing visible renderer must not jump offscreen to replay entry.
        self.avatar_display_status.pop("standby", None)
        try:
            result = await self._adapters["avatar"].command(
                {"type": "enter", "force": False}, wait=True,
                timeout=max(1.0, self._avatar_startup_wait),
            )
            return bool(isinstance(result, dict) and result.get("ok") and result.get("status") == "completed")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Avatar startup enter failed: %s", _error_text(exc))
            return False

    def _phrase_lines(self, text: str) -> list[str]:
        # Fixed phrases have no LLM. Honour explicit line breaks, never hard-wrap.
        pipeline = self._config["pipeline"]
        lines = text.splitlines() if pipeline["tts_timeline"] else [text]
        if pipeline["clean_tts_text"]:
            lines = [clean_for_speech(line) for line in lines]
        lines = [line.strip() for line in lines if line.strip()]
        if len(lines) > MAX_SEGMENTS:
            lines[MAX_SEGMENTS - 1:] = ["\n".join(lines[MAX_SEGMENTS - 1:])]
        return lines or [text]

    def _create_announcement(self, event: str) -> dict[str, Any] | None:
        """Queue one random configured phrase for a fixed operation event."""
        rules = [
            rule
            for rule in (self._config.get("event_phrases") or [])
            if rule.get("enabled") and rule.get("event") == event
        ]
        if not rules:
            return None
        chosen = random.choice(rules)
        record = {
            "id": self._announcement_next_id,
            "event": event,
            "text": str(chosen.get("text") or ""),
            "created_at": _now(),
            "status": "pending",
            "audio_file": None,
            "audio_url": None,
            "output": None,
            "delivered": True,
            "acked": False,
            "error": None,
        }
        self._announcement_next_id += 1
        self._announcements.append(record)
        self._trim_announcements()
        return record

    async def prepare_event_announcement(self, event: str) -> dict[str, Any] | None:
        """Synthesize a phrase while the model is still loaded, without playing it.

        Used before offloading CosyVoice: the spoken confirmation must not call
        ``/api/tts`` afterwards, because that would load the just-offloaded model
        straight back into VRAM.
        """
        record = self._create_announcement(event)
        if record is None:
            return None
        async with self._speech_lock:
            record["lines"] = self._phrase_lines(record["text"])
            # Keep prepared audio outside the retained event list. A no-op or
            # failed offload must neither publish the phrase nor retain its WAVs.
            clips = [await self._synthesize_announcement_audio(line) for line in record["lines"]]
        return {"record": record, "clips": clips}

    def play_prepared_announcement(self, prepared: dict[str, Any] | None) -> None:
        if prepared is not None:
            self._schedule_announcement(prepared["record"], prepared["clips"])

    def _schedule_announcement(self, record: dict[str, Any], clips: list[bytes] | None = None) -> None:
        task = asyncio.create_task(
            self._output_announcement(record, prepared=clips), name=f"announce-{record['id']}"
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def emit_event(self, event: str) -> dict[str, Any] | None:
        """Create a phrase record without starting playback (used by tests/tools)."""
        record = self._create_announcement(event)
        return self._public_announcement(record) if record is not None else None

    def trigger_event(self, event: str) -> dict[str, Any] | None:
        """Select a fixed phrase, bypass ASR/LLM and enter the shared output stage."""
        record = self._create_announcement(event)
        if record is None:
            return None
        self._schedule_announcement(record)
        return self._public_announcement(record)

    async def _wait_for_startup_tts(self) -> None:
        """Wait outside the speech lock: a launched process may still be loading weights."""
        deadline = time.monotonic() + _STARTUP_TTS_WAIT
        launch = next((item for item in self._auto_launch_results if item.get("role") == "tts"), {})
        while not self._shutdown and not self._service_stop_emitted:
            module = self._config["modules"]["tts"]
            adapter = self._adapters["tts"]
            if not module.get("enabled"):
                raise AdapterError("语音合成模块未启用")
            if adapter.kind != "cosyvoice":
                # Other TTS providers may support speech without a health/models endpoint.
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AdapterError(f"等待 CosyVoice 就绪超时（{_STARTUP_TTS_WAIT:g} 秒），请检查语音合成服务和启动日志")
            try:
                health = await asyncio.wait_for(adapter.health(), timeout=min(4.0, remaining))
            except Exception as exc:  # A connection refusal is normal during cold start.
                logger.debug("CosyVoice startup probe: %s", _error_text(exc))
            else:
                if adapter is not self._adapters["tts"]:
                    continue  # The user changed the module while the probe was running.
                if health.ok:
                    return
                if health.status in ("error", "failed"):
                    raise AdapterError(f"CosyVoice 服务异常：{health.detail or health.status}")
            if launch.get("state") == "failed":
                raise AdapterError(f"CosyVoice 启动失败：{launch.get('message') or '请检查启动日志'}")
            await asyncio.sleep(min(_STARTUP_TTS_POLL, max(0.0, deadline - time.monotonic())))

    async def _release_startup_standby(self) -> None:
        """A failed greeting must not leave a preloaded display permanently hidden."""
        if not self._display_startup or self._shutdown or self._service_stop_emitted:
            return
        result = await asyncio.shield(self._display_startup)
        if (not result or not result.get("standby") or result is not self.avatar_display_status
                or self._shutdown or self._service_stop_emitted):
            return
        # The Web renderer may still be loading. Let the kernel deliver once
        # ready, but never leave an unlimited enter queued for another session.
        result.pop("standby", None)
        try:
            await self._adapters["avatar"].command({"type": "enter", "ttl_ms": 15000}, wait=False)
        except Exception as exc:
            logger.warning("Could not release Avatar standby: %s", _error_text(exc))

    async def _output_announcement(
        self, record: dict[str, Any], *, prepared: list[bytes] | None = None, retry_window: float = 20.0,
    ) -> None:
        startup = record["event"] == "service_start"
        if startup:
            try:
                await self._wait_for_startup_tts()
            except AdapterError as exc:
                if not self._shutdown and not self._service_stop_emitted:
                    record.update(status="failed", error=str(exc), delivered=False)
                    logger.warning("Startup announcement: %s", exc)
                    await self._release_startup_standby()
                return
            # Display initialization runs in parallel with the TTS readiness probes.
            pipeline = self._config["pipeline"]
            if self._display_startup and pipeline["tts_avatar"] and pipeline["tts_playback"] != "manual":
                await asyncio.shield(self._display_startup)
        deadline = time.monotonic() + retry_window
        for attempt in range(_ANNOUNCEMENT_MAX_ATTEMPTS):
            try:
                async with self._speech_lock:
                    if startup and (self._shutdown or self._service_stop_emitted):
                        return  # Never play a delayed greeting after the farewell.
                    if prepared is None:
                        record["lines"] = self._phrase_lines(record["text"])
                    await self._output_speech(record, "\n".join(record["lines"]), prepared=prepared)
                break
            except Exception as exc:  # noqa: BLE001 - service startup must tolerate a cold TTS
                delay = min(2 ** (attempt + 1), 15)
                if (prepared is not None or record.get("output_started") or record.get("audio_file")
                        or attempt + 1 >= _ANNOUNCEMENT_MAX_ATTEMPTS or time.monotonic() + delay >= deadline):
                    record.update(status="failed", error=_error_text(exc), delivered=False)
                    logger.warning("Announcement %s failed: %s", record["event"], record["error"])
                    if startup:
                        await self._release_startup_standby()
                    return
                await asyncio.sleep(delay)

        if startup:
            await self._release_startup_standby()
        output = record["audio_output"]
        record.update(output=output, error=record.get("playback_error") or record.get("avatar_error"))
        if output == "manual":
            # Announcement IDs are session-local. Keep manual audio in the normal
            # run store so a farewell can be replayed even after the next boot.
            try:
                self._save_manual_announcement(record)
            except OSError as exc:
                logger.warning("Could not persist announcement: %s", exc)
        record["status"] = "ready" if output in ("browser", "manual") else "played"
        record["delivered"] = record["status"] == "played"

    def _save_manual_announcement(self, record: dict[str, Any]) -> None:
        run_id = self._new_run_id()
        output_file = f"{run_id}.output.wav"
        source = self._audio_path(record["audio_file"])
        self._audio_path(output_file).write_bytes(source.read_bytes())
        run = {
            "id": run_id, "origin": "announcement", "event": record["event"],
            "status": "succeeded", "created_at": record["created_at"], "finished_at": _now(),
            "input": {"type": "text", "text": record["text"]}, "transcript": record["text"],
            "reply_for_speech": record["reply_for_speech"], "audio_output": "manual",
            "output_file": output_file, "output_audio_url": f"/api/runs/{run_id}/audio",
            "stages": [_stage("input", "done", record["event"]), _stage("asr", "skipped"),
                       _stage("llm", "skipped"), _stage("tts", "done", "WAV")],
        }
        self._save_run(run)
        self._runs[run_id] = run
        self._prune_runs()

    @staticmethod
    def _public_announcement(record: dict[str, Any]) -> dict[str, Any]:
        return {
            key: record.get(key)
            for key in (
                "id",
                "event",
                "text",
                "created_at",
                "audio_url",
                "output",
                "playback_resume_seconds",
                "error",
            )
        }

    def _remove_announcement_files(self, record: dict[str, Any]) -> None:
        name = record.get("audio_file")
        if name:
            self._audio_path(str(name)).unlink(missing_ok=True)

    def _trim_announcements(self) -> None:
        while len(self._announcements) > _ANNOUNCEMENT_RETENTION:
            index = next(
                (
                    position
                    for position, item in enumerate(self._announcements)
                    if item.get("delivered")
                ),
                None,
            )
            if index is None:
                break
            removed = self._announcements.pop(index)
            self._remove_announcement_files(removed)

    async def _synthesize_announcement_audio(self, text: str, *, voice: str | None = None) -> bytes:
        modules = self._config["modules"]
        if not modules["tts"].get("enabled"):
            raise ValueError("TTS module is disabled")
        adapter = self._adapters.get("tts")
        if adapter is None:
            raise ValueError("TTS adapter is not available")
        try:
            return await self._synthesize_speech_audio(adapter, text, voice=voice, timeout=_ANNOUNCEMENT_TTS_TIMEOUT)
        except _StageFailure as exc:
            raise ValueError(exc.message) from exc

    async def pending_announcements(self) -> list[dict[str, Any]]:
        """Deliver completed clips once. Polling never starts a new TTS request."""
        results = []
        for record in self._announcements:
            if not record["delivered"]:
                record["delivered"] = True
                results.append(self._public_announcement(record))
        self._trim_announcements()
        return results

    def ack_announcement(self, announcement_id: int) -> bool:
        for record in self._announcements:
            if int(record.get("id") or 0) == announcement_id:
                record["acked"] = True
                record["delivered"] = True
                return True
        return False

    async def wait_for_announcement_acks(
        self, announcement_ids: list[int], timeout: float = 6.0
    ) -> bool:
        if not announcement_ids:
            return True
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            pending = {
                int(record.get("id") or 0)
                for record in self._announcements
                if not record.get("acked")
            }
            if not pending.intersection(announcement_ids):
                return True
            await asyncio.sleep(0.05)
        return False

    async def announce_service_stop(self, timeout: float = 6.0) -> None:
        """Finish the selected output route before closing client connections."""
        if self._service_stop_emitted:
            return
        self._service_stop_emitted = True
        record = self._create_announcement("service_stop")
        if record is None:
            return
        await self._output_announcement(record, retry_window=5.0)
        if record.get("output") == "browser":
            await self.wait_for_announcement_acks([int(record["id"])], timeout=timeout)

    def announcement_audio_path(self, announcement_id: int) -> Path | None:
        for record in self._announcements:
            if int(record.get("id") or 0) == announcement_id:
                name = record.get("audio_file")
                if name:
                    path = self._audio_path(str(name))
                    return path if path.is_file() else None
                return None
        return None

    async def preview_announcement(self, text: str, *, voice: str | None = None) -> bytes:
        if voice is not None and (not isinstance(voice, str) or not voice.strip() or len(voice) > 256):
            raise ValueError("试听音色必须为非空名称，最长 256 个字符")
        value = str(text or "").strip()
        if not value:
            raise ValueError("Phrase text is empty")
        if len(value) > 500:
            raise ValueError("Phrase text must be <= 500 characters")
        async with self._speech_lock:
            lines = self._phrase_lines(value)
            if len(lines) == 1:
                return await self._synthesize_announcement_audio(lines[0], voice=voice)
            # Preview mirrors the event's phrasing but only the requesting page plays it.
            clips = [await self._synthesize_announcement_audio(line, voice=voice) for line in lines]
            try:
                result = await self._segmented_speech(
                    self._adapters["tts"], None, run={"id": "preview"},
                    segments=[{"text": line, "actions": []} for line in lines],
                    prepared=clips, playback_mode="manual", prefetch=False,
                )
            except _StageFailure as exc:
                raise ValueError(exc.message) from exc
            return result["audio"]

    @staticmethod
    def _new_run_id() -> str:
        return datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8]

    def _enqueue(self, run: dict[str, Any], report: dict[str, str] | None) -> dict[str, Any]:
        if report is not None:
            run["report"] = report
            run["origin"] = "api_" + run["input"]["type"]
        run_id = run["id"]
        self._save_run(run)
        self._runs[run_id] = run
        task = asyncio.create_task(self._execute(run_id), name=f"run-{run_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return self.public_run(run)

    def submit_audio(
        self,
        audio: bytes,
        filename: str,
        content_type: str,
        origin: str,
        *,
        recording: dict[str, Any] | None = None,
        detail: str = "",
        report: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if not audio:
            raise ValueError("Audio is empty")
        pipeline = self._config["pipeline"]
        limit = int(pipeline["max_audio_mb"]) * 1024 * 1024
        if len(audio) > limit:
            raise ValueError(f"Audio is too large (limit {pipeline['max_audio_mb']} MB)")
        extension = audio_extension(filename, content_type)
        run_id = self._new_run_id()
        input_file = f"{run_id}.input{extension}"
        self._audio_path(input_file).write_bytes(audio)
        duration = wav_duration(audio)
        now = _now()
        input_stage = _stage("input", "done", detail or "Audio input")
        input_stage["started_at"] = now
        input_stage["finished_at"] = now
        run = {
            "id": run_id,
            "origin": origin,
            "status": "queued",
            "created_at": now,
            "started_at": None,
            "finished_at": None,
            "input": {
                "type": "audio",
                "file": input_file,
                "filename": filename,
                "content_type": content_type,
                "duration_s": round(duration, 2) if duration is not None else None,
                "size_bytes": len(audio),
                "audio_url": f"/api/runs/{run_id}/input",
                "recording": recording or {},
            },
            "transcript_raw": "",
            "transcript": "",
            "reply": "",
            "partial_reply": "",
            "reply_for_speech": "",
            "stages": [input_stage, _stage("asr"), _stage("llm"), _stage("tts")],
            "model": "",
            "provider": "",
            "session_id": "",
            "usage": {},
            "error": None,
            "output_file": None,
            "output_audio_url": None,
        }
        return self._enqueue(run, report)

    def submit_text(self, text: str, *, report: dict[str, str] | None = None) -> dict[str, Any]:
        return self._submit_lines(text, report)

    def submit_performance(self, segments: list[dict[str, Any]], *, report: dict[str, str]) -> dict[str, Any]:
        return self._submit_lines(joined_lines(segments), report, segments)

    def _submit_lines(self, text: str, report: dict[str, str] | None,
                      segments: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        value = str(text or "").strip()
        if not value:
            raise ValueError("Text is empty")
        max_chars = int(self._config["pipeline"]["max_text_chars"])
        if len(value) > max_chars:
            raise ValueError(f"Text is too long (limit {max_chars} characters)")
        run_id = self._new_run_id()
        now = _now()
        input_stage = _stage("input", "done", "Text input")
        input_stage["started_at"] = now
        input_stage["finished_at"] = now
        run = {
            "id": run_id,
            "origin": "panel_text",
            "status": "queued",
            "created_at": now,
            "started_at": None,
            "finished_at": None,
            "input": {"type": "text", "text": value},
            "transcript_raw": value,
            "transcript": value,
            "reply": "",
            "partial_reply": "",
            "reply_for_speech": "",
            "stages": [
                input_stage,
                _stage("asr", "skipped", "Skipped for text input"),
                _stage("llm"),
                _stage("tts"),
            ],
            "model": "",
            "provider": "",
            "session_id": "",
            "usage": {},
            "error": None,
            "output_file": None,
            "output_audio_url": None,
        }
        if segments is not None:
            input_stage["detail"] = "Performance input"
            run["input"] = {"type": "performance", "segments": segments}
            run["stages"][2] = _stage("llm", "skipped", "Direct performance")
        return self._enqueue(run, report)

    @staticmethod
    def _find_stage(run: dict[str, Any], key: str) -> dict[str, Any] | None:
        for stage in run.get("stages") or []:
            if stage.get("key") == key:
                return stage
        return None

    def _start_stage(self, run: dict[str, Any], key: str) -> None:
        stage = self._find_stage(run, key)
        if stage is not None:
            stage["status"] = "running"
            stage["started_at"] = _now()
            stage["finished_at"] = None
            stage["error"] = None
        self._save_run(run)

    def _finish_stage(self, run: dict[str, Any], key: str, detail: str = "") -> None:
        stage = self._find_stage(run, key)
        if stage is not None:
            stage["status"] = "done"
            stage["finished_at"] = _now()
            stage["detail"] = detail
        self._save_run(run)

    def _mark_active_stage_failed(self, run: dict[str, Any], message: str) -> None:
        stages = run.get("stages") or []
        stage = next((item for item in stages if item.get("status") == "running"), None)
        if stage is None:
            stage = next((item for item in stages if item.get("status") == "pending"), None)
        if stage is not None:
            if not stage.get("started_at"):
                stage["started_at"] = _now()
            stage["status"] = "failed"
            stage["error"] = message
            stage["finished_at"] = _now()

    def _fail_run(self, run: dict[str, Any], key: str | None, message: str) -> None:
        if key:
            stage = self._find_stage(run, key)
            if stage is not None:
                if not stage.get("started_at"):
                    stage["started_at"] = _now()
                stage["status"] = "failed"
                stage["error"] = message
                stage["finished_at"] = _now()
        else:
            self._mark_active_stage_failed(run, message)
        for active in run.get('stages', []):
            if active['status'] == 'running':
                active.update(status='failed', error=message, finished_at=_now())
        run["status"] = "failed"
        run["error"] = message
        run["finished_at"] = _now()
        if not run.get("started_at"):
            run["started_at"] = run["finished_at"]
        self._save_run(run)

    async def _execute(self, run_id: str) -> None:
        run = self._runs.get(run_id)
        if run is None:
            return
        try:
            async with self._run_lock:
                await self._execute_inner(run)
        except _StageFailure as exc:
            self._fail_run(run, exc.stage, exc.message)
        except asyncio.CancelledError:
            if run.get("status") not in TERMINAL_STATUSES:
                self._fail_run(run, None, "The run was cancelled.")
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("Run %s failed unexpectedly", run_id)
            self._fail_run(run, None, _error_text(exc))
        finally:
            self._prune_runs()

    async def _stream_tts(
        self,
        adapter: BaseAdapter,
        speech_text: str,
        *,
        voice: str | None = None,
        speed: float | None = None,
        run: dict[str, Any] | None = None,
        on_synthesized: Callable[[], None] | None = None,
    ) -> tuple[bytes, int, bool, str]:
        """Consume a streaming TTS response and play PCM on the system speaker.

        Returns (pcm, sample_rate, played_locally, playback_error). The complete
        stream is always accumulated so the caller can still save a WAV for
        browser fallback/replay when local playback is unavailable.
        """
        pcm = bytearray()
        sample_rate = 0
        player = None
        playback_error = ""
        block = 2  # PCM_S16LE mono
        submitted = 0
        started = time.perf_counter()
        first_arrival = None
        deficit = 0.0

        def flush(final: bool = False) -> None:
            nonlocal submitted, player, playback_error
            usable = len(pcm) - len(pcm) % block
            if player is None or usable <= submitted:
                return
            if not submitted and not final and usable * 1000 < sample_rate * block * self._pcm_buffer_ms:
                return
            try:
                player.write(bytes(pcm[submitted:usable]))
            except Exception as exc:
                if submitted:
                    raise
                playback_error = _error_text(exc)
                player.abort()
                player = None
                return
            if not submitted and run is not None:
                if run.get("event"):
                    run["output_started"] = True
                run['tts_first_write_ms'] = round((time.perf_counter() - started) * 1000)
                run['tts_buffer_ms'] = self._pcm_buffer_ms
            submitted = usable

        stream = adapter.synth_stream(
            speech_text,
            **_call_kwargs(adapter.synth_stream, voice=voice, speed=speed),
        )
        close_stream = getattr(stream, "aclose", None)
        try:
            async for chunk in stream:
                if isinstance(chunk, (bytes, bytearray)):
                    audio = bytes(chunk)
                    chunk_rate = 0
                else:
                    raw = _result_field(chunk, "audio", b"")
                    audio = bytes(raw) if isinstance(raw, (bytes, bytearray)) else b""
                    try:
                        chunk_rate = int(_result_field(chunk, "sample_rate", 0) or 0)
                    except (TypeError, ValueError):
                        chunk_rate = 0
                if not audio:
                    continue
                now = time.perf_counter()
                if first_arrival is None:
                    first_arrival = now
                    sample_rate = chunk_rate or 24000
                    if sample_rate <= 0:
                        raise ValueError('Invalid PCM sample rate')
                    if run is not None:
                        run['tts_first_pcm_ms'] = round((now - started) * 1000)
                    try:
                        player = open_stream_player(sample_rate)
                    except Exception as exc:
                        playback_error = _error_text(exc)
                elif chunk_rate and chunk_rate != sample_rate:
                    raise ValueError('PCM sample rate changed during synthesis')
                # Extra lead time that would have prevented starvation on this clip.
                deficit = max(deficit, now - first_arrival - len(pcm) / (sample_rate * block))
                pcm.extend(audio)
                flush()
            if not pcm or len(pcm) % block:
                raise ValueError('Empty or truncated PCM stream')
            flush(final=True)
            target = min(600, 100 + round(1000 * deficit))
            self._pcm_buffer_ms = max(target, round(self._pcm_buffer_ms * .8))
            if on_synthesized is not None:
                on_synthesized()
        except (Exception, asyncio.CancelledError) as exc:
            if player is not None:
                try:
                    player.abort()
                except Exception:  # noqa: BLE001
                    pass
            if submitted and not isinstance(exc, asyncio.CancelledError):
                raise _StageFailure('tts', 'PCM interrupted after playback began: ' + _error_text(exc)) from exc
            raise
        finally:
            if callable(close_stream):
                try:
                    await close_stream()
                except Exception:  # noqa: BLE001
                    pass
        data = bytes(pcm)
        played = False
        if player is not None:
            duration = len(data) / float(max(1, sample_rate * block))
            try:
                played = await asyncio.to_thread(player.finish, max(5.0, duration + 10.0))
            except asyncio.CancelledError:
                player.abort()
                raise
            except Exception as exc:  # noqa: BLE001
                playback_error = _error_text(exc)
                played = False
            if not played:
                try:
                    await asyncio.to_thread(player.abort)
                except Exception:  # noqa: BLE001
                    pass
                if not playback_error:
                    playback_error = "系统播放器未能正常结束"
                if submitted:
                    raise _StageFailure('tts', playback_error)
        return data, sample_rate, played, playback_error

    async def _synthesize_speech_audio(
        self,
        adapter: BaseAdapter,
        speech_text: str,
        *,
        voice: str | None = None,
        speed: float | None = None,
        timeout: float | None = None,
    ) -> bytes:
        synth_kwargs = _call_kwargs(adapter.synth, voice=voice, speed=speed)
        try:
            result = await asyncio.wait_for(adapter.synth(speech_text, **synth_kwargs), timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise _StageFailure("tts", "TTS synthesis timed out") from exc
        except Exception as exc:  # noqa: BLE001
            raise _StageFailure("tts", _error_text(exc)) from exc
        audio = _result_field(result, "audio", b"")
        if not isinstance(audio, (bytes, bytearray)) or not audio:
            raise _StageFailure("tts", "TTS returned empty audio")
        return bytes(audio)

    def _can_stream(self, adapter: BaseAdapter, speed: float | None) -> bool:
        options = self._config['modules']['tts'].get('options') or {}
        effective = speed if speed is not None else options.get('speed', 1.0)
        # CosyVoice3 applies non-unit speed only to the final full mel.
        return (self._config['pipeline']['tts_streaming'] and callable(getattr(adapter, 'synth_stream', None))
                and (getattr(adapter, 'kind', '') != 'cosyvoice' or effective == 1.0))

    async def _segmented_speech(
        self,
        tts_adapter: BaseAdapter,
        avatar_adapter: BaseAdapter | None,
        *,
        run: dict[str, Any],
        segments: list[dict[str, Any]],
        playback_mode: str,
        prefetch: bool,
        prepared: list[bytes] | None = None,
        enter: bool = False,
        farewell: bool = False,
        live: LiveLines | None = None,
    ) -> dict[str, Any]:
        """Play in order while synthesizing at most one clip ahead of playback."""
        run_id = run["id"]
        pcm = bytearray()

        async def prepare(position: int) -> tuple[bytes, bytes, int, int, int]:
            part = segments[position]
            if prepared is not None:
                return _prepare_tts_wav(prepared[position])
            for attempt in range(2):
                try:
                    audio = await self._synthesize_speech_audio(
                        tts_adapter, part["text"], voice=part.get("voice"), speed=part.get("speed"),
                        timeout=_ANNOUNCEMENT_TTS_TIMEOUT if run.get("event") else None,
                    )
                    return _prepare_tts_wav(audio)
                except _StageFailure as exc:
                    if attempt:
                        raise _StageFailure("tts", f"Segment {position + 1}/{len(segments)}: {exc.message}") from exc
                    # Retry only this clip. Restarting the entire reply repeats earlier dialogue.
                    run.setdefault("tts_segment_retries", []).append(position + 1)
                    logger.warning("Retrying TTS segment %s: %s", position + 1, exc.message)

        async def next_clip(index: int):
            if live is not None and not await live.available(index):
                return None
            if index >= len(segments):
                return None
            return await prepare(index)

        pending = None

        def prefetch_next(index: int) -> None:
            nonlocal pending
            if prefetch and (live is not None or index < len(segments)):
                pending = asyncio.create_task(next_clip(index), name=f'tts-{run_id}-{index + 1}')

        played_system = playback_mode == 'system'
        playback_error = ''
        streamed_first = False
        avatar_ok = avatar_adapter is not None
        avatar_error = ""
        played_frames = 0
        try:
            part = segments[0]
            first = None
            if (played_system and avatar_adapter is None and not run.get('event') and prepared is None
                    and self._can_stream(tts_adapter, part.get('speed'))):
                try:
                    data, rate, played_system, playback_error = await self._stream_tts(
                        tts_adapter, part['text'], voice=part.get('voice'), speed=part.get('speed'),
                        run=run, on_synthesized=lambda: prefetch_next(1))
                except _StageFailure:
                    raise
                except Exception as exc:
                    logger.warning('First PCM unavailable, preparing WAV: %s', exc)
                else:
                    first = (wav_from_pcm(data, rate), data, rate, 1, 2)
                    streamed_first = True
                    run['tts_streaming'] = True
            if first is None:
                first = await prepare(0)
            if enter and avatar_adapter is not None and not await self._enter_for_announcement():
                avatar_adapter = None
                avatar_ok = False
            sample_rate, channels, sample_width = first[2:]
            expected_format = first[2:]
            with tempfile.TemporaryDirectory(prefix=f"soulmate-{run_id}-segments-") as temp_dir:
                segment_path = Path(temp_dir) / 'segment.wav'
                for position in range(MAX_SEGMENTS):
                    if position == 0:
                        current = first
                    elif pending is not None:
                        current = await pending
                        pending = None
                    else:
                        current = await next_clip(position)
                    if current is None:
                        break
                    part = segments[position]
                    wav, pcm_part, rate, channel_count, width = current
                    if (rate, channel_count, width) != expected_format:
                        raise _StageFailure(
                            "tts", "TTS segments returned different audio formats"
                        )
                    if not (position == 0 and streamed_first):
                        prefetch_next(position + 1)
                    if run.get("avatar", {}).get("segments"):
                        start = len(pcm) // (channels * sample_width)
                        part["start_ms"] = round(start * 1000 / sample_rate)
                        part["duration_ms"] = round(len(pcm_part) * 1000 / (sample_rate * channels * sample_width))
                    pcm.extend(pcm_part)
                    if position == 0 and streamed_first:
                        if played_system:
                            played_frames = len(pcm) // (channels * sample_width)
                        continue
                    try:
                        segment_path.write_bytes(wav)
                    except OSError as exc:
                        raise _StageFailure("tts", _error_text(exc)) from exc

                    speak_task: asyncio.Task[Any] | None = None
                    if avatar_ok and avatar_adapter is not None:
                        payload: dict[str, Any] = {
                            "type": "leave" if farewell and position == len(segments) - 1 else "speak",
                            "text": part["text"],
                            "audio": base64.b64encode(wav).decode("ascii"),
                            "muted": playback_mode != "browser",
                        }
                        if part["actions"]:
                            payload["actions"] = part["actions"]
                        command_wait = max(20.0, (wav_duration(wav) or 0.0) + 20.0)
                        speak_task = asyncio.create_task(
                            avatar_adapter.command(
                                payload, wait=True, timeout=command_wait
                            ),
                            name=f"avatar-speak-{run_id}-{position + 1}",
                        )

                    try:
                        if played_system:
                            try:
                                await asyncio.to_thread(
                                    play_wav_file, segment_path, wait=True
                                )
                            except Exception as exc:  # noqa: BLE001
                                played_system = False
                                if not playback_error:
                                    playback_error = _error_text(exc)
                                logger.warning("System audio playback failed: %s", exc)

                        if speak_task is not None:
                            try:
                                avatar_result = await speak_task
                            except Exception as exc:  # noqa: BLE001
                                avatar_ok = False
                                if not avatar_error:
                                    avatar_error = _error_text(exc)
                                logger.warning(
                                    "Avatar speech command failed: %s", exc
                                )
                            else:
                                if not isinstance(avatar_result, dict) or not avatar_result.get(
                                    "ok"
                                ):
                                    avatar_ok = False
                                    if not avatar_error:
                                        avatar_error = _short(str(avatar_result))
                                    logger.warning(
                                        "Avatar speech command was not acknowledged: %s",
                                        avatar_result,
                                    )
                    except asyncio.CancelledError:
                        if speak_task is not None:
                            speak_task.cancel()
                            await asyncio.gather(speak_task, return_exceptions=True)
                        raise

                    if run.get("event"):
                        run["output_started"] = True
                    if played_system or (playback_mode == "browser" and avatar_ok):
                        played_frames = len(pcm) // (channels * sample_width)
        finally:
            if pending is not None:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

        if played_frames and not (played_system or (playback_mode == "browser" and avatar_ok)):
            run["playback_resume_seconds"] = played_frames / sample_rate
        combined = wav_from_pcm(
            bytes(pcm),
            sample_rate,
            channels=channels,
            sample_width=sample_width,
        )
        return {
            "audio": combined,
            "played_system": played_system,
            "playback_error": playback_error,
            "avatar_ok": avatar_ok,
            "avatar_error": avatar_error,
        }

    async def _execute_inner(self, run: dict[str, Any]) -> None:
        run["status"] = "running"
        run["started_at"] = _now()
        self._save_run(run)
        modules = self._config["modules"]
        adapters = self._adapters
        transcript = str(run.get("transcript") or "")
        if run["input"]["type"] == "performance":
            await self._perform(run)
            return
        if run["input"]["type"] == "audio":
            self._start_stage(run, "asr")
            input_data = run.get("input") or {}
            recording = input_data.get("recording") or {}
            direct = run.get("origin") == "kws" and recording.get("mode") == "direct"
            raw = str(recording.get("transcript") or "").strip() if direct else ""
            if raw:
                result = {"language": ""}
            else:
                if not modules["asr"].get("enabled"):
                    raise _StageFailure("asr", "ASR module is disabled")
                source = self.input_path(run["id"])
                if source is None or not source.is_file():
                    raise _StageFailure("asr", "Input audio file is missing")
                try:
                    audio = source.read_bytes()
                except OSError as exc:
                    raise _StageFailure("asr", _error_text(exc)) from exc
                try:
                    result = await adapters["asr"].transcribe(
                        audio,
                        str(input_data.get("filename") or source.name),
                        str(input_data.get("content_type") or "audio/wav"),
                    )
                except Exception as exc:  # noqa: BLE001
                    raise _StageFailure("asr", _error_text(exc)) from exc
                raw = str(_result_field(result, "text", "") or "").strip()
            run["transcript_raw"] = raw
            wake = modules.get("wake") or {}
            wake_options = wake.get("options") or {}
            if not direct and wake_options.get("strip_wake_word"):
                transcript = strip_wake_prefix(raw, self._config.get("wake_words") or [])
            else:
                transcript = raw
            transcript = transcript.strip()
            run["transcript"] = transcript
            if not transcript:
                raise _StageFailure("asr", "ASR returned an empty transcript")
            language = str(_result_field(result, "language", "") or "")
            self._finish_stage(run, "asr", f"ASR · {language}" if language else "ASR")
        elif not transcript.strip():
            raise _StageFailure("llm", "Text input is empty")

        self._start_stage(run, "llm")
        if not modules["llm"].get("enabled"):
            raise _StageFailure("llm", "LLM module is disabled")

        llm_adapter = adapters["llm"]
        pipeline = self._config["pipeline"]
        playback_mode = pipeline["tts_playback"]
        use_avatar = pipeline["tts_avatar"] and playback_mode != "manual"
        allow_actions = use_avatar and pipeline["tts_actions"]
        avatar_context: dict[str, Any] | None = None
        # Plain Animus deltas are append-only. A performance plan can instead
        # replace text/voice/cues at done, so it must never use this early path.
        live = LiveLines(bool(pipeline['clean_tts_text'])) if (
            pipeline['tts_live'] and playback_mode == 'system' and modules['tts'].get('enabled')
            and getattr(llm_adapter, 'kind', '') == 'animus') else None

        def on_delta(text: str) -> None:
            run['partial_reply'] = str(run.get('partial_reply') or '') + str(text)
            if live is not None:
                live.update(run['partial_reply'])

        async def play_live(lines: LiveLines) -> str:
            if not await lines.available(0):
                raise _StageFailure('tts', 'No speakable text in live reply')
            async with self._speech_lock:
                self._start_stage(run, 'tts')
                run['tts_live'] = True
                run['avatar'] = {'segments': lines.parts, 'actions': []}
                await self._output_speech(run, '', timeline=lines.parts, live=lines)
                run['reply_for_speech'] = joined_lines(lines.parts)
                return 'Live sentences'

        if live is None and getattr(llm_adapter, "supports_avatar_control", False):
            if use_avatar:
                try:
                    avatar_context = await self._avatar_chat_context()
                except Exception:  # noqa: BLE001
                    logger.exception("Could not prepare Avatar capabilities for the LLM")
            if pipeline["tts_timeline"]:
                if avatar_context is None:
                    avatar_context = {"actions": [], "voices": await self._tts_voice_choices()}
                avatar_context["timeline"] = True
            if avatar_context is not None:
                if not allow_actions:
                    avatar_context["actions"] = []
                if not pipeline["tts_dynamic_voice"]:
                    avatar_context["voices"] = []
        chat_kwargs: dict[str, Any] = {"on_delta": on_delta}
        if avatar_context is not None:
            chat_kwargs["avatar"] = avatar_context
        speaker = asyncio.create_task(play_live(live)) if live is not None else None
        try:
            async with _chat_result(llm_adapter, transcript, chat_kwargs, speaker) as result:
                await self._deliver_reply(run, result, avatar_context, allow_actions, live, speaker)
        finally:
            if speaker is not None:
                speaker.cancel()
                await asyncio.gather(speaker, return_exceptions=True)

    async def _perform(self, run: dict[str, Any]) -> None:
        """Use an explicit timeline, never entering ASR, chat or live sentence generation."""
        self._start_stage(run, "tts")
        pipeline = self._config["pipeline"]
        parts = run["input"]["segments"]
        context = None
        if (pipeline["tts_avatar"] and pipeline["tts_actions"] and pipeline["tts_playback"] != "manual"
                and any(part.get("actions") for part in parts)):
            context = await self._avatar_chat_context()
        if context is None:
            voices = await self._tts_voice_choices() if any(part.get("voice") for part in parts) else []
            context = {"actions": [], "voices": voices}
        context["timeline"] = True
        if not pipeline["tts_dynamic_voice"]:
            context["voices"] = []
        timeline = performance_segments(parts, context, clean=pipeline["clean_tts_text"])
        if not timeline:
            raise _StageFailure("tts", "Performance contains an empty or unspeakable segment")
        if not pipeline["tts_dynamic_speed"]:
            for part in timeline:
                part.pop("speed", None)
        run["reply"] = joined_lines(timeline)
        run["avatar"] = {"segments": timeline, "actions": [cue for part in timeline for cue in part["actions"]]}
        async with self._speech_lock:
            detail = await self._output_speech(run, run["reply"], timeline=timeline)
        self._complete_run(run, detail)

    async def _deliver_reply(self, run: dict[str, Any], result: Any, avatar_context: dict[str, Any] | None,
                             allow_actions: bool, live: LiveLines | None, speaker: asyncio.Task | None) -> None:
        pipeline = self._config['pipeline']
        raw_avatar = {} if live is not None else (_result_field(result, "avatar", {}) or {})
        timeline = performance_segments(
            raw_avatar.get("segments") if isinstance(raw_avatar, dict) else None,
            avatar_context, clean=bool(pipeline.get("clean_tts_text")),
        )
        if not pipeline["tts_dynamic_speed"]:
            for part in timeline:
                part.pop("speed", None)
        reply = str(_result_field(result, "content", "") or "").strip()
        if not reply and timeline:
            reply = joined_lines(timeline)
        if not reply:
            raise _StageFailure("llm", "LLM returned an empty reply")
        run["reply"] = reply
        run["partial_reply"] = reply
        run["model"] = str(_result_field(result, "model", "") or "")
        run["provider"] = str(_result_field(result, "provider", "") or "")
        run["session_id"] = str(_result_field(result, "session_id", "") or "")
        usage = _result_field(result, "usage", {}) or {}
        run["usage"] = usage if isinstance(usage, dict) else {}

        speech_override = ""
        voice_override = ""
        speed_override: float | None = None
        actions: list[dict[str, str]] = []
        if not timeline and isinstance(raw_avatar, dict):
            raw_speech = raw_avatar.get("speech")
            if isinstance(raw_speech, dict):
                speech_override = str(raw_speech.get("text") or "").strip()
                if pipeline["tts_dynamic_voice"]:
                    voice_override = str(raw_speech.get("voice") or "").strip()
                raw_speed = raw_speech.get("speed")
                if pipeline["tts_dynamic_speed"] and type(raw_speed) in (int, float):
                    speed_override = max(0.5, min(2.0, float(raw_speed)))
            raw_actions = raw_avatar.get("actions")
            if allow_actions and isinstance(raw_actions, list):
                for item in raw_actions:
                    if not isinstance(item, dict):
                        continue
                    kind = str(item.get("type") or "").strip()
                    name = str(item.get("name") or "").strip()
                    if kind in ("expression", "motion") and name:
                        actions.append({"type": kind, "name": name})
        if timeline:
            # Segment-local cues are authoritative; never apply the first cue to every line.
            speech_override = joined_lines(timeline)
            actions = [cue for part in timeline for cue in part["actions"]]
            run["avatar"] = {"segments": timeline, "actions": actions}
        elif actions or speech_override or voice_override or speed_override is not None:
            avatar_record: dict[str, Any] = {"actions": actions}
            if speech_override:
                avatar_record["speech_text"] = speech_override
            if voice_override:
                avatar_record["voice"] = voice_override
            if speed_override is not None:
                avatar_record["speed"] = speed_override
            run["avatar"] = avatar_record
        self._finish_stage(run, "llm", run["model"] or "LLM")

        if live is not None and speaker is not None:
            try:
                live.update(str(_result_field(result, 'content', '') or ''), final=True)
            except ValueError as exc:
                raise _StageFailure('llm', str(exc)) from exc
            detail = await speaker
        else:
            self._start_stage(run, "tts")
            async with self._speech_lock:
                detail = await self._output_speech(
                    run, reply, timeline=timeline, actions=actions, speech_override=speech_override,
                    voice_override=voice_override, speed_override=speed_override,
                    legacy_split=not (avatar_context and avatar_context.get("timeline")),
                )
        self._complete_run(run, detail)

    def _complete_run(self, run: dict[str, Any], detail: str) -> None:
        self._finish_stage(run, "tts", detail)
        run["status"] = "succeeded"
        run["error"] = None
        run["finished_at"] = _now()
        self._save_run(run)

    async def _output_speech(
        self, run: dict[str, Any], reply: str, *,
        timeline: list[dict[str, Any]] | None = None,
        actions: list[dict[str, str]] | None = None,
        speech_override: str = "", voice_override: str = "", speed_override: float | None = None,
        legacy_split: bool = False, prepared: list[bytes] | None = None,
        live: LiveLines | None = None,
    ) -> str:
        """Shared output stage for chat replies and already-selected event phrases."""
        modules = self._config["modules"]
        adapters = self._adapters
        pipeline = self._config["pipeline"]
        playback_mode = pipeline["tts_playback"]
        event = run.get("event")
        use_avatar = pipeline["tts_avatar"] and playback_mode != "manual"
        actions = actions or []
        timeline = timeline or []
        if not modules["tts"].get("enabled"):
            raise _StageFailure("tts", "TTS module is disabled")
        clean_speech = bool(pipeline.get("clean_tts_text"))
        speech_source = speech_override or reply
        speech_text = clean_for_speech(speech_source) if clean_speech and not (timeline or event) else speech_source
        if not speech_text:
            speech_text = clean_for_speech(reply) if clean_speech else reply
        if not speech_text:
            speech_text = reply
        run["reply_for_speech"] = speech_text
        tts_adapter = adapters["tts"]

        avatar_adapter = adapters.get("avatar")
        avatar_active = False
        if use_avatar and self._avatar_module_active():
            if event == "service_start":
                avatar_active = await self._wait_for_avatar_service(startup=True) and await self._wait_for_avatar_display()
            else:
                avatar_active = await self._avatar_display_ready()
        animate = bool(event and pipeline["tts_actions"])
        farewell = animate and event == "service_stop"
        if avatar_active:
            run["avatar_active"] = True

        audio = b""
        stream_used = False
        segmented_result: dict[str, Any] | None = None
        played_system = False
        playback_error = ""

        segments = timeline
        if event:
            lines = run["lines"]
            if len(lines) > 1:
                segments = [{"text": line, "actions": []} for line in lines]
        elif not timeline and avatar_active and pipeline["tts_timeline"] and legacy_split:
            lines = split_speech_segments(speech_text)
            if len(lines) > 1:
                segments = [
                    {"text": line, "voice": voice_override or None, "speed": speed_override,
                     "actions": actions if i == 0 else []}
                    for i, line in enumerate(lines)
                ]
        if segments:
            segmented_result = await self._segmented_speech(
                tts_adapter, avatar_adapter if avatar_active else None,
                run=run, segments=segments, playback_mode=playback_mode,
                prefetch=pipeline["tts_prefetch"], prepared=prepared,
                enter=animate and event == "service_start", farewell=farewell, live=live,
            )
            audio = segmented_result["audio"]
            played_system = segmented_result["played_system"]
            playback_error = segmented_result["playback_error"]

        if (
            segmented_result is None
            and prepared is None
            and playback_mode == "system"
            and self._can_stream(tts_adapter, speed_override)
            and not avatar_active
        ):
            try:
                pcm, sample_rate, played_system, playback_error = await self._stream_tts(
                    tts_adapter,
                    speech_text,
                    voice=voice_override or None,
                    speed=speed_override, run=run,
                )
                audio = wav_from_pcm(pcm, sample_rate)
                stream_used = True
                if event:
                    run["output_started"] = True
            except _StageFailure:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Streaming TTS failed, falling back to full synthesis: %s", exc
                )
                audio = b""
                stream_used = False
                played_system = False
                playback_error = ""
        if not audio:
            audio = prepared[0] if prepared is not None else await self._synthesize_speech_audio(
                tts_adapter, speech_text, voice=voice_override or None, speed=speed_override,
                timeout=_ANNOUNCEMENT_TTS_TIMEOUT if event else None,
            )
        output_file = f"announce-{run['id']}.wav" if event else f"{run['id']}.output.wav"
        output_path = self._audio_path(output_file)
        try:
            output_path.write_bytes(bytes(audio))
        except OSError as exc:
            raise _StageFailure("tts", _error_text(exc)) from exc
        if event:
            run["audio_file"] = output_file
            run["audio_url"] = f"/api/announcements/{run['id']}/audio"
        else:
            run["output_file"] = output_file
            run["output_audio_url"] = f"/api/runs/{run['id']}/audio"
        if segmented_result is None and avatar_active and animate and event == "service_start":
            avatar_active = await self._enter_for_announcement()
        avatar_played_audio = False
        if segmented_result is not None:
            if segmented_result.get("avatar_error"):
                run["avatar_error"] = str(segmented_result["avatar_error"])
            if playback_mode == "browser" and segmented_result.get("avatar_ok"):
                avatar_played_audio = True
        elif avatar_active:
            payload: dict[str, Any] = {
                "type": "leave" if farewell else "speak",
                "text": speech_text,
                "audio": base64.b64encode(bytes(audio)).decode("ascii"),
                "muted": playback_mode != "browser",
            }
            if actions:
                payload["actions"] = actions
            duration = wav_duration(bytes(audio)) or 0.0
            command_wait = max(20.0, duration + 20.0)
            speak_task = asyncio.create_task(
                avatar_adapter.command(payload, wait=True, timeout=command_wait),
                name=f"avatar-speak-{run['id']}",
            )
            if playback_mode == "system":
                try:
                    await asyncio.to_thread(play_wav_file, output_path, wait=True)
                    played_system = True
                except Exception as exc:  # noqa: BLE001
                    played_system = False
                    playback_error = _error_text(exc)
                    logger.warning("System audio playback failed: %s", exc)
            avatar_result: dict[str, Any] | None = None
            try:
                avatar_result = await speak_task
            except Exception as exc:  # noqa: BLE001
                run["avatar_error"] = _error_text(exc)
                logger.warning("Avatar speech command failed: %s", exc)
            else:
                if not isinstance(avatar_result, dict) or not avatar_result.get("ok"):
                    run["avatar_error"] = _short(str(avatar_result))
                    logger.warning("Avatar speech command was not acknowledged: %s", avatar_result)
            if (
                playback_mode == "browser"
                and isinstance(avatar_result, dict)
                and avatar_result.get("ok")
            ):
                avatar_played_audio = True
        elif playback_mode == "system" and not stream_used:
            try:
                await asyncio.to_thread(play_wav_file, output_path, wait=True)
                played_system = True
            except Exception as exc:  # noqa: BLE001
                played_system = False
                playback_error = _error_text(exc)
                logger.warning("System audio playback failed: %s", exc)

        if playback_mode == "manual":
            run["audio_output"] = "manual"
        elif avatar_played_audio:
            run["audio_output"] = "avatar"
        else:
            run["audio_output"] = "system" if played_system else "browser"
        if playback_error:
            run["playback_error"] = playback_error
        else:
            run.pop("playback_error", None)
        if stream_used:
            run["tts_streaming"] = True
        if segmented_result is not None:
            run["tts_segmented"] = True
            run["tts_segments"] = len(segments)
            detail = "Performance timeline" if timeline else "Segmented WAV"
        else:
            detail = "PCM stream" if stream_used else "WAV"
        return detail
