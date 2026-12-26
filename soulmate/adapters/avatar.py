"""Avatar display kernel adapter (browser-rendered Live2D)."""

from __future__ import annotations

import ipaddress
import time
from typing import Any
from urllib.parse import urlsplit

from .base import AdapterError, BaseAdapter, HealthResult, OptionField, _short


class AvatarAdapter(BaseAdapter):
    role = "avatar"
    kind = "avatar"
    label = "Avatar 虚拟形象 / PenguinDIY"
    description = "Browser-rendered Live2D avatar kernel with HTTP + SSE control API."
    default_base_url = "http://127.0.0.1:50030"
    supports_remote = True
    supports_avatar_control = True

    @classmethod
    def option_fields(cls) -> list[OptionField]:
        return [
            OptionField(
                "timeout_seconds",
                "Command timeout (s)",
                "number",
                30.0,
                min=1.0,
                max=120.0,
                step=1.0,
                help="How long to wait for the browser renderer to acknowledge a command.",
            ),
        ]

    async def health(self) -> HealthResult:
        started = time.perf_counter()
        try:
            data = await self._get_json("/api/health", timeout=2.0)
            if isinstance(data, dict) and data.get("ok") is False:
                return self._health(False, "error", _short(data.get("error") or "Avatar is not healthy"), {}, started)
            info: dict[str, Any] = {}
            if isinstance(data, dict):
                keys = ("name", "version", "model", "clients", "ready_clients", "phase", "visible", "uptime_sec",
                        "display_mode", "web_ready", "desktop_ready")
                info = {key: data.get(key) for key in keys if key in data}
            return self._health(True, "ready", "", info, started)
        except Exception as exc:  # noqa: BLE001 - health checks must never raise
            return self._health(False, "offline", _short(str(exc)), {}, started)

    async def select_display(self, mode: str, info: dict[str, Any], *, standby: bool = False) -> dict[str, Any]:
        """Only a loopback service may be asked to control the desktop."""
        host = urlsplit(self.base_url).hostname
        try:
            local = ipaddress.ip_address(host).is_loopback
        except ValueError:
            local = host == "localhost"
        if mode == "web" and info.get("display_mode", "web") == "web":
            # Legacy and remote services can be viewed without a control API.
            if not local or "display_mode" not in info:
                return info
            if not standby and (not info.get("web_ready") or info.get("visible") is not False):
                return info
        if (not standby and mode == "desktop" and local and info.get("display_mode") == "desktop"
                and info.get("desktop_ready") is True and info.get("visible") is not False):
            return info
        if not local:
            raise AdapterError("切换桌面形象需要本机回环地址，请使用 127.0.0.1 或 localhost")
        if "display_mode" not in info:
            raise AdapterError("此版本 Avatar 不支持桌面模式，请升级 Avatar")
        response = await self._request(
            "POST", "/api/display", headers={"X-Avatar-Control": "1"},
            json={"mode": mode, "standby": standby}, timeout=20.0,
        )
        try:
            result = response.json()
        except ValueError as exc:
            raise AdapterError("Avatar 显示接口未返回 JSON") from exc
        if (response.status_code != 200 or not isinstance(result, dict) or result.get("ok") is not True
                or result.get("display_mode") != mode or result.get("desktop_ready") is not (mode == "desktop")
                or type(result.get("web_ready")) is not int or result["web_ready"] < 0):
            raise AdapterError("Avatar 未确认显示模式或显示端尚未就绪")
        return result

    async def state(self) -> dict[str, Any]:
        data = await self._get_json("/api/state", timeout=4.0)
        if not isinstance(data, dict):
            raise AdapterError("Avatar returned unexpected state data")
        return data

    async def capabilities(self) -> dict[str, Any]:
        data = await self._get_json("/api/capabilities", timeout=4.0)
        if not isinstance(data, dict):
            raise AdapterError("Avatar returned unexpected capability data")
        return data

    async def display_ready(self) -> bool:
        """True when at least one browser renderer has loaded its model and accepted commands."""
        try:
            state = await self.state()
        except AdapterError:
            return False
        try:
            return int(state.get("ready_clients") or 0) > 0
        except (TypeError, ValueError):
            return False

    async def command(
        self,
        payload: dict[str, Any],
        *,
        wait: bool = False,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Send one kernel command; with wait=True returns after the renderer acks it."""
        wait_seconds = float(timeout if timeout is not None else self.options.get("timeout_seconds") or 30.0)
        wait_seconds = max(1.0, min(wait_seconds, 3600.0))
        params: dict[str, str] = {}
        if wait:
            params["wait"] = "1"
            params["timeout"] = str(int(wait_seconds * 1000))
        response = await self._request(
            "POST",
            "/api/command",
            json=payload,
            params=params or None,
            timeout=wait_seconds + 10.0,
        )
        try:
            data = response.json()
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {"result": data}
        result = dict(data)
        result.setdefault("action", str(payload.get("type") or ""))
        return result

    async def remote_state(self) -> dict[str, Any]:
        health = await self.health()
        result: dict[str, Any] = {
            "capabilities": {"display": True, "actions": True, "enter": True, "leave": True, "stop": True},
            "health": health.as_dict(),
            "state": {},
            "actions": [],
            "model": health.info.get("model", "") if isinstance(health.info, dict) else "",
            "clients": 0,
            "ready_clients": 0,
            "phase": "hidden",
            "visible": False,
            "errors": [],
        }
        if not health.ok:
            return result
        try:
            state = await self.state()
            result["state"] = state
            result["clients"] = int(state.get("clients") or 0)
            result["ready_clients"] = int(state.get("ready_clients") or 0)
            result["phase"] = str(state.get("phase") or "hidden")
            result["visible"] = bool(state.get("visible"))
            model_name = str(state.get("model") or "")
            if model_name:
                result["model"] = model_name
        except (AdapterError, TypeError, ValueError) as exc:
            result["errors"].append(f"state: {exc}")
        try:
            capabilities = await self.capabilities()
            actions = capabilities.get("actions") if isinstance(capabilities, dict) else None
            if isinstance(actions, list):
                result["actions"] = [
                    action for action in actions if isinstance(action, dict) and action.get("name")
                ]
            result["speech_bubble"] = bool((capabilities or {}).get("speechBubble"))
            result["default_expression"] = str((capabilities or {}).get("defaultExpression") or "")
        except AdapterError as exc:
            result["errors"].append(f"capabilities: {exc}")
        return result

    async def remote_action(self, payload: dict[str, Any]) -> dict[str, Any]:
        action = str(payload.get("action") or "")
        if action == "enter":
            result = await self.command(
                {"type": "enter", "force": payload.get("force", True) is not False},
                wait=True,
            )
        elif action == "leave":
            result = await self.command({"type": "leave"}, wait=True)
        elif action == "stop":
            result = await self.command({"type": "stop"}, wait=False)
        elif action == "action":
            name = str(payload.get("name") or "").strip()
            if not name:
                raise ValueError("Avatar action requires a name")
            result = await self.command({"type": "action", "name": name}, wait=False)
        else:
            raise ValueError("Unsupported Avatar action")
        result["action"] = action
        return result
