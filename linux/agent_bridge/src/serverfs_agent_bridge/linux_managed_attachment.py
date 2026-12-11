"""Read-only verification of an unchanged, independently installed managed owner.

Only a Core-facing nonsecret receipt leaves the pinned Bridge interpreter.
No task database access, service mutation, or credential publication.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import sys
from pathlib import Path

from .config import BridgeConfig
from .core_grants import _id, core_workdir_policy_digest
from .core_grants_private import _parse_grants
from .linux_managed_owner_process import capture_running_owner, require_inactive_owner
from .managed_owner_gate import owner_admission
from .managed_owner_state import _read, read_owner_state, verify_prepared_grants
from .sync_config import _policy_matches


def _capture_attachment(
    bridge_id: str,
    core_id: str,
    request: dict | None,
    *,
    shared: bool = False,
):
    _id(bridge_id)
    _id(core_id)
    if bridge_id == core_id or "default" in (bridge_id, core_id):
        raise ValueError("named independent owner required")
    root = Path.home() / ".config/serverfs-agent-bridge/instances" / bridge_id
    document = _read(root, "config.json", 0o600)
    config = BridgeConfig.from_document(document)
    generation = config.managed_generation
    if (
        config.bridge_id != bridge_id
        or generation is None
        or config.protocol_mode != "v2"
        or config.lease_key != "alias"
        or config.allowed_peer_uid != os.getuid()
        or config.allowed_peer_gid != os.getgid()
        or config.state_dir != root / "bridge/state"
        or config.lock_dir != root / "bridge/locks"
        or config.socket_path != root / "bridge/run/bridge.sock"
        or (not shared and request is not None and not _policy_matches(document, request))
    ):
        raise ValueError("owner policy change requires coordinated activation")
    if shared:
        from .managed_shared_owner_state import read_shared_owner_state
        from .managed_shared_reconciliation import capture_shared_scope, verify_shared_grants

        state = read_shared_owner_state(root, bridge_id=bridge_id)
        owner_scope = capture_shared_scope(tuple(config.policies._by_alias.values()))
        if state.prepared_generation != generation or state.prepared_scope != owner_scope:
            raise ValueError("Shared owner policy differs")
        active = {grant.core_id: grant for grant in state.expected_grants()}
        credential = active.get(core_id)
        if credential is None or not isinstance(request, dict):
            raise ValueError("Shared owner authorization required")
        aliases = {alias for alias, _ in credential.workdirs}
        projection = {
            **document,
            "workdirs": [w for w in document["workdirs"] if w["alias"] in aliases],
        }
        if not _policy_matches(projection, request):
            raise ValueError("Shared owner authorization required")
    else:
        state = read_owner_state(root, bridge_id=bridge_id, core_id=core_id)
        credential = state.credential
        aliases = {entry.alias for entry in state.prepared_scope}
    grants_doc = _read(config.state_dir, "core-grants.json", 0o600)
    if grants_doc.get("schema_version") != 3 or grants_doc.get("generation") != generation:
        raise ValueError("owner generation differs")
    grants = _parse_grants(grants_doc, bridge_id, config.policies)
    if shared:
        verify_shared_grants(state.expected_grants(), grants)
    else:
        verify_prepared_grants(state, generation=generation, grants=grants)
    binding_dir = root / "core-bindings" / core_id
    binding = _read(binding_dir, "core-bridge-binding.json", 0o400)
    if (
        set(binding)
        != {
            "schema_version",
            "generation",
            "instance_id",
            "core_id",
            "bridge_id",
            "key_id",
            "secret_hex",
            "socket_path",
            "workdirs",
        }
        or type(binding["schema_version"]) is not int
        or binding["schema_version"] != 3
        or binding["generation"] != generation
        or binding["instance_id"] != core_id
        or binding["core_id"] != core_id
        or binding["bridge_id"] != bridge_id
        or binding["key_id"] != credential.key_id
        or not isinstance(binding["secret_hex"], str)
        or not hmac.compare_digest(binding["secret_hex"], credential.secret.hex())
        or binding["socket_path"] != "/run/serverfs-agent-bridge/bridge.sock"
        or not isinstance(binding["workdirs"], list)
    ):
        raise ValueError("owner binding differs")
    slots = {}
    for entry in binding["workdirs"]:
        if not isinstance(entry, dict) or set(entry) != {
            "alias",
            "workdir_path",
            "policy_revision",
        }:
            raise ValueError("owner binding scope differs")
        alias, target = entry["alias"], entry["workdir_path"]
        if (
            alias in slots
            or target in slots.values()
            or not isinstance(target, str)
            or not re.fullmatch(r"/workdirs/(0[1-9]|1[0-6])", target)
            or entry["policy_revision"] != core_workdir_policy_digest(config.policies.get(alias))
        ):
            raise ValueError("owner binding scope differs")
        slots[alias] = target
    if set(slots) != aliases or (not slots and config.policies._by_alias):
        raise ValueError("owner binding scope differs")
    digest = hashlib.sha256(
        json.dumps([document, grants_doc, binding], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return (
        root,
        document,
        config,
        state,
        grants_doc,
        binding,
        {
            "generation": generation,
            "slots": slots,
            "revision": digest,
        },
    )


def inspect_staged_owned_attachment(
    bridge_id: str, core_id: str, request: dict, *, observation_only: bool = False
) -> dict:
    return _inspect_staged_attachment(
        bridge_id, core_id, request, shared=False, observation_only=observation_only
    )


def inspect_staged_shared_attachment(bridge_id: str, core_id: str, request: dict) -> dict:
    """Prove a staged attachment, never authorize or start its Shared owner."""
    return _inspect_staged_attachment(bridge_id, core_id, request, shared=True)


def _inspect_staged_attachment(
    bridge_id: str,
    core_id: str,
    request: dict,
    *,
    shared: bool,
    observation_only: bool = False,
) -> dict:
    """Read-only first-admission proof from the selected installed Bridge."""
    from contextlib import nullcontext

    from .linux_managed_owner_update import _hold_existing_leases, _service_action
    from .managed_owner_state import require_blocked_owner
    from .managed_reconciliation import capture_scope
    from .store import TaskStore

    captured = _capture_attachment(bridge_id, core_id, request, shared=shared)
    root, _, config, state, _, _, receipt = captured
    if shared:
        from .linux_managed_shared_update import (
            _capture_installed_shared,
            discover_shared_attachments,
        )
        from .managed_shared_reconciliation import capture_shared_scope

        capture_scope = capture_shared_scope

    def check_shared():
        if shared and (
            os.path.lexists(root / "legacy-v027-migration")
            or any(
                os.path.lexists(config.socket_path.parent / name)
                for name in (
                    "shared-commit.required",
                    "shared-commit.json",
                    "shared-probe.json",
                )
            )
            or _capture_installed_shared(root, bridge_id=bridge_id)[0] != state
            or discover_shared_attachments(root, bridge_id=bridge_id) != state.prepared_attachments
        ):
            raise ValueError("staged Shared topology differs")

    generation = receipt["generation"]

    def check():
        require_blocked_owner(config.state_dir, generation=generation, transaction=generation)
        check_shared()
        require_inactive_owner(bridge_id)
        _service_action(bridge_id, None, require_disabled=True)
        if (
            not receipt["slots"]
            or config.socket_path.exists()
            or config.socket_path.is_symlink()
            or capture_scope(tuple(config.policies._by_alias.values())) != state.prepared_scope
        ):
            raise ValueError("staged owner scope or native service differs")

    with nullcontext() if observation_only else _hold_existing_leases(config, state):
        check()
        repeated = _capture_attachment(bridge_id, core_id, request, shared=shared)
        if (
            repeated[-1] != receipt
            or repeated[3] != state
            or TaskStore.inspect_managed_transition_blockers(
                config.state_dir, core_id=core_id, rebound_aliases=()
            )
        ):
            raise ValueError("staged owner attachment or durable task state changed")
        check()
    return {**receipt, "invocation": None}


def inspect_attachment(
    bridge_id: str,
    core_id: str,
    request: dict | None,
    *,
    transaction: str | None = None,
    shared: bool = False,
) -> dict:
    from .managed_owner_gate import _directory
    from .managed_owner_gate import _read as _read_gate

    if shared and transaction is not None:
        raise ValueError("Shared Core cannot authorize owner activation")
    _, _, config, state, _, _, receipt = _capture_attachment(
        bridge_id, core_id, request, shared=shared
    )
    with _directory(config.state_dir) as parent:
        gate = _read_gate(parent)
        if (transaction is None and gate[0] != "applied") or (
            transaction is not None and (gate[0] != "authorized" or gate[2] != transaction)
        ):
            raise ValueError("owner activation phase differs")
    active = owner_admission(
        config.state_dir,
        receipt["generation"],
        shared_commit_directory=config.socket_path.parent if shared else None,
    )
    if not receipt["slots"]:

        def inactive():
            require_inactive_owner(bridge_id)
            if config.socket_path.exists() or config.socket_path.is_symlink():
                raise ValueError("dormant owner socket remains present")

        inactive()
        repeated = _capture_attachment(bridge_id, core_id, request, shared=shared)
        if repeated[-1] != receipt or repeated[3] != state or not active or not active():
            raise ValueError("dormant owner attachment changed")
        with _directory(config.state_dir) as parent:
            if _read_gate(parent) != gate:
                raise ValueError("dormant owner activation changed")
        inactive()
        return {**receipt, "invocation": None}
    with capture_running_owner(bridge_id) as running:
        if active is None or not active():
            raise ValueError("owner activation changed")
        repeated = _capture_attachment(bridge_id, core_id, request, shared=shared)
        if repeated[-1] != receipt or repeated[3] != state or not active():
            raise ValueError("owner attachment changed")
        with _directory(config.state_dir) as parent:
            if _read_gate(parent) != gate:
                raise ValueError("owner activation changed")
        return {**receipt, "invocation": running.invocation}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bridge-id", required=True)
    parser.add_argument("--core-id", required=True)
    args = parser.parse_args()
    try:
        raw = sys.stdin.buffer.read(256 * 1024 + 1)
        if not 0 < len(raw) <= 256 * 1024:
            raise ValueError("invalid input size")
        request = json.loads(raw)
        if not isinstance(request, dict):
            raise ValueError("invalid request")
        result = inspect_attachment(args.bridge_id, args.core_id, request)
    except Exception:  # noqa: BLE001 - never disclose private policy or credential diagnostics
        print("managed owner attachment refused", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
