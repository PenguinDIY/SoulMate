"""Fixed operation events that can play configured announcement phrases."""

from __future__ import annotations

from typing import Any

# Conditions are intentionally fixed and code-defined: each one corresponds to
# an explicit operation in SoulMate. Users configure the phrases per condition.
EVENT_DEFS: tuple[dict[str, Any], ...] = (
    {
        "key": "service_start",
        "label": "SoulMate 服务启动",
        "detail": "服务启动完成、页面连上后播放",
        "module_scoped": False,
    },
    {
        "key": "service_stop",
        "label": "SoulMate 服务关闭",
        "detail": "收到关闭请求后、进程退出前播放",
        "module_scoped": False,
    },
    {
        "key": "module_launch",
        "label": "本地模块启动成功",
        "detail": "从面板拉起本地模块，进程保持运行",
        "module_scoped": True,
    },
    {
        "key": "module_failed",
        "label": "本地模块启动失败",
        "detail": "拉起失败，或进程启动后立即退出",
        "module_scoped": True,
    },
    {
        "key": "kws_restart",
        "label": "重启 KWS 内核",
        "detail": "KWS 内核重启命令成功返回",
        "module_scoped": False,
    },
    {
        "key": "kws_enable",
        "label": "KWS 启用监听",
        "detail": "KWS 内核开始监听麦克风",
        "module_scoped": False,
    },
    {
        "key": "kws_disable",
        "label": "KWS 暂停监听",
        "detail": "KWS 内核暂停监听麦克风",
        "module_scoped": False,
    },
    {
        "key": "persona_switch",
        "label": "切换 Animus 人格",
        "detail": "Animus 切换人格成功",
        "module_scoped": False,
    },
    {
        "key": "model_default",
        "label": "设置 Animus 默认模型",
        "detail": "Animus 默认模型更新成功",
        "module_scoped": False,
    },
    {
        "key": "session_reset",
        "label": "重置 Animus 最近会话",
        "detail": "Animus 最近会话被重置",
        "module_scoped": False,
    },
    {
        "key": "watcher_error",
        "label": "KWS 监听异常",
        "detail": "KWS 监听器从正常状态进入错误状态",
        "module_scoped": False,
    },
)

EVENT_KEYS: frozenset[str] = frozenset(item["key"] for item in EVENT_DEFS)
MODULE_SCOPED_EVENTS: frozenset[str] = frozenset(
    item["key"] for item in EVENT_DEFS if item["module_scoped"]
)


def event_options() -> list[dict[str, Any]]:
    """Public metadata for the panel's fixed-condition selector."""
    return [dict(item) for item in EVENT_DEFS]
