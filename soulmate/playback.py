"""Play synthesized WAV files on the local machine (server-side output)."""

from __future__ import annotations

import ctypes
import os
import queue
import shutil
import subprocess
import threading
import time
from pathlib import Path


class PlaybackError(RuntimeError):
    """The local machine has no usable audio output command."""


_STREAM_SENTINEL = object()
_WHDR_DONE = 0x00000001
_WAVE_MAPPER = 0xFFFFFFFF
_WAVE_FORMAT_PCM = 1
_WAVE_MAX_INFLIGHT = 8


class _WAVEFORMATEX(ctypes.Structure):
    _fields_ = [
        ("wFormatTag", ctypes.c_ushort),
        ("nChannels", ctypes.c_ushort),
        ("nSamplesPerSec", ctypes.c_uint),
        ("nAvgBytesPerSec", ctypes.c_uint),
        ("nBlockAlign", ctypes.c_ushort),
        ("wBitsPerSample", ctypes.c_ushort),
        ("cbSize", ctypes.c_ushort),
    ]


class _WAVEHDR(ctypes.Structure):
    _fields_ = [
        ("lpData", ctypes.c_void_p),
        ("dwBufferLength", ctypes.c_uint),
        ("dwBytesRecorded", ctypes.c_uint),
        ("dwUser", ctypes.c_size_t),
        ("dwFlags", ctypes.c_uint),
        ("dwLoops", ctypes.c_uint),
        ("lpNext", ctypes.c_void_p),
        ("reserved", ctypes.c_size_t),
    ]


_WINMM: dict | None | bool = None


def _winmm():
    """Load winmm waveOut bindings lazily (Windows only)."""
    global _WINMM
    if _WINMM is not None:
        return _WINMM
    if os.name != "nt":
        _WINMM = False
        return _WINMM
    dll = ctypes.WinDLL("winmm", use_last_error=True)
    dll.waveOutOpen.argtypes = [
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_uint,
        ctypes.POINTER(_WAVEFORMATEX),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint,
    ]
    dll.waveOutOpen.restype = ctypes.c_uint
    for name in (
        "waveOutPrepareHeader",
        "waveOutUnprepareHeader",
        "waveOutWrite",
    ):
        func = getattr(dll, name)
        func.argtypes = [ctypes.c_void_p, ctypes.POINTER(_WAVEHDR), ctypes.c_uint]
        func.restype = ctypes.c_uint
    for name in ("waveOutReset", "waveOutClose"):
        func = getattr(dll, name)
        func.argtypes = [ctypes.c_void_p]
        func.restype = ctypes.c_uint
    dll.waveOutGetNumDevs.argtypes = []
    dll.waveOutGetNumDevs.restype = ctypes.c_uint
    dll.waveOutGetErrorTextW.argtypes = [ctypes.c_uint, ctypes.c_wchar_p, ctypes.c_uint]
    dll.waveOutGetErrorTextW.restype = ctypes.c_uint
    _WINMM = {"dll": dll}
    return _WINMM


def _waveout_error(dll, code: int) -> str:
    if not code:
        return ""
    buffer = ctypes.create_unicode_buffer(256)
    try:
        dll.waveOutGetErrorTextW(int(code), buffer, len(buffer))
    except Exception:  # noqa: BLE001
        pass
    return buffer.value or f"waveOut error {code}"


class _WaveOutPlayer:
    """Stream raw PCM to the Windows system audio device via waveOut."""

    def __init__(self, sample_rate: int, channels: int = 1, sample_width: int = 2):
        win = _winmm()
        if not win:
            raise PlaybackError("Windows waveOut 不可用")
        dll = win["dll"]
        if dll.waveOutGetNumDevs() == 0:
            raise PlaybackError("系统没有可用的音频输出设备")
        self._dll = dll
        self._handle = ctypes.c_void_p()
        fmt = _WAVEFORMATEX()
        fmt.wFormatTag = _WAVE_FORMAT_PCM
        fmt.nChannels = int(channels)
        fmt.nSamplesPerSec = int(sample_rate)
        fmt.wBitsPerSample = int(sample_width) * 8
        fmt.nBlockAlign = int(channels) * int(sample_width)
        fmt.nAvgBytesPerSec = fmt.nSamplesPerSec * fmt.nBlockAlign
        fmt.cbSize = 0
        self._format = fmt
        code = dll.waveOutOpen(
            ctypes.byref(self._handle),
            _WAVE_MAPPER,
            ctypes.byref(fmt),
            None,
            None,
            0,
        )
        if code:
            raise PlaybackError("无法打开系统音频输出：" + _waveout_error(dll, code))
        self._queue: queue.Queue = queue.Queue()
        self._inflight: list[tuple[_WAVEHDR, ctypes.Array]] = []
        self._error: Exception | None = None
        self._closed = False
        self._aborting = False
        self._lock = threading.Lock()
        self._thread = threading.Thread(
            target=self._run, name="soulmate-waveout", daemon=True
        )
        self._thread.start()

    def _unprepare(self, header: _WAVEHDR) -> None:
        try:
            self._dll.waveOutUnprepareHeader(
                self._handle, ctypes.byref(header), ctypes.sizeof(_WAVEHDR)
            )
        except Exception:  # noqa: BLE001
            pass

    def _reap(self) -> bool:
        """Remove one finished buffer; return whether one was removed."""
        if self._inflight and (self._inflight[0][0].dwFlags & _WHDR_DONE):
            header, _buffer = self._inflight.pop(0)
            self._unprepare(header)
            return True
        return False

    def _wait_slot(self) -> None:
        while len(self._inflight) >= _WAVE_MAX_INFLIGHT:
            if not self._reap():
                time.sleep(0.002)

    def _write(self, data: bytes) -> None:
        buffer = ctypes.create_string_buffer(data, len(data))
        header = _WAVEHDR()
        header.lpData = ctypes.cast(buffer, ctypes.c_void_p)
        header.dwBufferLength = len(data)
        code = self._dll.waveOutPrepareHeader(
            self._handle, ctypes.byref(header), ctypes.sizeof(_WAVEHDR)
        )
        if code:
            raise PlaybackError("准备音频缓冲区失败：" + _waveout_error(self._dll, code))
        code = self._dll.waveOutWrite(
            self._handle, ctypes.byref(header), ctypes.sizeof(_WAVEHDR)
        )
        if code:
            self._unprepare(header)
            raise PlaybackError("写入音频缓冲区失败：" + _waveout_error(self._dll, code))
        self._inflight.append((header, buffer))

    def _run(self) -> None:
        try:
            while not self._aborting:
                item = self._queue.get()
                if item is _STREAM_SENTINEL:
                    break
                self._wait_slot()
                if self._aborting:
                    break
                self._write(item)
            if not self._aborting:
                while self._inflight:
                    if not self._reap():
                        time.sleep(0.002)
        except Exception as exc:  # noqa: BLE001
            self._error = exc if isinstance(exc, PlaybackError) else PlaybackError(str(exc))
        finally:
            try:
                if self._aborting or self._error is not None:
                    self._dll.waveOutReset(self._handle)
                    time.sleep(0.005)
                while self._inflight:
                    header, _buffer = self._inflight.pop(0)
                    self._unprepare(header)
                self._dll.waveOutClose(self._handle)
            except Exception as exc:  # noqa: BLE001
                if self._error is None:
                    self._error = PlaybackError(str(exc))
            self._handle = ctypes.c_void_p()

    def write(self, data: bytes) -> None:
        if not data:
            return
        with self._lock:
            if self._closed:
                raise PlaybackError("系统播放器已经关闭")
            if self._error is not None:
                raise PlaybackError(str(self._error))
            if not self._thread.is_alive():
                raise PlaybackError("系统播放器已经停止")
            self._queue.put(bytes(data))

    def finish(self, timeout: float | None = None) -> bool:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._queue.put(_STREAM_SENTINEL)
        self._thread.join(timeout)
        if self._thread.is_alive():
            if self._error is None:
                self._error = PlaybackError("等待系统播放结束超时")
            return False
        return self._error is None

    def abort(self) -> None:
        with self._lock:
            self._closed = True
            self._aborting = True
            try:
                self._queue.put_nowait(_STREAM_SENTINEL)
            except Exception:  # noqa: BLE001
                pass
        try:
            self._dll.waveOutReset(self._handle)
        except Exception:  # noqa: BLE001
            pass
        self._thread.join(2.0)


def _stream_player_command(sample_rate: int, channels: int) -> list[str] | None:
    """Build a stdin-fed raw PCM command for non-Windows hosts."""
    ffplay = shutil.which("ffplay")
    if ffplay:
        return [
            ffplay, "-nodisp", "-autoexit", "-loglevel", "quiet",
            "-f", "s16le", "-ar", str(sample_rate), "-ac", str(channels), "-i", "pipe:0",
        ]
    mpv = shutil.which("mpv")
    if mpv:
        return [
            mpv, "--no-video", "--really-quiet", "--demuxer=rawaudio",
            "--demuxer-lavf-format=s16le",
            f"--demuxer-lavf-o=sample_rate={sample_rate},channels={channels}", "-",
        ]
    aplay = shutil.which("aplay")
    if aplay:
        return [
            aplay, "-q", "-t", "raw", "-f", "S16_LE",
            "-r", str(sample_rate), "-c", str(channels), "-",
        ]
    return None


class _PipePlayer:
    """Stream raw PCM into an external player reading from stdin."""

    def __init__(self, sample_rate: int, channels: int = 1, sample_width: int = 2):
        if sample_width != 2:
            raise PlaybackError("外部播放器目前只支持 16-bit PCM")
        command = _stream_player_command(sample_rate, channels)
        if command is None:
            raise PlaybackError("找不到可用的流式系统播放器（ffplay/mpv/aplay）")
        try:
            self._process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise PlaybackError(f"无法启动系统播放器：{exc}") from exc
        self._queue: queue.Queue = queue.Queue()
        self._error: Exception | None = None
        self._closed = False
        self._lock = threading.Lock()
        self._thread = threading.Thread(
            target=self._run, name="soulmate-stream-player", daemon=True
        )
        self._thread.start()

    def _run(self) -> None:
        try:
            assert self._process.stdin is not None
            while True:
                item = self._queue.get()
                if item is _STREAM_SENTINEL:
                    break
                self._process.stdin.write(item)
                self._process.stdin.flush()
            self._process.stdin.close()
            code = self._process.wait()
            if code not in (0, None):
                self._error = PlaybackError(f"系统播放器退出码 {code}")
        except Exception as exc:  # noqa: BLE001
            self._error = exc if isinstance(exc, PlaybackError) else PlaybackError(str(exc))

    def write(self, data: bytes) -> None:
        if not data:
            return
        with self._lock:
            if self._closed:
                raise PlaybackError("系统播放器已经关闭")
            if self._error is not None:
                raise PlaybackError(str(self._error))
            self._queue.put(bytes(data))

    def finish(self, timeout: float | None = None) -> bool:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._queue.put(_STREAM_SENTINEL)
        self._thread.join(timeout)
        if self._thread.is_alive():
            if self._error is None:
                self._error = PlaybackError("等待系统播放结束超时")
            return False
        return self._error is None

    def abort(self) -> None:
        with self._lock:
            self._closed = True
        try:
            if self._process.poll() is None:
                self._process.terminate()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._queue.put_nowait(_STREAM_SENTINEL)
        except Exception:  # noqa: BLE001
            pass
        self._thread.join(1.0)


def open_stream_player(
    sample_rate: int, channels: int = 1, sample_width: int = 2
) -> _WaveOutPlayer | _PipePlayer:
    """Open the host's audio output for incremental 16-bit PCM playback."""
    if int(sample_rate) <= 0:
        raise PlaybackError("无效的音频采样率")
    if os.name == "nt":
        return _WaveOutPlayer(sample_rate, channels, sample_width)
    return _PipePlayer(sample_rate, channels, sample_width)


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
