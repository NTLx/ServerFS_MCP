"""Create and inspect a fresh native Shared owner; never start services.

The trusted native manager owns installation directories and publication of
the signed service manifest. This worker owns grants, policy, and task state.
"""

from __future__ import annotations

import json
import os
import secrets
import sys
from pathlib import Path

from .config import BridgeConfig
from .core_grants_private import _parse_grants
from .macos_owned_config import _config_document, _name, _owner_home, named_socket_path
from .managed_owner_gate import _directory, _pairs
from .managed_owner_state import _create, _read
from .managed_shared_owner_state import (
    discover_shared_attachments,
    read_shared_owner_state,
    stage_managed_shared_grants,
)
from .managed_shared_reconciliation import capture_shared_scope, verify_shared_grants

_METHODS = {"bridge.ping", "task.get", "task.list", "runtime.list"}


def _candidate(root, bridge_id, policy, generation):
    _owner_home(bridge_id, root)
    document = _config_document(bridge_id, root, policy, allow_test_fake=False)
    document.update(bridge_id=bridge_id, protocol_mode="v2", managed_generation=generation)
    config = BridgeConfig.from_document(document)
    if (
        config.lease_key != "alias"
        or config.enable_fake_runtime
        or config.codex.enabled
        or config.acp_profiles
        or any(
            p.repo_ops_enabled or p.mode.value == "disabled"
            for p in config.policies._by_alias.values()
        )
    ):
        raise ValueError("unsupported Shared owner containment")
    return document, config


def _attachments(rows, bridge_id, scope):
    if not isinstance(rows, list) or not 1 <= len(rows) <= 32:
        raise ValueError("invalid Shared installation inventory")
    available = {entry.alias for entry in scope}
    selected = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"core_id", "aliases", "methods"}:
            raise ValueError("invalid Shared attachment")
        core_id = _name(row["core_id"])
        aliases, methods = row["aliases"], row["methods"]
        if (
            core_id == bridge_id
            or core_id in selected
            or not isinstance(aliases, list)
            or not 1 <= len(aliases) <= 16
            or any(not isinstance(a, str) for a in aliases)
            or len(set(aliases)) != len(aliases)
            or not set(aliases) <= available
            or not isinstance(methods, list)
            or any(not isinstance(m, str) for m in methods)
            or len(set(methods)) != len(methods)
            or not set(methods) <= _METHODS
            or not {"bridge.ping", "task.get", "task.list"} <= set(methods)
        ):
            raise ValueError("unsupported Shared attachment scope")
        selected[core_id] = (sorted(aliases), sorted(methods))
    if {a for aliases, _ in selected.values() for a in aliases} != available:
        raise ValueError("Shared owner policy and attachments differ")
    return selected


def _binding(grant, config, generation):
    return {
        "schema_version": 3,
        "generation": generation,
        "bridge_id": config.bridge_id,
        "core_id": grant.core_id,
        "key_id": grant.key_id,
        "secret_hex": grant.secret.hex(),
        "bridge_config_path": str(config.state_dir.parent / "bridge.json"),
        "socket_path": str(config.socket_path),
        "workdirs": [
            {
                "alias": alias,
                "path": str(config.policies.get(alias).host_path),
                "policy_revision": revision,
            }
            for alias, revision in grant.workdirs
        ],
    }


def stage(root, bridge_id, request):
    if set(request) != {"policy", "attachments"}:
        raise ValueError("invalid Shared installation request")
    generation = secrets.token_hex(16)
    document, config = _candidate(root, bridge_id, request["policy"], generation)
    scope = capture_shared_scope(tuple(config.policies._by_alias.values()))
    selected = _attachments(request["attachments"], bridge_id, scope)
    indexed = {entry.alias: entry for entry in scope}
    grants = []
    for core_id, (aliases, methods) in sorted(selected.items()):
        if os.path.lexists(root.parents[3] / core_id):
            raise ValueError("Shared Core identity already installed")
        grants.append(
            {
                "core_id": core_id,
                "key_id": "k-" + secrets.token_hex(12),
                "secret_hex": secrets.token_hex(32),
                "methods": methods,
                "workdirs": [
                    {
                        "alias": alias,
                        "policy_sha256": indexed[alias].policy_revision,
                        "root_sha256": indexed[alias].root_digest,
                    }
                    for alias in aliases
                ],
            }
        )
    socket = named_socket_path(bridge_id)
    if os.path.lexists(socket.parent):
        raise ValueError("Shared owner socket namespace occupied")
    with _directory(root), _directory(config.state_dir), _directory(config.lock_dir):
        if set(p.name for p in root.iterdir()) != {"serverfs.toml", "state", "locks"}:
            raise ValueError("Shared owner installation already contains state")
        if any(config.state_dir.iterdir()) or any(config.lock_dir.iterdir()):
            raise ValueError("Shared owner durable state already exists")
        _create(root, "bridge.json", document, 0o600)
        state = stage_managed_shared_grants(
            root,
            config,
            {
                "schema_version": 3,
                "bridge_id": bridge_id,
                "generation": generation,
                "grants": grants,
            },
        )
        bindings = root / "initial-bindings"
        bindings.mkdir(mode=0o700)
        for grant in state.expected_grants():
            _create(bindings, grant.core_id + ".json", _binding(grant, config, generation), 0o600)
    return inspect(root, bridge_id, {"policy": request["policy"]})


def inspect(root, bridge_id, request):
    """Verify all retained authority and initial binding bytes without publishing."""
    if set(request) != {"policy"}:
        raise ValueError("invalid Shared installation inspection request")
    state = read_shared_owner_state(root, bridge_id=bridge_id)
    generation = state.prepared_generation
    document, config = _candidate(root, bridge_id, request["policy"], generation)
    if (
        _read(root, "bridge.json", 0o600) != document
        or state.prepared_scope != capture_shared_scope(tuple(config.policies._by_alias.values()))
        or state.prepared_attachments != discover_shared_attachments(root, bridge_id=bridge_id)
    ):
        raise ValueError("Shared installed policy differs")
    raw = _read(config.state_dir, "core-grants.json", 0o600)
    if raw.get("schema_version") != 3 or raw.get("generation") != generation:
        raise ValueError("Shared installed grants differ")
    grants = state.expected_grants()
    verify_shared_grants(grants, _parse_grants(raw, bridge_id, config.policies))
    bindings = root / "initial-bindings"
    with _directory(bindings):
        if set(p.name for p in bindings.iterdir()) != {g.core_id + ".json" for g in grants}:
            raise ValueError("Shared initial binding inventory differs")
        for grant in grants:
            if _read(bindings, grant.core_id + ".json", 0o600) != _binding(
                grant, config, generation
            ):
                raise ValueError("Shared initial binding differs")
    return {"generation": generation, "cores": sorted(g.core_id for g in grants)}


def main():
    try:
        if sys.platform != "darwin" or len(sys.argv) != 4:
            raise ValueError
        action, root, bridge_id = sys.argv[1], Path(sys.argv[2]), sys.argv[3]
        raw = sys.stdin.buffer.read(262_145)
        if not 0 < len(raw) <= 262_144:
            raise ValueError
        request = json.loads(raw, object_pairs_hook=_pairs)
        if action == "stage":
            result = stage(root, bridge_id, request)
        elif action == "inspect":
            result = inspect(root, bridge_id, request)
        else:
            raise ValueError
        print(json.dumps(result, sort_keys=True))
        return 0
    except Exception:
        print("managed Shared owner installation refused", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
