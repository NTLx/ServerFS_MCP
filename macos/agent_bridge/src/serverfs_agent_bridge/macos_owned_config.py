"""macOS v0.25: private configuration for a *named owned* Agent Bridge.

The separate Bridge distribution owns its own policy translation and private
state publication. This module is intentionally not a ServiceManagement
installer and never starts a Bridge or modifies the legacy default instance.
Input is bounded non-secret JSON on stdin, with no user-supplied socket path.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import sys
import traceback
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .managed_owner_state import OwnerState
    from .managed_reconciliation import ReconciliationPlan

from .config import BridgeConfig
from .data_home import darwin_runtime_dir
from .errors import BridgeError, ManagedTaskStateBlocked
from .leases import hold_existing_owner_leases
from .private_state import (
    DirectoryMessages,
    ensure_private_directory,
    verify_private_file,
)
from .render_config import MAX_INPUT_BYTES, _publish_private_file, build_policy_document

_SOCKET_BUDGET = 103
_OWNER_SUFFIX = ("service-manager", "data", "agent-bridge")
_MAX_INSTANCE_LENGTH = 32
_DIRECTORY_ERRORS = DirectoryMessages(
    not_a_directory="named Bridge directory is not a directory",
    not_owned="named Bridge directory is not current-user private",
    private_mode="named Bridge directory must be private",
)


def _name(identifier: str) -> str:
    if not isinstance(identifier, str) or not 1 <= len(identifier) <= _MAX_INSTANCE_LENGTH:
        raise BridgeError("BRIDGE_CONFIG_INVALID", "named Bridge instance ID is invalid")
    if not identifier[0].isalnum() or not identifier[-1].isalnum():
        raise BridgeError("BRIDGE_CONFIG_INVALID", "named Bridge instance ID is invalid")
    if any(ch not in "abcdefghijklmnopqrstuvwxyz0123456789-" for ch in identifier):
        raise BridgeError("BRIDGE_CONFIG_INVALID", "named Bridge instance ID is invalid")
    if identifier == "default":
        raise BridgeError("BRIDGE_CONFIG_INVALID", "default Bridge owner is reserved")
    return identifier


def named_socket_path(identifier: str) -> Path:
    """Independently derive the same short AF_UNIX identity as the Mac Core."""
    _name(identifier)
    if sys.platform != "darwin":
        raise BridgeError("BRIDGE_PLATFORM_UNSUPPORTED", "named Bridge requires macOS")
    root = darwin_runtime_dir().resolve(strict=True)
    suffix = hashlib.sha256(identifier.encode("ascii")).hexdigest()[:16]
    socket = root / f"sfbr25-{suffix}" / "bridge.sock"
    if len(os.fsencode(str(socket))) > _SOCKET_BUDGET:
        raise BridgeError("SOCKET_PATH_TOO_LONG", "named Bridge socket exceeds Darwin budget")
    return socket


def _private_dir(path: Path) -> None:
    if path.is_symlink() or any(part.is_symlink() for part in path.parents):
        raise BridgeError("PRIVATE_STATE_UNSAFE", "named Bridge path contains a symlink")
    try:
        info = path.lstat()
    except OSError as exc:
        raise BridgeError(
            "PRIVATE_STATE_UNSAFE", "named Bridge owner directory is missing"
        ) from exc
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise BridgeError("PRIVATE_STATE_UNSAFE", "named Bridge directory is not private")


def _owner_home(identifier: str, bridge_home: Path) -> None:
    _name(identifier)
    if not bridge_home.is_absolute() or bridge_home.name != "agent-bridge":
        raise BridgeError("BRIDGE_CONFIG_INVALID", "named Bridge home is invalid")
    if (
        tuple(part.name for part in (bridge_home.parent.parent, bridge_home.parent, bridge_home))
        != _OWNER_SUFFIX
    ):
        raise BridgeError("BRIDGE_CONFIG_INVALID", "named Bridge home does not match owner")
    instance_dir = bridge_home.parent.parent.parent
    if instance_dir.name != identifier or instance_dir.parent.name != "instances":
        raise BridgeError("BRIDGE_CONFIG_INVALID", "named Bridge home instance ID disagrees")
    for path in (instance_dir.parent, instance_dir, bridge_home.parent.parent, bridge_home.parent):
        _private_dir(path)
    if bridge_home.exists() or bridge_home.is_symlink():
        _private_dir(bridge_home)


def _config_document(
    identifier: str, bridge_home: Path, request: dict, *, allow_test_fake: bool
) -> dict:
    socket = named_socket_path(identifier)
    derived = build_policy_document(request)
    if derived.get("enable_fake_runtime") and not allow_test_fake:
        raise BridgeError("BRIDGE_CONFIG_INVALID", "fake runtime requires isolated test mode")
    if not derived["workdirs"]:
        raise BridgeError("BRIDGE_CONFIG_INVALID", "named Bridge requires workdir policy")
    private_root = bridge_home.parent.parent
    for workdir in derived["workdirs"]:
        try:
            root = Path(workdir["host_path"]).resolve(strict=True)
        except OSError as exc:
            raise BridgeError(
                "BRIDGE_CONFIG_INVALID", "named Bridge workdir cannot be resolved"
            ) from exc
        if root == private_root or root in private_root.parents or private_root in root.parents:
            raise BridgeError(
                "BRIDGE_CONFIG_INVALID",
                "named Bridge cannot expose its private service state",
            )
    derived.update(
        {
            "socket_path": str(socket),
            "state_dir": str(bridge_home / "state"),
            "lock_dir": str(bridge_home / "locks"),
            "allowed_peer_uid": os.getuid(),
        }
    )
    # Do not pass allowed_peer_gid: it would force the Bridge socket to mode 0660
    # rather than mode 0600, weakening per-instance access control.
    return derived


def stage_named_owned_config(
    identifier: str,
    bridge_home: Path,
    request: dict,
    *,
    allow_test_fake: bool = False,
    managed_owned: bool = False,
) -> dict[str, str | int]:
    """Create one NEW private named config; never replace an existing one."""
    _name(identifier)
    if sys.platform != "darwin":
        raise BridgeError("BRIDGE_PLATFORM_UNSUPPORTED", "named Bridge requires macOS")
    bridge_home = Path(bridge_home)
    _owner_home(identifier, bridge_home)
    config_path = bridge_home / "bridge.json"
    if config_path.exists() or config_path.is_symlink():
        raise BridgeError("BRIDGE_CONFIG_INVALID", "named Bridge config already exists")
    socket = named_socket_path(identifier)
    if socket.parent.exists() or socket.parent.is_symlink():
        raise BridgeError("SOCKET_PATH_IN_USE", "named Bridge socket namespace is occupied")
    document = _config_document(identifier, bridge_home, request, allow_test_fake=allow_test_fake)
    if type(managed_owned) is not bool or (managed_owned and os.path.lexists(bridge_home)):
        raise ValueError("managed v1 requires a new private Bridge home")
    generation = secrets.token_hex(16) if managed_owned else None
    if generation is not None:
        document["managed_generation"] = generation
    created: list[Path] = []
    published = False
    try:
        for directory in (bridge_home, bridge_home / "state", bridge_home / "locks"):
            if directory.exists() or directory.is_symlink():
                _private_dir(directory)
            else:
                ensure_private_directory(directory, mode=0o700, messages=_DIRECTORY_ERRORS)
                created.append(directory)
        _publish_private_file(config_path, json.dumps(document, sort_keys=True) + "\n")
        published = True
        config = BridgeConfig.load(config_path)
        if (
            config.socket_path != Path(document["socket_path"])
            or config.state_dir != bridge_home / "state"
            or config.lock_dir != bridge_home / "locks"
            or config.allowed_peer_uid != os.getuid()
            or config.allowed_peer_gid is not None
        ):
            raise BridgeError("BRIDGE_CONFIG_INVALID", "named Bridge identity mismatch")
        verify_private_file(
            config_path,
            not_regular="named Bridge config is not regular",
            not_private="named Bridge config is not private",
        )
        if managed_owned:
            from .macos_managed_v1 import stage_v1_records

            stage_v1_records(identifier, bridge_home, document)
    except Exception:
        # Only the newly published config and empty directories created here
        # may be removed; never delete pre-existing Bridge data.
        if published and config_path.is_file() and not config_path.is_symlink():
            config_path.unlink()
        for directory in reversed(created):
            try:
                directory.rmdir()
            except OSError:
                pass
        raise
    return {
        "instance_id": identifier,
        "state": "staged-not-registered",
        "private_config": "verified",
        "workdirs": len(config.policies.lease_ids()),
        **({"generation": generation, "protocol_mode": "v1"} if managed_owned else {}),
    }


def stage_named_owned_v2_config(
    identifier: str,
    bridge_home: Path,
    request: dict,
    grant_materials: list[dict[str, str]],
    *,
    allow_test_fake: bool = False,
    managed_owned: bool = False,
) -> dict[str, object]:
    """Create a new self-owned v2 Bridge and one private CoreGrant per Agent alias.

    This is a staging primitive only. It does not register or start the Bridge,
    alter an existing v1 owner, or provision authority for another Bridge.
    """
    _name(identifier)
    if sys.platform != "darwin":
        raise BridgeError("BRIDGE_PLATFORM_UNSUPPORTED", "named Bridge requires macOS")
    from . import core_grants
    from .core_grants import core_workdir_policy_digest

    if type(managed_owned) is not bool:
        raise BridgeError("BRIDGE_CONFIG_INVALID", "invalid managed owner mode")
    if not isinstance(grant_materials, list) or not 1 <= len(grant_materials) <= 16:
        raise BridgeError("BRIDGE_CONFIG_INVALID", "owned Core grant material is invalid")
    materials: dict[str, tuple[str, str]] = {}
    for item in grant_materials:
        if not isinstance(item, dict) or set(item) != {"alias", "key_id", "secret_hex"}:
            raise BridgeError("BRIDGE_CONFIG_INVALID", "owned Core grant material is invalid")
        alias, key_id, secret_hex = item["alias"], item["key_id"], item["secret_hex"]
        if (
            not isinstance(alias, str)
            or re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", alias) is None
            or not isinstance(key_id, str)
            or re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?", key_id) is None
            or key_id == "default"
            or not isinstance(secret_hex, str)
            or re.fullmatch(r"[0-9a-f]{64}", secret_hex) is None
            or alias in materials
            or any(
                key_id == existing[0] or secret_hex == existing[1]
                for existing in materials.values()
            )
        ):
            raise BridgeError("BRIDGE_CONFIG_INVALID", "owned Core grant material is invalid")
        materials[alias] = (key_id, secret_hex)

    bridge_home = Path(bridge_home)
    _owner_home(identifier, bridge_home)
    config_path = bridge_home / "bridge.json"
    grants_path = bridge_home / "state" / "core-grants.json"
    if config_path.exists() or config_path.is_symlink():
        raise BridgeError("BRIDGE_CONFIG_INVALID", "named Bridge config already exists")
    if grants_path.exists() or grants_path.is_symlink():
        raise BridgeError("BRIDGE_CONFIG_INVALID", "named Bridge grants already exist")
    methods = frozenset(
        method
        for method in core_grants._WORKDIR_METHODS
        if method == "bridge.ping" or method.startswith(("runtime.", "task."))
    )
    if "task.list" not in methods:
        raise BridgeError("BRIDGE_CONFIG_INVALID", "Bridge task.list capability is unavailable")
    socket = named_socket_path(identifier)
    if socket.parent.exists() or socket.parent.is_symlink():
        raise BridgeError("SOCKET_PATH_IN_USE", "named Bridge socket namespace is occupied")

    document = _config_document(identifier, bridge_home, request, allow_test_fake=allow_test_fake)
    document["protocol_mode"] = "v2"
    document["bridge_id"] = identifier
    generation = secrets.token_hex(16) if managed_owned else None
    if generation is not None:
        document["managed_generation"] = generation
    created: list[Path] = []
    published = False
    try:
        for directory in (bridge_home, bridge_home / "state", bridge_home / "locks"):
            if directory.exists() or directory.is_symlink():
                _private_dir(directory)
            else:
                ensure_private_directory(directory, mode=0o700, messages=_DIRECTORY_ERRORS)
                created.append(directory)
        _publish_private_file(config_path, json.dumps(document, sort_keys=True) + "\n")
        published = True
        config = BridgeConfig.load(config_path)
        scoped_policies = {
            alias: policy
            for alias, policy in config.policies._by_alias.items()
            if policy.mode.value != "disabled" or policy.repo_ops_enabled
        }
        if not scoped_policies or set(materials) != set(scoped_policies):
            raise BridgeError(
                "BRIDGE_CONFIG_INVALID", "owned Core grants do not match Bridge-enabled aliases"
            )
        grant_scopes: list[dict[str, str]] = []
        grants: list[dict[str, object]] = []
        for alias, policy in scoped_policies.items():
            allowed = {"bridge.ping"}
            if policy.mode.value != "disabled" and policy.runtimes:
                allowed.update(methods)
            if policy.repo_ops_enabled:
                allowed.add("repo.inspect")
                if not policy.read_only:
                    allowed.update({"repo.action", "repo.commit", "repo.push"})
            if not allowed <= core_grants._WORKDIR_METHODS or len(allowed) == 1:
                raise BridgeError("BRIDGE_CONFIG_INVALID", "owned Core grant scope is invalid")
            key_id, secret_hex = materials[alias]
            revision = core_workdir_policy_digest(policy)
            grant_scopes.append({"alias": alias, "key_id": key_id, "policy_revision": revision})
            grants.append(
                {
                    "core_id": identifier,
                    "key_id": key_id,
                    "secret_hex": secret_hex,
                    "methods": sorted(allowed),
                    "workdirs": [{"alias": alias, "policy_sha256": revision}],
                }
            )

        from .core_grants_private import _parse_grants, provision_private_core_grants
        from .store import TaskStore

        grant_document = {"schema_version": 1, "bridge_id": identifier, "grants": grants}
        if generation is not None:
            from .managed_owner_state import stage_owner_state, verify_prepared_grants
            from .submission_identity import measure_root_identity

            grant_document.update(schema_version=3, generation=generation)
            for grant in grants:
                entry = grant["workdirs"][0]
                entry["root_sha256"] = measure_root_identity(
                    scoped_policies[entry["alias"]].host_path
                )
            parsed = _parse_grants(grant_document, identifier, config.policies)
            state = stage_owner_state(
                bridge_home, owner_id=identifier, grants=parsed, generation=generation
            )
            verify_prepared_grants(state, generation=generation, grants=parsed)

        store = TaskStore(config.state_dir)
        provision_private_core_grants(
            store=store,
            bridge_id=identifier,
            policies=config.policies,
            document=grant_document,
        )
        verify_private_file(
            grants_path,
            not_regular="owned Bridge grants are not regular",
            not_private="owned Bridge grants are not private",
        )
        verify_private_file(
            config_path,
            not_regular="named Bridge config is not regular",
            not_private="named Bridge config is not private",
        )
    except Exception:
        # Preserve any private grant/database state created by the owner helper;
        # only remove this invocation's newly published config and empty dirs.
        if published and config_path.is_file() and not config_path.is_symlink():
            config_path.unlink()
        for directory in reversed(created):
            try:
                directory.rmdir()
            except OSError:
                pass
        raise
    return {
        "instance_id": identifier,
        "state": "staged-not-registered",
        "private_config": "verified",
        "protocol_mode": "v2",
        "grant_scopes": grant_scopes,
        **({"generation": generation} if generation is not None else {}),
    }


def check_named_owned_config(
    identifier: str,
    bridge_home: Path,
    request: dict | None,
    *,
    allow_test_fake: bool = False,
) -> dict[str, str | int]:
    """Read-only verification of both owner identity and exact derived policy."""
    _name(identifier)
    if sys.platform != "darwin":
        raise BridgeError("BRIDGE_PLATFORM_UNSUPPORTED", "named Bridge requires macOS")
    bridge_home = Path(bridge_home)
    _owner_home(identifier, bridge_home)
    _private_dir(bridge_home)
    for directory in (bridge_home / "state", bridge_home / "locks"):
        _private_dir(directory)
    path = bridge_home / "bridge.json"
    verify_private_file(
        path,
        not_regular="named Bridge config is not regular",
        not_private="named Bridge config is not private",
    )
    from .managed_owner_state import INSTALLATION, LEDGER, _read

    # Existing owner records cannot be treated as a legacy attachment by
    # removing the generation from its mutable policy.
    markers = (
        bridge_home / INSTALLATION,
        bridge_home / LEDGER,
        bridge_home / "state/activation.json",
    )
    managed = any(marker.exists() or marker.is_symlink() for marker in markers)
    if request is None and not managed:
        raise BridgeError("BRIDGE_CONFIG_INVALID", "installed managed owner required")
    derived = (
        _config_document(identifier, bridge_home, request, allow_test_fake=allow_test_fake)
        if request is not None
        else {
            "socket_path": str(named_socket_path(identifier)),
            "state_dir": str(bridge_home / "state"),
            "lock_dir": str(bridge_home / "locks"),
        }
    )
    try:
        if managed:
            document = _read(bridge_home, "bridge.json", 0o600)
        else:
            document = json.loads(path.read_text(encoding="utf-8"))
        actual = BridgeConfig.from_document(document)
        if managed != (actual.managed_generation is not None):
            raise ValueError("managed owner identity differs")
    except (OSError, UnicodeError, ValueError) as exc:
        raise BridgeError("BRIDGE_CONFIG_INVALID", "named Bridge policy is unreadable") from exc
    expected_bridge_id = identifier if actual.protocol_mode == "v2" else None
    if (
        actual.protocol_mode not in {"v1", "v2"}
        or actual.bridge_id != expected_bridge_id
        or actual.socket_path != Path(derived["socket_path"])
        or actual.state_dir != Path(derived["state_dir"])
        or actual.lock_dir != Path(derived["lock_dir"])
        or actual.allowed_peer_uid != os.getuid()
        or actual.allowed_peer_gid is not None
        or (actual.enable_fake_runtime and not allow_test_fake)
    ):
        raise BridgeError("BRIDGE_CONFIG_INVALID", "named Bridge runtime identity drift")
    if actual.protocol_mode == "v2":
        from .core_grants import _WORKDIR_METHODS

        if "task.list" not in _WORKDIR_METHODS:
            raise BridgeError("BRIDGE_CONFIG_INVALID", "Bridge task.list capability is unavailable")
    if actual.managed_generation is not None and actual.protocol_mode == "v1":
        from .macos_managed_v1 import read_v1_records

        v1_records = read_v1_records(identifier, bridge_home, document)
    elif actual.managed_generation is not None:
        from .core_grants_private import _parse_grants
        from .managed_owner_state import read_owner_state, verify_prepared_grants

        grants_document = _read(actual.state_dir, "core-grants.json", 0o600)
        if (
            grants_document.get("schema_version") != 3
            or grants_document.get("generation") != actual.managed_generation
        ):
            raise ValueError("managed owner grants generation differs")
        state = read_owner_state(bridge_home, owner_id=identifier)
        verify_prepared_grants(
            state,
            generation=actual.managed_generation,
            grants=_parse_grants(grants_document, identifier, actual.policies),
        )
    from .sync_config import _policy_matches

    # Compare the same captured document that was parsed above, not a
    # separately opened file. Do not return/log private proxy/Jev blocks.
    if request is not None and not _policy_matches(document, request):
        raise BridgeError("BRIDGE_CONFIG_INVALID", "named Bridge TOML policy drift")
    if request is None:
        private_root = bridge_home.parent.parent
        for policy in actual.policies._by_alias.values():
            root = policy.host_path
            if root == private_root or root in private_root.parents or private_root in root.parents:
                raise BridgeError("BRIDGE_CONFIG_INVALID", "named Bridge exposes private state")
    if actual.managed_generation is not None and actual.protocol_mode == "v1":
        if read_v1_records(identifier, bridge_home, document) != v1_records:
            raise ValueError("managed v1 owner attachment changed")
    elif actual.managed_generation is not None and (
        _read(bridge_home, "bridge.json", 0o600) != document
        or _read(actual.state_dir, "core-grants.json", 0o600) != grants_document
        or read_owner_state(bridge_home, owner_id=identifier) != state
    ):
        raise BridgeError("BRIDGE_CONFIG_INVALID", "managed owner attachment changed")
    return {
        "instance_id": identifier,
        "state": "verified-not-registered",
        "policy": "synced",
        "protocol_mode": actual.protocol_mode,
        "workdirs": len(actual.policies.lease_ids()),
    }


def _hold_existing_leases(bridge_home: Path, state):
    return hold_existing_owner_leases(
        bridge_home / "locks", (entry.alias for entry in state.prepared_scope)
    )


def _binding_document(
    identifier: str, bridge_home: Path, document: dict, state: OwnerState
) -> dict:
    config = BridgeConfig.from_document(document)
    return {
        "schema_version": 3,
        "owner": "v0.26-named-owned-core-v2",
        "instance_id": identifier,
        "core_id": identifier,
        "bridge_id": identifier,
        "bridge_config_path": str(bridge_home / "bridge.json"),
        "socket_path": document["socket_path"],
        "generation": state.prepared_generation,
        "workdirs": sorted(
            [
                {
                    "alias": grant.workdirs[0][0],
                    "path": str(config.policies.get(grant.workdirs[0][0]).host_path),
                    "key_id": grant.key_id,
                    "secret_hex": grant.secret.hex(),
                    "policy_revision": grant.workdirs[0][1],
                }
                for grant in state.prepared_grants
            ],
            key=lambda row: row["alias"],
        ),
    }


def _check_binding(identifier: str, bridge_home: Path, document: dict, state: OwnerState) -> dict:
    from .managed_owner_state import _read

    binding = _read(bridge_home.parent.parent, "owned-bridge-v2-binding.json", 0o600)
    if {
        **binding,
        "workdirs": sorted(binding["workdirs"], key=lambda row: row["alias"]),
    } != _binding_document(identifier, bridge_home, document, state):
        raise ValueError("Core binding differs from prepared owner credentials")
    return binding


@dataclass(frozen=True)
class OwnerUpdateCandidate:
    """Private candidate, including credentials; never serialize to CLI output."""

    previous: OwnerState = field(repr=False)
    old_config: dict = field(repr=False)
    old_grants: dict = field(repr=False)
    old_binding: dict = field(repr=False)
    candidate_config: dict = field(repr=False)
    plan: ReconciliationPlan = field(repr=False)
    prepared: OwnerState = field(repr=False)


def _capture_named_owner_update(
    identifier: str,
    bridge_home: Path,
    old_request: dict | None,
    candidate_request: dict,
    *,
    generation: str,
    allow_test_fake: bool = False,
    blocked_transaction: str | None = None,
    leases_held: bool = False,
    observation_only: bool = False,
) -> OwnerUpdateCandidate:
    """Prepare a narrowing-only policy update without writing private state.

    The local manager must separately establish installed Core identity,
    native root inventory, provider exit and lease/guard proof before
    publishing. This function is deliberately not an activation command.
    """
    from .core_grants_private import _parse_grants
    from .managed_owner_gate import _directory, generation_revision
    from .managed_owner_gate import _read as read_gate
    from .managed_owner_state import (
        _read,
        prepare_owner_state,
        read_owner_state,
        require_blocked_owner,
        verify_prepared_grants,
    )
    from .managed_reconciliation import plan_owned_alias_transition
    from .store import TaskStore
    from .sync_config import _merge_derived_policy, _policy_matches

    check_named_owned_config(identifier, bridge_home, old_request, allow_test_fake=allow_test_fake)
    old = _read(bridge_home, "bridge.json", 0o600)
    config = BridgeConfig.from_document(old)
    state = read_owner_state(bridge_home, owner_id=identifier)
    if config.managed_generation != state.prepared_generation or (
        old_request is not None and not _policy_matches(old, old_request)
    ):
        raise ValueError("managed owner generation or policy differs")
    with _directory(config.state_dir) as parent:
        gate = read_gate(parent)
    if blocked_transaction is None:
        if gate[:2] != ("applied", generation_revision(state.prepared_generation)):
            raise ValueError("owner generation is not applied")
    else:
        require_blocked_owner(
            config.state_dir, generation=generation, transaction=blocked_transaction
        )
    grants = _read(config.state_dir, "core-grants.json", 0o600)
    if grants.get("schema_version") != 3 or grants.get("generation") != state.prepared_generation:
        raise ValueError("owner grants generation differs")
    parsed = _parse_grants(grants, identifier, config.policies)
    verify_prepared_grants(state, generation=state.prepared_generation, grants=parsed)
    binding = _check_binding(identifier, bridge_home, old, state)
    derived = _config_document(
        identifier, bridge_home, candidate_request, allow_test_fake=allow_test_fake
    )
    candidate = _merge_derived_policy(old, derived)
    candidate["managed_generation"] = generation
    if not _policy_matches(candidate, candidate_request):
        raise ValueError("owner policy differs")
    next_config = BridgeConfig.from_document(candidate)
    if next_config.acp_profiles != config.acp_profiles:
        raise ValueError("custom ACP changes require separate verification")
    old_policies = config.policies._by_alias
    # The manager checks the candidate against other native owners. The
    # existing per-alias planner checks historical root and credential pins.
    credentials = {grant.workdirs[0][0]: grant for grant in state.credentials}
    for alias, policy in next_config.policies._by_alias.items():
        prior = old_policies.get(alias)
        credential = credentials.get(alias)
        if prior is not None and prior.host_path != policy.host_path:
            raise ValueError("owner scope expansion requires separate root verification")
        if policy.mode.value != "disabled" or policy.repo_ops_enabled:
            if credential is None:
                raise ValueError("owner credential allocation required")
            if policy.runtimes and "task.submit" not in credential.methods:
                raise ValueError("owner scope expansion exceeds installed task authority")
            if policy.repo_ops_enabled and "repo.inspect" not in credential.methods:
                raise ValueError("owner scope expansion exceeds installed repository authority")
        if policy.repo_ops_enabled and policy.repo_actions != (prior.repo_actions if prior else ()):
            raise ValueError("owner repository action changes require separate verification")
    plan = plan_owned_alias_transition(
        owner_id=identifier,
        installed_credentials=state.credentials,
        applied_scope=state.prepared_scope,
        applied_grants=parsed,
        retained_scope=state.retained_scope,
        candidate_policies=tuple(next_config.policies._by_alias.values()),
    )
    prepared = prepare_owner_state(state, plan=plan, generation=generation)
    with (
        nullcontext()
        if leases_held or observation_only
        else _hold_existing_leases(bridge_home, state)
    ):
        blockers = TaskStore.inspect_managed_transition_blockers(
            config.state_dir, core_id=identifier, rebound_aliases=plan.rebound_aliases
        )
        if blockers:
            raise ManagedTaskStateBlocked(blockers, "owner durable task state is unsafe")
        check_named_owned_config(
            identifier, bridge_home, old_request, allow_test_fake=allow_test_fake
        )
        with _directory(config.state_dir) as parent:
            if read_gate(parent) != gate:
                raise ValueError("owner activation changed")
        if (
            _read(bridge_home, "bridge.json", 0o600) != old
            or _read(config.state_dir, "core-grants.json", 0o600) != grants
            or _check_binding(identifier, bridge_home, old, state) != binding
            or read_owner_state(bridge_home, owner_id=identifier) != state
        ):
            raise ValueError("owner attachment changed")
    return OwnerUpdateCandidate(state, old, grants, binding, candidate, plan, prepared)


def preflight_named_owner_update(
    identifier: str,
    bridge_home: Path,
    old_request: dict,
    candidate_request: dict,
    *,
    generation: str,
    allow_test_fake: bool = False,
):
    """Read-only candidate preparation, with no service authority."""
    return _capture_named_owner_update(
        identifier,
        bridge_home,
        old_request,
        candidate_request,
        generation=generation,
        allow_test_fake=allow_test_fake,
    ).prepared


def _require_publishable_owner(expected: OwnerUpdateCandidate) -> None:
    # Built-in local SDK tasks have durable session/lease/guard checks in
    # the existing capture. The manager still proves the launchd job exited.
    # External daemons, arbitrary ACP commands and Repo Ops need their own
    # exit evidence; do not confuse idle task state with that proof.
    config = BridgeConfig.from_document(expected.old_config)
    methods = {method for grant in expected.previous.credentials for method in grant.methods}
    if any(method.startswith("repo.") for method in methods) or (
        any(method.startswith(("task.", "runtime.")) for method in methods)
        and (config.codex.enabled or config.acp_profiles or config.enable_fake_runtime)
    ):
        raise ValueError("owner execution quiescence requires separate proof")


def publish_blocked_named_owner_update(
    identifier: str,
    bridge_home: Path,
    old_request: dict | None,
    candidate_request: dict,
    *,
    generation: str,
    transaction: str,
    expected: OwnerUpdateCandidate,
    require_stopped,
    allow_test_fake: bool = False,
):
    """Publish Bridge-owned records only under the verified local stop fence.

    The caller must hold the Core and Owner lifecycle locks, supply a
    repeated native stop/isolation proof before authorizing a new generation.
    The existing Core binding is published in the same fenced transaction.
    """
    from .core_grants_private import _parse_grants
    from .managed_owner_state import (
        _read,
        publish_prepared_ledger,
        read_owner_state,
        replace_private_record,
        require_blocked_owner,
        verify_prepared_grants,
    )

    state_dir = bridge_home / "state"

    def fenced():
        require_blocked_owner(state_dir, generation=generation, transaction=transaction)
        require_stopped()

    _require_publishable_owner(expected)
    fenced()
    with _hold_existing_leases(bridge_home, expected.previous):
        captured = _capture_named_owner_update(
            identifier,
            bridge_home,
            old_request,
            candidate_request,
            generation=generation,
            allow_test_fake=allow_test_fake,
            blocked_transaction=transaction,
            leases_held=True,
        )
        if captured != expected:
            raise ValueError("owner update preflight changed")
        prepared = captured.prepared
        grants = {
            "schema_version": 3,
            "bridge_id": identifier,
            "generation": generation,
            "grants": [
                {
                    "core_id": g.core_id,
                    "key_id": g.key_id,
                    "secret_hex": g.secret.hex(),
                    "methods": sorted(g.methods),
                    "workdirs": [
                        {
                            "alias": alias,
                            "policy_sha256": digest,
                            "root_sha256": dict(g.root_pins)[alias],
                        }
                        for alias, digest in g.workdirs
                    ],
                }
                for g in captured.plan.grants
            ],
        }
        config = BridgeConfig.from_document(captured.candidate_config)
        verify_prepared_grants(
            prepared,
            generation=generation,
            grants=_parse_grants(grants, identifier, config.policies),
        )
        fenced()
        observed = publish_prepared_ledger(
            bridge_home,
            previous=captured.previous,
            plan=captured.plan,
            generation=generation,
            transaction=transaction,
        )
        binding = _binding_document(identifier, bridge_home, captured.candidate_config, prepared)
        for directory, name, old, new in (
            (bridge_home, "bridge.json", captured.old_config, captured.candidate_config),
            (state_dir, "core-grants.json", captured.old_grants, grants),
            (
                bridge_home.parent.parent,
                "owned-bridge-v2-binding.json",
                captured.old_binding,
                binding,
            ),
        ):
            fenced()
            replace_private_record(directory, name, previous=old, document=new)
        if (
            observed != prepared
            or read_owner_state(bridge_home, owner_id=identifier) != prepared
            or _read(bridge_home, "bridge.json", 0o600) != captured.candidate_config
            or _read(state_dir, "core-grants.json", 0o600) != grants
            or _check_binding(identifier, bridge_home, captured.candidate_config, prepared)
            != binding
        ):
            raise ValueError("owner publication is unverified")
        fenced()
    return prepared


def _installed_owner_update(
    identifier: str,
    bridge_home: Path,
    request: dict,
    *,
    allow_test_fake: bool = False,
    blocked_transaction: str | None = None,
    observation_only: bool = False,
) -> tuple[OwnerUpdateCandidate, dict]:
    """Use identical captured inputs for preflight and stopped publication."""
    from .managed_owner_gate import generation_revision
    from .managed_owner_state import _read

    if observation_only and blocked_transaction is not None:
        raise ValueError("preview cannot authorize owner publication")
    document = _read(bridge_home, "bridge.json", 0o600)
    old_generation = document.get("managed_generation")
    generation_revision(old_generation)

    def encode(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()

    generation = hashlib.sha256(
        b"serverfs-darwin-owner-generation-v1\0" + bytes.fromhex(old_generation) + encode(request)
    ).hexdigest()[:32]

    def capture(*, leases_held=False):
        result = _capture_named_owner_update(
            identifier,
            bridge_home,
            None,
            request,
            generation=generation,
            allow_test_fake=allow_test_fake,
            leases_held=leases_held,
            blocked_transaction=blocked_transaction,
            observation_only=observation_only,
        )
        if result.old_config != document:
            raise ValueError("installed owner policy changed")
        return result

    expected = capture()
    with (
        nullcontext() if observation_only else _hold_existing_leases(bridge_home, expected.previous)
    ):
        if capture(leases_held=not observation_only) != expected:
            raise ValueError("owner update preflight changed")
        credentials = expected.previous.credentials
        if not credentials:
            raise ValueError("installed owner credential unavailable")
        revision = hmac.new(
            credentials[0].secret,
            b"serverfs-darwin-owner-update-v1\0"
            + encode(
                {
                    "configuration": expected.old_config,
                    "grants": expected.old_grants,
                    "binding": expected.old_binding,
                    "candidate": expected.candidate_config,
                    "retained": [
                        [entry.alias, entry.policy_revision, entry.root_digest]
                        for entry in expected.previous.retained_scope
                    ],
                    "credentials": [
                        {
                            "key_id": grant.key_id,
                            "secret_hex": grant.secret.hex(),
                            "methods": sorted(grant.methods),
                            "workdirs": grant.workdirs,
                            "root_pins": grant.root_pins,
                        }
                        for grant in credentials
                    ],
                }
            ),
            hashlib.sha256,
        ).hexdigest()
    return expected, {
        "previous_generation": old_generation,
        "generation": generation,
        "revision": revision,
        "aliases": [entry.alias for entry in expected.prepared.prepared_scope],
    }


def prepare_installed_owner_update(
    identifier: str,
    bridge_home: Path,
    request: dict,
    *,
    allow_test_fake: bool = False,
    observation_only: bool = False,
) -> dict:
    """Read-only receipt; refuse unsupported execution before stopping services."""
    from .managed_owner_state import _read

    document = _read(bridge_home, "bridge.json", 0o600)
    if document.get("protocol_mode", "v1") == "v1":
        from .macos_managed_v1 import prepare_v1_update

        return prepare_v1_update(
            identifier,
            bridge_home,
            request,
            allow_test_fake=allow_test_fake,
            observation_only=observation_only,
        )
    expected, receipt = _installed_owner_update(
        identifier,
        bridge_home,
        request,
        allow_test_fake=allow_test_fake,
        observation_only=observation_only,
    )
    _require_publishable_owner(expected)
    return receipt


def publish_manager_update(identifier: str, bridge_home: Path, envelope: dict) -> dict:
    """Publish inside the local manager's existing native stop transaction."""
    from .managed_owner_state import _read, require_blocked_record

    if set(envelope) != {"request", "receipt", "transaction", "core_revision"}:
        raise ValueError("invalid owner publication request")
    request, receipt = envelope["request"], envelope["receipt"]
    transaction = envelope["transaction"]
    document = _read(bridge_home, "bridge.json", 0o600)
    if document.get("protocol_mode", "v1") == "v1":
        from .macos_managed_v1 import publish_v1_update

        def stopped_v1():
            # The selected Core lifecycle manager proves native job exit.
            # Independently repeat the private stop/fence evidence here.
            require_blocked_record(
                bridge_home.parent.parent,
                revision=envelope["core_revision"],
                transaction=transaction,
            )
            if os.path.lexists(Path(document["socket_path"])):
                raise ValueError("stopped owner socket remains present")

        return publish_v1_update(
            identifier,
            bridge_home,
            envelope,
            require_stopped=stopped_v1,
        )
    expected, observed = _installed_owner_update(
        identifier,
        bridge_home,
        request,
        blocked_transaction=transaction,
    )
    if observed != receipt or not observed["aliases"]:
        raise ValueError("owner update receipt changed or scope is empty")

    def stopped():
        require_blocked_record(
            bridge_home.parent.parent,
            revision=envelope["core_revision"],
            transaction=transaction,
        )
        socket = Path(expected.old_config["socket_path"])
        if socket.exists() or socket.is_symlink():
            raise ValueError("stopped owner socket remains present")

    prepared = publish_blocked_named_owner_update(
        identifier,
        bridge_home,
        None,
        request,
        generation=observed["generation"],
        transaction=transaction,
        expected=expected,
        require_stopped=stopped,
    )
    return {
        "generation": prepared.prepared_generation,
        "aliases": [entry.alias for entry in prepared.prepared_scope],
    }


def check_initial_managed_owner(identifier: str, bridge_home: Path, request: dict) -> dict:
    """Only an original, never-admitted installation can take the initial path."""
    return check_managed_attachment(identifier, bridge_home, request, staged=True)


def check_managed_attachment(
    identifier: str,
    bridge_home: Path,
    request: dict,
    *,
    staged: bool = False,
) -> dict:
    """Verify exact private grants and binding without granting startup authority."""
    from .managed_owner_gate import _directory, generation_revision, owner_admission
    from .managed_owner_gate import _read as read_gate
    from .managed_owner_state import _read, read_owner_state
    from .store import TaskStore

    document = _read(bridge_home, "bridge.json", 0o600)
    if document.get("protocol_mode", "v1") == "v1":
        from .macos_managed_v1 import check_v1_attachment

        return check_v1_attachment(identifier, bridge_home, request, staged=staged)
    result = check_named_owned_config(identifier, bridge_home, request)
    if _read(bridge_home, "bridge.json", 0o600) != document:
        raise ValueError("managed owner policy changed")
    generation = document.get("managed_generation")
    revision = generation_revision(generation)
    state = read_owner_state(bridge_home, owner_id=identifier)
    if (
        state.prepared_generation != generation
        or not state.prepared_grants
        or (
            staged
            and (
                state.credentials != state.prepared_grants
                or state.retained_scope != state.prepared_scope
            )
        )
    ):
        raise ValueError("owner installation or prepared scope differs")
    binding = _check_binding(identifier, bridge_home, document, state)
    with _directory(bridge_home / "state") as parent:
        gate = read_gate(parent)
        if staged:
            if gate != ("blocked", revision, generation):
                raise ValueError("owner is not initially blocked")
            if TaskStore.inspect_managed_transition_blockers(
                bridge_home / "state", core_id=identifier, rebound_aliases=()
            ):
                raise ValueError("initial owner task state is unsafe")
            active = None
        else:
            active = owner_admission(bridge_home / "state", generation)
            if active is None or not active():
                raise ValueError("owner admission is unverified")
        if (
            check_named_owned_config(identifier, bridge_home, request) != result
            or _read(bridge_home, "bridge.json", 0o600) != document
            or _read(bridge_home.parent.parent, "owned-bridge-v2-binding.json", 0o600) != binding
            or read_owner_state(bridge_home, owner_id=identifier) != state
            or read_gate(parent) != gate
            or (active is not None and not active())
        ):
            raise ValueError("owner attachment changed")
    return {**result, "generation": generation}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="serverfs-agent-bridge-macos-owned-config")
    parser.add_argument("--instance", required=True)
    parser.add_argument("--bridge-home", type=Path, required=True)
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify an already staged config without modifying private state",
    )
    parser.add_argument("--managed-owned", action="store_true")
    parser.add_argument("--managed-owned-v1", action="store_true")
    parser.add_argument("--prepare-update", action="store_true")
    parser.add_argument("--preview-update", action="store_true")
    parser.add_argument("--publish-update", action="store_true")
    parser.add_argument("--check-staged", action="store_true")
    parser.add_argument("--check-attached", action="store_true")
    args = parser.parse_args(argv)
    if (
        sum(
            (
                args.prepare_update,
                args.preview_update,
                args.publish_update,
                args.check,
                args.check_staged,
                args.check_attached,
                args.managed_owned,
                args.managed_owned_v1,
            )
        )
        > 1
    ):
        parser.error("select one owned configuration operation")
    if sys.platform != "darwin":
        print("named Bridge requires macOS", file=sys.stderr)
        return 2
    raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        print("named Bridge request is too large", file=sys.stderr)
        return 2
    try:
        request = json.loads(raw.decode("utf-8"))
        if not isinstance(request, dict):
            raise BridgeError("BRIDGE_CONFIG_INVALID", "named Bridge request must be an object")
        if args.managed_owned and (args.check or set(request) != {"policy", "grant_materials"}):
            raise ValueError("managed staging requires a new v2 owned instance")
        if args.prepare_update or args.preview_update:
            result = prepare_installed_owner_update(
                args.instance,
                args.bridge_home,
                request,
                observation_only=args.preview_update,
            )
        elif args.publish_update:
            result = publish_manager_update(args.instance, args.bridge_home, request)
        elif args.check_staged:
            result = check_initial_managed_owner(args.instance, args.bridge_home, request)
        elif args.check_attached:
            result = check_managed_attachment(args.instance, args.bridge_home, request)
        elif args.check:
            result = check_named_owned_config(args.instance, args.bridge_home, request)
        elif args.managed_owned_v1:
            if set(request) == {"policy", "grant_materials"}:
                raise ValueError("managed v1 staging cannot accept signing credentials")
            result = stage_named_owned_config(
                args.instance,
                args.bridge_home,
                request,
                managed_owned=True,
            )
        elif set(request) == {"policy", "grant_materials"}:
            policy = request["policy"]
            if not isinstance(policy, dict) or not isinstance(request["grant_materials"], list):
                raise BridgeError("BRIDGE_CONFIG_INVALID", "owned v2 staging request is invalid")
            result = stage_named_owned_v2_config(
                args.instance,
                args.bridge_home,
                policy,
                request["grant_materials"],
                managed_owned=args.managed_owned,
            )
        else:
            result = stage_named_owned_config(args.instance, args.bridge_home, request)
    except ManagedTaskStateBlocked as exc:
        if args.preview_update:
            return exc.preview_exit_code
        print("managed owner update refused", file=sys.stderr)
        return 2
    except (BridgeError, ValueError, OSError, UnicodeDecodeError) as exc:
        frames = traceback.extract_tb(exc.__traceback__)
        location = (
            f"{Path(frames[-1].filename).name}:{frames[-1].lineno}" if frames else "unknown:0"
        )
        print(
            f"named Bridge config refused: {type(exc).__name__} at {location}",
            file=sys.stderr,
        )
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
