"""Build launch commands for local downstream module projects."""

from __future__ import annotations

import ipaddress
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

DEFAULT_PORTS = {"wake": 50020, "asr": 50010, "llm": 7788, "tts": 50000}
DEFAULT_HOST = "127.0.0.1"
_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?$")


@dataclass(frozen=True, slots=True)
class LaunchSpec:
    """How to launch one local adapter kind."""

    mode: str
    marker: str
    project_hint: str
    host_supported: bool = True


LAUNCH_SPECS: dict[tuple[str, str], LaunchSpec] = {
    ("wake", "kws"): LaunchSpec(
        mode="powershell",
        marker="scripts/start-kws.ps1",
        project_hint="KWS 仓库根目录（包含 scripts/start-kws.ps1）",
    ),
    ("asr", "asr"): LaunchSpec(
        mode="powershell",
        marker="scripts/start-asr.ps1",
        project_hint="ASR 仓库根目录（包含 scripts/start-asr.ps1）",
    ),
    ("llm", "animus"): LaunchSpec(
        mode="node",
        marker="src/server.js",
        project_hint="Animus 仓库根目录（包含 src/server.js）",
    ),
    ("tts", "cosyvoice"): LaunchSpec(
        mode="powershell",
        marker="local/start-webui.ps1",
        project_hint="CosyVoice 仓库根目录（包含 local/start-webui.ps1）",
        host_supported=False,
    ),
}


class LaunchError(RuntimeError):
    """A local module process could not be started or validated."""


def launch_spec(role: str, kind: str) -> LaunchSpec | None:
    return LAUNCH_SPECS.get((role, kind))


def launch_supported(role: str, kind: str) -> bool:
    return launch_spec(role, kind) is not None


def default_launch(role: str, base_url: str | None = None) -> dict[str, Any]:
    """Return launch defaults, inferring host/port from the service base URL."""
    parsed = urlparse(str(base_url or ""))
    host = parsed.hostname or DEFAULT_HOST
    try:
        port = parsed.port
    except ValueError:
        port = None
    return {
        "project_path": "",
        "host": host or DEFAULT_HOST,
        "port": int(port or DEFAULT_PORTS.get(role, 8787)),
        "runtime_path": "",
    }


def _normalize_host(value: Any) -> str:
    text = str(value if value is not None else "").strip()
    if not text:
        raise ValueError("launch.host is required")
    try:
        ipaddress.ip_address(text)
        return text
    except ValueError:
        pass
    if len(text) <= 253 and _HOST_RE.fullmatch(text):
        return text
    raise ValueError("launch.host must be an IP address or hostname")


def _normalize_port(value: Any) -> int:
    if isinstance(value, bool) or value is None or value == "":
        raise ValueError("launch.port must be an integer")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("launch.port must be an integer") from exc
    if not number.is_integer():
        raise ValueError("launch.port must be an integer")
    port = int(number)
    if port < 1 or port > 65535:
        raise ValueError("launch.port must be between 1 and 65535")
    return port


def normalize_launch(role: str, raw: Any, base: Any = None) -> dict[str, Any]:
    """Merge and validate the per-module launch settings."""
    result = default_launch(role)
    if isinstance(base, dict):
        for key in result:
            if key in base:
                result[key] = base[key]
    result["project_path"] = str(result.get("project_path") or "").strip()
    result["runtime_path"] = str(result.get("runtime_path") or "").strip()
    result["host"] = _normalize_host(result.get("host"))
    result["port"] = _normalize_port(result.get("port"))

    if raw is None:
        return result
    if not isinstance(raw, dict):
        raise ValueError("launch must be an object")
    if "project_path" in raw:
        result["project_path"] = str(raw.get("project_path") or "").strip()
    if "runtime_path" in raw:
        result["runtime_path"] = str(raw.get("runtime_path") or "").strip()
    if "host" in raw:
        result["host"] = _normalize_host(raw.get("host"))
    if "port" in raw:
        result["port"] = _normalize_port(raw.get("port"))
    return result


@dataclass(slots=True)
class LaunchCommand:
    command: list[str]
    cwd: str
    env: dict[str, str]
    host_supported: bool = True


def _resolve_path(value: str, label: str) -> Path:
    raw = str(value or "").strip()
    if not raw:
        raise LaunchError(f"{label} is not configured")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    try:
        return path.resolve()
    except OSError:
        return path


def _resolve_project(module: dict[str, Any]) -> Path:
    launch = module.get("launch") or {}
    project = _resolve_path(str(launch.get("project_path") or ""), "Project path")
    if not project.is_dir():
        raise LaunchError(f"Project path does not exist or is not a directory: {project}")
    return project


def _find_powershell() -> str:
    for name in ("pwsh", "powershell"):
        found = shutil.which(name)
        if found:
            return found
    if os.name == "nt":
        candidate = (
            Path(os.environ.get("SystemRoot", r"C:\Windows"))
            / "System32"
            / "WindowsPowerShell"
            / "v1.0"
            / "powershell.exe"
        )
        if candidate.is_file():
            return str(candidate)
    raise LaunchError("PowerShell was not found; it is required to launch this local module")


def _find_node(runtime_path: str) -> str:
    if str(runtime_path or "").strip():
        node = _resolve_path(runtime_path, "Node.js runtime")
        if not node.is_file():
            raise LaunchError(f"Node.js runtime not found: {node}")
        return str(node)

    found = shutil.which("node")
    if found:
        return found
    if os.name == "nt":
        roots = (
            os.environ.get("ProgramFiles"),
            os.environ.get("ProgramFiles(x86)"),
            os.environ.get("LOCALAPPDATA"),
        )
        for root in roots:
            if not root:
                continue
            for candidate in (
                Path(root) / "nodejs" / "node.exe",
                Path(root) / "Programs" / "nodejs" / "node.exe",
            ):
                if candidate.is_file():
                    return str(candidate)
    raise LaunchError(
        "Node.js was not found. Install Node.js or set the runtime path to node.exe."
    )


def build_launch_command(role: str, module: dict[str, Any]) -> LaunchCommand:
    """Translate a module configuration into a concrete launch command."""
    kind = str(module.get("kind") or "")
    spec = launch_spec(role, kind)
    if spec is None:
        raise LaunchError("This module kind does not support local launching")

    project = _resolve_project(module)
    marker = project / spec.marker
    if not marker.is_file():
        raise LaunchError(f"Project path does not look like this module: missing {spec.marker}")

    launch = module.get("launch") or {}
    host = _normalize_host(launch.get("host"))
    try:
        port = _normalize_port(launch.get("port"))
    except ValueError as exc:
        raise LaunchError(str(exc)) from exc

    env = os.environ.copy()
    if spec.mode == "node":
        node = _find_node(str(launch.get("runtime_path") or ""))
        env["ANIMUS_HOST"] = host
        env["ANIMUS_PORT"] = str(port)
        command = [node, str(marker)]
        return LaunchCommand(command=command, cwd=str(project), env=env, host_supported=spec.host_supported)

    powershell = _find_powershell()
    command = [powershell, "-NoProfile"]
    if os.name == "nt":
        command += ["-ExecutionPolicy", "Bypass"]
    command += ["-File", str(marker)]
    if role == "wake":
        command += ["-HostAddress", host, "-Port", str(port), "-NoBrowser"]
    elif role == "asr":
        command += ["-HostAddress", host, "-Port", str(port)]
    elif role == "tts":
        command += ["-Port", str(port)]
    else:
        raise LaunchError("No launch recipe was found for this module")
    return LaunchCommand(command=command, cwd=str(project), env=env, host_supported=spec.host_supported)


def _decode_output(raw: bytes) -> str:
    for encoding in ("utf-8", "mbcs" if os.name == "nt" else "utf-8"):
        try:
            return raw.decode(encoding).rstrip("\r\n")
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace").rstrip("\r\n")


def _read_log_tail(path: Path, limit: int = 20) -> list[str]:
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 64 * 1024))
            data = handle.read()
    except OSError:
        return []
    lines = data.splitlines()[-limit:]
    return [_decode_output(line) for line in lines if line.strip()]


def _reap(process: subprocess.Popen[bytes]) -> None:
    """Reap an independently launched process without owning its lifetime."""
    try:
        process.wait()
    except Exception:  # noqa: BLE001 - best-effort reaping only
        pass


def launch_module(
    role: str,
    module: dict[str, Any],
    log_dir: str | os.PathLike[str],
    *,
    builder=build_launch_command,
    settle_seconds: float = 0.25,
) -> dict[str, Any]:
    """Start a downstream project as an independent, detached process.

    Output is redirected to a log file; the process is not owned by SoulMate's
    lifecycle, so stopping or restarting SoulMate does not stop the module.
    """
    launch = builder(role, module)
    log_path = Path(log_dir) / f"{role}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    started_at = datetime.now().astimezone().isoformat(timespec="seconds")
    command_text = (
        subprocess.list2cmdline(launch.command)
        if os.name == "nt"
        else " ".join(launch.command)
    )
    header = f"# SoulMate launch {role} at {started_at}\n# {command_text}\n"
    kwargs: dict[str, Any] = {
        "cwd": launch.cwd,
        "env": launch.env,
        "stdin": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        # DETACHED_PROCESS makes Windows PowerShell 5.1 exit immediately, so use
        # a hidden console plus a new process group instead. Try to break away from
        # a containing job object so a managed parent can't take the module down.
        base_flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) | int(
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
        breakaway = int(getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0))
        flag_attempts = [base_flags | breakaway, base_flags] if breakaway else [base_flags]
    else:
        kwargs["start_new_session"] = True
        flag_attempts = [0]
    process: subprocess.Popen[bytes] | None = None
    last_error: OSError | None = None
    try:
        with log_path.open("wb") as log_file:
            log_file.write(header.encode("utf-8"))
            log_file.flush()
            for flags in flag_attempts:
                spawn_kwargs = dict(kwargs)
                if os.name == "nt":
                    spawn_kwargs["creationflags"] = flags
                try:
                    process = subprocess.Popen(
                        launch.command,
                        stdout=log_file,
                        stderr=subprocess.STDOUT,
                        **spawn_kwargs,
                    )
                    break
                except OSError as exc:
                    last_error = exc
    except OSError as exc:
        raise LaunchError(f"Could not write the launch log: {exc}") from exc
    if process is None:
        raise LaunchError(f"Could not start the module process: {last_error}")

    if settle_seconds > 0:
        time.sleep(settle_seconds)
    exit_code = process.poll()
    if exit_code is None:
        threading.Thread(
            target=_reap,
            args=(process,),
            name=f"soulmate-reap-{role}",
            daemon=True,
        ).start()
    return {
        "role": role,
        "pid": process.pid,
        "state": "running" if exit_code is None else "exited",
        "exit_code": exit_code,
        "started_at": started_at,
        "log_path": str(log_path),
        "command": launch.command,
        "log": _read_log_tail(log_path),
        "host_supported": launch.host_supported,
        "detached": True,
    }

