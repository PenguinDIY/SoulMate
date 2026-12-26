"""Append-only spoken sentences from plain Animus content deltas, never reasoning."""
from __future__ import annotations

import asyncio
import re
from typing import Any

from .audio import _period_ends_speech, clean_for_speech, split_speech_segments
from .timeline import MAX_SEGMENTS

# A period needs lookahead (abbreviations, decimals); do not read control blocks.
_END = re.compile(r'[。！？!?；;\n]+[”’」』）]*|\.(?=\s)')
_CONTROL = re.compile(r'<(avatar|think|reasoning)\b[^>]*>.*?(?:</\1\s*>|$)', re.S | re.I)


class LiveLines:
    """Single producer and one consumer, bounded to MAX_SEGMENTS per reply."""
    def __init__(self, clean: bool):
        self.clean = clean
        self.parts: list[dict[str, Any]] = []
        self.prefix = ''
        self.done = False
        self.changed = asyncio.Event()

    def _append(self, text: str) -> None:
        text = _CONTROL.sub(' ', text)
        text = clean_for_speech(text) if self.clean else text.strip()
        if any(c.isalnum() for c in text):
            self.parts.append({'text': text, 'actions': []})
            self.changed.set()

    def update(self, content: str, *, final: bool = False) -> None:
        if self.done:
            return
        if not content.startswith(self.prefix):
            raise ValueError('Animus revised an already submitted sentence; stopped to avoid replay')
        tail = content[len(self.prefix):]
        if final:
            # Strip complete markup before splitting: punctuation inside a code
            # fence or URL must not expose fragments of it to the speaker.
            tail = _CONTROL.sub(' ', tail)
            if self.clean:
                tail = clean_for_speech(tail)
            for line in split_speech_segments(tail, max_segments=MAX_SEGMENTS - len(self.parts)):
                self._append(line)
            self.done = True
            self.changed.set()
            return
        if len(self.parts) >= MAX_SEGMENTS - 1:
            return
        start = 0
        for end in _END.finditer(tail):
            piece = tail[start:end.end()]
            # Keep markup, links and code together for the final cleaner.
            if any(mark in piece for mark in ('<', '`', '[', '://')):
                break
            if piece.endswith('.') and not _period_ends_speech(tail, end.end() - 1):
                continue
            if not any(c.isalnum() for c in piece):
                continue
            self._append(piece)
            self.prefix += piece
            start = end.end()
            if len(self.parts) == MAX_SEGMENTS - 1:
                break

    async def available(self, index: int) -> bool:
        while index >= len(self.parts) and not self.done:
            self.changed.clear()
            await self.changed.wait()
        return index < len(self.parts)
