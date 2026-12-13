"""Prepare and publish a blocked legacy owner migration generation.

No service control, release selection, activation or automatic recovery. The
local coordinator must serialize lifecycle changes and independently verify
registration, native process/provider quiescence and attachment authority.
An incomplete staging tree is retained and must not be automatically adopted.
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
from .linux_legacy_binding_capture import LegacyLinuxCore, capture_legacy_linux_candidate
from .linux_managed_owner_process import RunningOwner, owner_unit_name, require_owner_stopped
from .managed_owner_gate import _directory, _pairs, generation_revision
from .managed_owner_state import (
    _create_json,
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
from .managed_shared_owner_state import read_shared_owner_state, stage_shared_owner_state
from .managed_shared_reconciliation import capture_shared_scope, verify_shared_grants

_STAGE = "legacy-v027-migration"


def _mkdir(parent: Path, name: str) -> Path:
    with _directory(parent) as fd:
        os.mkdir(name, mode=0o700, dir_fd=fd)
        os.fsync(fd)
        _require_current_directory(parent, fd)
    return parent / name


def _layout(root: Path, name: str, core_ids: tuple[str, ...]) -> Path:
    tree = _mkdir(root, name)
    _mkdir(_mkdir(tree, "bridge"), "state")
    bindings = _mkdir(tree, "core-bindings")
    for core_id in core_ids:
        _mkdir(bindings, core_id)
    return tree


def _snapshot(root: Path, artifacts: dict[Path, int]) -> dict[Path, bytes]:
    result = {}
    for relative, mode in artifacts.items():
        with _directory(root / relative.parent) as fd:
            result[relative] = _read_raw_at(fd, relative.name, mode)
            _require_current_directory(root / relative.parent, fd)
    return result


def stage_legacy_linux_migration(
    root: Path,
    *,
    bridge_id: str,
    mode: str,
    cores: tuple[LegacyLinuxCore, ...],
    verified_old_scope: tuple[ScopeEntry, ...] | None,
    generation: str,
) -> Path:
    """Create an exact old-artifact backup and a blocked candidate, never select it.

    Mode is independently authorized by the local coordinator, not inferred
    from attachment count. The old scope and method ceilings have the same
    independent-evidence requirement as capture_legacy_linux_candidate.
    Actual native stop and registration proofs remain publication prerequisites.
    """
    if mode not in {"owned", "shared"} or (mode == "owned" and len(cores) != 1):
        raise ValueError("legacy owner topology differs")
    revision = generation_revision(generation)

    def capture():
        return capture_legacy_linux_candidate(
            root,
            bridge_id=bridge_id,
            cores=cores,
            verified_old_scope=verified_old_scope,
            generation=generation,
        )

    candidate = capture()
    core_ids = tuple(core_id for core_id, _ in candidate.bindings)
    artifacts = {
        Path("config.json"): 0o600,
        Path("bridge/state/core-grants.json"): 0o600,
        **{
            Path("core-bindings") / core_id / "core-bridge-binding.json": 0o400
            for core_id in core_ids
        },
    }
    state = root / "bridge/state"
    socket = root / "bridge/run/bridge.sock"
    aliases = tuple(entry.alias for entry in candidate.grants.scope)

    def require_staged_source():
        if socket.exists() or socket.is_symlink():
            raise ValueError("legacy owner socket remains present")
        if capture() != candidate or _snapshot(root, artifacts) != original:
            raise ValueError("legacy migration source changed")

    with hold_existing_owner_leases(root / "bridge/locks", aliases):
        original = _snapshot(root, artifacts)
        require_staged_source()
        old_config = json.loads(original[Path("config.json")], object_pairs_hook=_pairs)
        new_config = {**old_config, "managed_generation": generation}
        config = BridgeConfig.from_document(new_config)
        grants = candidate.grants
        if (
            config.state_dir != state
            or config.managed_generation != generation
            or _parse_grants(grants.document, bridge_id, config.policies) != grants.grants
        ):
            raise ValueError("legacy migration candidate differs")

        # Create-only: concurrent or interrupted staging is never overwritten.
        stage = _mkdir(root, _STAGE)
        backup = _layout(stage, "backup", core_ids)
        prepared = _layout(stage, "prepared", core_ids)
        for relative, raw in original.items():
            with _directory(backup / relative.parent) as fd:
                _create_raw_at(fd, relative.name, raw, mode=artifacts[relative])
        _create_json(prepared, "config.json", new_config, mode=0o600)
        _create_json(prepared / "bridge/state", "core-grants.json", grants.document, mode=0o600)
        for core_id, binding in candidate.bindings:
            _create_json(
                prepared / "core-bindings" / core_id,
                "core-bridge-binding.json",
                binding,
                mode=0o400,
            )
        if mode == "owned":
            stage_owner_state(
                prepared,
                bridge_id=bridge_id,
                grant=grants.document["grants"][0],
                generation=generation,
            )
            owner = read_owner_state(prepared, bridge_id=bridge_id, core_id=core_ids[0])
            verify_prepared_grants(owner, generation=generation, grants=grants.grants)
            if owner.prepared_scope != grants.scope:
                raise ValueError("prepared owned scope differs")
        else:
            shared = stage_shared_owner_state(
                prepared,
                bridge_id=bridge_id,
                grants=grants.grants,
                scope=grants.scope,
                generation=generation,
            )
            observed = read_shared_owner_state(prepared, bridge_id=bridge_id)
            verify_shared_grants(observed.expected_grants(), grants.grants)
            if observed != shared or observed.prepared_scope != grants.scope:
                raise ValueError("prepared Shared scope differs")

        if (
            _snapshot(backup, artifacts) != original
            or _read(prepared, "config.json", 0o600) != new_config
            or _read(prepared / "bridge/state", "core-grants.json", 0o600) != grants.document
            or any(
                _read(prepared / "core-bindings" / core_id, "core-bridge-binding.json", 0o400)
                != binding
                for core_id, binding in candidate.bindings
            )
            or _read(prepared / "bridge/state", "activation.json", 0o600)
            != {"schema": 1, "phase": "blocked", "revision": revision, "transaction": generation}
        ):
            raise ValueError("legacy migration staging not verified")
        require_staged_source()
    return stage


def _read_optional(root: Path, relative: Path, mode: int) -> bytes | None:
    with _directory(root / relative.parent) as fd:
        try:
            return _read_raw_at(fd, relative.name, mode)
        except FileNotFoundError:
            return None


def _replace_artifact(
    root: Path, relative: Path, raw: bytes, mode: int, previous: bytes | None
) -> None:
    directory = root / relative.parent
    with _directory(directory) as parent:
        name = ".migration-" + secrets.token_hex(16)
        _create_raw_at(parent, name, raw, mode=mode)
        try:
            _require_current_directory(directory, parent)
            try:
                observed = _read_raw_at(parent, relative.name, mode)
            except FileNotFoundError:
                observed = None
            if observed != previous or _read_raw_at(parent, name, mode) != raw:
                raise ValueError("legacy migration publication input changed")
            if previous is None:
                # A newly introduced authority record is create-only. Do not
                # replace a record that appeared after the absence check.
                os.link(
                    name,
                    relative.name,
                    src_dir_fd=parent,
                    dst_dir_fd=parent,
                    follow_symlinks=False,
                )
                os.unlink(name, dir_fd=parent)
            else:
                os.replace(name, relative.name, src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(parent)
            _require_current_directory(directory, parent)
            if _read_raw_at(parent, relative.name, mode) != raw:
                raise ValueError("legacy migration publication not verified")
        finally:
            try:
                os.unlink(name, dir_fd=parent)
            except FileNotFoundError:
                pass


def publish_blocked_legacy_linux_migration(
    root: Path,
    *,
    bridge_id: str,
    mode: str,
    cores: tuple[LegacyLinuxCore, ...],
    verified_old_scope: tuple[ScopeEntry, ...] | None,
    generation: str,
    evidence: RunningOwner,
    verify_inhibited: Callable[[], None],
) -> None:
    """Publish a fresh staged owner generation, retaining the blocked fence.

    Only a trusted local coordinator may call this primitive, holding the
    existing activation lock and native lifecycle exclusion. Its verifier
    must raise unless the exact old registration, all attached Cores, provider
    quiescence and inhibition of new starts are independently established.
    The live pidfd/cgroup witness is mandatory in addition to that verifier.
    Never resume a partial publication or select/activate a release here.
    """
    if mode not in {"owned", "shared"} or (mode == "owned" and len(cores) != 1):
        raise ValueError("legacy owner topology differs")
    if evidence.unit != owner_unit_name(bridge_id):
        raise ValueError("legacy owner stop evidence differs")
    state = root / "bridge/state"
    socket = root / "bridge/run/bridge.sock"
    revision = generation_revision(generation)

    def stopped():
        with _directory(state) as parent:
            _require_manager_lock(parent)
        verify_inhibited()
        require_owner_stopped(evidence)
        if socket.exists() or socket.is_symlink():
            raise ValueError("legacy owner socket remains present")

    stopped()

    def capture():
        return capture_legacy_linux_candidate(
            root,
            bridge_id=bridge_id,
            cores=cores,
            verified_old_scope=verified_old_scope,
            generation=generation,
        )

    candidate = capture()
    grants = candidate.grants
    with hold_existing_owner_leases(root / "bridge/locks", (e.alias for e in grants.scope)):
        stopped()
        if capture() != candidate:
            raise ValueError("legacy migration candidate changed")
        config_path = Path("config.json")
        grant_path = Path("bridge/state/core-grants.json")
        gate_path = Path("bridge/state/activation.json")
        binding_paths = {
            Path("core-bindings") / core_id / "core-bridge-binding.json": binding
            for core_id, binding in candidate.bindings
        }
        old_modes = {
            config_path: 0o600,
            grant_path: 0o600,
            **{path: 0o400 for path in binding_paths},
        }
        original = _snapshot(root, old_modes)
        stage = root / _STAGE
        prepared = stage / "prepared"
        if _snapshot(stage / "backup", old_modes) != original:
            raise ValueError("legacy migration backup differs")
        old_config = json.loads(original[config_path], object_pairs_hook=_pairs)
        config = BridgeConfig.from_document({**old_config, "managed_generation": generation})
        if config.state_dir != state or config.managed_generation != generation:
            raise ValueError("legacy migration configuration differs")
        # Explicit order: the verified config-first barrier denies new starts
        # even before the current runtime has a journal. Never roll it back.
        modes = {
            config_path: 0o600,
            gate_path: 0o600,
            Path("owner-installation.json"): 0o400,
            Path("owner-scope.json"): 0o600,
        }
        if mode == "shared":
            modes[Path("attachments.json")] = 0o600
        modes.update({grant_path: 0o600, **{path: 0o400 for path in binding_paths}})
        next_bytes = _snapshot(prepared, modes)
        documents = {
            path: json.loads(raw, object_pairs_hook=_pairs) for path, raw in next_bytes.items()
        }
        if (
            documents[config_path] != {**old_config, "managed_generation": generation}
            or documents[gate_path]
            != {"schema": 1, "phase": "blocked", "revision": revision, "transaction": generation}
            or documents[grant_path] != grants.document
            or _parse_grants(documents[grant_path], bridge_id, config.policies) != grants.grants
            or any(documents[path] != binding for path, binding in binding_paths.items())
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
                    raise ValueError("legacy migration owned authority differs")
            else:
                owner = read_shared_owner_state(directory, bridge_id=bridge_id)
                verify_shared_grants(owner.expected_grants(), grants.grants)
                if (
                    owner.credentials != grants.grants
                    or owner.retained_scope != grants.scope
                    or owner.prepared_scope != grants.scope
                    or owner.prepared_generation != generation
                ):
                    raise ValueError("legacy migration Shared authority differs")
                expected = {
                    "attachments": [
                        {
                            "core_id": item.core_id,
                            "aliases": list(item.aliases),
                            "methods": sorted(item.methods),
                        }
                        for item in owner.prepared_attachments
                    ]
                }
                if _read(directory, "attachments.json", 0o600) != expected:
                    raise ValueError("legacy migration Shared attachment request differs")

        verify_owner(prepared)
        expected = {path: original.get(path) for path in modes}

        def verify_prefix():
            stopped()
            if (
                _snapshot(stage / "backup", old_modes) != original
                or _snapshot(prepared, modes) != next_bytes
                or capture_shared_scope(tuple(config.policies._by_alias.values())) != grants.scope
                or inspect_legacy_migration_blockers(
                    state, grants, require_complete_root_history=verified_old_scope is None
                )
                or any(
                    _read_optional(root, path, modes[path]) != raw for path, raw in expected.items()
                )
            ):
                raise ValueError("legacy migration publication prefix differs")
            if expected[gate_path] is not None:
                require_blocked_owner(state, generation=generation, transaction=generation)

        verify_prefix()
        for path, mode_bits in modes.items():
            _replace_artifact(root, path, next_bytes[path], mode_bits, expected[path])
            expected[path] = next_bytes[path]
            verify_prefix()
        verify_owner(root)
        verify_prefix()
