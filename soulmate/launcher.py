"""Build launch commands for local downstream module projects."""

from __future__ import annotations

import ipaddress
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

DEFAULT_PORTS = {"wake": 50020, "asr": 50010, "llm": 50040, "tts": 50000, "avatar": 50030}
DEFAULT_HOST = "127.0.0.1"
_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?$")


@dataclass(frozen=True, slots=True)
class LaunchSpec:
    """How to launch one local adapter kind."""

    mode: str
    marker: str
    project_hint: str
    host_supported: bool = True
    process_pattern: str = ""

    def matches(self, value: str) -> bool:
        return bool(self.process_pattern) and re.search(self.process_pattern, value) is not None


LAUNCH_SPECS: dict[tuple[str, str], LaunchSpec] = {
    ("wake", "kws"): LaunchSpec(
        mode="powershell",
        marker="scripts/start-kws.ps1",
        project_hint="KWS 仓库根目录（包含 scripts/start-kws.ps1）",
        process_pattern=r"kws\.server",
    ),
    ("asr", "asr"): LaunchSpec(
        mode="powershell",
        marker="scripts/start-asr.ps1",
        project_hint="ASR 仓库根目录（包含 scripts/start-asr.ps1）",
        process_pattern=r"app\.server",
    ),
    ("llm", "animus"): LaunchSpec(
        mode="node",
        marker="src/server.js",
        project_hint="Animus 仓库根目录（包含 src/server.js）",
        process_pattern=r"src[\\/]server\.js",
    ),
    ("tts", "cosyvoice"): LaunchSpec(
        mode="powershell",
        marker="local/start-runtime.ps1",
        project_hint="CosyVoice 仓库根目录（local/start-runtime.ps1，旧版 start-webui.ps1）",
        host_supported=False,
        process_pattern=r'''(?:^|[\s"'\\/])(?:local[\\/]runtime|webui)\.py(?=[\s"']|$)''',
    ),
    ("avatar", "avatar"): LaunchSpec(
        mode="node",
        marker="src/server.js",
        project_hint="Avatar 仓库根目录（包含 src/server.js）",
        process_pattern=r"src[\\/]server\.js",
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
        "port": int(port or DEFAULT_PORTS.get(role, 50050)),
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


def _powershell_script(marker: Path) -> list[str]:
    command = [_find_powershell(), "-NoProfile"]
    if os.name == "nt":
        command += ["-ExecutionPolicy", "Bypass"]
    return command + ["-File", str(marker)]


STUDIO_PORT = 50060


def build_studio_command(module: dict[str, Any], runtime_url: str, idle_seconds: int) -> LaunchCommand:
    project = _resolve_project(module)
    marker = project / "local/start-studio.ps1"
    if not marker.is_file() or not marker.resolve().is_relative_to(project):
        raise LaunchError("请在已保存的 CosyVoice 项目中检查 local/start-studio.ps1")
    command = _powershell_script(marker) + [
        "-Port", str(STUDIO_PORT), "-RuntimeUrl", runtime_url, "-IdleSeconds", str(idle_seconds),
    ]
    return LaunchCommand(command, str(project), os.environ.copy(), host_supported=False)


def build_launch_command(role: str, module: dict[str, Any]) -> LaunchCommand:
    """Translate a module configuration into a concrete launch command."""
    kind = str(module.get("kind") or "")
    spec = launch_spec(role, kind)
    if spec is None:
        raise LaunchError("This module kind does not support local launching")

    project = _resolve_project(module)
    marker = project / spec.marker
    if role == "tts" and not marker.exists():
        # Only old projects use Full; a broken Runtime must not silently start Full.
        marker = project / "local/start-webui.ps1"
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
        env_prefix = {"llm": "ANIMUS", "avatar": "AVATAR"}.get(role)
        if not env_prefix:
            raise LaunchError("No Node launch recipe was found for this module")
        env[f"{env_prefix}_HOST"] = host
        env[f"{env_prefix}_PORT"] = str(port)
        command = [node, str(marker)]
        return LaunchCommand(command=command, cwd=str(project), env=env, host_supported=spec.host_supported)

    command = _powershell_script(marker)
    if role == "wake":
        command += ["-HostAddress", host, "-Port", str(port), "-NoBrowser"]
    elif role == "asr":
        backend = (module.get("options") or {}).get("backend")
        if backend:
            env["ASR_BACKEND"] = backend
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


def _run_output(command: list[str], timeout: float = 10.0) -> tuple[int, str]:
    try:
        completed = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LaunchError(f"Could not run {command[0]}: {exc}") from exc
    return completed.returncode, _decode_output(completed.stdout or b"")


def _ps_literal(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def cosyvoice_process_pattern(project_path: str, *, studio: bool = False) -> str:
    """Anchor absolute entry points to the saved checkout, not just its Python executable."""
    if not project_path:
        if studio:
            raise LaunchError("请先保存本机 CosyVoice 项目路径")
        return LAUNCH_SPECS["tts", "cosyvoice"].process_pattern
    project = _resolve_path(project_path, "Project path")
    root = re.escape(project.as_posix().rstrip("/")).replace("/", r"[\\/]")
    entry = r"local[\\/]studio" if studio else r"(?:local[\\/]runtime|webui)"
    return rf'''(?:^|[\s"']){root}[\\/]{entry}\.py(?=[\s"']|$)'''


def find_service_processes(
    port: int, pattern: str, project_path: str = "", *, listeners_only: bool = False
) -> list[int]:
    """Find local service processes listening on *port* or bound to it.

    Candidates are restricted to Python/Node processes whose command line
    matches *pattern* (or contains *project_path*) so a misconfigured port does
    not stop an unrelated service. Additional processes with the same
    ``--port`` argument are included for duplicate/stale instances.
    """
    port = int(port)
    if port < 1 or port > 65535:
        raise LaunchError("Port must be between 1 and 65535")
    if not pattern:
        raise LaunchError("A process command-line pattern is required")
    project = str(project_path or "").strip()
    pids: set[int] = set()
    if os.name == "nt":
        powershell = _find_powershell()
        script = (
            "$pids = @(); "
            f"$pattern = {_ps_literal(pattern)}; "
            f"$project = {_ps_literal(project)}; "
            f"$listeners = Get-NetTCPConnection -LocalPort {port} -State Listen "
            "-ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique; "
            "foreach ($pidValue in $listeners) { "
            "$proc = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $pidValue) "
            "-ErrorAction SilentlyContinue; "
            "if ($proc -and $proc.Name -match 'python|node' -and "
            "($proc.CommandLine -match $pattern -or ($project -and $proc.CommandLine -like ('*' + $project + '*')))) "
            "{ $pids += [int]$pidValue } }; "
        )
        if not listeners_only:
            script += (
                "$owned = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { "
                "$_.Name -match 'python|node' -and "
                "($_.CommandLine -match $pattern -or ($project -and $_.CommandLine -like ('*' + $project + '*'))) -and "
                f"$_.CommandLine -match '(^|\\s)--port\\s+{port}(\\s|$)' }}; "
                "foreach ($proc in $owned) { $pids += [int]$proc.ProcessId }; "
            )
        script += "$pids | Sort-Object -Unique"
        _, output = _run_output([powershell, "-NoProfile", "-Command", script])
        return _parse_pids(output)
    candidates: list[str] = []
    if shutil.which("lsof"):
        _, output = _run_output(
            ["lsof", "-ti", f"tcp:{port}", "-sTCP:LISTEN"], timeout=6.0
        )
        candidates.extend(line.strip() for line in output.splitlines() if line.strip())
    args_map: dict[int, str] = {}
    comm_map: dict[int, str] = {}
    if shutil.which("ps"):
        _, output = _run_output(["ps", "-eo", "pid=,comm=,args="], timeout=6.0)
        for line in output.splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) != 3 or not parts[0].isdigit():
                continue
            pid = int(parts[0])
            comm = parts[1].lower()
            comm_map[pid] = comm
            args_map[pid] = parts[2]
            if "python" not in comm and "node" not in comm:
                continue
            matches = re.search(pattern, parts[2]) is not None or (
                bool(project) and project in parts[2]
            )
            if not listeners_only and matches and re.search(rf"(^|\s)--port\s+{port}(\s|$)", parts[2]):
                pids.add(pid)
    for value in candidates:
        if not value.isdigit():
            continue
        pid = int(value)
        comm = comm_map.get(pid, "")
        args = args_map.get(pid, "")
        if "python" not in comm and "node" not in comm:
            continue
        if re.search(pattern, args) is not None or (project and project in args):
            pids.add(pid)
    return sorted(pids)


def find_kws_processes(port: int) -> list[int]:
    """Find local KWS service processes for the wake-word sync action."""
    return find_service_processes(port, r"kws\.server")


def _parse_pids(output: str) -> list[int]:
    pids: set[int] = set()
    for line in output.splitlines():
        value = line.strip()
        if value.isdigit():
            pids.add(int(value))
    return sorted(pids)


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        # os.kill(pid, 0) on Windows is not a liveness check (it sends
        # CTRL_C_EVENT), so query the process handle through Win32 instead.
        import ctypes
        from ctypes import wintypes

        process_query_limited_information = 0x1000
        still_active = 259
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(process_query_limited_information, False, int(pid))
        if not handle:
            # Access denied still means the process exists.
            return ctypes.get_last_error() == 5
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def stop_local_processes(pids: list[int], timeout: float = 5.0) -> list[int]:
    """Force-stop local processes; return PIDs that are still alive."""
    unique = sorted({int(pid) for pid in pids if int(pid) > 0})
    if not unique:
        return []
    if os.name == "nt":
        for pid in unique:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=8.0,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
    else:
        for pid in unique:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        remaining = [pid for pid in unique if _pid_alive(pid)]
        if not remaining:
            return []
        time.sleep(0.1)
    if os.name != "nt":
        for pid in unique:
            if _pid_alive(pid):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        time.sleep(0.1)
    return [pid for pid in unique if _pid_alive(pid)]


def launch_module(
    role: str,
    module: dict[str, Any],
    log_dir: str | os.PathLike[str],
    *,
    builder=build_launch_command,
    settle_seconds: float = 0.25,
    on_started=None,
) -> dict[str, Any]:
    """Start a downstream project as an independent, detached process.

    Output is redirected to a log file. A caller may retain the live launcher
    handle for opt-in shutdown; do not infer ownership from the listening port.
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
        if on_started is not None:
            on_started(process)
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

