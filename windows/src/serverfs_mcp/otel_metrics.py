"""Opt-in low-cardinality metrics at existing Core tool audit boundaries.

MCP 2.x already supplies tracing. This module never creates an SDK provider,
exporter, listener or network connection; operators own the metrics pipeline.
"""

from __future__ import annotations

import math
import os
from functools import lru_cache

TOOL_NAMES = frozenset(
    {
        "answer_agent_question",
        "cancel_agent_task",
        "commit_repo_changes",
        "create_directory",
        "create_text_file",
        "delete_directory",
        "delete_file",
        "download_binary_file",
        "edit_text_file",
        "find_files",
        "get_agent_task",
        "inspect_repo",
        "list_agent_models",
        "list_agent_runtimes",
        "list_agent_tasks",
        "list_directory",
        "list_workdirs",
        "preview_edit_text_file",
        "push_repo",
        "read_agent_task_events",
        "read_agent_task_result",
        "read_image",
        "read_text_file",
        "respond_agent_approval",
        "run_repo_action",
        "search_text",
        "send_agent_message",
        "stat_file",
        "submit_agent_task",
        "upload_binary_file",
    }
)


@lru_cache(maxsize=1)
def _instruments():
    try:
        from opentelemetry import metrics

        meter = metrics.get_meter("serverfs.core")
        return (
            meter.create_counter("serverfs.core.tool.calls", unit="1"),
            meter.create_histogram("serverfs.core.tool.duration", unit="s"),
        )
    except Exception:
        # Telemetry must never change a tool's result or retry behavior.
        return None


METRICS_ENABLED_ENV = "SERVERFS_OTEL_METRICS_ENABLED"


def metrics_enabled() -> bool:
    return os.getenv(METRICS_ENABLED_ENV, "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def observe_tool(tool: str, duration_ms: float, success: bool) -> None:
    if not metrics_enabled():
        return
    if tool not in TOOL_NAMES or type(success) is not bool:
        return
    if (
        not isinstance(duration_ms, (float, int))
        or not math.isfinite(duration_ms)
        or duration_ms < 0
    ):
        return
    try:
        instruments = _instruments()
        if instruments is not None:
            count, duration = instruments
            attributes = {"tool": tool, "outcome": "success" if success else "failure"}
            count.add(1, attributes=attributes)
            duration.record(duration_ms / 1000, attributes=attributes)
    except Exception:
        pass
