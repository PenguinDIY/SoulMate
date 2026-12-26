"""Validate the ordered performance returned by an avatar-aware chat adapter."""

from __future__ import annotations

import math
import re
from typing import Any

from .audio import clean_for_speech

MAX_SEGMENTS = 32


def joined_lines(parts: list[dict[str, Any]]) -> str:
    """Restore spaces lost when trimming separate English utterances."""
    text = ""
    for part in parts:
        line = part["text"]
        if re.search(r"[A-Za-z][,.!?;:]*$", text) and re.match(r"[A-Za-z]", line):
            text += " "
        text += line
    return text


def performance_segments(
    raw: Any, capabilities: dict[str, Any] | None, *, clean: bool
) -> list[dict[str, Any]]:
    """Reject an incomplete plan as a whole; optional cues may be dropped independently."""
    if not capabilities or not capabilities.get("timeline"):
        return []
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_SEGMENTS:
        return []
    allowed = {(item["type"], item["name"]) for item in capabilities["actions"]}
    plan: list[dict[str, Any]] = []
    for source in raw:
        if not isinstance(source, dict) or not isinstance(source.get("text"), str):
            return []
        text = source["text"].strip()
        if clean:
            text = clean_for_speech(text)
        if not text:
            return []
        segment: dict[str, Any] = {"text": text, "actions": []}
        voice = source.get("voice")
        if isinstance(voice, str) and voice in capabilities["voices"]:
            segment["voice"] = voice
        speed = source.get("speed")
        if type(speed) is int or (isinstance(speed, float) and math.isfinite(speed)):
            segment["speed"] = float(max(0.5, min(2.0, speed)))
        actions = source.get("actions")
        if isinstance(actions, list):
            for action in actions:
                if not isinstance(action, dict):
                    continue
                kind, name = action.get("type"), action.get("name")
                if not isinstance(name, str) or not isinstance(kind, str) or (kind, name) not in allowed:
                    continue
                cue = {"type": kind, "name": name}
                if cue not in segment["actions"]:
                    segment["actions"].append(cue)
                if len(segment["actions"]) == 4:
                    break
        plan.append(segment)
    return plan
