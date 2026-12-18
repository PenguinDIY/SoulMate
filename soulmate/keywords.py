"""Synchronise SoulMate's wake-word list into a local KWS project."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

from .launcher import _decode_output, _find_powershell

_UNSUPPORTED_KEYWORD_CHARS = ("@", "#", ":")


class KeywordSyncError(RuntimeError):
    """The KWS keyword files could not be validated, generated or restored."""


def _project_dir(module: dict[str, Any]) -> Path:
    launch = module.get("launch") or {}
    raw = str(launch.get("project_path") or "").strip()
    if not raw:
        raise KeywordSyncError("KWS project path is not configured")
    project = Path(raw).expanduser()
    if not project.is_absolute():
        project = Path.cwd() / project
    try:
        project = project.resolve()
    except OSError:
        pass
    if not project.is_dir():
        raise KeywordSyncError(f"KWS project path does not exist: {project}")
    return project


def keyword_lines(words: list[str]) -> str:
    lines: list[str] = []
    for value in words:
        word = str(value).strip()
        if not word:
            continue
        if any(char in word for char in _UNSUPPORTED_KEYWORD_CHARS) or "\n" in word:
            raise KeywordSyncError(
                f"Wake word contains characters KWS cannot parse: {word}"
            )
        lines.append(f"{word} @{word}")
    if not lines:
        raise KeywordSyncError("Wake word list is empty")
    return "\n".join(lines) + "\n"


def _write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".soulmate.tmp")
    temp.write_bytes(data)
    temp.replace(path)


def _restore(path: Path, previous: bytes | None) -> None:
    try:
        if previous is None:
            path.unlink(missing_ok=True)
        else:
            _write_bytes(path, previous)
    except OSError:
        pass


def _run_build(script: Path, project: Path) -> str:
    try:
        powershell = _find_powershell()
    except Exception as exc:  # noqa: BLE001
        raise KeywordSyncError(f"PowerShell is not available: {exc}") from exc
    command = [powershell, "-NoProfile"]
    if os.name == "nt":
        command += ["-ExecutionPolicy", "Bypass"]
    command += ["-File", str(script)]
    try:
        completed = subprocess.run(
            command,
            cwd=str(project),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=90,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise KeywordSyncError(f"Could not run build-keywords.ps1: {exc}") from exc
    output = _decode_output(completed.stdout or b"")
    if completed.returncode != 0:
        detail = output.splitlines()[-1] if output else f"exit code {completed.returncode}"
        raise KeywordSyncError(f"build-keywords.ps1 failed: {detail}")
    return output


def sync_kws_keywords(module: dict[str, Any], words: list[str]) -> dict[str, Any]:
    """Rewrite keywords_raw.txt, rebuild keywords.txt and return a summary.

    Both files are restored if keyword generation fails, so a bad build does
    not leave the KWS project with a partially applied lexicon.
    """
    project = _project_dir(module)
    raw_file = project / "config" / "keywords_raw.txt"
    script = project / "scripts" / "build-keywords.ps1"
    generated = project / "config" / "keywords.txt"
    if not script.is_file():
        raise KeywordSyncError(f"build-keywords.ps1 not found under {project}")
    if not generated.parent.is_dir():
        raise KeywordSyncError(f"KWS config directory not found under {project}")

    text = keyword_lines(words)
    previous_raw = raw_file.read_bytes() if raw_file.is_file() else None
    previous_generated = generated.read_bytes() if generated.is_file() else None
    try:
        _write_bytes(raw_file, text.encode("utf-8"))
        output = _run_build(script, project)
        if not generated.is_file() or generated.stat().st_size == 0:
            raise KeywordSyncError("build-keywords.ps1 did not produce keywords.txt")
    except Exception:
        _restore(raw_file, previous_raw)
        _restore(generated, previous_generated)
        raise

    return {
        "project_path": str(project),
        "raw_file": str(raw_file),
        "keywords_file": str(generated),
        "wake_words": [str(word).strip() for word in words if str(word).strip()],
        "output": "\n".join(output.splitlines()[-12:]) if output else "",
    }
