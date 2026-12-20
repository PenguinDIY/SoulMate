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

_STRONG_SPEECH_ENDINGS = frozenset("。！？!?；;…\n")
_WEAK_SPEECH_ENDINGS = frozenset("，,、：:")
_SPEECH_CLOSERS = frozenset("\"'”’)]}】》」』")
_SPEECH_SEGMENT_CHARS = 60
_SPEECH_SEGMENT_LIMIT = 24
_SPEECH_ABBREVIATIONS = frozenset(
    {"mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "vs", "etc", "e.g", "i.e"}
)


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


def _has_speech_content(part: str) -> bool:
    return any(char.isalnum() for char in part)


def _period_ends_speech(text: str, index: int) -> bool:
    previous = text[index - 1] if index > 0 else ""
    following = text[index + 1] if index + 1 < len(text) else ""
    if previous.isdigit() and following.isdigit():
        return False
    word = ""
    cursor = index - 1
    while cursor >= 0 and text[cursor].isalpha():
        word = text[cursor] + word
        cursor -= 1
    if word.casefold() in _SPEECH_ABBREVIATIONS:
        return False
    return not following or following.isspace() or following in _SPEECH_CLOSERS or following == "."


def _split_at_endings(
    text: str, endings: frozenset[str], *, periods: bool = False
) -> list[str]:
    parts: list[str] = []
    start = 0
    index = 0
    while index < len(text):
        char = text[index]
        boundary = char in endings or (
            periods and char == "." and _period_ends_speech(text, index)
        )
        if not boundary:
            index += 1
            continue
        end = index + 1
        while end < len(text) and text[end] in _SPEECH_CLOSERS:
            end += 1
        while end < len(text) and text[end] in " \t\r\n":
            end += 1
        parts.append(text[start:end])
        start = end
        index = end
    if start < len(text):
        parts.append(text[start:])
    return parts


def _hard_split(text: str, max_chars: int) -> list[str]:
    chunks: list[str] = []
    remaining = text
    while len(remaining) > max_chars:
        cut = remaining.rfind(" ", 0, max_chars + 1)
        if cut < max_chars // 2:
            cut = max_chars
        chunks.append(remaining[:cut])
        remaining = remaining[cut:]
    if remaining:
        chunks.append(remaining)
    return chunks


def _merge_punctuation_only(parts: list[str]) -> list[str]:
    merged: list[str] = []
    prefix = ""
    for part in parts:
        if not _has_speech_content(part):
            prefix += part
            continue
        merged.append((prefix + part).strip())
        prefix = ""
    if prefix:
        if merged:
            merged[-1] = (merged[-1] + prefix).strip()
        else:
            merged = [prefix.strip()]
    return [part for part in merged if part]


def split_speech_segments(
    text: str,
    *,
    max_chars: int = _SPEECH_SEGMENT_CHARS,
    max_segments: int = _SPEECH_SEGMENT_LIMIT,
) -> list[str]:
    """Split spoken text into sentence-sized TTS requests.

    Strong sentence endings are preferred. A sentence longer than ``max_chars``
    is split at commas/colons and, as a last resort, hard-wrapped. All
    characters are preserved inside the returned pieces so a run can synthesize
    them independently and still represent the complete spoken reply.
    """
    value = str(text or "").strip()
    if not value:
        return []
    limit = max(1, int(max_chars))
    pieces: list[str] = []
    for sentence in _split_at_endings(value, _STRONG_SPEECH_ENDINGS, periods=True):
        if len(sentence) <= limit:
            pieces.append(sentence)
            continue
        for clause in _split_at_endings(sentence, _WEAK_SPEECH_ENDINGS):
            pieces.extend(_hard_split(clause, limit))
    merged = _merge_punctuation_only(pieces)
    if len(merged) > max(1, int(max_segments)):
        limit_segments = max(1, int(max_segments))
        merged = merged[:limit_segments - 1] + [" ".join(merged[limit_segments - 1:])]
    return merged


def wav_to_pcm(data: bytes) -> tuple[bytes, int, int, int]:
    """Return ``(pcm, sample_rate, channels, sample_width)`` for a WAV file."""
    try:
        with wave.open(io.BytesIO(bytes(data)), "rb") as reader:
            channels = reader.getnchannels()
            sample_width = reader.getsampwidth()
            sample_rate = reader.getframerate()
            frames = reader.readframes(reader.getnframes())
    except Exception as exc:  # noqa: BLE001 - surface one clear validation error
        raise ValueError(f"Invalid WAV audio: {exc}") from exc
    if channels < 1 or sample_width < 1 or sample_rate <= 0:
        raise ValueError("Invalid WAV audio format")
    return frames, sample_rate, channels, sample_width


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
