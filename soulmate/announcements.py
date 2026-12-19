"""Fixed operation events that can play configured announcement phrases."""

from __future__ import annotations

from typing import Any

# Conditions are intentionally fixed and code-defined. Users only manage the
# phrases for each condition; more conditions can be added here later.
EVENT_DEFS: tuple[dict[str, Any], ...] = (
    {
        "key": "service_start",
        "label": "启动服务",
        "detail": "SoulMate 服务启动完成，页面连上后播放",
    },
    {
        "key": "service_stop",
        "label": "退出服务",
        "detail": "收到退出请求后、进程退出前播放",
    },
    {
        "key": "tts_offload",
        "label": "释放显存",
        "detail": "通过 SoulMate 的显存搬运开关把 CosyVoice 模型从显存换出到内存时播放",
    },
    {
        "key": "tts_load",
        "label": "加载显存",
        "detail": "通过 SoulMate 的显存搬运开关把 CosyVoice 模型从内存搬回显存时播放",
    },
)

EVENT_KEYS: frozenset[str] = frozenset(item["key"] for item in EVENT_DEFS)


def event_options() -> list[dict[str, Any]]:
    """Public metadata for the panel's fixed-condition groups."""
    return [dict(item) for item in EVENT_DEFS]
