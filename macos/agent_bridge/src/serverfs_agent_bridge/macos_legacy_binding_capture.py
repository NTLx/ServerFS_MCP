"""Read-only capture of published macOS owned/shared signed-v2 bindings.

The native migration manager must supply independently verified Core topology,
historical root scope and method authority. This module never registers or
stops a service, repairs a private file, or publishes a managed generation.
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
from .macos_owned_config import _owner_home, named_socket_path
from .managed_owner_gate import _directory
from .managed_owner_state import _read
from .managed_reconciliation import ReconciliationError, ScopeEntry
from .managed_shared_reconciliation import capture_shared_scope

_OWNED = "owned-bridge-v2-binding.json"
_SHARED = "shared-bridge-binding.json"
_COMMON = {"schema_version", "bridge_id", "core_id", "bridge_config_path", "socket_path"}
# Exact method family used by the released v0.27.0 owned provisioner.
_OWNED_AGENT_METHODS = frozenset(
    {
        "bridge.ping",
        "runtime.list",
        "runtime.models",
        "task.submit",
        "task.list",
        "task.get",
        "task.events",
        "task.result.read",
        "task.cancel",
        "task.message.send",
        "task.approval.respond",
        "task.question.answer",
    }
)


@dataclass(frozen=True)
class LegacyDarwinCore:
    core_id: str
    roots: tuple[tuple[str, Path], ...] = field(repr=False)
    # Shared methods come from the independently authorized old attachment.
    # Owned per-alias methods follow the exact published policy contract.
    shared_methods: frozenset[str] | None = None


@dataclass(frozen=True)
class LegacyDarwinCandidate:
    grants: LegacyGrantCandidate = field(repr=False)
    bindings: tuple[tuple[str, dict], ...] = field(repr=False)


def _absent(directory: Path, names: tuple[str, ...]) -> None:
    with _directory(directory) as parent:
        for name in names:
            try:
                os.stat(name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                continue
            raise ReconciliationError("NOT_VERIFIED")


def _secret(value: object) -> bytes:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ReconciliationError("OWNER_AUTH_REQUIRED")
    return bytes.fromhex(value)


def _owned_methods(policy) -> frozenset[str]:
    methods = {"bridge.ping"}
    if policy.mode.value != "disabled" and policy.runtimes:
        methods.update(_OWNED_AGENT_METHODS)
    if policy.repo_ops_enabled:
        methods.add("repo.inspect")
        if not policy.read_only:
            methods.update({"repo.action", "repo.commit", "repo.push"})
    return frozenset(methods)


def capture_legacy_darwin_candidate(
    root: Path,
    *,
    bridge_id: str,
    mode: str,
    cores: tuple[LegacyDarwinCore, ...],
    verified_old_scope: tuple[ScopeEntry, ...] | None,
    generation: str,
) -> LegacyDarwinCandidate:
    """Read exact published binding shapes and project private schema-3 candidates.

    The caller must prove native registration/stop and full attachment inventory,
    and repeat capture under the owner lock before any migration publication.
    Pass None for verified_old_scope only to require complete retained signed
    root history for every attachment; empty/partial/conflicting history cannot
    authorize adoption. An explicit scope still requires independent old-root
    evidence from the native coordinator, not current path measurements.
    """
    try:
        _owner_home(bridge_id, root)
        if (
            _id(bridge_id) == "default"
            or mode not in {"owned", "shared"}
            or not 1 <= len(cores) <= 32
            or len({c.core_id for c in cores}) != len(cores)
            or any(_id(c.core_id) == "default" for c in cores)
            or (
                mode == "owned"
                and (
                    len(cores) != 1
                    or cores[0].core_id != bridge_id
                    or cores[0].shared_methods is not None
                )
            )
            or (
                mode == "shared"
                and any(
                    c.core_id == bridge_id or not isinstance(c.shared_methods, frozenset)
                    for c in cores
                )
            )
        ):
            raise ReconciliationError("OWNER_AUTH_REQUIRED")
        state = root / "state"
        socket = named_socket_path(bridge_id)
        filename = _OWNED if mode == "owned" else _SHARED
        other = _SHARED if mode == "owned" else _OWNED
        homes = {c.core_id: root.parents[3] / c.core_id / "service-manager" for c in cores}

        def check_legacy():
            _absent(root, ("owner-installation.json", "owner-scope.json", "attachments.json"))
            _absent(
                state,
                (
                    "activation.json",
                    "shared-commit.required",
                    "shared-commit.json",
                    "shared-probe.json",
                ),
            )
            for home in homes.values():
                _absent(home, (other, "activation.json", "services.v0270.json"))

        check_legacy()
        raw_config = _read(root, "bridge.json", 0o600)
        for row in raw_config["workdirs"]:
            path = Path(row["host_path"])
            if not path.is_absolute() or path.resolve(strict=True) != path or not path.is_dir():
                raise ReconciliationError("ROOT_CONFLICT")
        config = BridgeConfig.from_document(raw_config)
        if (
            config.protocol_mode != "v2"
            or config.bridge_id != bridge_id
            or config.managed_generation is not None
            or "managed_generation" in raw_config
            or config.core_grants_enabled
            or config.lease_key != "alias"
            or config.allowed_peer_uid != os.getuid()
            or config.allowed_peer_gid is not None
            or config.state_dir != state
            or config.lock_dir != root / "locks"
            or config.socket_path != socket
        ):
            raise ReconciliationError("NOT_VERIFIED")
        raw_grants = _read(state, "core-grants.json", 0o600)
        originals = {}
        grants = []
        bindings = []
        for core in sorted(cores, key=lambda c: c.core_id):
            doc = _read(homes[core.core_id], filename, 0o600)
            originals[core.core_id] = doc
            version = doc["schema_version"]
            if (
                type(version) is not int
                or doc["bridge_id"] != bridge_id
                or doc["core_id"] != core.core_id
                or doc["bridge_config_path"] != str(root / "bridge.json")
                or doc["socket_path"] != str(socket)
            ):
                raise ReconciliationError("OWNER_AUTH_REQUIRED")
            expected = {}
            for alias, path in core.roots:
                policy = config.policies.get(alias)
                if (
                    alias in expected
                    or path != policy.host_path
                    or path.resolve(strict=True) != path
                    or not path.is_dir()
                ):
                    raise ReconciliationError("ROOT_CONFLICT")
                expected[alias] = {
                    "alias": alias,
                    "path": str(path),
                    "policy_revision": core_workdir_policy_digest(policy),
                }
            if not 1 <= len(expected) <= 16:
                raise ReconciliationError("OWNER_AUTH_REQUIRED")
            if mode == "owned":
                if (
                    version != 1
                    or set(doc) != _COMMON | {"owner", "instance_id", "workdirs"}
                    or doc["owner"] != "v0.26-named-owned-core-v2"
                    or doc["instance_id"] != core.core_id
                    or not isinstance(doc["workdirs"], list)
                    or len(doc["workdirs"]) != len(expected)
                ):
                    raise ReconciliationError("OWNER_AUTH_REQUIRED")
                entries = []
                seen = set()
                for row in doc["workdirs"]:
                    alias = row["alias"]
                    if (
                        alias in seen
                        or alias not in expected
                        or set(row) != set(expected[alias]) | {"key_id", "secret_hex"}
                        or {k: row[k] for k in expected[alias]} != expected[alias]
                    ):
                        raise ReconciliationError("OWNER_AUTH_REQUIRED")
                    seen.add(alias)
                    grants.append(
                        CoreGrant(
                            core.core_id,
                            row["key_id"],
                            _secret(row["secret_hex"]),
                            ((alias, row["policy_revision"]),),
                            _owned_methods(config.policies.get(alias)),
                        )
                    )
                    entries.append(dict(row))
                bindings.append(
                    (
                        core.core_id,
                        {**doc, "schema_version": 3, "generation": generation, "workdirs": entries},
                    )
                )
            else:
                fields = _COMMON | {"key_id", "secret_hex"}
                if version == 1 and set(doc) == fields | {
                    "workdir_alias",
                    "workdir_path",
                    "policy_revision",
                }:
                    entries = [
                        {
                            "alias": doc["workdir_alias"],
                            "path": doc["workdir_path"],
                            "policy_revision": doc["policy_revision"],
                        }
                    ]
                elif version == 2 and set(doc) == fields | {"workdirs"}:
                    entries = doc["workdirs"]
                    if not isinstance(entries, list) or len(entries) < 2:
                        raise ReconciliationError("OWNER_AUTH_REQUIRED")
                else:
                    raise ReconciliationError("OWNER_AUTH_REQUIRED")
                if (
                    len(entries) != len(expected)
                    or sorted(entries, key=lambda row: row["alias"])
                    != [expected[a] for a in sorted(expected)]
                    or any(config.policies.get(a).repo_ops_enabled for a in expected)
                ):
                    raise ReconciliationError("OWNER_AUTH_REQUIRED")
                grants.append(
                    CoreGrant(
                        core.core_id,
                        doc["key_id"],
                        _secret(doc["secret_hex"]),
                        tuple((a, expected[a]["policy_revision"]) for a in sorted(expected)),
                        core.shared_methods,
                    )
                )
                bindings.append(
                    (
                        core.core_id,
                        {
                            **{key: doc[key] for key in fields},
                            "schema_version": 3,
                            "generation": generation,
                            "workdirs": entries,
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
        check_legacy()
        if (
            capture_shared_scope(tuple(config.policies._by_alias.values())) != candidate.scope
            or _read(root, "bridge.json", 0o600) != raw_config
            or _read(state, "core-grants.json", 0o600) != raw_grants
            or any(_read(homes[c], filename, 0o600) != doc for c, doc in originals.items())
        ):
            raise ReconciliationError("NOT_VERIFIED")
        return LegacyDarwinCandidate(candidate, tuple(bindings))
    except ReconciliationError:
        raise
    except (OSError, ValueError, TypeError, AttributeError, KeyError, RuntimeError, BridgeError):
        raise ReconciliationError("NOT_VERIFIED") from None
