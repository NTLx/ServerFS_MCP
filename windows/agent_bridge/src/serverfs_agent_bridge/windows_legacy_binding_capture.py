"""Read-only capture of the named Windows v0.27 signed attachment layout.

The local native coordinator supplies independently verified Core roots,
method ceilings, complete Scheduler attachment inventory and endpoint identity.
This helper does not start/stop jobs, publish authority or infer old roots.
"""

from __future__ import annotations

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
from .managed_owner_gate import _directory
from .managed_owner_state import _read
from .managed_reconciliation import ReconciliationError, ScopeEntry
from .managed_shared_reconciliation import capture_shared_scope
from .windows_security import current_user_sid, is_reparse_point

_BINDING = "bridge-binding.json"
_FIELDS = {
    "schema_version",
    "instance_id",
    "bridge_mode",
    "bridge_id",
    "key_id",
    "secret_hex",
    "workdirs",
}
_MARKERS = ("activation.json", "shared-commit.required", "shared-commit.json", "shared-probe.json")


@dataclass(frozen=True)
class LegacyWindowsCore:
    core_id: str
    roots: tuple[tuple[str, Path], ...] = field(repr=False)
    methods: frozenset[str]


@dataclass(frozen=True)
class LegacyWindowsCandidate:
    grants: LegacyGrantCandidate = field(repr=False)
    bindings: tuple[tuple[str, dict], ...] = field(repr=False)


def _absent(directory: Path, names: tuple[str, ...]) -> None:
    with _directory(directory):
        for name in names:
            try:
                (directory / name).lstat()
            except FileNotFoundError:
                continue
            raise ReconciliationError("NOT_VERIFIED")


def _root(path: Path) -> Path:
    if (
        not path.is_absolute()
        or path.resolve(strict=True) != path
        or not path.is_dir()
        or any(is_reparse_point(part) for part in (path, *path.parents))
    ):
        raise ReconciliationError("ROOT_CONFLICT")
    return path


def capture_legacy_windows_candidate(
    root: Path,
    *,
    bridge_id: str,
    mode: str,
    cores: tuple[LegacyWindowsCore, ...],
    expected_pipe: str,
    verified_old_scope: tuple[ScopeEntry, ...] | None,
    generation: str,
) -> LegacyWindowsCandidate:
    """Recapture protected v0.27 records and derive a private managed candidate.

    The caller authenticates the named install and complete native topology,
    including the exact pipe, and verifies each Core's full effective policy.
    An explicit old scope requires independent historical root evidence.
    None requires matching retained signed execution history for every pair.
    A later publisher must repeat this capture under the native lifecycle
    fence and existing owner leases. No write or startup occurs here.
    """
    try:
        if (
            _id(bridge_id) == "default"
            or not root.is_absolute()
            or root.name != "bridge"
            or root.parent.name != "services"
            or root.parents[1].name != bridge_id
            or root.parents[2].name != "instances"
            or mode not in {"owned", "shared"}
            or not 1 <= len(cores) <= 16
            or len({c.core_id for c in cores}) != len(cores)
            or any(_id(c.core_id) == "default" for c in cores)
            or (mode == "owned" and (len(cores) != 1 or cores[0].core_id != bridge_id))
            or (mode == "shared" and any(c.core_id == bridge_id for c in cores))
        ):
            raise ReconciliationError("OWNER_AUTH_REQUIRED")
        state = root / "state"
        sid = current_user_sid()
        homes = {c.core_id: root.parents[2] / c.core_id / "services/core" for c in cores}

        def check_legacy():
            _absent(root, ("owner-installation.json", "owner-scope.json", "attachments.json"))
            _absent(state, _MARKERS)
            for home in homes.values():
                _absent(home, (*_MARKERS, "service.v0270.json"))

        check_legacy()
        raw_config = _read(root, "bridge.json")
        for row in raw_config["workdirs"]:
            _root(Path(row["host_path"]))
        config = BridgeConfig.from_document(raw_config)
        if (
            config.bridge_id != bridge_id
            or not config.core_grants_enabled
            or config.protocol_mode != "v1"
            or "managed_generation" in raw_config
            or config.lease_key != "alias"
            or config.allowed_peer_sid != sid
            or config.allowed_peer_uid is not None
            or config.allowed_peer_gid is not None
            or config.state_dir != state
            or config.lock_dir != root / "locks"
            or config.socket_path != Path(expected_pipe)
        ):
            raise ReconciliationError("NOT_VERIFIED")
        raw_grants = _read(state, "core-grants.json")
        original = {}
        grants = []
        bindings = []
        for core in sorted(cores, key=lambda item: item.core_id):
            doc = _read(homes[core.core_id], _BINDING)
            original[core.core_id] = doc
            if (
                set(doc) != _FIELDS
                or type(doc["schema_version"]) is not int
                or doc["schema_version"] != 1
                or doc["instance_id"] != core.core_id
                or doc["bridge_id"] != bridge_id
                or doc["bridge_mode"] != mode
                or not isinstance(doc["secret_hex"], str)
                or len(doc["secret_hex"]) != 64
                or any(c not in "0123456789abcdef" for c in doc["secret_hex"])
            ):
                raise ReconciliationError("OWNER_AUTH_REQUIRED")
            expected = {}
            for alias, path in core.roots:
                policy = config.policies.get(alias)
                if alias in expected or _root(path) != policy.host_path:
                    raise ReconciliationError("ROOT_CONFLICT")
                expected[alias] = core_workdir_policy_digest(policy)
            rows = [
                {"alias": alias, "policy_sha256": digest}
                for alias, digest in sorted(expected.items())
            ]
            if (
                not 1 <= len(rows) <= 16
                or not isinstance(doc["workdirs"], list)
                or sorted(doc["workdirs"], key=lambda row: row["alias"]) != rows
            ):
                raise ReconciliationError("OWNER_AUTH_REQUIRED")
            grants.append(
                CoreGrant(
                    core.core_id,
                    doc["key_id"],
                    bytes.fromhex(doc["secret_hex"]),
                    tuple(sorted(expected.items())),
                    core.methods,
                )
            )
            bindings.append(
                (
                    core.core_id,
                    {
                        **doc,
                        "schema_version": 2,
                        "generation": generation,
                        "workdirs": [dict(row) for row in doc["workdirs"]],
                    },
                )
            )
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
            legacy_owned=mode == "owned",
        )
        blockers = inspect_legacy_migration_blockers(
            state, candidate, require_complete_root_history=history_only
        )
        if blockers:
            reason = (
                "ROOT_EVIDENCE_REQUIRED" if blockers == {"missing-root-history"} else "NOT_VERIFIED"
            )
            raise ReconciliationError(reason)
        check_legacy()
        if (
            capture_shared_scope(tuple(config.policies._by_alias.values())) != candidate.scope
            or _read(root, "bridge.json") != raw_config
            or _read(state, "core-grants.json") != raw_grants
            or any(_read(homes[c], _BINDING) != doc for c, doc in original.items())
        ):
            raise ReconciliationError("NOT_VERIFIED")
        return LegacyWindowsCandidate(candidate, tuple(bindings))
    except ReconciliationError:
        raise
    except (OSError, ValueError, TypeError, AttributeError, KeyError, RuntimeError, BridgeError):
        raise ReconciliationError("NOT_VERIFIED") from None
