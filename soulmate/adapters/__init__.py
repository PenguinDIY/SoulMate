"""Adapter registry: maps role + kind to implementation and UI metadata."""

from __future__ import annotations

import copy
from typing import Any

from ..launcher import default_launch, launch_spec
from .asr import ASRAdapter, OpenAIASRAdapter
from .avatar import AvatarAdapter
from .base import AdapterError, BaseAdapter, HealthResult, OptionField
from .llm import AnimusAdapter, OpenAILLMAdapter
from .tts import CosyVoiceAdapter, OpenAITTSAdapter
from .wake import KWSWakeAdapter, ManualWakeAdapter

ROLE_ORDER = ("wake", "asr", "llm", "tts", "avatar")

ROLE_META: dict[str, dict[str, Any]] = {
    "wake": {
        "label": "KWS 唤醒 + 声纹",
        "short": "KWS",
        "description": "常驻监听唤醒词、校验声纹并输出一轮完整录音。",
        "default_kind": "kws",
    },
    "asr": {
        "label": "ASR 语音识别",
        "short": "ASR",
        "description": "把语音输入转写成文本，兼容 OpenAI 转写协议。",
        "default_kind": "asr",
    },
    "llm": {
        "label": "Animus 对话内核",
        "short": "Animus",
        "description": "负责大模型对话、人格设定与长期记忆。",
        "default_kind": "animus",
    },
    "tts": {
        "label": "CosyVoice 语音合成",
        "short": "CosyVoice",
        "description": "把回复合成为自然语音，返回 WAV 音频。",
        "default_kind": "cosyvoice",
    },
    "avatar": {
        "label": "Avatar 虚拟形象",
        "short": "Avatar",
        "description": "在网页或桌面悬浮窗展示 Live2D 虚拟形象，并接收语音、表情与动作控制。",
        "default_kind": "avatar",
    },
}

KINDS: dict[str, dict[str, type[BaseAdapter]]] = {
    "wake": {"kws": KWSWakeAdapter, "manual": ManualWakeAdapter},
    "asr": {"asr": ASRAdapter, "openai_asr": OpenAIASRAdapter},
    "llm": {"animus": AnimusAdapter, "openai_llm": OpenAILLMAdapter},
    "tts": {"cosyvoice": CosyVoiceAdapter, "openai_tts": OpenAITTSAdapter},
    "avatar": {"avatar": AvatarAdapter},
}


def default_options(role: str, kind: str) -> dict[str, Any]:
    cls = adapter_class(role, kind)
    return {field.key: copy.deepcopy(field.default) for field in cls.option_fields()}


def adapter_class(role: str, kind: str) -> type[BaseAdapter]:
    if role not in KINDS:
        raise ValueError(f"Unknown module role: {role}")
    cls = KINDS[role].get(kind)
    if cls is None:
        raise ValueError(f"Unsupported adapter kind for {role}: {kind}")
    return cls


def create_adapter(role: str, settings: dict[str, Any]) -> BaseAdapter:
    cls = adapter_class(role, str(settings.get("kind") or ""))
    return cls(settings)


def default_module(
    role: str,
    kind: str | None = None,
    *,
    base_url: str | None = None,
    api_key: str = "",
    enabled: bool = True,
) -> dict[str, Any]:
    meta = ROLE_META[role]
    kind = kind or meta["default_kind"]
    cls = adapter_class(role, kind)
    url = cls.default_base_url if base_url is None else base_url
    return {
        "kind": kind,
        "enabled": bool(enabled),
        "base_url": url,
        "api_key": api_key,
        "options": default_options(role, kind),
        "launch": default_launch(role, url),
    }


def role_metadata() -> list[dict[str, Any]]:
    roles: list[dict[str, Any]] = []
    for role in ROLE_ORDER:
        meta = ROLE_META[role]
        kinds = []
        for kind, cls in KINDS[role].items():
            spec = launch_spec(role, kind)
            kinds.append(
                {
                    "kind": kind,
                    "label": cls.label,
                    "description": cls.description,
                    "default_base_url": cls.default_base_url,
                    "supports_remote": cls.supports_remote,
                    "option_fields": [field.to_public() for field in cls.option_fields()],
                    "launch": {
                        "supported": spec is not None,
                        "project_hint": spec.project_hint if spec else "",
                        "host_supported": spec.host_supported if spec else False,
                    },
                }
            )
        roles.append(
            {
                "role": role,
                "label": meta["label"],
                "short": meta["short"],
                "description": meta["description"],
                "default_kind": meta["default_kind"],
                "kinds": kinds,
            }
        )
    return roles

