"""Small audio and spoken-text utilities used by the pipeline."""

from __future__ import annotations

import io
import re
import unicodedata
import wave
from pathlib import Path

_ALLOWED_EXTENSIONS = {".wav", ".mp3", ".m4a", ".webm", ".ogg", ".flac", ".aac", ".opus"}
_EXTENSION_BY_TYPE = {
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/wave": ".wav",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/webm": ".webm",
    "audio/ogg": ".ogg",
    "audio/flac": ".flac",
}
_PUNCTUATION = " \t\r\n，,。.!！?？、；;:：—…\"'“”‘’"

_FENCED_CODE = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE = re.compile(r"`([^`]*)`")
_MARKDOWN_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MARKDOWN_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_HTML_TAG = re.compile(r"<[^>]+>")
_URL = re.compile(r"https?://\S+")
_EMOJI = re.compile("[\U0001f300-\U0001faff\u2600-\u27bf]")
_MARKUP = re.compile(r"[#*_~>]+")
_BULLET = re.compile(r"(?m)^\s*[-+]\s+")
_SPACES = re.compile(r"[ \t]+")
_NEWLINES = re.compile(r"\n{3,}")


def _is_ignorable(char: str) -> bool:
    return char.isspace() or unicodedata.category(char).startswith("P")


def _skip_ignorable(text: str) -> str:
    index = 0
    while index < len(text) and _is_ignorable(text[index]):
        index += 1
    return text[index:]


def strip_wake_prefix(text: str, wake_words: list[str] | None) -> str:
    value = str(text or "").strip()
    phrases = sorted(
        {str(word).strip() for word in (wake_words or []) if str(word).strip()},
        key=len,
        reverse=True,
    )
    for phrase in phrases:
        phrase_chars = [char.casefold() for char in phrase if not _is_ignorable(char)]
        if not phrase_chars:
            continue
        matched = 0
        end_index = -1
        for index, char in enumerate(value):
            if _is_ignorable(char):
                continue
            if char.casefold() != phrase_chars[matched]:
                break
            matched += 1
            if matched == len(phrase_chars):
                end_index = index + 1
                break
        if end_index >= 0:
            return _skip_ignorable(value[end_index:])
    return value


def clean_for_speech(text: str) -> str:
    """Strip common Markdown/HTML noise before sending text to TTS."""
    result = str(text or "")
    result = _FENCED_CODE.sub(" ", result)
    result = _MARKDOWN_IMAGE.sub(" ", result)
    result = _MARKDOWN_LINK.sub(r"\1", result)
    result = _HTML_TAG.sub(" ", result)
    result = _URL.sub(" ", result)
    result = _INLINE_CODE.sub(r"\1", result)
    result = _MARKUP.sub("", result)
    result = _BULLET.sub("", result)
    result = _EMOJI.sub("", result)
    result = _SPACES.sub(" ", result)
    result = _NEWLINES.sub("\n\n", result)
    return result.strip()


def audio_extension(filename: str | None, content_type: str | None) -> str:
    suffix = Path(filename or "").suffix.lower()
    if suffix in _ALLOWED_EXTENSIONS:
        return suffix
    media_type = (content_type or "").split(";")[0].strip().lower()
    if media_type in _EXTENSION_BY_TYPE:
        return _EXTENSION_BY_TYPE[media_type]
    if media_type.startswith("audio/"):
        return ".wav"
    raise ValueError("Unsupported audio format; please use WAV, MP3, M4A, WebM, OGG or FLAC.")


def wav_duration(data: bytes) -> float | None:
    try:
        with wave.open(io.BytesIO(data), "rb") as reader:
            rate = reader.getframerate()
            if rate <= 0:
                return None
            return reader.getnframes() / float(rate)
    except Exception:  # noqa: BLE001 - callers treat this as optional metadata
        return None


def wav_from_pcm(
    pcm: bytes, sample_rate: int, *, channels: int = 1, sample_width: int = 2
) -> bytes:
    """Wrap raw PCM_S16LE bytes into a complete WAV container."""
    if sample_rate <= 0:
        raise ValueError("sample_rate must be positive")
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(max(1, int(channels)))
        writer.setsampwidth(max(1, int(sample_width)))
        writer.setframerate(int(sample_rate))
        writer.writeframes(bytes(pcm))
    return buffer.getvalue()
