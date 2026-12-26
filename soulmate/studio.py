"""On-demand control for the local CosyVoice editor, separate from the five modules."""

from __future__ import annotations

import asyncio
import socket
import time
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException

from .launcher import (
    STUDIO_PORT, LaunchError, build_studio_command, cosyvoice_process_pattern,
    find_service_processes, launch_module,
)

STUDIO_URL = f"http://127.0.0.1:{STUDIO_PORT}"


def runtime_url(module: dict[str, Any]) -> str:
    launch = module["launch"]
    base = urlsplit(module["base_url"])
    port = launch["port"]
    if (module["kind"] != "cosyvoice" or base.scheme != "http" or
            base.hostname not in {"127.0.0.1", "localhost"} or base.username is not None or
            base.path not in ("", "/") or base.query or base.fragment or
            launch["host"] not in {"127.0.0.1", "localhost", "0.0.0.0"} or
            (base.port or 80) != port or port == STUDIO_PORT):
        raise ValueError("Studio 仅支持本机 CosyVoice，请核对已保存的 HTTP 地址和启动端口")
    return f"http://127.0.0.1:{port}"


def _port_free() -> bool:
    # Windows may report a refused loopback connection as a timeout. Only a
    # successful bind proves the port is free, including non-HTTP listeners.
    with socket.socket() as probe:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", STUDIO_PORT))
        except OSError:
            return False
    return True


async def _health(client: httpx.AsyncClient, url: str) -> dict | None:
    # A listener with bad HTTP, a redirect, or a different schema is NOT a free port.
    try:
        response = await client.get(url + "/api/health")
        if response.status_code == 200:
            data = response.json()
            if isinstance(data, dict):
                return data
    except httpx.ConnectError:
        return None
    except (httpx.HTTPError, ValueError):
        pass
    return {}


def _valid_studio(data: dict, runtime: str) -> bool:
    return (data.get("status") == "ok" and data.get("mode") == "studio" and
            data.get("runtime_url") in (runtime, runtime + "/") and
            isinstance(data.get("busy"), bool) and
            type(data.get("idle_seconds")) in (int, float) and data["idle_seconds"] >= 0)


class StudioControl:
    def __init__(self, store):
        self.store = store
        self.lock = asyncio.Lock()
        self.process = None
        self.deadline = 0.0
        self.stopping_until = 0.0
        self.failure = ""

    async def _verify_listener(self, module: dict, *, studio: bool) -> None:
        launch = module["launch"]
        port = STUDIO_PORT if studio else launch["port"]
        pattern = cosyvoice_process_pattern(launch["project_path"], studio=studio)
        pids = await asyncio.to_thread(find_service_processes, port, pattern, listeners_only=True)
        if not pids:
            raise HTTPException(409, f"无法确认端口 {port} 属于已保存的 CosyVoice 项目，未操作")

    async def run(self, action: str, idle_seconds: int = 600) -> dict:
        async with self.lock:
            module = self.store.config["modules"]["tts"]
            try:
                runtime = runtime_url(module)
                async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=2) as client:
                    return await self._control(client, module, runtime, action, idle_seconds)
            except (LaunchError, ValueError, OSError) as exc:
                raise HTTPException(400, str(exc)) from exc
            except httpx.HTTPError as exc:
                raise HTTPException(502, "Studio 控制请求失败，请刷新状态") from exc

    async def _control(self, client, module, runtime, action, idle_seconds):
        health = None
        if action == "open":
            health = await _health(client, runtime)
            if health and health.get("status") in ("ok", "ready") and health.get("mode") in (None, "full"):
                if not health.get("mode") and not ("sample_rate" in health and "voices" in health):
                    raise HTTPException(409, "无法识别旧版 CosyVoice WebUI，请检查合成服务端口")
                return {"state": "full", "url": runtime + "/"}

        if not _port_free():
            data = await _health(client, STUDIO_URL)
            if not data and self.deadline > time.monotonic() and self.process and self.process.poll() is None:
                # Gradio may have bound the socket before mounting its routes.
                return {"state": "starting"}
            if not data or not _valid_studio(data, runtime):
                raise HTTPException(409, "端口 50060 已占用或 Studio 连接的是其他 Runtime，未操作")
            if self.deadline or action in ("open", "stop"):
                await self._verify_listener(module, studio=True)
            self.deadline = 0
            self.failure = ""
            if self.stopping_until > time.monotonic():
                return {"state": "stopping"}
            if action == "stop":
                if data["busy"]:
                    raise HTTPException(409, "Studio 正忙，请稍后关闭")
                response = await client.post(STUDIO_URL + "/api/shutdown", headers={"X-SoulMate-Control": "1"})
                if response.status_code == 409:
                    raise HTTPException(409, "Studio 正忙，请稍后关闭")
                response.raise_for_status()
                self.stopping_until = time.monotonic() + 8
                return {"state": "stopping"}
            return {"state": "ready", "url": STUDIO_URL + "/", "idle_seconds": data["idle_seconds"],
                    "busy": data["busy"]}

        self.stopping_until = 0
        if self.process is not None and self.process.poll() is not None:
            if self.deadline:
                self.failure = f"Studio 启动后退出（{self.process.returncode}），请检查 logs/studio.log"
            self.process = None
            self.deadline = 0
        if self.deadline and time.monotonic() < self.deadline:
            return {"state": "starting"}
        if self.process is not None:
            raise HTTPException(409, "Studio 进程仍在运行但未就绪，未重复启动，请检查 logs/studio.log")
        if action == "stop":
            return {"state": "stopped"}
        if action == "status":
            return {"state": "failed", "message": self.failure} if self.failure else {"state": "stopped"}

        if not health or health.get("status") not in ("ok", "ready") or health.get("ready") is False:
            raise HTTPException(409, "请先启动本机 CosyVoice 并等待合成服务就绪")
        if health.get("mode") != "runtime":
            raise HTTPException(409, "合成服务端口被其他项目占用")
        command = build_studio_command(module, runtime, idle_seconds)
        await self._verify_listener(module, studio=False)
        if not _port_free():
            raise HTTPException(409, "端口 50060 已被占用，请刷新 Studio 状态")
        launched = await asyncio.to_thread(
            launch_module, "studio", module, self.store.data_dir / "logs",
            builder=lambda *_: command, on_started=lambda proc: setattr(self, "process", proc),
        )
        self.failure = ""
        if launched["state"] != "running":
            self.failure = f"Studio 启动失败（{launched['exit_code']}），请检查 logs/studio.log"
            raise HTTPException(502, self.failure)
        self.deadline = time.monotonic() + 90
        return {"state": "starting"}
