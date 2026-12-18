"""Play synthesized WAV files on the local machine (server-side output)."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path


class PlaybackError(RuntimeError):
    """The local machine has no usable audio output command."""


def _posix_player() -> list[str] | None:
    for name, extra in (
        ("aplay", ["-q"]),
        ("paplay", []),
        ("afplay", []),
        ("ffplay", ["-nodisp", "-autoexit", "-loglevel", "quiet"]),
    ):
        executable = shutil.which(name)
        if executable:
            return [executable, *extra]
    return None


def play_wav_file(path: str | os.PathLike[str], *, wait: bool = True) -> None:
    """Play a WAV file through the operating system's audio output.

    On Windows this uses ``winsound`` from the standard library. On other
    platforms it calls the first available command-line player. Raising
    :class:`PlaybackError` lets the caller fall back to browser playback.
    """
    target = Path(path)
    if not target.is_file():
        raise PlaybackError(f"Audio file not found: {target}")
    if os.name == "nt":
        try:
            import winsound
        except Exception as exc:  # noqa: BLE001
            raise PlaybackError(f"winsound is not available: {exc}") from exc
        flags = winsound.SND_FILENAME | winsound.SND_NODEFAULT
        if not wait:
            flags |= winsound.SND_ASYNC
        try:
            winsound.PlaySound(str(target), flags)
        except Exception as exc:  # noqa: BLE001
            raise PlaybackError(f"Could not play audio locally: {exc}") from exc
        return
    player = _posix_player()
    if player is None:
        raise PlaybackError("No local audio player was found (aplay/paplay/afplay/ffplay)")
    command = [*player, str(target)]
    try:
        if wait:
            subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=120,
                check=False,
            )
        else:
            subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PlaybackError(f"Could not play audio locally: {exc}") from exc
