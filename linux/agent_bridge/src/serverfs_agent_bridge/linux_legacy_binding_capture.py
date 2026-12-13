"""Read-only capture of the published Linux signed-v2 binding layout.

The local migration manager supplies the complete independently verified Core
inventory, effective method ceilings and historical native root evidence.
Neither Docker stop/registration evidence nor owner authority is inferred by
this reader. No file publication, service operation or credential generation.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .config import BridgeConfig
from .core_grants import CoreGrant, _id, core_workdir_policy_digest
from .errors import BridgeError
from .legacy_grant_migration import (
    LegacyGrantCandidate,
    inspect_legacy_migration_blockers,
    prepare_legacy_grant_candidate,
)
from .linux_v0250_provision import _canonical_no_links
from .managed_owner_gate import _directory
from .managed_owner_state import _read
from .managed_reconciliation import ReconciliationError, ScopeEntry
from .managed_shared_reconciliation import capture_shared_scope

_SOCKET = "/run/serverfs-agent-bridge/bridge.sock"
_SLOT = re.compile(r"/workdirs/(0[1-9]|1[0-6])\Z")
_FIELDS = {
    "schema_version",
    "instance_id",
    "core_id",
    "bridge_id",
    "key_id",
    "secret_hex",
    "socket_path",
}


@dataclass(frozen=True)
class LegacyLinuxCore:
    core_id: str
    # Exact independently inspected host source and container destination.
    mounts: tuple[tuple[str, Path, str], ...] = field(repr=False)
    methods: frozenset[str]


@dataclass(frozen=True)
class LegacyLinuxCandidate:
    grants: LegacyGrantCandidate = field(repr=False)
    bindings: tuple[tuple[str, dict], ...] = field(repr=False)


def capture_legacy_linux_candidate(
    root: Path,
    *,
    bridge_id: str,
    cores: tuple[LegacyLinuxCore, ...],
    verified_old_scope: tuple[ScopeEntry, ...] | None,
    generation: str,
) -> LegacyLinuxCandidate:
    """Capture the exact v0.27 owner tree and project generation-bound bindings.

    This is a preflight primitive, not a migration command. The caller must
    independently establish native mount/registration inventory and repeat the
    capture under its stopped-service/owner lock before publication.
    Pass None for verified_old_scope only to require complete retained signed
    root history for every attachment; empty/partial/conflicting history cannot
    authorize adoption. An explicit scope still requires independent old-root
    evidence from the native coordinator, not current path measurements.
    """
    try:
        if (
            _id(bridge_id) == "default"
            or root != Path.home() / ".config/serverfs-agent-bridge/instances" / bridge_id
            or not 1 <= len(cores) <= 32
            or len({c.core_id for c in cores}) != len(cores)
            or any(_id(c.core_id) in {"default", bridge_id} for c in cores)
        ):
            raise ReconciliationError("OWNER_AUTH_REQUIRED")
        state = root / "bridge/state"
        bindings = root / "core-bindings"

        def inventory():
            with _directory(bindings) as parent:
                if set(os.listdir(parent)) != {c.core_id for c in cores}:
                    raise ReconciliationError("OWNER_AUTH_REQUIRED")
            for directory, names in (
                (root, ("owner-installation.json", "owner-scope.json", "attachments.json")),
                (state, ("activation.json",)),
                (
                    root / "bridge/run",
                    ("shared-commit.required", "shared-commit.json", "shared-probe.json"),
                ),
            ):
                with _directory(
                    directory, socket_parent=directory == root / "bridge/run"
                ) as parent:
                    if directory == root / "bridge/run" and os.fstat(parent).st_gid != os.getgid():
                        raise ReconciliationError("NOT_VERIFIED")
                    for name in names:
                        try:
                            os.stat(name, dir_fd=parent, follow_symlinks=False)
                        except FileNotFoundError:
                            continue
                        raise ReconciliationError("NOT_VERIFIED")

        inventory()
        raw_config = _read(root, "config.json", 0o600)
        for row in raw_config["workdirs"]:
            _canonical_no_links(Path(row["host_path"]), must_exist=True)
        config = BridgeConfig.from_document(raw_config)
        if (
            config.protocol_mode != "v2"
            or config.bridge_id != bridge_id
            or config.managed_generation is not None
            or config.core_grants_enabled
            or config.lease_key != "alias"
            or config.allowed_peer_uid != os.getuid()
            or config.allowed_peer_gid != os.getgid()
            or config.state_dir != state
            or config.lock_dir != root / "bridge/locks"
            or config.socket_path != root / "bridge/run/bridge.sock"
        ):
            raise ReconciliationError("NOT_VERIFIED")
        raw_grants = _read(state, "core-grants.json", 0o600)
        original = {}
        grants = []
        projected = []
        for core in sorted(cores, key=lambda c: c.core_id):
            directory = bindings / core.core_id
            with _directory(directory) as parent:
                if set(os.listdir(parent)) != {"core-bridge-binding.json"}:
                    raise ReconciliationError("OWNER_AUTH_REQUIRED")
            doc = _read(directory, "core-bridge-binding.json", 0o400)
            original[core.core_id] = doc
            version = doc["schema_version"]
            if (
                type(version) is not int
                or version not in {1, 2}
                or set(doc)
                != _FIELDS
                | (
                    {"workdir_alias", "workdir_path", "policy_revision"}
                    if version == 1
                    else {"workdirs"}
                )
                or doc["core_id"] != core.core_id
                or doc["instance_id"] != core.core_id
                or doc["bridge_id"] != bridge_id
                or doc["socket_path"] != _SOCKET
                or not isinstance(doc["secret_hex"], str)
                or re.fullmatch(r"[0-9a-f]{64}", doc["secret_hex"]) is None
            ):
                raise ReconciliationError("OWNER_AUTH_REQUIRED")
            expected = {}
            targets = set()
            for alias, source, target in core.mounts:
                policy = config.policies.get(alias)
                if (
                    alias in expected
                    or target in targets
                    or not _SLOT.fullmatch(target)
                    or _canonical_no_links(source, must_exist=True) != policy.host_path
                    or (version == 1 and target != "/workdirs/01")
                ):
                    raise ReconciliationError("ROOT_CONFLICT")
                targets.add(target)
                expected[alias] = {
                    "alias": alias,
                    "workdir_path": target,
                    "policy_revision": core_workdir_policy_digest(policy),
                }
            entries = (
                [
                    {
                        "alias": doc["workdir_alias"],
                        "workdir_path": doc["workdir_path"],
                        "policy_revision": doc["policy_revision"],
                    }
                ]
                if version == 1
                else doc["workdirs"]
            )
            if (
                not isinstance(entries, list)
                or not 1 <= len(entries) <= 16
                or len(entries) != len(expected)
                or sorted(entries, key=lambda row: row["alias"])
                != [expected[alias] for alias in sorted(expected)]
            ):
                raise ReconciliationError("OWNER_AUTH_REQUIRED")
            grants.append(
                CoreGrant(
                    core.core_id,
                    doc["key_id"],
                    bytes.fromhex(doc["secret_hex"]),
                    tuple(
                        (alias, expected[alias]["policy_revision"]) for alias in sorted(expected)
                    ),
                    core.methods,
                )
            )
            projected.append(
                (
                    core.core_id,
                    {
                        **{key: doc[key] for key in _FIELDS},
                        "schema_version": 3,
                        "generation": generation,
                        "workdirs": [expected[a] for a in sorted(expected)],
                    },
                )
            )
        # Current measurements are only proposed values in history-only mode.
        # They become acceptable solely if the protected old database proves
        # every Core/alias identity and contains no conflicting history.
        history_only = verified_old_scope is None
        scope = (
            capture_shared_scope(tuple(config.policies._by_alias.values()))
            if history_only
            else verified_old_scope
        )
        candidate = prepare_legacy_grant_candidate(
            raw_grants,
            bridge_id=bridge_id,
            policies=config.policies,
            verified_bindings=tuple(grants),
            verified_old_scope=scope,
            generation=generation,
        )
        blockers = inspect_legacy_migration_blockers(
            state, candidate, require_complete_root_history=history_only
        )
        if blockers:
            reason = (
                "ROOT_EVIDENCE_REQUIRED" if blockers == {"missing-root-history"} else "NOT_VERIFIED"
            )
            raise ReconciliationError(reason)
        inventory()
        for core in cores:
            with _directory(bindings / core.core_id) as parent:
                if set(os.listdir(parent)) != {"core-bridge-binding.json"}:
                    raise ReconciliationError("OWNER_AUTH_REQUIRED")
        if (
            capture_shared_scope(tuple(config.policies._by_alias.values())) != candidate.scope
            or _read(root, "config.json", 0o600) != raw_config
            or _read(state, "core-grants.json", 0o600) != raw_grants
            or any(
                _read(bindings / core, "core-bridge-binding.json", 0o400) != doc
                for core, doc in original.items()
            )
        ):
            raise ReconciliationError("NOT_VERIFIED")
        return LegacyLinuxCandidate(candidate, tuple(projected))
    except ReconciliationError:
        raise
    except (OSError, ValueError, TypeError, AttributeError, KeyError, RuntimeError, BridgeError):
        raise ReconciliationError("NOT_VERIFIED") from None
