"""Versioned local operator result envelope for the managed Core slice.

No network-facing methods and no private data in diagnostic output.
Platform backends own native validation and lifecycle authority.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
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


def preview_result(
    target: str,
    observation: dict,
    *,
    container_action: str,
    reason_code: str | None = None,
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

    if reason_code == "BUSY":
        outcome = "blocked"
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
        "affected_components": ["core"] if restart_required is True else [],
        "container_action": container_action,
        "container_recreation_required": recreation,
        "owner_authorization_required": owner_authorization_required,
        "active_task_conflicts": "not_checked",
        "before_after_capability_diff": "unavailable_without_persisted_effective_policy_snapshot",
        "reason_code": reason_code,
        "limitations": [
            "field-level before/after policy diff is unavailable without a "
            "persisted effective-policy snapshot",
            "active task and writer-lease conflicts are not checked by this preview",
            "Connector lifecycle is independent; this preview reports only "
            "the selected Core impact",
        ],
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


def support_bundle_result(
    target: str,
    preview: dict,
    *,
    bridge_mode: str,
    platform_name: str,
) -> dict:
    """Create a shareable report without raw logs, paths, credentials, or task data."""
    return {
        "schema_version": 1,
        "server_version": SERVER_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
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
            "availability": "disabled" if bridge_mode == "disabled" else "not_checked",
        },
        "connectors": {
            "ownership": "independent",
            "availability": "not_checked",
        },
        "configuration_preview": preview,
        "logs": {
            "status": "omitted",
            "reason": (
                "Raw logs may contain secrets, private paths, request tokens, and task content; "
                "this report contains only redacted state and stable reason codes."
            ),
        },
        "limitations": [
            "Bridge readiness is not asserted by this Core-scoped report",
            "Connector processes are independently managed and are not probed here",
            "Raw log records, file contents, credentials, grants, "
            "and task prompts/results are omitted",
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
            observation = (
                preview
                if operation == "preview"
                else support_bundle_result(
                    target,
                    preview,
                    bridge_mode=_bridge_mode(backend),
                    platform_name=sys.platform,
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
        if backend is not None and operation != "config-path":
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
            )
        )
        print(json.dumps(result, sort_keys=True))
        return code
    print(json.dumps(_envelope(target, operation, observation, code, reason), sort_keys=True))
    return code
