"""Prepare private, unselected Darwin legacy migration artifacts.

The local coordinator supplies independently verified native attachment and
historical authority. It must separately prove registration, process/provider
quiescence and lifecycle exclusion before publication. Staging never changes
a live configuration, selects a runtime, activates a generation or resumes
an incomplete staging tree.
"""

from __future__ import annotations

import json
import os
import secrets
from collections.abc import Callable
from pathlib import Path

from .config import BridgeConfig
from .core_grants_private import _parse_grants
from .leases import hold_existing_owner_leases
from .legacy_grant_migration import inspect_legacy_migration_blockers
from .macos_legacy_binding_capture import (
    _OWNED,
    _SHARED,
    LegacyDarwinCore,
    capture_legacy_darwin_candidate,
)
from .macos_owned_config import named_socket_path
from .managed_owner_gate import _directory, _pairs, generation_revision
from .managed_owner_state import (
    _create,
    _create_raw_at,
    _read,
    _read_raw_at,
    _require_current_directory,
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

_STAGE = "legacy-v027-migration"


def _mkdir(parent: Path, name: str) -> Path:
    with _directory(parent) as fd:
        os.mkdir(name, mode=0o700, dir_fd=fd)
        os.fsync(fd)
        _require_current_directory(parent, fd)
    return parent / name


def _layout(stage: Path, name: str, core_ids: tuple[str, ...]) -> Path:
    tree = _mkdir(stage, name)
    _mkdir(_mkdir(tree, "owner"), "state")
    bindings = _mkdir(tree, "bindings")
    for core_id in core_ids:
        _mkdir(bindings, core_id)
    return tree


def _snapshot(paths: dict[Path, Path]) -> dict[Path, bytes]:
    result = {}
    for relative, path in paths.items():
        with _directory(path.parent) as fd:
            result[relative] = _read_raw_at(fd, path.name, 0o600)
            _require_current_directory(path.parent, fd)
    return result


def stage_legacy_darwin_migration(
    root: Path,
    *,
    bridge_id: str,
    mode: str,
    cores: tuple[LegacyDarwinCore, ...],
    verified_old_scope: tuple[ScopeEntry, ...] | None,
    generation: str,
) -> Path:
    """Stage exact original bytes and the next blocked owner generation."""
    revision = generation_revision(generation)

    def capture():
        return capture_legacy_darwin_candidate(
            root,
            bridge_id=bridge_id,
            mode=mode,
            cores=cores,
            verified_old_scope=verified_old_scope,
            generation=generation,
        )

    candidate = capture()
    grants = candidate.grants
    core_ids = tuple(core_id for core_id, _ in candidate.bindings)
    filename = _OWNED if mode == "owned" else _SHARED
    config_key = Path("owner/bridge.json")
    grant_key = Path("owner/state/core-grants.json")
    binding_keys = {core_id: Path("bindings") / core_id / filename for core_id in core_ids}
    sources = {
        config_key: root / "bridge.json",
        grant_key: root / "state/core-grants.json",
        **{
            key: root.parents[3] / core_id / "service-manager" / filename
            for core_id, key in binding_keys.items()
        },
    }
    socket = named_socket_path(bridge_id)

    with hold_existing_owner_leases(root / "locks", (e.alias for e in grants.scope)):
        original = _snapshot(sources)

        def verify_source():
            if socket.exists() or socket.is_symlink():
                raise ValueError("legacy owner socket remains present")
            if capture() != candidate or _snapshot(sources) != original:
                raise ValueError("legacy migration source changed")

        verify_source()
        new_config = {
            **json.loads(original[config_key], object_pairs_hook=_pairs),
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
            with _directory(path.parent) as fd:
                _create_raw_at(fd, path.name, raw, 0o600)
                _require_current_directory(path.parent, fd)
        _create(prepared / "owner", "bridge.json", new_config, 0o600)
        _create(prepared / "owner/state", "core-grants.json", grants.document, 0o600)
        for core_id, binding in candidate.bindings:
            path = prepared / binding_keys[core_id]
            _create(path.parent, path.name, binding, 0o600)

        owner_root = prepared / "owner"
        if mode == "owned":
            owner = stage_owner_state(
                owner_root,
                owner_id=bridge_id,
                grants=grants.grants,
                generation=generation,
            )
            observed = read_owner_state(owner_root, owner_id=bridge_id)
            verify_prepared_grants(observed, generation=generation, grants=grants.grants)
            if (
                observed != owner
                or set(observed.credentials) != set(grants.grants)
                or observed.retained_scope != grants.scope
                or observed.prepared_scope != grants.scope
            ):
                raise ValueError("prepared Owned authority differs")
        else:
            owner = stage_shared_owner_state(
                owner_root,
                bridge_id=bridge_id,
                grants=grants.grants,
                scope=grants.scope,
                generation=generation,
            )
            observed = read_shared_owner_state(owner_root, bridge_id=bridge_id)
            verify_shared_grants(observed.expected_grants(), grants.grants)
            if (
                observed != owner
                or observed.credentials != grants.grants
                or observed.retained_scope != grants.scope
                or observed.prepared_scope != grants.scope
                or discover_shared_attachments(owner_root, bridge_id=bridge_id)
                != observed.prepared_attachments
            ):
                raise ValueError("prepared Shared authority differs")

        if (
            _snapshot({key: backup / key for key in sources}) != original
            or _read(owner_root, "bridge.json", 0o600) != new_config
            or _read(owner_root / "state", "core-grants.json", 0o600) != grants.document
            or any(
                _read((prepared / binding_keys[core_id]).parent, filename, 0o600) != binding
                for core_id, binding in candidate.bindings
            )
            or _read(owner_root / "state", "activation.json", 0o600)
            != {"schema": 1, "phase": "blocked", "revision": revision, "transaction": generation}
        ):
            raise ValueError("legacy migration staging not verified")
        verify_source()
    return stage


def _read_optional(path: Path, mode: int) -> bytes | None:
    with _directory(path.parent) as fd:
        try:
            raw = _read_raw_at(fd, path.name, mode)
        except FileNotFoundError:
            raw = None
        _require_current_directory(path.parent, fd)
        return raw


def _publish(path: Path, raw: bytes, mode: int, previous: bytes | None) -> None:
    with _directory(path.parent) as fd:
        name = ".migration-" + secrets.token_hex(16)
        _create_raw_at(fd, name, raw, mode)
        try:
            _require_current_directory(path.parent, fd)
            try:
                observed = _read_raw_at(fd, path.name, mode)
            except FileNotFoundError:
                observed = None
            if observed != previous or _read_raw_at(fd, name, mode) != raw:
                raise ValueError("legacy migration publication input changed")
            if previous is None:
                # New records must not replace an unexpected existing file.
                os.link(name, path.name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
                os.unlink(name, dir_fd=fd)
            else:
                os.replace(name, path.name, src_dir_fd=fd, dst_dir_fd=fd)
            os.fsync(fd)
            _require_current_directory(path.parent, fd)
            if _read_raw_at(fd, path.name, mode) != raw:
                raise ValueError("legacy migration publication not verified")
        finally:
            try:
                os.unlink(name, dir_fd=fd)
            except FileNotFoundError:
                pass


def publish_blocked_legacy_darwin_migration(
    root: Path,
    *,
    bridge_id: str,
    mode: str,
    cores: tuple[LegacyDarwinCore, ...],
    verified_old_scope: tuple[ScopeEntry, ...] | None,
    generation: str,
    verify_inhibited: Callable[[], None],
) -> None:
    """Publish a blocked generation, never select, register, start or recover.

    Trusted native coordinator only. Its verifier must raise unless native
    registration, complete Core inventory, process/provider stop continuity
    and exclusion of new starts are independently established. The existing
    manager lock and writer leases are mandatory but are not stop evidence.
    """
    state = root / "state"
    socket = named_socket_path(bridge_id)
    revision = generation_revision(generation)

    def stopped():
        with _directory(state) as parent:
            _require_manager_lock(parent)
        verify_inhibited()
        if socket.exists() or socket.is_symlink():
            raise ValueError("legacy owner socket remains present")

    def capture():
        return capture_legacy_darwin_candidate(
            root,
            bridge_id=bridge_id,
            mode=mode,
            cores=cores,
            verified_old_scope=verified_old_scope,
            generation=generation,
        )

    stopped()
    candidate = capture()
    grants = candidate.grants
    with hold_existing_owner_leases(root / "locks", (e.alias for e in grants.scope)):
        stopped()
        if capture() != candidate:
            raise ValueError("legacy migration candidate changed")
        config_key = Path("owner/bridge.json")
        grant_key = Path("owner/state/core-grants.json")
        gate_key = Path("owner/state/activation.json")
        filename = _OWNED if mode == "owned" else _SHARED
        bindings = {
            Path("bindings") / core_id / filename: binding
            for core_id, binding in candidate.bindings
        }
        sources = {
            config_key: root / "bridge.json",
            grant_key: root / "state/core-grants.json",
            **{
                key: root.parents[3] / key.parts[1] / "service-manager" / filename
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
            **json.loads(original[config_key], object_pairs_hook=_pairs),
            "managed_generation": generation,
        }
        config = BridgeConfig.from_document(new_config)
        if config.state_dir != state or config.managed_generation != generation:
            raise ValueError("legacy migration configuration differs")
        # Config first: already verified released/current startup refusal.
        modes = {
            config_key: 0o600,
            gate_key: 0o600,
            Path("owner/owner-installation.json"): 0o400,
            Path("owner/owner-scope.json"): 0o600,
        }
        if mode == "shared":
            modes[Path("owner/attachments.json")] = 0o600
        modes.update({grant_key: 0o600, **{key: 0o600 for key in bindings}})
        targets = {
            key: sources[key] if key in sources else root.joinpath(*key.parts[1:]) for key in modes
        }

        def staged():
            return {key: _read_optional(prepared / key, bits) for key, bits in modes.items()}

        next_bytes = staged()
        documents = {
            key: json.loads(raw, object_pairs_hook=_pairs) for key, raw in next_bytes.items()
        }
        if (
            documents[config_key] != new_config
            or documents[gate_key]
            != {
                "schema": 1,
                "phase": "blocked",
                "revision": revision,
                "transaction": generation,
            }
            or documents[grant_key] != grants.document
            or _parse_grants(documents[grant_key], bridge_id, config.policies) != grants.grants
            or any(documents[key] != binding for key, binding in bindings.items())
        ):
            raise ValueError("legacy migration prepared artifacts differ")

        def verify_owner(directory):
            if mode == "owned":
                owner = read_owner_state(directory, owner_id=bridge_id)
                verify_prepared_grants(owner, generation=generation, grants=grants.grants)
                if (
                    set(owner.credentials) != set(grants.grants)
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

        verify_owner(prepared / "owner")
        expected = {key: original.get(key) for key in modes}

        def verify_prefix():
            stopped()
            if (
                _snapshot(backup) != original
                or staged() != next_bytes
                or capture_shared_scope(tuple(config.policies._by_alias.values())) != grants.scope
                or inspect_legacy_migration_blockers(
                    state,
                    grants,
                    require_complete_root_history=verified_old_scope is None,
                )
                or any(
                    _read_optional(targets[key], modes[key]) != raw for key, raw in expected.items()
                )
            ):
                raise ValueError("legacy migration publication prefix differs")
            if expected[gate_key] is not None:
                require_blocked_owner(state, generation=generation, transaction=generation)

        verify_prefix()
        for key, bits in modes.items():
            _publish(targets[key], next_bytes[key], bits, expected[key])
            expected[key] = next_bytes[key]
            verify_prefix()
        verify_owner(root)
        verify_prefix()
