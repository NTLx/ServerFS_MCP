"""Versioned local operator result envelope for the managed Core slice.

No network-facing methods and no private data in diagnostic output.
Platform backends own native validation and lifecycle authority.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
from datetime import UTC, datetime
from pathlib import Path

from . import SERVER_VERSION
from .instance_identity import DEFAULT_INSTANCE_ID, InstanceIdentityError, valid_id
from .managed_activation import ActivationBusy, ActivationChanged, ActivationError, ActivationFailed
from .managed_policy_input import PolicyInputError
from .native_config import NativeConfigError


class OperatorRefusal(ValueError):
    def __init__(self, reason: str, code: int = 3):
        super().__init__(reason)
        self.reason = reason
        self.code = code


def preview_task_state_refusal(returncode: int, stdout: str) -> OperatorRefusal | None:
    """Decode only the installed preview worker's fixed refusal exit codes."""
    if stdout != "":
        return None
    reason = {6: "ACTIVE_TASK_CONFLICT", 7: "DURABLE_TASK_STATE_BLOCKED"}.get(returncode)
    return OperatorRefusal(reason) if reason is not None else None


def _envelope(target: str, operation: str, observation: dict, code: int, reason: str | None):
    effective = observation.get("effective_revision")
    configured = observation.get("configured_revision")
    state = observation.get("configuration_state", "unknown")
    component_state = observation.get("component_state", "unknown")
    if component_state != "ready":
        effective = None
    if code == 2 and operation != "status":
        state = "invalid"
    elif code == 4:
        state = "failed"
    elif code == 5 and reason == "CONFIG_CHANGED":
        state = "pending"
    if state == "applied" and (effective is None or configured != effective):
        state = "unknown"
    return {
        "schema_version": 1,
        "target_kind": "core",
        "target_id": target,
        "operation": operation,
        "outcome": "ok" if code == 0 else "failed" if code == 4 else "refused",
        "configuration_state": state,
        "configured_revision": configured,
        "effective_revision": effective,
        "affected_components": (
            [{"kind": "core", "id": target}]
            if operation in {"validate", "restart"} and code == 0
            else []
        ),
        "components": [
            {
                "kind": "core",
                "id": target,
                "state": component_state,
                "effective_revision": effective,
            }
        ],
        "reason_code": reason,
    }


def _error(exc: Exception) -> tuple[int, str]:
    if isinstance(exc, OperatorRefusal):
        return exc.code, exc.reason
    if isinstance(exc, ActivationBusy):
        return 5, "BUSY"
    if isinstance(exc, ActivationChanged):
        return 5, "CONFIG_CHANGED"
    if isinstance(exc, ActivationFailed):
        return 4, "ACTIVATION_FAILED"
    if isinstance(exc, InstanceIdentityError):
        return 2, "INVALID_CONFIG"
    if isinstance(exc, NativeConfigError):
        return 2, "INVALID_CONFIG"
    if isinstance(exc, PolicyInputError):
        return 3, "PRIVATE_INPUT_UNSAFE"
    if isinstance(exc, (ActivationError, ValueError, OSError)):
        return 3, "NOT_VERIFIED"
    return 4, "NOT_VERIFIED"


def _unavailable_capability_diff(reason: str = "NOT_CHECKED") -> dict:
    if reason not in {"NOT_CHECKED", "CORE_NOT_READY", "RESOURCE_UNAVAILABLE", "CONFIG_CHANGED"}:
        reason = "NOT_CHECKED"
    return {
        "status": "not_checked",
        "source": "none",
        "direction": "effective_to_configured",
        "reason_code": reason,
        "added_workdirs": [],
        "removed_workdirs": [],
        "changes": [],
        "change_count": 0,
        "truncated": False,
    }


def _configured_capabilities(candidate) -> dict:
    bridge = bool(candidate.settings.bridge_required)
    workdirs = []
    for workdir in candidate.workdirs:
        workdirs.append(
            {
                "alias": workdir.alias,
                "access": workdir.access,
                "binary_transfer": bool(workdir.policy.binary_transfer_enabled),
                "repo_ops": bool(bridge and workdir.policy.repo_ops_enabled),
                "agent": {
                    "enabled": bool(bridge and workdir.agent_mode != "disabled"),
                    "mode": workdir.agent_mode,
                    "runtimes": sorted(workdir.agent_runtimes),
                },
            }
        )
    workdirs.sort(key=lambda item: item["alias"])
    agent = any(item["agent"]["enabled"] for item in workdirs)
    repo_ops = any(item["repo_ops"] for item in workdirs)
    return {
        "components": {"agent_bridge": {"configured": bridge}},
        "capabilities": {
            "filesystem": {
                "read": bool(workdirs),
                "write": any(item["access"] == "read-write" for item in workdirs),
                "binary_transfer": any(item["binary_transfer"] for item in workdirs),
            },
            "agent_delegation": {"configured": agent},
            "repo_ops": {"configured": repo_ops},
        },
        "workdirs": workdirs,
    }


def _bridge_capability_changed(item: dict) -> bool:
    return (
        item["scope"] == "workdir"
        and item["field"] in {"repo_ops", "agent.enabled", "agent.mode", "agent.runtimes"}
        and (
            item["before"] not in (None, False, "disabled", [])
            or item["after"] not in (None, False, "disabled", [])
        )
    ) or (
        item["scope"] == "capability"
        and item["field"]
        in {
            "components.agent_bridge.configured",
            "capabilities.agent_delegation.configured",
            "capabilities.repo_ops.configured",
        }
    )


def capability_diff_result(candidate, effective: dict) -> dict:
    """Compare live effective MCP capabilities with the current parsed candidate.

    The before side is read from the running Core's authenticated, redacted
    capabilities resource. The after side reuses the native parser's candidate.
    No paths, descriptions, credentials, raw TOML, or revision digests leave
    the host. The caller must re-capture the candidate after the HTTP read.
    """
    configured = _configured_capabilities(candidate)
    before_workdirs = {item["alias"]: item for item in effective["workdirs"]}
    after_workdirs = {item["alias"]: item for item in configured["workdirs"]}
    added = sorted(after_workdirs.keys() - before_workdirs.keys())
    removed = sorted(before_workdirs.keys() - after_workdirs.keys())
    changes = []

    def add(scope, field, before, after, alias=None):
        if before == after:
            return
        item = {"scope": scope, "field": field, "before": before, "after": after}
        if alias is not None:
            item["alias"] = alias
        changes.append(item)

    fields = (
        ("access", lambda item: item["access"]),
        ("binary_transfer", lambda item: item["binary_transfer"]),
        ("repo_ops", lambda item: item["repo_ops"]),
        ("agent.enabled", lambda item: item["agent"]["enabled"]),
        ("agent.mode", lambda item: item["agent"]["mode"]),
        ("agent.runtimes", lambda item: item["agent"]["runtimes"]),
    )
    for alias in sorted(before_workdirs.keys() | after_workdirs.keys()):
        before = before_workdirs.get(alias)
        after = after_workdirs.get(alias)
        for field, value_of in fields:
            add(
                "workdir",
                field,
                value_of(before) if before is not None else None,
                value_of(after) if after is not None else None,
                alias,
            )

    add(
        "capability",
        "components.agent_bridge.configured",
        effective["components"]["agent_bridge"]["configured"],
        configured["components"]["agent_bridge"]["configured"],
    )
    for section, names in (
        ("filesystem", ("read", "write", "binary_transfer")),
        ("agent_delegation", ("configured",)),
        ("repo_ops", ("configured",)),
    ):
        for field in names:
            add(
                "capability",
                f"capabilities.{section}.{field}",
                effective["capabilities"][section][field],
                configured["capabilities"][section][field],
            )

    total = len(added) + len(removed) + len(changes)
    visible = changes[:128]
    # Preserve a witness for Bridge capability impact even when the detail list is bounded.
    # The preview derives affected_components from this same redacted list.
    if len(changes) > 128 and not any(_bridge_capability_changed(item) for item in visible):
        witness = next((item for item in changes[128:] if _bridge_capability_changed(item)), None)
        if witness is not None:
            visible[-1] = witness
    return {
        "status": "available",
        "source": "authenticated_local_mcp_resource",
        "direction": "effective_to_configured",
        "reason_code": None,
        "added_workdirs": added[:16],
        "removed_workdirs": removed[:16],
        "changes": visible,
        "change_count": total,
        "truncated": len(changes) > 128 or len(added) > 16 or len(removed) > 16,
    }


def preview_result(
    target: str,
    observation: dict,
    *,
    container_action: str,
    reason_code: str | None = None,
    capability_diff: dict | None = None,
) -> dict:
    """Build a redacted, conservative configuration-impact preview."""
    try:
        valid_id(target)
    except InstanceIdentityError:
        target = "invalid"
    allowed_reasons = {
        None,
        "INVALID_CONFIG",
        "ACTIVATION_FAILED",
        "CONFIG_CHANGED",
        "NOT_VERIFIED",
        "OWNER_AUTH_REQUIRED",
        "COMPONENT_NOT_INSTALLED",
        "PRIVATE_INPUT_UNSAFE",
        "ROOT_CONFLICT",
        "BUSY",
        "ACTIVE_TASK_CONFLICT",
        "DURABLE_TASK_STATE_BLOCKED",
    }
    if reason_code not in allowed_reasons:
        reason_code = "NOT_VERIFIED"

    state = observation.get("configuration_state", "unknown")
    if state not in {"applied", "pending", "invalid", "failed", "unknown", "applying"}:
        state = "unknown"
    component_state = observation.get("component_state", "unknown")
    if component_state not in {"ready", "stopped", "unknown"}:
        component_state = "unknown"
    if reason_code == "INVALID_CONFIG":
        state = "invalid"
    elif reason_code == "ACTIVATION_FAILED":
        state = "failed"

    configured = observation.get("configured_revision")
    effective = observation.get("effective_revision")
    matches = None
    if (
        reason_code is None
        and state in {"applied", "pending"}
        and component_state == "ready"
        and isinstance(configured, str)
        and isinstance(effective, str)
    ):
        matches = configured == effective
        if (state == "applied") != matches:
            state, matches = "unknown", None
    elif state == "applied":
        state = "unknown"

    change_detected = None if matches is None else not matches
    restart_required = None
    if reason_code is None:
        if state == "applied" and matches is True:
            restart_required = False
        elif state == "pending" and (
            matches is False or (component_state == "stopped" and isinstance(configured, str))
        ):
            restart_required = True

    if reason_code is None and state == "invalid":
        reason_code = "INVALID_CONFIG"
    elif reason_code is None and state == "failed":
        reason_code = "ACTIVATION_FAILED"
    elif reason_code is None and state == "applying":
        reason_code = "BUSY"

    if reason_code in {"CONFIG_CHANGED", "BUSY", "ACTIVATION_FAILED"}:
        capability_diff = None
    capability_diff = capability_diff or _unavailable_capability_diff()
    revision_projection_conflict = (
        reason_code is None
        and component_state == "ready"
        and isinstance(configured, str)
        and isinstance(effective, str)
        and configured == effective
        and capability_diff.get("status") == "available"
        and type(capability_diff.get("change_count")) is int
        and capability_diff["change_count"] > 0
    )
    if revision_projection_conflict:
        state = "unknown"
        matches = None
        change_detected = None
        restart_required = None
        reason_code = "NOT_VERIFIED"

    if reason_code in {"BUSY", "ACTIVE_TASK_CONFLICT", "DURABLE_TASK_STATE_BLOCKED"}:
        outcome = "blocked"
        if reason_code != "BUSY" and state == "invalid":
            state = "unknown"
    elif reason_code == "CONFIG_CHANGED":
        outcome = "stale"
    elif reason_code == "NOT_VERIFIED":
        outcome = "unknown"
    elif reason_code == "ACTIVATION_FAILED":
        outcome = "failed"
    elif reason_code is not None:
        outcome = "refused"
    else:
        outcome = "ok" if restart_required is not None else "unknown"

    if container_action not in {"create", "recreate", "restart", "none", "not_applicable"}:
        container_action = "unknown"
    if outcome != "ok" and container_action != "not_applicable":
        container_action = "unknown"
    recreation = (
        True
        if container_action == "recreate"
        else False
        if container_action in {"create", "restart", "none"}
        else None
    )
    owner_authorization_required = True if reason_code == "OWNER_AUTH_REQUIRED" else None
    bridge_changed = any(
        _bridge_capability_changed(item) for item in capability_diff.get("changes", [])
    )
    affected_components = []
    if restart_required is True or (
        capability_diff["status"] == "available" and capability_diff["change_count"] > 0
    ):
        affected_components.append("core")
    if bridge_changed and "core" in affected_components:
        affected_components.append("bridge")
    limitations = [
        "Durable task refusals are reported when observed; absence is not a quiescence proof. "
        "Writer-lease conflicts are not checked by this preview",
        "affected_components describes observed capability impact, not a complete "
        "native restart plan; independent Connector and other Bridge policy impact is not checked",
    ]
    if revision_projection_conflict:
        limitations.insert(
            0,
            "matching revisions conflict with observed capability changes; "
            "restart impact is unknown",
        )
    if capability_diff["status"] != "available":
        limitations.insert(
            0,
            "field-level before/after capability diff was not verified from the live Core",
        )
    return {
        "schema_version": 1,
        "target_kind": "core",
        "target_id": target,
        "operation": "preview",
        "outcome": outcome,
        "configuration_state": state,
        "component_state": component_state,
        "configured_matches_effective": matches,
        "change_detected": change_detected,
        "restart_required": restart_required,
        "impact_known": restart_required is not None,
        "affected_components": affected_components,
        "container_action": container_action,
        "container_recreation_required": recreation,
        "owner_authorization_required": owner_authorization_required,
        "active_task_conflicts": (
            "detected" if reason_code == "ACTIVE_TASK_CONFLICT" else "not_checked"
        ),
        "before_after_capability_diff": capability_diff,
        "reason_code": reason_code,
        "limitations": limitations,
    }


def _preview_exit_code(observation: dict) -> int:
    if observation.get("outcome") == "ok":
        return 0
    reason = observation.get("reason_code")
    if reason == "INVALID_CONFIG":
        return 2
    if reason in {"BUSY", "CONFIG_CHANGED"}:
        return 5
    if reason == "ACTIVATION_FAILED":
        return 4
    return 3


def _bridge_mode(backend) -> str:
    if hasattr(backend, "bridge_id") and backend.bridge_id is None:
        return "disabled"
    mode = getattr(backend, "bridge_mode", None)
    if mode in {"disabled", "owned", "shared"}:
        return mode
    identity = getattr(backend, "identity", None)
    mode = getattr(identity, "bridge_mode", None)
    if mode in {"disabled", "owned", "shared"}:
        return mode
    manifest = getattr(backend, "manifest", None)
    settings = getattr(manifest, "settings", None)
    if isinstance(settings, dict):
        policy_mode = settings.get("policy_mode")
        if policy_mode == "managed-owned":
            return "owned"
        if policy_mode == "managed-shared":
            return "shared"
        if policy_mode == "managed-file-only":
            return "disabled"
    return "unknown"


def _empty_active_task_summary(availability: str) -> dict:
    return {
        "availability": availability,
        "active": None,
        "queued": None,
        "starting": None,
        "running": None,
        "waiting_for_approval": None,
        "waiting_for_question": None,
        "pending_interactions": None,
    }


def observe_active_tasks(clients, aliases) -> dict:
    """Count active tasks through existing signed, per-workdir read-only RPC."""
    selected = tuple(aliases)
    if not selected:
        return _empty_active_task_summary("not_applicable")
    if (
        not isinstance(clients, dict)
        or len(selected) > 16
        or any(not isinstance(alias, str) or not alias for alias in selected)
        or len(set(selected)) != len(selected)
    ):
        return _empty_active_task_summary("not_verified")

    statuses = (
        "queued",
        "starting",
        "running",
        "waiting_for_approval",
        "waiting_for_question",
    )

    async def inspect():
        counts = {status: 0 for status in statuses}
        pending = 0
        truncated = False
        async with asyncio.timeout(10):
            for alias in sorted(selected):
                client = clients.get(alias)
                if client is None:
                    raise ValueError("signed task-list client is unavailable")
                page = await client.call(
                    "task.list",
                    {"workdir": alias, "status": "active", "limit": 100},
                )
                if (
                    not isinstance(page, dict)
                    or set(page) != {"tasks", "next_cursor"}
                    or not isinstance(page["tasks"], list)
                    or len(page["tasks"]) > 100
                    or (
                        page["next_cursor"] is not None and not isinstance(page["next_cursor"], str)
                    )
                ):
                    raise ValueError("signed task-list response is invalid")
                truncated = truncated or page["next_cursor"] is not None
                for task in page["tasks"]:
                    if not isinstance(task, dict) or task.get("status") not in counts:
                        raise ValueError("signed task-list status is invalid")
                    interaction = task.get("pending_interaction")
                    if interaction not in (None, "approval", "question"):
                        raise ValueError("signed task-list interaction is invalid")
                    counts[task["status"]] += 1
                    pending += interaction is not None
        return {
            "availability": "truncated" if truncated else "known",
            "active": sum(counts.values()),
            **counts,
            "pending_interactions": pending,
        }

    try:
        return asyncio.run(inspect())
    except Exception:  # noqa: BLE001 - task identifiers and Bridge details stay local
        return _empty_active_task_summary("not_verified")


_TASK_DIAGNOSTIC_KINDS = (
    "agent.queue_wait",
    "agent.lease_acquire",
    "agent.runtime_start",
    "agent.execution",
    "agent.waiting_external",
    "agent.finalization",
    "agent.recovery",
)
_TASK_DIAGNOSTIC_RUNTIME_FAMILIES = {"codex", "claude", "qoder", "acp", "unknown"}
_TASK_DIAGNOSTIC_TERMINAL_OUTCOMES = {"succeeded", "failed", "cancelled", "interrupted"}
_TASK_DIAGNOSTIC_SEAL_REASONS = {
    "succeeded": "ok",
    "failed": "degraded",
    "cancelled": "safe",
    "interrupted": "unavailable",
}
_TASK_DIAGNOSTIC_COMPLETENESS = {
    "complete",
    "truncated_prefix",
    "restarted",
    "restarted_truncated_prefix",
}
_TASK_DIAGNOSTIC_REASON_CODES = {
    "ok",
    "safe",
    "absent",
    "disabled",
    "not_applicable",
    "unsupported",
    "configured_not_checked",
    "stale",
    "probe_failed",
    "invalid_configuration",
    "not_ready",
    "unavailable",
    "degraded",
    "unsafe",
    "busy",
    "recovery_guard",
    "stop_unproven",
    "required_component_missing",
    "required_component_unavailable",
    "required_component_degraded",
    "required_component_unknown",
    "optional_component_degraded",
    "optional_component_unknown",
    "all_required_healthy",
    "unknown_value",
}


def _empty_task_diagnostics(availability: str) -> dict:
    return {
        "availability": availability,
        "tasks_sampled": None,
        "tasks_available": None,
        "tasks_not_retained": None,
        "truncated": False,
        "operation_counts": None,
        "operation_duration_seconds": None,
        "lease_outcomes": None,
        "recovery_outcomes": None,
        "terminal_outcomes": None,
    }


def observe_task_diagnostics(clients, aliases, *, max_tasks: int = 8) -> dict:
    """Aggregate bounded task traces obtained only through signed Core-owned scopes."""
    selected = tuple(aliases)
    if not selected:
        return _empty_task_diagnostics("not_applicable")
    if (
        not isinstance(clients, dict)
        or type(max_tasks) is not int
        or not 1 <= max_tasks <= 8
        or len(selected) > 16
        or any(not isinstance(alias, str) or not 1 <= len(alias) <= 32 for alias in selected)
        or len(set(selected)) != len(selected)
    ):
        return _empty_task_diagnostics("not_verified")

    async def inspect():
        semaphore = asyncio.Semaphore(4)

        async def list_page(alias):
            client = clients.get(alias)
            if client is None:
                raise ValueError("signed task-list client is unavailable")
            async with semaphore:
                page = await client.call(
                    "task.list",
                    {"workdir": alias, "status": "all", "limit": max_tasks},
                )
            if (
                not isinstance(page, dict)
                or set(page) != {"tasks", "next_cursor"}
                or not isinstance(page["tasks"], list)
                or len(page["tasks"]) > max_tasks
                or (
                    page["next_cursor"] is not None
                    and (
                        not isinstance(page["next_cursor"], str)
                        or not 1 <= len(page["next_cursor"]) <= 2048
                    )
                )
            ):
                raise ValueError("signed task-list response is invalid")
            return alias, client, page

        async with asyncio.timeout(10):
            pages = await asyncio.gather(*(list_page(alias) for alias in sorted(selected)))
            candidates = []
            seen = set()
            truncated = False
            for alias, client, page in pages:
                truncated = truncated or page["next_cursor"] is not None
                for task in page["tasks"]:
                    if not isinstance(task, dict) or task.get("workdir") != alias:
                        raise ValueError("signed task-list row is invalid")
                    task_id = task.get("task_id")
                    created_at = task.get("created_at")
                    if (
                        not isinstance(task_id, str)
                        or not 1 <= len(task_id) <= 256
                        or task_id in seen
                        or not isinstance(created_at, str)
                        or not 1 <= len(created_at) <= 64
                    ):
                        raise ValueError("signed task-list identity is invalid")
                    created = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
                    if created.tzinfo is None:
                        raise ValueError("task creation time has no timezone")
                    seen.add(task_id)
                    candidates.append((created.timestamp(), task_id, alias, client))

            candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
            if len(candidates) > max_tasks:
                truncated = True
            selected_tasks = candidates[:max_tasks]

            async def read_diagnostics(item):
                _, task_id, alias, client = item
                async with semaphore:
                    result = await client.call(
                        "diagnostics.task", {"task_id": task_id, "workdir": alias}
                    )
                return task_id, result

            projections = await asyncio.gather(*(read_diagnostics(item) for item in selected_tasks))

        operation_counts = {kind: 0 for kind in _TASK_DIAGNOSTIC_KINDS}
        operation_durations = {kind: 0.0 for kind in _TASK_DIAGNOSTIC_KINDS}
        lease_outcomes = {"acquired": 0, "busy": 0, "failure": 0}
        recovery_outcomes = {"success": 0, "failure": 0, "unknown": 0}
        terminal_outcomes = {name: 0 for name in sorted(_TASK_DIAGNOSTIC_TERMINAL_OUTCOMES)}
        available = 0
        not_retained = 0
        partial = False

        for task_id, raw in projections:
            if not isinstance(raw, dict) or type(raw.get("catalog_version")) is not int:
                raise ValueError("task diagnostic projection is invalid")
            disposition = raw.get("disposition")
            if disposition in {"unknown_task", "not_retained"}:
                if set(raw) - {"catalog_version", "disposition", "reason"}:
                    raise ValueError("not-retained task projection is invalid")
                not_retained += 1
                partial = True
                continue
            required = {
                "catalog_version",
                "disposition",
                "task_id",
                "runtime_family",
                "status",
                "completeness",
                "operations",
                "terminal_seal",
                "rollups",
            }
            if disposition != "available" or set(raw) != required:
                raise ValueError("task diagnostic disposition is invalid")
            if (
                raw["task_id"] != task_id
                or raw["runtime_family"] not in _TASK_DIAGNOSTIC_RUNTIME_FAMILIES
                or raw["status"] not in ({"active"} | _TASK_DIAGNOSTIC_TERMINAL_OUTCOMES)
                or raw["completeness"] not in _TASK_DIAGNOSTIC_COMPLETENESS
                or not isinstance(raw["operations"], list)
                or len(raw["operations"]) > 64
                or not isinstance(raw["rollups"], dict)
            ):
                raise ValueError("task diagnostic fields are invalid")
            seal = raw["terminal_seal"]
            if raw["status"] == "active":
                if seal is not None:
                    raise ValueError("active task diagnostic has a terminal seal")
            else:
                seal_fields = {
                    "outcome",
                    "reason_code",
                    "wall_clock_seconds",
                    "terminal_completed_at",
                    "completeness",
                }
                if not isinstance(seal, dict) or set(seal) != seal_fields:
                    raise ValueError("terminal task diagnostic seal is invalid")
                if (
                    seal["outcome"] != raw["status"]
                    or seal["reason_code"] != _TASK_DIAGNOSTIC_SEAL_REASONS[raw["status"]]
                    or seal["completeness"] != raw["completeness"]
                ):
                    raise ValueError("terminal task diagnostic seal is inconsistent")
                for field in ("wall_clock_seconds", "terminal_completed_at"):
                    value = seal[field]
                    if (
                        isinstance(value, bool)
                        or not isinstance(value, (int, float))
                        or not math.isfinite(value)
                        or value < 0
                        or value > 1_000_000_000_000
                    ):
                        raise ValueError("terminal task diagnostic seal value is invalid")
                terminal_outcomes[raw["status"]] += 1
            if raw["completeness"] != "complete":
                partial = True
            previous_sequence = -1
            for operation in raw["operations"]:
                if not isinstance(operation, dict):
                    raise ValueError("task diagnostic operation is invalid")
                required_operation = {"kind", "duration_seconds", "sequence"}
                optional_operation = {
                    "outcome",
                    "reason_code",
                    "runtime_family",
                    "interaction_class",
                }
                if (
                    not required_operation.issubset(operation)
                    or set(operation) - required_operation - optional_operation
                ):
                    raise ValueError("task diagnostic operation fields are invalid")
                kind = operation["kind"]
                duration = operation["duration_seconds"]
                sequence = operation["sequence"]
                if (
                    kind not in _TASK_DIAGNOSTIC_KINDS
                    or isinstance(duration, bool)
                    or not isinstance(duration, (int, float))
                    or not math.isfinite(duration)
                    or duration < 0
                    or type(sequence) is not int
                    or sequence != previous_sequence + 1
                ):
                    raise ValueError("task diagnostic operation values are invalid")
                previous_sequence = sequence
                outcome = operation.get("outcome")
                if outcome is not None:
                    domain = (
                        {"acquired", "busy", "failure"}
                        if kind == "agent.lease_acquire"
                        else {"success", "failure", "unknown"}
                        if kind == "agent.recovery"
                        else _TASK_DIAGNOSTIC_TERMINAL_OUTCOMES | {"started"}
                    )
                    if outcome not in domain:
                        raise ValueError("task diagnostic outcome is invalid")
                reason = operation.get("reason_code")
                if reason is not None and reason not in _TASK_DIAGNOSTIC_REASON_CODES:
                    raise ValueError("task diagnostic reason is invalid")
                family = operation.get("runtime_family")
                if family is not None and family not in _TASK_DIAGNOSTIC_RUNTIME_FAMILIES:
                    raise ValueError("task diagnostic runtime family is invalid")
                interaction = operation.get("interaction_class")
                if kind == "agent.waiting_external":
                    if interaction not in {"approval", "question"}:
                        raise ValueError("task diagnostic interaction class is invalid")
                elif interaction is not None:
                    raise ValueError("task diagnostic interaction class is invalid")
                operation_counts[kind] += 1
                operation_durations[kind] += float(duration)
                if not math.isfinite(operation_durations[kind]):
                    raise ValueError("task diagnostic duration overflowed")
                if kind == "agent.lease_acquire" and outcome is not None:
                    lease_outcomes[outcome] += 1
                if kind == "agent.recovery" and outcome is not None:
                    recovery_outcomes[outcome] += 1
            available += 1

        availability = "partial" if partial else "truncated" if truncated else "known"
        return {
            "availability": availability,
            "tasks_sampled": len(selected_tasks),
            "tasks_available": available,
            "tasks_not_retained": not_retained,
            "truncated": truncated,
            "operation_counts": operation_counts,
            "operation_duration_seconds": {
                kind: round(value, 3) for kind, value in operation_durations.items()
            },
            "lease_outcomes": lease_outcomes,
            "recovery_outcomes": recovery_outcomes,
            "terminal_outcomes": terminal_outcomes,
        }

    try:
        return asyncio.run(inspect())
    except Exception:  # noqa: BLE001 - task IDs and raw Bridge evidence stay local
        return _empty_task_diagnostics("not_verified")


def _empty_runtime_readiness(availability: str) -> dict:
    return {"availability": availability, "runtimes": []}


def observe_runtime_readiness(clients, aliases, *, explicit_workdir: bool = False) -> dict:
    """Probe only authorized local runtime adapters through signed read-only RPC."""
    selected = tuple(aliases)
    if not selected:
        return _empty_runtime_readiness("not_applicable")
    if (
        not isinstance(clients, dict)
        or type(explicit_workdir) is not bool
        or len(selected) > 16
        or any(not isinstance(alias, str) or not alias or len(alias) > 32 for alias in selected)
        or len(set(selected)) != len(selected)
    ):
        return _empty_runtime_readiness("not_verified")

    requests = []
    for alias in sorted(selected):
        client = clients.get(alias)
        if client is None:
            return _empty_runtime_readiness("not_verified")
        requests.append((alias, client))

    async def inspect():
        semaphore = asyncio.Semaphore(4)

        async def fetch(alias, client):
            async with semaphore:
                params = {"workdir": alias} if explicit_workdir else {}
                return await client.call("runtime.list", params)

        async with asyncio.timeout(10):
            results = await asyncio.gather(*(fetch(alias, client) for alias, client in requests))

        catalog = {}
        for response in results:
            if not isinstance(response, dict) or not isinstance(response.get("runtimes"), list):
                raise ValueError("signed runtime catalog is invalid")
            entries = response["runtimes"]
            if len(entries) > 16:
                raise ValueError("signed runtime catalog exceeds limit")
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ValueError("signed runtime entry is invalid")
                name, available = entry.get("name"), entry.get("available")
                if (
                    not isinstance(name, str)
                    or not 1 <= len(name) <= 32
                    or name[0] not in "abcdefghijklmnopqrstuvwxyz"
                    or any(char not in "abcdefghijklmnopqrstuvwxyz0123456789_-" for char in name)
                    or type(available) is not bool
                ):
                    raise ValueError("signed runtime entry is invalid")
                previous = catalog.get(name)
                if previous is not None and previous is not available:
                    raise ValueError("runtime availability changed during observation")
                catalog[name] = available
                if len(catalog) > 16:
                    raise ValueError("runtime inventory exceeds limit")
        return {
            "availability": "known",
            "runtimes": [{"name": name, "available": catalog[name]} for name in sorted(catalog)],
        }

    try:
        return asyncio.run(inspect())
    except Exception:  # noqa: BLE001 - runtime details and provider errors stay local
        return _empty_runtime_readiness("not_verified")


def _safe_runtime_readiness(raw) -> dict:
    if raw is None:
        return _empty_runtime_readiness("not_checked")
    if not isinstance(raw, dict):
        return _empty_runtime_readiness("not_verified")
    availability = raw.get("availability")
    if not isinstance(availability, str):
        return _empty_runtime_readiness("not_verified")
    if availability in {"not_checked", "not_verified", "not_applicable"}:
        return _empty_runtime_readiness(availability)
    if availability != "known":
        return _empty_runtime_readiness("not_verified")
    rows = raw.get("runtimes")
    if not isinstance(rows, list) or len(rows) > 16:
        return _empty_runtime_readiness("not_verified")
    catalog = {}
    for row in rows:
        if not isinstance(row, dict):
            return _empty_runtime_readiness("not_verified")
        name, available = row.get("name"), row.get("available")
        if (
            not isinstance(name, str)
            or not 1 <= len(name) <= 32
            or name[0] not in "abcdefghijklmnopqrstuvwxyz"
            or any(char not in "abcdefghijklmnopqrstuvwxyz0123456789_-" for char in name)
            or type(available) is not bool
            or name in catalog
        ):
            return _empty_runtime_readiness("not_verified")
        catalog[name] = available
    return {
        "availability": "known",
        "runtimes": [{"name": name, "available": catalog[name]} for name in sorted(catalog)],
    }


def _safe_active_task_summary(raw) -> dict:
    if not isinstance(raw, dict):
        return _empty_active_task_summary("not_checked")
    availability = raw.get("availability")
    if not isinstance(availability, str):
        return _empty_active_task_summary("not_verified")
    if availability in {"not_checked", "not_verified", "not_applicable"}:
        return _empty_active_task_summary(availability)
    if availability not in {"known", "truncated"}:
        return _empty_active_task_summary("not_verified")
    fields = (
        "active",
        "queued",
        "starting",
        "running",
        "waiting_for_approval",
        "waiting_for_question",
        "pending_interactions",
    )
    counts = {name: raw.get(name) for name in fields}
    if any(type(value) is not int or not 0 <= value <= 10_000 for value in counts.values()):
        return _empty_active_task_summary("not_verified")
    if (
        counts["active"] != sum(counts[name] for name in fields[1:6])
        or counts["pending_interactions"] > counts["active"]
    ):
        return _empty_active_task_summary("not_verified")
    return {"availability": availability, **counts}


def _safe_task_diagnostics(raw) -> dict:
    if raw is None:
        return _empty_task_diagnostics("not_checked")
    if not isinstance(raw, dict):
        return _empty_task_diagnostics("not_verified")
    availability = raw.get("availability")
    if not isinstance(availability, str):
        return _empty_task_diagnostics("not_verified")
    if availability in {"not_checked", "not_verified", "not_applicable"}:
        return _empty_task_diagnostics(availability)
    if availability not in {"known", "partial", "truncated"}:
        return _empty_task_diagnostics("not_verified")
    sampled, available, missing = (
        raw.get("tasks_sampled"),
        raw.get("tasks_available"),
        raw.get("tasks_not_retained"),
    )
    truncated = raw.get("truncated")
    if (
        not all(type(v) is int and 0 <= v <= 8 for v in (sampled, available, missing))
        or available + missing != sampled
        or type(truncated) is not bool
    ):
        return _empty_task_diagnostics("not_verified")
    if availability == "known" and (missing != 0 or truncated):
        return _empty_task_diagnostics("not_verified")
    if availability == "truncated" and (missing != 0 or not truncated or sampled == 0):
        return _empty_task_diagnostics("not_verified")
    if availability == "partial" and sampled == 0:
        return _empty_task_diagnostics("not_verified")

    count_fields = {
        "operation_counts": _TASK_DIAGNOSTIC_KINDS,
        "lease_outcomes": ("acquired", "busy", "failure"),
        "recovery_outcomes": ("success", "failure", "unknown"),
        "terminal_outcomes": tuple(sorted(_TASK_DIAGNOSTIC_TERMINAL_OUTCOMES)),
    }
    clean = {}
    for field, names in count_fields.items():
        values = raw.get(field)
        if (
            not isinstance(values, dict)
            or set(values) != set(names)
            or any(type(value) is not int or not 0 <= value <= 512 for value in values.values())
        ):
            return _empty_task_diagnostics("not_verified")
        clean[field] = dict(values)
    operation_counts = clean["operation_counts"]
    if (
        sum(operation_counts.values()) > available * 64
        or sum(clean["lease_outcomes"].values()) > operation_counts["agent.lease_acquire"]
        or sum(clean["recovery_outcomes"].values()) > operation_counts["agent.recovery"]
        or sum(clean["terminal_outcomes"].values()) > available
    ):
        return _empty_task_diagnostics("not_verified")

    durations = raw.get("operation_duration_seconds")
    if (
        not isinstance(durations, dict)
        or set(durations) != set(_TASK_DIAGNOSTIC_KINDS)
        or any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or value < 0
            or value > 1_000_000_000_000
            or not math.isfinite(value)
            for value in durations.values()
        )
    ):
        return _empty_task_diagnostics("not_verified")
    return {
        "availability": availability,
        "tasks_sampled": sampled,
        "tasks_available": available,
        "tasks_not_retained": missing,
        "truncated": truncated,
        **clean,
        "operation_duration_seconds": {
            name: round(float(durations[name]), 3) for name in _TASK_DIAGNOSTIC_KINDS
        },
    }


def _safe_guard_presence(raw) -> dict:
    """Keep only counts of observed guard artifacts, not their content or meaning."""
    if raw is None:
        availability = "not_checked"
    elif not isinstance(raw, dict):
        availability = "not_verified"
    else:
        availability = raw.get("availability")
        if availability == "known":
            checked, present = raw.get("checked"), raw.get("present")
            if (
                type(checked) is int
                and type(present) is int
                and 1 <= checked <= 16
                and 0 <= present <= checked
            ):
                return {"availability": "known", "checked": checked, "present": present}
        if availability not in ("not_checked", "not_verified", "not_applicable"):
            availability = "not_verified"
    return {"availability": availability, "checked": None, "present": None}


def _safe_owner_guard_inventory(raw) -> dict:
    """Allowlist bounded Owner-wide guard counts; never expose filenames or payloads."""
    unavailable = {
        "configured_alias_count": None,
        "recognized_guard_artifact_count": None,
        "matched_guard_artifact_count": None,
        "unmatched_guard_artifact_count": None,
    }
    if raw is None:
        availability = "not_checked"
    elif not isinstance(raw, dict):
        availability = "not_verified"
    else:
        availability = raw.get("availability")
        if availability == "known":
            configured = raw.get("configured_alias_count")
            recognized = raw.get("recognized_guard_artifact_count")
            matched = raw.get("matched_guard_artifact_count")
            unmatched = raw.get("unmatched_guard_artifact_count")
            if (
                all(type(value) is int for value in (configured, recognized, matched, unmatched))
                and 0 <= configured <= 16
                and 0 <= recognized <= 512
                and 0 <= matched <= configured
                and 0 <= unmatched <= recognized
                and recognized == matched + unmatched
            ):
                return {
                    "availability": "known",
                    "configured_alias_count": configured,
                    "recognized_guard_artifact_count": recognized,
                    "matched_guard_artifact_count": matched,
                    "unmatched_guard_artifact_count": unmatched,
                }
        if availability not in ("not_checked", "not_verified", "not_applicable"):
            availability = "not_verified"
    return {"availability": availability, **unavailable}


def _native_observations(raw) -> dict:
    """Allowlist local process, Bridge RPC, and aggregate Agent task evidence."""
    states = {
        "not_checked",
        "not_verified",
        "not_registered",
        "needs_approval",
        "offline",
        "owner_alive",
        "running",
        "disabled",
    }
    result = {
        "source": "none",
        "bridge_process": "not_checked",
        "bridge_admission": "not_checked",
        "bridge_rpc": "not_checked",
        "connector_inventory": "not_checked",
        "connectors": [],
        "agent_tasks": _empty_active_task_summary("not_checked"),
        "agent_diagnostics": _empty_task_diagnostics("not_checked"),
        "runtime_readiness": _empty_runtime_readiness("not_checked"),
        "guard_presence": _safe_guard_presence(None),
        "owner_guard_inventory": _safe_owner_guard_inventory(None),
    }
    if not isinstance(raw, dict):
        return result
    source = raw.get("source")
    if source not in ("linux_managed", "macos_service_manager", "windows_task_scheduler"):
        return result
    result["source"] = source
    result["agent_tasks"] = _safe_active_task_summary(raw.get("agent_tasks"))
    result["agent_diagnostics"] = _safe_task_diagnostics(raw.get("agent_diagnostics"))
    result["runtime_readiness"] = _safe_runtime_readiness(raw.get("runtime_readiness"))
    result["guard_presence"] = _safe_guard_presence(raw.get("guard_presence"))
    result["owner_guard_inventory"] = _safe_owner_guard_inventory(raw.get("owner_guard_inventory"))
    state = raw.get("bridge_process")
    if isinstance(state, str) and state in states:
        result["bridge_process"] = state
    phase = raw.get("bridge_admission")
    if phase in ("blocked", "authorized", "applied", "failed", "not_verified"):
        result["bridge_admission"] = phase
    rpc = raw.get("bridge_rpc")
    if rpc in ("not_checked", "not_applicable", "not_verified", "unavailable", "ready"):
        result["bridge_rpc"] = rpc
    inventory = raw.get("connector_inventory")
    if inventory not in ("known", "not_supported", "not_verified", "truncated"):
        return result
    rows = raw.get("connectors")
    if not isinstance(rows, list):
        return result
    for row in rows[:16]:
        if not isinstance(row, dict):
            result["connector_inventory"] = "not_verified"
            return result
        provider, state = row.get("provider"), row.get("state")
        if provider not in ("cloudflare", "openai") or not isinstance(state, str):
            result["connector_inventory"] = "not_verified"
            return result
        if state not in states:
            state = "not_verified"
        result["connectors"].append({"provider": provider, "state": state})
    result["connector_inventory"] = "truncated" if len(rows) > 16 else inventory
    return result


def _observe_native(backend) -> dict:
    try:
        return _native_observations(backend.support_observations())
    except Exception:  # noqa: BLE001 - optional diagnostics must not erase Core evidence
        return _native_observations(None)


def support_bundle_result(
    target: str,
    preview: dict,
    *,
    bridge_mode: str,
    platform_name: str,
    native_observations: dict | None = None,
) -> dict:
    """Create a shareable report with aggregate task counts but no task content or secrets."""
    native = _native_observations(native_observations)
    bridge_availability = "disabled" if bridge_mode == "disabled" else native["bridge_rpc"]
    return {
        "schema_version": 1,
        "server_version": SERVER_VERSION,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "platform": platform_name,
        "target_kind": "core",
        "target_id": target,
        "core": {
            "component_state": preview.get("component_state", "unknown"),
            "configuration_state": preview.get("configuration_state", "unknown"),
            "change_detected": preview.get("change_detected"),
            "restart_required": preview.get("restart_required"),
            "reason_code": preview.get("reason_code"),
        },
        "bridge": {
            "mode": bridge_mode,
            "availability": bridge_availability,
        },
        "connectors": {
            "ownership": "independent",
            # Process state is useful local evidence, but never proves public MCP ingress.
            "availability": "not_checked",
            "process_inventory": native["connector_inventory"],
            "processes": native["connectors"],
        },
        "configuration_preview": preview,
        "native_observations": native,
        "agent_tasks": native["agent_tasks"],
        "logs": {
            "status": "omitted",
            "reason": (
                "Raw logs may contain secrets, private paths, request tokens, and task content; "
                "bounded Core-scoped task diagnostics are summarized separately."
            ),
        },
        "limitations": [
            (
                "A successful signed Bridge ping verifies local RPC for the probed authorized "
                "workdir(s); it does not establish account authentication, task execution or "
                "public ingress."
            ),
            (
                "Runtime availability is a local adapter probe; it does not prove account "
                "authentication or model availability"
            ),
            "Connector process observations do not establish public ingress readiness",
            "Task counts and diagnostic summaries are bounded point-in-time Core-owned "
            "observations; task IDs, aliases, prompts, results and provider payloads are omitted",
            "Writer-lease liveness is not checked; guard presence is attachment-scoped "
            "metadata only, not a recovery or quiescence determination",
            "Raw log records, file contents, credentials and grants are omitted",
        ],
    }


def run_operator(factory, argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="serverfs-managed-instance")
    parser.add_argument(
        "operation",
        choices=("config-path", "preview", "support-bundle", "validate", "restart", "status"),
    )
    parser.add_argument("--instance", required=True)
    parser.add_argument("--json", action="store_true", help="JSON result (default)")
    args = parser.parse_args(argv)
    target, operation = args.instance, args.operation
    backend = None
    observation = {}
    native_observations = None
    code, reason = 0, None
    try:
        valid_id(target)
        if target == DEFAULT_INSTANCE_ID:
            raise OperatorRefusal("COMPONENT_NOT_INSTALLED")
        backend = factory(target)
        if operation == "config-path":
            path = backend.config_path()
            if not isinstance(path, Path) or not path.is_absolute():
                raise OperatorRefusal("PRIVATE_INPUT_UNSAFE")
            print(path)
            return 0
        if operation in {"preview", "support-bundle"}:
            preview = backend.preview()
            if operation == "support-bundle":
                native_observations = _observe_native(backend)
            observation = (
                preview
                if operation == "preview"
                else support_bundle_result(
                    target,
                    preview,
                    bridge_mode=_bridge_mode(backend),
                    platform_name=sys.platform,
                    native_observations=native_observations,
                )
            )
            print(json.dumps(observation, sort_keys=True))
            return _preview_exit_code(preview)
        if operation == "validate":
            observation = backend.validate()
        elif operation == "status":
            observation = backend.status()
        else:
            result = backend.restart()
            observation = backend.status()
            if result.get("configuration_changed"):
                code, reason = 5, "CONFIG_CHANGED"
            elif observation.get("configuration_state") == "pending":
                code, reason = 5, "CONFIG_CHANGED"
            elif (
                observation.get("configuration_state") != "applied"
                or not result.get("effective_revision")
                or observation.get("effective_revision") != result.get("effective_revision")
                or observation.get("configured_revision") != result.get("effective_revision")
                or observation.get("component_state") != "ready"
            ):
                code, reason = 4, "GENERATION_MISMATCH"
    except Exception as exc:  # noqa: BLE001 - redact all native diagnostics
        code, reason = _error(exc)
        if backend is not None and operation == "support-bundle" and native_observations is None:
            # Preserve independent Bridge/Connector evidence when Core preview fails.
            native_observations = _observe_native(backend)
        if backend is not None and operation not in {"config-path", "preview", "support-bundle"}:
            try:
                observation = backend.status()
            except Exception:  # noqa: BLE001 - do not manufacture effective authority
                observation = {}
    if operation == "config-path":
        print(reason, file=sys.stderr)
        return code
    if operation in {"preview", "support-bundle"}:
        preview = preview_result(
            target, observation, container_action="unknown", reason_code=reason
        )
        result = (
            preview
            if operation == "preview"
            else support_bundle_result(
                preview["target_id"],
                preview,
                bridge_mode=_bridge_mode(backend),
                platform_name=sys.platform,
                native_observations=native_observations,
            )
        )
        print(json.dumps(result, sort_keys=True))
        return code
    print(json.dumps(_envelope(target, operation, observation, code, reason), sort_keys=True))
    return code
