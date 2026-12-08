"""Stage and publish a blocked Windows legacy owner migration.

The local native coordinator must independently authenticate the complete
Scheduler topology and prove process/provider stop and exclusion of starts.
Never select a release, start services, activate or resume partial publication.
"""

from __future__ import annotations

import ctypes
import json
import secrets
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path

from .config import BridgeConfig
from .core_grants_private import _parse_grants
from .legacy_grant_migration import inspect_legacy_migration_blockers
from .managed_owner_gate import _directory, _pairs, generation_revision
from .managed_owner_state import (
    _create_json,
    _create_raw,
    _read,
    _read_raw,
    _require_manager_lock,
    read_owner_state,
    require_blocked_owner,
    stage_owner_state,
    verify_prepared_grants,
)
from .managed_reconciliation import ScopeEntry
from .managed_shared_owner_state import (
    discover_shared_attachments,
    read_shared_owner_state,
    stage_shared_owner_state,
)
from .managed_shared_reconciliation import capture_shared_scope, verify_shared_grants
from .windows_legacy_binding_capture import LegacyWindowsCore, capture_legacy_windows_candidate
from .windows_managed_attachment import _hold_existing_leases
from .windows_security import create_private_directory, current_user_sid, private_state_sddl

_STAGE = "legacy-v027-migration"
_CONFIG = Path("bridge/bridge.json")
_GRANTS = Path("bridge/state/core-grants.json")
_POLICY = Path("bridge/serverfs.toml")


def _mkdir(parent: Path, name: str) -> Path:
    path = parent / name
    with _directory(parent):
        if not create_private_directory(path, private_state_sddl(current_user_sid())):
            raise FileExistsError("legacy migration staging already exists")
        with _directory(path) as (native, _):
            native.private(path, protected=True)
    return path


def _layout(stage: Path, name: str, core_ids: tuple[str, ...]) -> Path:
    tree = _mkdir(stage, name)
    _mkdir(_mkdir(tree, "bridge"), "state")
    bindings = _mkdir(tree, "bindings")
    for core_id in core_ids:
        _mkdir(bindings, core_id)
    return tree


def _snapshot(paths: dict[Path, Path]) -> dict[Path, bytes]:
    return {key: _read_raw(path.parent, path.name) for key, path in paths.items()}


def stage_legacy_windows_migration(
    root: Path,
    *,
    bridge_id: str,
    mode: str,
    cores: tuple[LegacyWindowsCore, ...],
    expected_pipe: str,
    verified_old_scope: tuple[ScopeEntry, ...] | None,
    generation: str,
    verify_inhibited: Callable[[], None],
    shared_owner_policy: bytes | None = None,
) -> Path:
    """Preserve exact old bytes and build a blocked, never selected generation.

    The verifier is supplied by the trusted local coordinator and must refuse
    absent native stop/inhibition evidence. The existing NTFS writer leases
    remain held during capture and staging; they are not themselves stop proof.
    A failed or interrupted staging tree is retained, never automatically adopted.
    """
    revision = generation_revision(generation)
    if shared_owner_policy is not None and (
        mode != "shared"
        or not 0 < len(shared_owner_policy) <= 262_144
        or _read_optional(root / "serverfs.toml") is not None
    ):
        raise ValueError("invalid independent Shared owner policy target")

    def capture():
        return capture_legacy_windows_candidate(
            root,
            bridge_id=bridge_id,
            mode=mode,
            cores=cores,
            expected_pipe=expected_pipe,
            verified_old_scope=verified_old_scope,
            generation=generation,
        )

    verify_inhibited()
    candidate = capture()
    grants = candidate.grants
    core_ids = tuple(core_id for core_id, _ in candidate.bindings)
    binding_keys = {
        core_id: Path("bindings") / core_id / "bridge-binding.json" for core_id in core_ids
    }
    sources = {
        _CONFIG: root / "bridge.json",
        _GRANTS: root / "state/core-grants.json",
        **{
            key: root.parents[2] / core_id / "services/core/bridge-binding.json"
            for core_id, key in binding_keys.items()
        },
    }

    with _hold_existing_leases(root, grants.scope):
        original = _snapshot(sources)

        def verify_source():
            verify_inhibited()
            if capture() != candidate or _snapshot(sources) != original:
                raise ValueError("legacy migration source changed")

        verify_source()
        new_config = {
            **json.loads(original[_CONFIG], object_pairs_hook=_pairs),
            "managed_generation": generation,
        }
        config = BridgeConfig.from_document(new_config)
        if (
            config.state_dir != root / "state"
            or config.managed_generation != generation
            or _parse_grants(grants.document, bridge_id, config.policies) != grants.grants
        ):
            raise ValueError("legacy migration candidate differs")

        stage = _mkdir(root, _STAGE)
        backup = _layout(stage, "backup", core_ids)
        prepared = _layout(stage, "prepared", core_ids)
        for key, raw in original.items():
            path = backup / key
            _create_raw(path.parent, path.name, raw)
        owner_root = prepared / "bridge"
        _create_json(owner_root, "bridge.json", new_config)
        if shared_owner_policy is not None:
            _create_raw(owner_root, "serverfs.toml", shared_owner_policy)
        _create_json(owner_root / "state", "core-grants.json", grants.document)
        for core_id, binding in candidate.bindings:
            path = prepared / binding_keys[core_id]
            _create_json(path.parent, path.name, binding)

        if mode == "owned":
            stage_owner_state(
                owner_root,
                bridge_id=bridge_id,
                grant=grants.document["grants"][0],
                generation=generation,
            )
            owner = read_owner_state(owner_root, bridge_id=bridge_id, core_id=core_ids[0])
            verify_prepared_grants(owner, generation=generation, grants=grants.grants)
            if (
                owner.credential != grants.grants[0]
                or owner.retained_scope != grants.scope
                or owner.prepared_scope != grants.scope
            ):
                raise ValueError("prepared Owned authority differs")
        else:
            shared = stage_shared_owner_state(
                owner_root,
                bridge_id=bridge_id,
                grants=grants.grants,
                scope=grants.scope,
                generation=generation,
            )
            observed = read_shared_owner_state(owner_root, bridge_id=bridge_id)
            verify_shared_grants(observed.expected_grants(), grants.grants)
            if (
                observed != shared
                or observed.credentials != grants.grants
                or observed.retained_scope != grants.scope
                or observed.prepared_scope != grants.scope
                or discover_shared_attachments(owner_root, bridge_id=bridge_id)
                != observed.prepared_attachments
            ):
                raise ValueError("prepared Shared authority differs")

        if (
            _snapshot({key: backup / key for key in sources}) != original
            or _read(owner_root, "bridge.json") != new_config
            or (
                shared_owner_policy is not None
                and (
                    _read_raw(owner_root, "serverfs.toml") != shared_owner_policy
                    or _read_optional(root / "serverfs.toml") is not None
                )
            )
            or _read(owner_root / "state", "core-grants.json") != grants.document
            or any(
                _read((prepared / binding_keys[core_id]).parent, "bridge-binding.json") != binding
                for core_id, binding in candidate.bindings
            )
            or _read(owner_root / "state", "activation.json")
            != {
                "schema": 1,
                "phase": "blocked",
                "revision": revision,
                "transaction": generation,
            }
        ):
            raise ValueError("legacy migration staging not verified")
        verify_source()
    return stage


def _read_optional(path: Path) -> bytes | None:
    with _directory(path.parent):
        try:
            path.lstat()
        except FileNotFoundError:
            return None
        # Do not treat an inaccessible, redirected or malformed file as absent.
        return _read_raw(path.parent, path.name)


def _publish(path: Path, raw: bytes, previous: bytes | None) -> None:
    """Publish one protected file through a native write-through rename."""
    with _directory(path.parent):
        name = ".migration-" + secrets.token_hex(16)
        temporary = path.parent / name
        _create_raw(path.parent, name, raw)
        try:
            if _read_optional(path) != previous or _read_raw(path.parent, name) != raw:
                raise ValueError("legacy migration publication input changed")
            move = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
            move.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
            move.restype = wintypes.BOOL
            # Missing authority records are create-only, including a late race.
            flags = 0x8 | (0x1 if previous is not None else 0)
            if not move(str(temporary), str(path), flags):
                if previous is None and ctypes.get_last_error() in (80, 183):
                    raise FileExistsError("legacy migration target already exists")
                raise ValueError("legacy migration write-through publication refused")
            if _read_raw(path.parent, path.name) != raw:
                raise ValueError("legacy migration publication not verified")
        finally:
            temporary.unlink(missing_ok=True)


def publish_blocked_legacy_windows_migration(
    root: Path,
    *,
    bridge_id: str,
    mode: str,
    cores: tuple[LegacyWindowsCore, ...],
    expected_pipe: str,
    verified_old_scope: tuple[ScopeEntry, ...] | None,
    generation: str,
    verify_inhibited: Callable[[], None],
    shared_owner_policy: bytes | None = None,
) -> None:
    """Publish only under a held native manager lock and stopped-owner proof.

    The trusted local coordinator supplies repeated native registration,
    complete attachment inventory, original Job/provider exit and exclusion of
    new starts. Neither the manager lock nor writer leases substitute for it.
    All published prefixes remain blocked; partial publication never resumes.
    """
    state = root / "state"
    revision = generation_revision(generation)

    def stopped():
        with _directory(state) as (native, _):
            _require_manager_lock(native, state)
        verify_inhibited()

    def capture():
        return capture_legacy_windows_candidate(
            root,
            bridge_id=bridge_id,
            mode=mode,
            cores=cores,
            expected_pipe=expected_pipe,
            verified_old_scope=verified_old_scope,
            generation=generation,
        )

    stopped()
    candidate = capture()
    grants = candidate.grants
    with _hold_existing_leases(root, grants.scope):
        stopped()
        if capture() != candidate:
            raise ValueError("legacy migration candidate changed")
        gate_key = Path("bridge/state/activation.json")
        bindings = {
            Path("bindings") / core_id / "bridge-binding.json": binding
            for core_id, binding in candidate.bindings
        }
        sources = {
            _CONFIG: root / "bridge.json",
            _GRANTS: state / "core-grants.json",
            **{
                key: root.parents[2] / key.parts[1] / "services/core/bridge-binding.json"
                for key in bindings
            },
        }
        original = _snapshot(sources)
        stage = root / _STAGE
        prepared = stage / "prepared"
        backup = {key: stage / "backup" / key for key in sources}
        if _snapshot(backup) != original:
            raise ValueError("legacy migration backup differs")
        new_config = {
            **json.loads(original[_CONFIG], object_pairs_hook=_pairs),
            "managed_generation": generation,
        }
        config = BridgeConfig.from_document(new_config)
        if config.state_dir != state or config.managed_generation != generation:
            raise ValueError("legacy migration configuration differs")

        # Config first: the old parser rejects the new field; the managed
        # runtime refuses a missing or blocked generation journal.
        keys = [
            _CONFIG,
            gate_key,
            Path("bridge/owner-installation.json"),
            Path("bridge/owner-scope.json"),
        ]
        if mode == "shared":
            keys.append(Path("bridge/attachments.json"))
        if shared_owner_policy is not None:
            if mode != "shared" or not 0 < len(shared_owner_policy) <= 262_144:
                raise ValueError("invalid independent Shared owner policy")
            keys.append(_POLICY)
        keys.extend([_GRANTS, *bindings])
        targets = {
            key: sources[key] if key in sources else root.joinpath(*key.parts[1:]) for key in keys
        }
        staged = {key: prepared / key for key in keys}
        next_bytes = _snapshot(staged)
        if next_bytes.get(_POLICY) != shared_owner_policy or (
            shared_owner_policy is None and _read_optional(prepared / _POLICY) is not None
        ):
            raise ValueError("sealed Shared owner policy differs")
        documents = {
            key: json.loads(raw, object_pairs_hook=_pairs)
            for key, raw in next_bytes.items()
            if key != _POLICY
        }
        if (
            documents[_CONFIG] != new_config
            or documents[gate_key]
            != {"schema": 1, "phase": "blocked", "revision": revision, "transaction": generation}
            or documents[_GRANTS] != grants.document
            or _parse_grants(documents[_GRANTS], bridge_id, config.policies) != grants.grants
            or any(documents[key] != binding for key, binding in bindings.items())
        ):
            raise ValueError("legacy migration prepared artifacts differ")

        def verify_owner(directory):
            if mode == "owned":
                owner = read_owner_state(directory, bridge_id=bridge_id, core_id=cores[0].core_id)
                verify_prepared_grants(owner, generation=generation, grants=grants.grants)
                if (
                    owner.credential != grants.grants[0]
                    or owner.retained_scope != grants.scope
                    or owner.prepared_scope != grants.scope
                ):
                    raise ValueError("legacy migration Owned authority differs")
            else:
                owner = read_shared_owner_state(directory, bridge_id=bridge_id)
                verify_shared_grants(owner.expected_grants(), grants.grants)
                if (
                    owner.credentials != grants.grants
                    or owner.retained_scope != grants.scope
                    or owner.prepared_scope != grants.scope
                    or owner.prepared_generation != generation
                    or discover_shared_attachments(directory, bridge_id=bridge_id)
                    != owner.prepared_attachments
                ):
                    raise ValueError("legacy migration Shared authority differs")

        verify_owner(prepared / "bridge")
        expected = {key: original.get(key) for key in keys}

        def verify_prefix():
            stopped()
            if (
                _snapshot(backup) != original
                or _snapshot(staged) != next_bytes
                or capture_shared_scope(tuple(config.policies._by_alias.values())) != grants.scope
                or inspect_legacy_migration_blockers(
                    state, grants, require_complete_root_history=verified_old_scope is None
                )
                or any(_read_optional(targets[key]) != raw for key, raw in expected.items())
            ):
                raise ValueError("legacy migration publication prefix differs")
            if expected[gate_key] is not None:
                require_blocked_owner(state, generation=generation, transaction=generation)

        verify_prefix()
        if capture() != candidate:
            raise ValueError("legacy migration candidate changed")
        for key in keys:
            _publish(targets[key], next_bytes[key], expected[key])
            expected[key] = next_bytes[key]
            verify_prefix()
        verify_owner(root)
        verify_prefix()
