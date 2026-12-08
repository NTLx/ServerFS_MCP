"""Versioned local operator result envelope for the managed Core slice.

No network-facing methods and no private data in diagnostic output.
Platform backends own native validation and lifecycle authority.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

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


def run_operator(factory, argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="serverfs-managed-instance")
    parser.add_argument("operation", choices=("config-path", "validate", "restart", "status"))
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
        import sys

        print(reason, file=sys.stderr)
        return code
    print(json.dumps(_envelope(target, operation, observation, code, reason), sort_keys=True))
    return code
