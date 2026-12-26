"""Local service ownership and serialized, optional GPU residency changes."""
from __future__ import annotations

import asyncio
import logging
import os
import signal
from typing import Any
from urllib.parse import urlsplit

from .adapters.base import AdapterError
from .launcher import stop_local_processes

logger = logging.getLogger(__name__)
VOICE_ROLES = ("asr", "tts")
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def exit_action(pipeline: dict, role: str) -> str:
    mode = pipeline["residency"]
    if mode == "custom":
        return pipeline["exit_actions"][role]
    if mode == "eco":
        if role in VOICE_ROLES:
            return "offload"
        return "stop" if role in ("wake", "avatar") else "keep"
    return mode


def _stop_owned(process) -> None:
    # Only the Popen object we actually started, never all processes matching
    # a port. Windows launchers own a child tree; POSIX uses start_new_session.
    if process.poll() is not None:
        return
    if os.name == "nt":
        if stop_local_processes([process.pid]):
            raise RuntimeError(f"服务进程 {process.pid} 未退出")
    else:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=5)


class ResourceManager:
    def __init__(self, manager):
        self.manager = manager
        self.lock = asyncio.Lock()
        self.owned: dict[str, Any] = {}
        self.guard_task: asyncio.Task | None = None
        self.held_url: str | None = None

    def remember(self, role, process):
        self.owned[role] = process

    def local(self, role):
        cfg = self.manager._config["modules"][role]
        return (cfg["enabled"] and cfg["kind"] == ("asr" if role == "asr" else "cosyvoice")
                and urlsplit(cfg["base_url"]).hostname in LOCAL_HOSTS)

    async def status(self, role):
        if not self.local(role):
            return None
        health = await self.manager.adapter(role).health()
        off = health.info.get("offload") if health.ok else None
        return off if isinstance(off, dict) and off.get("enabled", True) else None

    async def _move(self, role, action, *, hold=False, release_guard=False):
        off = await self.status(role)
        if off is None:
            return {"role": role, "skipped": True, "message": "未启用或无可搬运的本机模型"}
        if off.get("active_requests") or off.get("state") in ("loading", "offloading"):
            raise AdapterError("模型正在使用，请稍后再试")
        if role == "asr" and off.get("paused") and action == "offload" and not release_guard:
            return {"role": role, "ok": True, "changed": False, "message": "游戏保护中，保持暂停"}
        if action == "load" and role == "tts" and off.get("paused"):
            raise AdapterError("游戏保护期间不加载语音模型")
        if role == "asr" and action == "load" and self.manager._config["pipeline"]["asr_game_guard"]:
            if (await self.status("tts") or {}).get("paused"):
                raise AdapterError("游戏保护期间不加载识别模型")
        result = await self.manager.adapter(role).remote_action({"action": action, "hold": hold, "wait": False})
        return {"role": role, "ok": True, "changed": bool(result.get("changed"))}

    async def move(self, roles, action):
        if action not in ("load", "offload") or not roles or any(r not in VOICE_ROLES for r in roles):
            raise ValueError("无效的语音显存操作")
        results = []
        async with self.lock:
            for role in roles:
                try:
                    results.append(await self._move(role, action))
                except Exception as exc:
                    results.append({"role": role, "ok": False, "message": str(exc)})
        return results

    async def sync_game_guard(self):
        async with self.lock:
            guard = await self.status("tts")
            if not guard or not self.local("asr"):
                return
            url = self.manager.adapter("asr").base_url
            if guard.get("paused") and self.held_url is None:
                off = await self.status("asr")
                # Never restore a manually offloaded or previously paused model.
                if off and off.get("loaded") and not off.get("paused"):
                    result = await self._move("asr", "offload", hold=True)
                    if result.get("changed"):
                        self.held_url = url
            elif not guard.get("paused") and self.held_url == url:
                result = await self._move("asr", "load")
                if result.get("ok"):
                    self.held_url = None

    async def _guard(self):
        while True:
            try:
                await self.sync_game_guard()
            except Exception as exc:
                logger.debug("Game protection: %s", exc)
            await asyncio.sleep(3)

    def start_guard(self):
        if self.manager._config["pipeline"]["asr_game_guard"] and self.guard_task is None:
            self.guard_task = asyncio.create_task(self._guard(), name="asr-game-guard")

    async def stop_guard(self):
        # Finish any in-flight hold request before stopping the poller; cancelling
        # it midway could leave the service paused without recording ownership.
        async with self.lock:
            if self.guard_task is not None:
                self.guard_task.cancel()
                await asyncio.gather(self.guard_task, return_exceptions=True)
                self.guard_task = None
            if self.held_url and self.held_url == self.manager.adapter("asr").base_url:
                try:
                    await self._move("asr", "offload", release_guard=True)
                except Exception as exc:
                    logger.warning("Unable to release ASR hold: %s", exc)
                self.held_url = None

    async def resume(self, rows):
        policy = self.manager._config["pipeline"]
        reused = {row["role"] for row in rows if row.get("state") == "already_running"}
        roles = [r for r in ("tts", "asr") if r in reused and exit_action(policy, r) == "offload"]
        if roles:
            for row in await self.move(roles, "load"):
                if row.get("ok") is False:
                    logger.warning("Restore %s: %s", row["role"], row["message"])

    async def shutdown(self):
        await self.stop_guard()
        policy = self.manager._config["pipeline"]
        for role in ("wake", "avatar", "asr", "tts", "llm"):
            action = exit_action(policy, role)
            try:
                if action == "stop" and role in self.owned:
                    await asyncio.to_thread(_stop_owned, self.owned.pop(role))
                elif action == "offload":
                    result, = await self.move([role], "offload")
                    if result.get("ok") is False:
                        logger.warning("Offload %s: %s", role, result["message"])
            except Exception:
                logger.exception("Shutdown policy failed for %s", role)
