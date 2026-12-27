"""Scoped, opt-in reporting API. The panel credential never leaves the panel."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from fastapi.security import HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .audio import audio_extension
from .pipeline import PipelineManager
from .timeline import MAX_SEGMENTS

PREFIX = "/api/reports/v1"
MAX_ACTIVE = 10


class ReportAccess:
    """Single-worker access policy, independent of module config and its hot reload lock."""

    def __init__(self, data_dir: Path):
        self.path = data_dir / "report-access.json"
        self.enabled = False
        self.digest = ""
        self.preview = ""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            digest, preview = data["digest"], data["preview"]
            if not isinstance(preview, str) or not isinstance(digest, str) or len(bytes.fromhex(digest)) != 32:
                raise ValueError("invalid key metadata")
            self.digest, self.preview = digest, preview
            self.enabled = data["enabled"] is True
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            logging.getLogger(__name__).warning("Invalid report access settings; external access disabled")

    def save(self, enabled: bool, *, rotate: bool = False) -> str | None:
        digest, preview = self.digest, self.preview
        key = None
        if rotate or (enabled and not digest):
            key = secrets.token_urlsafe(32)
            digest = hashlib.sha256(key.encode()).hexdigest()
            preview = key[:4] + "…" + key[-4:]
        if not digest:
            return None
        data = {"enabled": enabled, "digest": digest, "preview": preview}
        temp = self.path.with_suffix(".json.tmp")
        temp.write_text(json.dumps(data) + "\n", encoding="utf-8")
        temp.replace(self.path)
        self.enabled, self.digest, self.preview = enabled, digest, preview
        return key

    def check(self, request: Request) -> None:
        if not self.enabled:
            raise HTTPException(403, "汇报 API 已关闭")
        scheme, _, key = request.headers.get("authorization", "").partition(" ")
        if (scheme.lower() != "bearer" or not key or
                not hmac.compare_digest(hashlib.sha256(key.encode()).hexdigest(), self.digest)):
            raise HTTPException(401, "需要有效的汇报 API 密钥", headers={"WWW-Authenticate": "Bearer"})


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class AccessUpdate(_Body):
    enabled: bool


class TextReport(_Body):
    text: str = Field(min_length=1)


Name = Annotated[str, StringConstraints(min_length=1, max_length=128)]


class Cue(_Body):
    type: Literal["motion", "expression"]
    name: Name


class Segment(TextReport):
    voice: Name | None = None
    speed: float | None = Field(default=None, ge=0.5, le=2)
    actions: list[Cue] = Field(default_factory=list, max_length=4)


class PerformanceReport(_Body):
    segments: list[Segment] = Field(min_length=1, max_length=MAX_SEGMENTS)


def _result(run: dict[str, Any]) -> dict[str, Any]:
    """Only expose the result, not internal errors, provider/session data or panel URLs."""
    url = f"{PREFIX}/runs/{run['id']}"
    return {
        "id": run["id"], "status": run["status"], "status_url": url,
        "kind": run["input"]["type"], "transcript": run["transcript"], "reply": run["reply"],
        "stages": {stage["key"]: stage["status"] for stage in run["stages"]},
        "audio_url": url + "/audio" if run["output_audio_url"] else None,
        "audio_output": run.get("audio_output"),
        "avatar_active": bool(run.get("avatar_active") and not run.get("avatar_error")),
        "segments": (run.get("avatar") or {}).get("segments", []),
    }


def report_router(manager: PipelineManager, access: ReportAccess, require_local) -> APIRouter:
    routes = APIRouter()
    admin = APIRouter(prefix="/api/report-access", dependencies=[Depends(require_local)], tags=["API 管理"])

    @admin.get("")
    async def activity():
        return {"enabled": access.enabled, "key_preview": access.preview, **manager.report_activity()}

    @admin.put("")
    async def update(payload: AccessUpdate):
        key = access.save(payload.enabled)
        result = await activity()
        if key:
            result["key"] = key
        return result

    @admin.post("/rotate")
    async def rotate():
        key = access.save(access.enabled, rotate=True)
        return {**await activity(), "key": key}

    # Middleware authenticates before parsing uploads. Check again at admission:
    # the user may have disabled access or rotated the key during a long upload.
    api = APIRouter(prefix=PREFIX, dependencies=[Depends(HTTPBearer())], tags=["外部汇报"])

    def submit(request: Request, method, *args):
        access.check(request)
        if manager.summary()["active"] >= MAX_ACTIVE:
            raise HTTPException(429, "运行队列已满，请稍后重试")
        report = {"client": request.client.host if request.client else "", "key_id": access.digest[:16]}
        try:
            return _result(method(*args, report=report))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @api.post("/audio", status_code=202)
    async def audio(request: Request, file: UploadFile = File(...)):
        limit = manager.store.config["pipeline"]["max_audio_mb"] * 1024 * 1024
        data = await file.read(limit + 1)
        if len(data) > limit:
            raise HTTPException(413, "音频超过大小限制")
        # Never reflect an uploader-supplied non-audio MIME type in the panel's input player.
        try:
            extension = audio_extension(file.filename, file.content_type)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        media = {".mp3": "mpeg", ".m4a": "mp4"}.get(extension, extension[1:])
        return submit(request, manager.submit_audio, data, "report" + extension, "audio/" + media, "api_audio")

    @api.post("/text", status_code=202)
    async def text(request: Request, payload: TextReport):
        return submit(request, manager.submit_text, payload.text)

    @api.post("/performance", status_code=202)
    async def performance(request: Request, payload: PerformanceReport):
        return submit(request, manager.submit_performance, [part.model_dump(exclude_none=True) for part in payload.segments])

    def lookup(request: Request, run_id: str):
        access.check(request)
        run = manager.get_run(run_id)
        if not run or run.get("report", {}).get("key_id") != access.digest[:16]:
            raise HTTPException(404, "汇报不存在或已过期")
        return run

    @api.get("/runs/{run_id}")
    async def status(request: Request, run_id: str):
        return _result(lookup(request, run_id))

    @api.get("/runs/{run_id}/audio")
    async def output(request: Request, run_id: str):
        lookup(request, run_id)
        path = manager.output_path(run_id)
        if not path or not path.is_file():
            raise HTTPException(404, "尚无合成音频")
        return FileResponse(path, media_type="audio/wav", filename=f"report-{run_id}.wav")

    routes.include_router(admin)
    routes.include_router(api)
    return routes
