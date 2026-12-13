"""Local status for managed file-only Core; no lifecycle authority."""

from __future__ import annotations

from serverfs_mcp.managed_activation import ActivationError, lock_active, read_record
from serverfs_mcp.managed_policy_input import file_core_revision, owned_core_revision

from . import storage
from .readiness import effective_policy_revision
from .runtime import (
    _core_configuration,
    _managed_core_candidate,
    capture_managed_owned,
    capture_managed_owned_update,
    capture_managed_shared,
)
from .spec import Manifest


def configuration_status(
    manifest: Manifest, service_status: dict, *, observation_only=False
) -> dict:
    """Disk policy is independent of the verified live process stamp."""
    configured = None
    effective = None
    invalid = False
    try:
        if manifest.settings.get("policy_mode") == "managed-owned":
            try:
                candidate, _, binding, _, _ = capture_managed_owned(manifest)
                configured = owned_core_revision(candidate, binding.managed_generation)
            except Exception:  # noqa: BLE001 - the edited policy may need Owner reconciliation
                candidate, _, receipt, _, _ = capture_managed_owned_update(
                    manifest, observation_only=observation_only
                )
                configured = owned_core_revision(candidate, receipt["generation"])
        elif manifest.settings.get("policy_mode") == "managed-shared":
            candidate, _, binding, _, _ = capture_managed_shared(manifest)
            configured = owned_core_revision(candidate, binding.managed_generation)
        else:
            candidate = _managed_core_candidate(manifest)
            _core_configuration(manifest, candidate=candidate)
            configured = file_core_revision(candidate)
    except Exception:  # noqa: BLE001 - status must not leak private input details
        invalid = True
    if service_status.get("running") is True and service_status.get("readiness") == "verified":
        effective = effective_policy_revision(manifest)
    try:
        gate = read_record(storage.home("core", manifest.instance_id), sid=manifest.sid)
    except ActivationError:
        gate = None
    if gate is not None and gate.phase == "failed":
        state = "failed"
    elif invalid:
        state = "invalid"
    elif gate is not None and gate.phase in {"blocked", "authorized"}:
        active = lock_active(
            storage.home("core", manifest.instance_id),
            sid=manifest.sid,
            admission=gate.phase == "authorized",
        )
        state = "applying" if active else "failed"
    elif effective is None:
        state = "unknown" if service_status.get("running") else "pending"
    elif gate is None or gate.revision != effective:
        state = "unknown"
    else:
        state = "applied" if configured == effective else "pending"
    return {
        "activation_phase": gate.phase if gate is not None else None,
        "configured_revision": configured,
        "effective_revision": effective,
        "configuration_state": state,
    }
