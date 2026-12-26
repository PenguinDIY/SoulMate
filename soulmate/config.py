"""Configuration storage and validation for SoulMate."""

from __future__ import annotations

import copy
import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .adapters import ROLE_ORDER, adapter_class, default_module, default_options
from .announcements import EVENT_KEYS
from .launcher import default_launch, normalize_launch

logger = logging.getLogger("soulmate.config")

CONFIG_VERSION = 1
DEFAULT_URLS = {
    "wake": ("SOULMATE_KWS_URL", "http://127.0.0.1:50020"),
    "asr": ("SOULMATE_ASR_URL", "http://127.0.0.1:50010"),
    "llm": ("SOULMATE_LLM_URL", "http://127.0.0.1:50040"),
    "tts": ("SOULMATE_TTS_URL", "http://127.0.0.1:50000"),
    "avatar": ("SOULMATE_AVATAR_URL", "http://127.0.0.1:50030"),
}
DEFAULT_PIPELINE = {
    "retain_runs": 100,
    "clean_tts_text": True,
    "max_audio_mb": 30,
    "max_text_chars": 8000,
    "tts_streaming": True,
    "tts_live": False,
    "tts_timeline": True,
    "tts_prefetch": True,
    "tts_dynamic_speed": True,
    "tts_dynamic_voice": True,
    "tts_avatar": True,
    "tts_actions": True,
    "tts_playback": "system",
    "auto_launch_modules": True,
    "residency": "keep",
    "exit_actions": {role: "keep" for role in ROLE_ORDER},
    "asr_game_guard": False,
}
DEFAULT_WAKE_WORDS = ["你好小智"]
_ANNOUNCEMENT_LIMIT = 100
_ANNOUNCEMENT_TEXT_LIMIT = 500
_WAKE_WORD_UNSUPPORTED = ("@", "#", ":")


def default_config() -> dict[str, Any]:
    modules: dict[str, Any] = {}
    for role in ROLE_ORDER:
        env_name, fallback = DEFAULT_URLS[role]
        base_url = os.getenv(env_name) or fallback
        modules[role] = default_module(role, base_url=base_url)
    modules["avatar"]["display_mode"] = "web"
    return {
        "version": CONFIG_VERSION,
        "modules": modules,
        "pipeline": copy.deepcopy(DEFAULT_PIPELINE),
        "wake_words": list(DEFAULT_WAKE_WORDS),
        "event_phrases": [],
    }


def _as_bool(value: Any, label: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "1", "yes", "on"):
        return True
    if isinstance(value, str) and value.strip().lower() in ("false", "0", "no", "off"):
        return False
    raise ValueError(f"{label} must be a boolean")


def _normalize_wake_words(value: Any) -> list[str]:
    if isinstance(value, str):
        items = value.replace("\n", ",").split(",")
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise ValueError("wake_words must be a list of strings")
    words: list[str] = []
    for item in items:
        word = str(item).strip()
        if not word:
            continue
        if "\n" in word or "\r" in word:
            raise ValueError("wake_words entries must be single-line strings")
        if any(char in word for char in _WAKE_WORD_UNSUPPORTED):
            raise ValueError("wake_words entries cannot contain @, # or :")
        if word not in words:
            words.append(word)
    if len(words) > 50:
        raise ValueError("wake_words can contain at most 50 entries")
    if any(len(word) > 64 for word in words):
        raise ValueError("wake_words entries must be 64 characters or fewer")
    return words


def _normalize_event_phrases(raw: Any, *, strict: bool = True) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("event_phrases must be a list")
    if len(raw) > _ANNOUNCEMENT_LIMIT:
        raise ValueError(f"event_phrases can contain at most {_ANNOUNCEMENT_LIMIT} entries")
    phrases: list[dict[str, Any]] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"event_phrases[{index}] must be an object")
        event = str(item.get("event") or "").strip()
        if event not in EVENT_KEYS:
            if strict:
                raise ValueError(f"event_phrases[{index}].event is not a supported event")
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            raise ValueError(f"event_phrases[{index}].text is required")
        if len(text) > _ANNOUNCEMENT_TEXT_LIMIT:
            raise ValueError(
                f"event_phrases[{index}].text must be <= {_ANNOUNCEMENT_TEXT_LIMIT} characters"
            )
        enabled = _as_bool(item.get("enabled", True), f"event_phrases[{index}].enabled")
        phrases.append({"event": event, "text": text, "enabled": enabled})
    return phrases


def _normalize_base_url(value: Any, kind: str, label: str) -> str:
    text = str(value or "").strip().rstrip("/")
    if kind == "manual":
        return ""
    if not text:
        raise ValueError(f"{label} is required")
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"{label} must be an http or https URL")
    return text


def _mask_key(value: str) -> str:
    if not value:
        return ""
    if len(value) < 12:
        return "•" * min(len(value), 8)
    return f"{value[:4]}…{value[-4:]}"


def _normalize_option(field: Any, value: Any) -> Any:
    label = field.label
    if field.type == "boolean":
        return _as_bool(value, label)
    if field.type == "number":
        if isinstance(value, bool) or value is None or value == "":
            raise ValueError(f"{label} must be a number")
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{label} must be a number") from exc
        if field.min is not None and number < field.min:
            raise ValueError(f"{label} must be >= {field.min}")
        if field.max is not None and number > field.max:
            raise ValueError(f"{label} must be <= {field.max}")
        if field.integer:
            return int(number)
        return number
    if field.type == "select":
        choices = [choice["value"] for choice in (field.choices or [])]
        text = str(value)
        if text not in choices:
            raise ValueError(f"{label} must be one of: {', '.join(choices)}")
        return text
    if field.type == "list":
        if isinstance(value, str):
            items = value.replace("\n", ",").split(",")
        elif isinstance(value, (list, tuple)):
            items = list(value)
        else:
            raise ValueError(f"{label} must be a list of strings")
        return [str(item).strip() for item in items if str(item).strip()]
    if field.type == "textarea":
        return str(value or "")
    return str(value or "").strip()


def _normalize_options(
    role: str,
    kind: str,
    incoming: Any,
    base: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cls = adapter_class(role, kind)
    fields = {field.key: field for field in cls.option_fields()}
    options = default_options(role, kind)
    if base:
        for key in fields:
            if key in base:
                options[key] = base[key]
    if incoming is None:
        incoming = {}
    if not isinstance(incoming, dict):
        raise ValueError("options must be an object")
    for key, value in incoming.items():
        field = fields.get(key)
        if field is None:
            continue
        options[key] = _normalize_option(field, value)
    return options


def _as_int(value: Any, label: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be an integer")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be an integer") from exc
    if not number.is_integer():
        raise ValueError(f"{label} must be an integer")
    result = int(number)
    if result < minimum or result > maximum:
        raise ValueError(f"{label} must be between {minimum} and {maximum}")
    return result


def _normalize_pipeline(raw: Any, base: dict[str, Any] | None = None) -> dict[str, Any]:
    result = copy.deepcopy(base or DEFAULT_PIPELINE)
    if raw is None:
        return result
    if not isinstance(raw, dict):
        raise ValueError("pipeline must be an object")
    if "retain_runs" in raw:
        result["retain_runs"] = _as_int(raw["retain_runs"], "retain_runs", 1, 1000)
    if "clean_tts_text" in raw:
        result["clean_tts_text"] = _as_bool(raw["clean_tts_text"], "clean_tts_text")
    if "max_audio_mb" in raw:
        result["max_audio_mb"] = _as_int(raw["max_audio_mb"], "max_audio_mb", 1, 200)
    if "max_text_chars" in raw:
        result["max_text_chars"] = _as_int(raw["max_text_chars"], "max_text_chars", 100, 20000)
    for key in ("tts_streaming", "tts_live", "tts_timeline", "tts_prefetch", "tts_dynamic_speed",
                "tts_dynamic_voice", "tts_avatar", "tts_actions"):
        if key in raw:
            result[key] = _as_bool(raw[key], key)
    # Older files and clients use one flag for both the timeline and PCM.
    if "tts_streaming" in raw and "tts_timeline" not in raw:
        result["tts_timeline"] = result["tts_streaming"]
    if "tts_playback" in raw:
        playback = str(raw["tts_playback"] or "").strip().lower()
        if playback not in ("system", "browser", "manual"):
            raise ValueError("tts_playback must be 'system', 'browser' or 'manual'")
        result["tts_playback"] = playback
    if "residency" in raw:
        if raw["residency"] not in ("keep", "stop", "eco", "custom"):
            raise ValueError("residency must be keep, stop, eco or custom")
        result["residency"] = raw["residency"]
    if "exit_actions" in raw:
        if not isinstance(raw["exit_actions"], dict):
            raise ValueError("exit_actions must be an object")
        for role, action in raw["exit_actions"].items():
            valid = ("keep", "stop", "offload") if role in ("asr", "tts") else ("keep", "stop")
            if role not in ROLE_ORDER or action not in valid:
                raise ValueError(f"Invalid exit action for {role}")
            result["exit_actions"][role] = action
    if "asr_game_guard" in raw:
        result["asr_game_guard"] = _as_bool(raw["asr_game_guard"], "asr_game_guard")
    if "auto_launch_modules" in raw:
        result["auto_launch_modules"] = _as_bool(
            raw["auto_launch_modules"], "auto_launch_modules"
        )
    return result


def _apply_module(role: str, current: dict[str, Any], incoming: Any) -> dict[str, Any]:
    if not isinstance(incoming, dict):
        raise ValueError(f"{role} must be an object")
    kind = str(incoming.get("kind") or current["kind"])
    adapter_class(role, kind)
    if kind != current["kind"]:
        module = default_module(role, kind)
        module["api_key"] = current.get("api_key", "")
    else:
        module = copy.deepcopy(current)
    if role == "avatar" and "display_mode" in incoming:
        if incoming["display_mode"] not in ("web", "desktop"):
            raise ValueError("avatar.display_mode must be web or desktop")
        module["display_mode"] = incoming["display_mode"]
    if "enabled" in incoming:
        module["enabled"] = _as_bool(incoming["enabled"], f"{role}.enabled")
    if "base_url" in incoming:
        module["base_url"] = str(incoming.get("base_url") or "")
    options_raw = incoming.get("options") if "options" in incoming else {}
    base_options = module["options"] if kind == current["kind"] else None
    module["options"] = _normalize_options(role, kind, options_raw, base=base_options)
    module["base_url"] = _normalize_base_url(module.get("base_url", ""), kind, f"{role}.base_url")
    base_launch = current.get("launch")
    if not isinstance(base_launch, dict):
        base_launch = default_launch(role, module.get("base_url") or "")
    module["launch"] = normalize_launch(role, incoming.get("launch"), base_launch)
    if incoming.get("clear_api_key"):
        module["api_key"] = ""
    elif isinstance(incoming.get("api_key"), str) and incoming["api_key"].strip():
        module["api_key"] = incoming["api_key"].strip()
    else:
        module["api_key"] = str(module.get("api_key") or "").strip()
    return module


def normalize_config(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("config must be an object")
    config = default_config()
    modules_raw = raw.get("modules") or {}
    if not isinstance(modules_raw, dict):
        raise ValueError("modules must be an object")
    legacy_wake_words: Any = None
    wake_incoming = modules_raw.get("wake")
    if isinstance(wake_incoming, dict):
        wake_options = wake_incoming.get("options")
        if isinstance(wake_options, dict) and "wake_words" in wake_options:
            legacy_wake_words = wake_options["wake_words"]
    if "wake_words" in raw:
        config["wake_words"] = _normalize_wake_words(raw.get("wake_words"))
    elif legacy_wake_words is not None:
        config["wake_words"] = _normalize_wake_words(legacy_wake_words)
    for role in ROLE_ORDER:
        incoming = modules_raw.get(role)
        if incoming is None:
            continue
        if not isinstance(incoming, dict):
            raise ValueError(f"{role} must be an object")
        if "launch" not in incoming:
            # Older config files have no launch block; derive host/port from base_url.
            migrated = copy.deepcopy(incoming)
            migrated["launch"] = default_launch(
                role, migrated.get("base_url") or config["modules"][role]["base_url"]
            )
            incoming = migrated
        config["modules"][role] = _apply_module(role, config["modules"][role], incoming)
    config["pipeline"] = _normalize_pipeline(raw.get("pipeline"), config["pipeline"])
    if "event_phrases" in raw:
        config["event_phrases"] = _normalize_event_phrases(
            raw.get("event_phrases"), strict=False
        )
    return config


def avatar_display_url(config: dict[str, Any]) -> str | None:
    """Return the Avatar project's standalone browser page when it is enabled."""

    module = (config.get("modules") or {}).get("avatar")
    if not isinstance(module, dict) or not module.get("enabled"):
        return None
    base_url = str(module.get("base_url") or "").strip().rstrip("/")
    parsed = urlparse(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return base_url + "/"


class SettingsStore:
    """JSON-backed settings with validation, secret masking and atomic writes."""

    def __init__(self, data_dir: str | Path | None = None) -> None:
        if data_dir is None:
            data_dir = os.getenv("SOULMATE_DATA_DIR") or "data"
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.config_file = self.data_dir / "config.json"
        self._config = self._load()

    @property
    def config(self) -> dict[str, Any]:
        return copy.deepcopy(self._config)

    def _load(self) -> dict[str, Any]:
        if not self.config_file.is_file():
            config = normalize_config(default_config())
            self._write(config)
            return config
        try:
            raw = json.loads(self.config_file.read_text(encoding="utf-8"))
            return normalize_config(raw)
        except Exception as exc:  # noqa: BLE001
            logger.error("Could not load %s: %s", self.config_file, exc)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            backup = self.config_file.with_name(f"config.broken-{stamp}.json")
            try:
                self.config_file.replace(backup)
            except OSError:
                pass
            config = normalize_config(default_config())
            self._write(config)
            return config

    def _write(self, config: dict[str, Any]) -> None:
        self.config_file.parent.mkdir(parents=True, exist_ok=True)
        temp = self.config_file.with_suffix(".json.tmp")
        temp.write_text(
            json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        temp.replace(self.config_file)
        try:
            os.chmod(self.config_file, 0o600)
        except OSError:
            pass

    def update(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("payload must be an object")
        candidate = copy.deepcopy(self._config)
        modules = payload.get("modules")
        if modules is not None:
            if not isinstance(modules, dict):
                raise ValueError("modules must be an object")
            unknown = set(modules) - set(ROLE_ORDER)
            if unknown:
                raise ValueError("Unknown modules: " + ", ".join(sorted(unknown)))
            for role, incoming in modules.items():
                candidate["modules"][role] = _apply_module(
                    role, candidate["modules"][role], incoming
                )
        if "pipeline" in payload:
            candidate["pipeline"] = _normalize_pipeline(
                payload["pipeline"], candidate["pipeline"]
            )
        if "wake_words" in payload:
            candidate["wake_words"] = _normalize_wake_words(payload.get("wake_words"))
        else:
            # Older clients keep wake words inside the wake adapter options.
            wake_payload = (modules or {}).get("wake")
            if isinstance(wake_payload, dict):
                legacy_options = wake_payload.get("options")
                if isinstance(legacy_options, dict) and "wake_words" in legacy_options:
                    candidate["wake_words"] = _normalize_wake_words(
                        legacy_options.get("wake_words")
                    )
        if "event_phrases" in payload:
            candidate["event_phrases"] = _normalize_event_phrases(
                payload.get("event_phrases")
            )
        result = normalize_config(candidate)
        self._write(result)
        self._config = result
        return copy.deepcopy(result)

    def public_config(self) -> dict[str, Any]:
        public = copy.deepcopy(self._config)
        for module in public["modules"].values():
            secret = module.pop("api_key", "")
            module["has_api_key"] = bool(secret)
            module["api_key_preview"] = _mask_key(secret)
        return public
