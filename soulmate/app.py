"""FastAPI application for the SoulMate voice companion."""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response

from . import __version__
from .adapters import ROLE_ORDER, role_metadata
from .adapters.base import AdapterError
from .announcements import event_options
from .config import SettingsStore
from .keywords import KeywordSyncError
from .launcher import LaunchError
from .pipeline import PipelineManager
from .reports import PREFIX as REPORT_PREFIX, ReportAccess, report_router
from .studio import StudioControl

logger = logging.getLogger("soulmate.app")

_MEDIA_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}


def _env_int(name: str, fallback: int) -> int:
    try:
        return int(os.getenv(name, str(fallback)))
    except (TypeError, ValueError):
        return fallback


def create_app(store: SettingsStore | None = None) -> FastAPI:
    store = store or SettingsStore()
    manager = PipelineManager(store)
    web_dir = Path(__file__).resolve().parent / "web"
    token = (os.getenv("SOULMATE_ACCESS_TOKEN") or "").strip()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await manager.start()
        try:
            await manager.auto_launch_local_modules()
        except Exception:  # noqa: BLE001 - startup must continue
            logger.exception("Could not auto-launch local modules")
        manager.schedule_avatar_display()
        manager.trigger_event("service_start")
        try:
            yield
        finally:
            await manager.announce_service_stop()
            await manager.stop()

    app = FastAPI(
        title="SoulMate",
        description="Modular soulmate: KWS -> ASR -> Animus -> CosyVoice, with an optional Avatar display.",
        version=__version__,
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.store = store
    app.state.manager = manager
    app.state.token = token

    reports = ReportAccess(store.data_dir)

    @app.middleware("http")
    async def api_guard(request: Request, call_next):
        path = request.scope["path"]
        if path.startswith(REPORT_PREFIX + "/"):
            try:
                reports.check(request)
            except HTTPException as exc:
                return JSONResponse({"detail": exc.detail}, status_code=exc.status_code,
                                    headers={"Cache-Control": "no-store", **(exc.headers or {})})
            if request.method == "POST":
                # Bound multipart spooling and JSON parsing before FastAPI reads the body.
                length = request.headers.get("content-length", "")
                if not length.isascii() or not length.isdigit() or len(length) > 10:
                    return JSONResponse({"detail": "需要 Content-Length"}, status_code=411)
                limit = 1024 * 1024
                if path.rstrip("/") == REPORT_PREFIX + "/audio":
                    limit += store.config["pipeline"]["max_audio_mb"] * 1024 * 1024
                if int(length) > limit:
                    return JSONResponse({"detail": "请求体过大"}, status_code=413)
        elif path.startswith("/api") and path not in ("/api/health", "/api/docs", "/api/openapi.json"):
            provided = request.headers.get("x-soulmate-token") or ""
            if token and not hmac.compare_digest(provided.encode(), token.encode()):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "A valid X-SoulMate-Token header is required."},
                )
            # Binding the server to a LAN address for reports must not also open
            # the panel's unguarded pipeline, config or process controls.
            if not token and request.client:
                try:
                    remote = not ipaddress.ip_address(request.client.host).is_loopback
                except ValueError:  # Non-TCP ASGI transports do not have a peer IP.
                    remote = False
                if remote:
                    return JSONResponse({"detail": "远程面板访问需要设置 SOULMATE_ACCESS_TOKEN"}, status_code=403)
        response = await call_next(request)
        if path.startswith("/api"):
            response.headers["Cache-Control"] = "no-store"
        elif path in ("/", "/index.html") or path.startswith("/static/"):
            response.headers.setdefault("Cache-Control", "no-cache")
        return response

    def get_adapter(role: str):
        if role not in ROLE_ORDER:
            raise HTTPException(status_code=404, detail=f"Unknown module: {role}")
        return manager.adapter(role)

    async def prepare_offload_announcement(adapter) -> dict[str, Any] | None:
        """Synthesize the offload phrase while the TTS model is still on the GPU."""
        try:
            health = await adapter.health()
            offload = (
                health.info.get("offload")
                if health.ok and isinstance(health.info, dict)
                else None
            )
            if not isinstance(offload, dict) or not offload.get("loaded"):
                return None
            return await manager.prepare_event_announcement("tts_offload")
        except Exception:  # noqa: BLE001 - a phrase must never block the move
            logger.exception("Could not prepare the TTS offload announcement")
            return None

    @app.get("/api/health")
    async def health():
        return {"ok": True, "name": "SoulMate", "version": __version__}

    @app.get("/api/config")
    async def get_config():
        return {
            "config": store.public_config(),
            "server": {
                "host": os.getenv("SOULMATE_HOST", "127.0.0.1"),
                "port": _env_int("SOULMATE_PORT", 50050),
                "version": __version__,
            },
            "auth_required": bool(token),
            "event_options": event_options(),
        }

    @app.put("/api/config")
    async def put_config(payload: dict[str, Any] = Body(...)):
        async with manager.display_lock:
            try:
                updated = store.update(payload)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            try:
                await manager.apply_config(updated)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Could not apply configuration")
                raise HTTPException(status_code=500, detail=f"Could not apply config: {exc}") from exc
        return {"config": store.public_config()}

    @app.get("/api/adapters")
    async def adapters():
        return {"roles": role_metadata()}

    studio = StudioControl(store)

    def require_local_panel(request: Request):
        local = {"127.0.0.1", "::1"}
        origin = request.headers.get("origin")
        if (not request.client or request.client.host not in local or
                request.url.hostname not in local | {"localhost"} or
                (origin is not None and origin != str(request.base_url).rstrip("/"))):
            raise HTTPException(403, "请从本机回环地址访问 SoulMate 面板进行管理")

    app.include_router(report_router(manager, reports, require_local_panel))

    @app.get("/api/modules/tts/studio")
    async def studio_status(request: Request):
        require_local_panel(request)
        return await studio.run("status")

    @app.post("/api/modules/tts/studio/{action}")
    async def control_studio(request: Request, action: str, payload: dict[str, Any] = Body(default={})):
        require_local_panel(request)
        if action not in ("open", "stop"):
            raise HTTPException(404, "未知 Studio 操作")
        idle = payload.get("idle_seconds", 600)
        if (set(payload) - ({"idle_seconds"} if action == "open" else set()) or
                type(idle) is not int or idle not in (0, 600)):
            raise HTTPException(400, "只可在打开时指定 idle_seconds 为 600 或 0")
        return await studio.run(action, idle)

    @app.post("/api/modules/avatar/display")
    async def avatar_display(payload: dict[str, Any] = Body(...)):
        mode = payload.get("mode")
        if mode not in ("web", "desktop"):
            raise HTTPException(status_code=400, detail="mode 必须为 web 或 desktop")
        result = await manager.open_avatar_display(mode)
        if not result.get("ok"):
            raise HTTPException(status_code=502, detail=result.get("message", "无法控制 Avatar 显示端"))
        return result

    @app.post("/api/modules/start-all")
    async def start_all_modules():
        results = await manager.start_all_local_modules()
        return {
            "results": results,
            "ok": all(item["ok"] for item in results if not item.get("skipped")),
        }

    @app.post("/api/modules/stop-all")
    async def stop_all_modules():
        results = await manager.stop_all_local_modules()
        return {
            "results": results,
            "ok": all(item["ok"] for item in results if not item.get("skipped")),
        }

    @app.post("/api/shutdown")
    async def shutdown_service():
        request_shutdown = getattr(app.state, "request_shutdown", None)
        if not callable(request_shutdown):
            raise HTTPException(
                status_code=400,
                detail="当前启动方式不支持从面板退出服务（请用 python -m soulmate 启动）。",
            )
        asyncio.get_running_loop().call_later(0.3, request_shutdown)
        return {"ok": True, "message": "SoulMate 正在退出"}

    @app.post("/api/modules/{role}/test")
    async def test_module(role: str):
        get_adapter(role)
        return {"module": await manager.test_module(role)}

    @app.get("/api/modules/{role}/remote")
    async def module_remote(role: str):
        adapter = get_adapter(role)
        try:
            state = await adapter.remote_state()
        except AdapterError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"role": role, "kind": adapter.kind, "base_url": adapter.base_url, **state}

    @app.put("/api/modules/wake/remote")
    async def update_wake_remote(payload: dict[str, Any] = Body(...)):
        adapter = get_adapter("wake")
        remote_update = getattr(adapter, "remote_update", None)
        if not callable(remote_update):
            raise HTTPException(
                status_code=400, detail="Current wake adapter does not support remote settings."
            )
        try:
            result = await remote_update(payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except AdapterError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"remote": result}

    @app.post("/api/voice/memory")
    async def voice_memory(payload: dict[str, Any] = Body(...)):
        # Bulk changes never trigger sound effects that could reload a model.
        action = payload.get("action")
        if action not in ("load", "offload"):
            raise HTTPException(status_code=400, detail="无效的显存操作")
        results = await manager.resources.move(["asr", "tts"], action)
        return {"results": results, "ok": all(row.get("ok", False) for row in results if not row.get("skipped"))}

    @app.post("/api/modules/{role}/actions")
    async def module_action(role: str, payload: dict[str, Any] = Body(...)):
        adapter = get_adapter(role)
        remote_action = getattr(adapter, "remote_action", None)
        if not callable(remote_action):
            raise HTTPException(
                status_code=400, detail="Current adapter does not support remote actions."
            )
        action = str(payload.get("action") or "")
        prepared = None
        if role == "tts" and action == "offload":
            # The phrase has to be synthesized before the model leaves the GPU;
            # otherwise /api/tts would load it straight back in.
            prepared = await prepare_offload_announcement(adapter)
        try:
            if role == "asr" and action in ("load", "offload"):
                result, = await manager.resources.move([role], action)
                if not result.get("ok"):
                    raise AdapterError(result["message"])
            elif role == "tts" and action in ("load", "offload"):
                async with manager.resources.lock:
                    result = await remote_action(payload)
            else:
                result = await remote_action(payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except AdapterError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        if role == "tts" and action in ("offload", "load"):
            changed = True
            if isinstance(result, dict):
                changed = result.get("changed", True) is not False
            if changed:
                if action == "offload":
                    manager.play_prepared_announcement(prepared)
                else:
                    manager.trigger_event("tts_load")
        return {"remote": result}

    @app.post("/api/modules/{role}/launch")
    async def launch_local_module(role: str):
        get_adapter(role)
        try:
            started = time.monotonic()
            launched = await asyncio.to_thread(manager.launch_local_module, role)
            manager.track_launch(role, launched, started)
        except LaunchError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        display = await manager.display_after_launch(role, launched)
        return {"launch": launched, **({"display": display} if display else {})}

    @app.post("/api/modules/{role}/stop")
    async def stop_local_module(role: str):
        get_adapter(role)
        try:
            return await asyncio.to_thread(manager.stop_local_module, role)
        except (LaunchError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/modules/{role}/restart")
    async def restart_local_module(role: str):
        get_adapter(role)
        try:
            started = time.monotonic()
            result = await asyncio.to_thread(manager.restart_local_module, role)
            manager.track_launch(role, result["launch"], started)
            display = await manager.display_after_launch(role, result["launch"])
            if display:
                result["display"] = display
            return result
        except (LaunchError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/wake-words/sync")
    async def sync_wake_words():
        try:
            result = await manager.sync_wake_words_to_kws()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except KeywordSyncError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"sync": result}

    @app.get("/api/announcements")
    async def announcements():
        return {"events": await manager.pending_announcements()}

    @app.get("/api/announcements/{announcement_id}/audio")
    async def announcement_audio(announcement_id: int):
        path = manager.announcement_audio_path(announcement_id)
        if path is None:
            raise HTTPException(status_code=404, detail="Announcement audio is not available")
        return FileResponse(
            path, media_type="audio/wav", filename=f"soulmate-announcement-{announcement_id}.wav"
        )

    @app.post("/api/announcements/{announcement_id}/ack")
    async def ack_announcement(announcement_id: int):
        if not manager.ack_announcement(announcement_id):
            raise HTTPException(status_code=404, detail="Announcement not found")
        return {"ok": True}

    @app.post("/api/announcements/preview")
    async def preview_announcement(payload: dict[str, Any] = Body(...)):
        try:
            audio = await manager.preview_announcement(str(payload.get("text") or ""), voice=payload.get("voice"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return Response(content=audio, media_type="audio/wav")

    @app.get("/api/status")
    async def status():
        return {
            "modules": await manager.module_health(),
            "watcher": manager.watcher_status(),
            "summary": manager.summary(),
            "auto_launch": manager.auto_launch_status(),
            "avatar_display": manager.avatar_display_status,
        }

    @app.post("/api/pipeline/audio")
    async def pipeline_audio(file: UploadFile = File(...)):
        data = await file.read()
        try:
            run = manager.submit_audio(
                data,
                file.filename or "audio.wav",
                file.content_type or "application/octet-stream",
                "panel_audio",
                detail="Panel audio input",
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"run": run}

    @app.post("/api/pipeline/text")
    async def pipeline_text(payload: dict[str, Any] = Body(...)):
        try:
            run = manager.submit_text(str(payload.get("text") or ""))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"run": run}

    @app.get("/api/runs")
    async def list_runs(
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ):
        return {"runs": manager.list_runs(limit, offset), "summary": manager.summary()}

    @app.get("/api/runs/{run_id}")
    async def get_run(run_id: str):
        run = manager.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        return {"run": run}

    @app.get("/api/runs/{run_id}/audio")
    async def run_audio(run_id: str):
        path = manager.output_path(run_id)
        if path is None or not path.is_file():
            raise HTTPException(status_code=404, detail="Output audio is not available")
        return FileResponse(path, media_type="audio/wav", filename=f"soulmate-{run_id}.wav")

    @app.get("/api/runs/{run_id}/input")
    async def run_input(run_id: str):
        path = manager.input_path(run_id)
        if path is None or not path.is_file():
            raise HTTPException(status_code=404, detail="Input audio is not available")
        return FileResponse(path, media_type=manager.input_media_type(run_id))

    def web_file(asset_path: str) -> Path | None:
        root = web_dir.resolve()
        candidate = (root / asset_path).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            return None
        return candidate if candidate.is_file() else None

    @app.get("/")
    @app.get("/index.html")
    async def index():
        page = web_file("index.html")
        if page is None:
            return JSONResponse(
                status_code=503,
                content={"detail": "The web panel assets are missing."},
            )
        return FileResponse(
            page, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-cache"}
        )

    @app.get("/static/{asset_path:path}")
    async def static_asset(asset_path: str):
        page = web_file(asset_path)
        if page is None:
            raise HTTPException(status_code=404, detail="Asset not found")
        media_type = _MEDIA_TYPES.get(page.suffix.lower(), "application/octet-stream")
        return FileResponse(page, media_type=media_type)

    return app

