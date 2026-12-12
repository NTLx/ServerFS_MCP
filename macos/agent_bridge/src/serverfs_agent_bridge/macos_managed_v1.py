"""Private managed Owned v1 identity, independent of signed-v2 credentials.

The named v1 socket remains a same-user endpoint. Do not invent signed task
ownership or permit Shared attachments through this record format.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import replace
from pathlib import Path

from .config import BridgeConfig
from .errors import BridgeError, ManagedTaskStateBlocked
from .managed_owner_gate import generation_revision, owner_admission
from .managed_owner_state import INSTALLATION, LEDGER, _create, _encode_scope, _read, _scope
from .managed_reconciliation import capture_scope


def _digest(document: object) -> str:
    return hashlib.sha256(
        json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def _verify_identity(identifier: str, root: Path, config: BridgeConfig) -> None:
    from .macos_owned_config import _owner_home, named_socket_path

    _owner_home(identifier, root)
    if (
        config.protocol_mode != "v1"
        or config.bridge_id is not None
        or config.managed_generation is None
        or config.lease_key != "alias"
        or config.allowed_peer_uid != os.getuid()
        or config.allowed_peer_gid is not None
        or config.state_dir != root / "state"
        or config.lock_dir != root / "locks"
        or config.socket_path != named_socket_path(identifier)
        or os.path.lexists(config.state_dir / "core-grants.json")
        or os.path.lexists(root.parent.parent / "owned-bridge-v2-binding.json")
        or any(
            os.path.lexists(config.state_dir / name)
            for name in (
                "shared-commit.required",
                "shared-commit.json",
                "shared-probe.json",
            )
        )
    ):
        raise ValueError("managed v1 named owner identity differs")
    generation_revision(config.managed_generation)


def _current_scope(config: BridgeConfig):
    scope = capture_scope(tuple(config.policies._by_alias.values()))
    if not scope:
        raise ValueError("managed v1 owner requires an active scope")
    return scope


def _initial_records(identifier: str, document: dict, config: BridgeConfig, scope):
    installation = {
        "schema_version": 1,
        "owner_id": identifier,
        "protocol_mode": "v1",
        "bridge_mode": "owned",
    }
    return installation, {
        **installation,
        "prepared_generation": config.managed_generation,
        "configuration_sha256": _digest(document),
        "retained_scope": _encode_scope(scope),
        "prepared_scope": _encode_scope(scope),
    }


def capture_legacy_v1_candidate(
    identifier: str,
    root: Path,
    request: dict,
    *,
    generation: str,
    allow_test_fake: bool = False,
    _leases_held: bool = False,
) -> tuple[dict, dict, dict, dict]:
    """Read-only v1 migration preparation; never adopt a new policy or task scope.

    The native caller must separately prove the exact old Core/Owner
    installation and provider quiescence, then repeat this capture under
    retained manager locks before publication. Existing alias-only task
    history is neither signed nor reinterpreted. No fresh store, lock,
    binding or activation record is created here.
    """
    from contextlib import nullcontext

    from .leases import hold_existing_owner_leases
    from .macos_legacy_binding_capture import _absent
    from .macos_owned_config import check_named_owned_config
    from .store import TaskStore

    generation_revision(generation)

    def require_legacy():
        _absent(root, (INSTALLATION, LEDGER, "attachments.json", "legacy-v027-migration"))
        _absent(root / "state", ("activation.json",))
        _absent(
            root.parent.parent,
            (
                "activation.json",
                "services.v0270.json",
                "shared-bridge-binding.json",
            ),
        )

    require_legacy()
    old = _read(root, "bridge.json", 0o600)
    if "managed_generation" in old:
        raise ValueError("legacy v1 generation already exists")
    legacy = BridgeConfig.from_document(old)
    candidate = {**old, "managed_generation": generation}
    config = BridgeConfig.from_document(candidate)
    _verify_identity(identifier, root, config)
    if (
        legacy.protocol_mode != "v1"
        or legacy.managed_generation is not None
        or legacy.core_grants_enabled
        or legacy.codex.enabled
        or legacy.acp_profiles
        or (legacy.enable_fake_runtime and not allow_test_fake)
        or any(p.repo_ops_enabled for p in legacy.policies._by_alias.values())
    ):
        raise ValueError("legacy v1 execution quiescence requires separate proof")
    if (
        check_named_owned_config(identifier, root, request, allow_test_fake=allow_test_fake)[
            "protocol_mode"
        ]
        != "v1"
    ):
        raise ValueError("legacy v1 policy differs")
    scope = _current_scope(config)
    installation, ledger = _initial_records(identifier, candidate, config, scope)
    with (
        nullcontext()
        if _leases_held
        else hold_existing_owner_leases(legacy.lock_dir, (entry.alias for entry in scope))
    ):
        if TaskStore.inspect_owned_v1_transition_blockers(legacy.state_dir, changed_aliases=()):
            raise ValueError("legacy v1 durable task state blocks migration")
        require_legacy()
        if (
            _read(root, "bridge.json", 0o600) != old
            or _current_scope(config) != scope
            or check_named_owned_config(identifier, root, request, allow_test_fake=allow_test_fake)[
                "protocol_mode"
            ]
            != "v1"
        ):
            raise ValueError("legacy v1 migration candidate changed")
    return old, candidate, installation, ledger


def publish_blocked_legacy_v1(
    identifier: str,
    root: Path,
    request: dict,
    *,
    generation: str,
    expected,
    verify_inhibited,
    allow_test_fake: bool = False,
) -> Path:
    """Publish only the blocked v1 owner, under both native manager locks.

    This is an internal one-shot migration primitive. The coordinator owns
    the native stop and registration proof, Core selector and later activation.
    Never resume a partially published tree or authorize an owner here.
    """
    from .leases import hold_existing_owner_leases
    from .macos_legacy_binding_capture import _absent
    from .macos_legacy_migration_stage import (
        _layout,
        _mkdir,
        _publish,
        _read_optional,
    )
    from .managed_owner_gate import _directory
    from .managed_owner_state import (
        _create_raw_at,
        _require_current_directory,
        _require_manager_lock,
        require_blocked_owner,
    )
    from .store import TaskStore

    revision = generation_revision(generation)
    state = root / "state"
    core = root.parent.parent

    def stopped():
        for directory in (core, state):
            with _directory(directory) as parent:
                _require_manager_lock(parent)
        verify_inhibited()

    def capture(*, held=False):
        return capture_legacy_v1_candidate(
            identifier,
            root,
            request,
            generation=generation,
            allow_test_fake=allow_test_fake,
            _leases_held=held,
        )

    stopped()
    old, candidate, installation, ledger = capture()
    if (old, candidate, installation, ledger) != expected:
        raise ValueError("legacy v1 migration candidate changed")
    config = BridgeConfig.from_document(candidate)
    scope = _current_scope(config)

    def inhibited():
        stopped()
        if os.path.lexists(config.socket_path.parent):
            raise ValueError("legacy v1 owner socket namespace remains present")
        _absent(
            core,
            (
                "activation.json",
                "services.v0270.json",
                "owned-bridge-v2-binding.json",
                "shared-bridge-binding.json",
            ),
        )
        _absent(root, ("attachments.json",))
        _verify_identity(identifier, root, config)

    with hold_existing_owner_leases(config.lock_dir, (entry.alias for entry in scope)):
        inhibited()
        if capture(held=True) != expected:
            raise ValueError("legacy v1 migration candidate changed")
        config_path = root / "bridge.json"
        original = _read_optional(config_path, 0o600)
        if original is None or _read(root, "bridge.json", 0o600) != old:
            raise ValueError("legacy v1 migration source changed")

        stage = _mkdir(root, "legacy-v027-migration")
        backup = _layout(stage, "backup", (identifier,)) / "owner"
        prepared = _layout(stage, "prepared", (identifier,)) / "owner"
        with _directory(backup) as parent:
            _create_raw_at(parent, "bridge.json", original, 0o600)
            _require_current_directory(backup, parent)
        artifacts = (
            ("bridge.json", 0o600, candidate),
            (
                "state/activation.json",
                0o600,
                {
                    "schema": 1,
                    "phase": "blocked",
                    "revision": revision,
                    "transaction": generation,
                },
            ),
            (INSTALLATION, 0o400, installation),
            (LEDGER, 0o600, ledger),
        )
        for name, mode, document in artifacts:
            path = prepared / name
            _create(path.parent, path.name, document, mode)
        next_bytes = {name: _read_optional(prepared / name, mode) for name, mode, _ in artifacts}
        if any(
            next_bytes[name] is None or json.loads(next_bytes[name]) != document
            for name, _, document in artifacts
        ):
            raise ValueError("legacy v1 migration prepared artifacts differ")
        published = {name: None for name, _, _ in artifacts}
        published["bridge.json"] = original

        def verify_prefix():
            inhibited()
            if (
                _read_optional(backup / "bridge.json", 0o600) != original
                or _current_scope(config) != scope
                or TaskStore.inspect_owned_v1_transition_blockers(state, changed_aliases=())
                or any(
                    _read_optional(prepared / name, mode) != next_bytes[name]
                    or _read_optional(root / name, mode) != published[name]
                    for name, mode, _ in artifacts
                )
            ):
                raise ValueError("legacy v1 migration publication prefix differs")
            if published["state/activation.json"] is not None:
                require_blocked_owner(state, generation=generation, transaction=generation)

        verify_prefix()
        for name, mode, _ in artifacts:
            _publish(root / name, next_bytes[name], mode, published[name])
            published[name] = next_bytes[name]
            verify_prefix()
        if read_v1_records(identifier, root, candidate) != (installation, ledger):
            raise ValueError("legacy v1 migration owner records differ")
        verify_prefix()
    return stage


def stage_v1_records(identifier: str, root: Path, document: dict) -> None:
    """Create records only inside an unpublished new private Bridge home."""
    from .leases import LeaseManager, hold_existing_owner_leases
    from .recovery import ActiveGuardManager
    from .store import TaskStore

    config = BridgeConfig.from_document(document)
    _verify_identity(identifier, root, config)
    scope = _current_scope(config)
    generation = config.managed_generation
    installation, ledger = _initial_records(identifier, document, config, scope)
    if any(
        os.path.lexists(root / name) for name in (INSTALLATION, LEDGER, "state/activation.json")
    ):
        raise ValueError("managed v1 records already exist")
    TaskStore(config.state_dir)
    LeaseManager(config.lock_dir, lease_ids=config.policies.lease_ids())
    ActiveGuardManager(config.lock_dir)
    with hold_existing_owner_leases(config.lock_dir, (entry.alias for entry in scope)):
        if TaskStore.inspect_owned_v1_transition_blockers(config.state_dir, changed_aliases=()):
            raise ValueError("managed v1 initial task state differs")
        _create(root, INSTALLATION, installation, 0o400)
        _create(root, LEDGER, ledger, 0o600)
        _create(
            config.state_dir,
            "activation.json",
            {
                "schema": 1,
                "phase": "blocked",
                "revision": generation_revision(generation),
                "transaction": generation,
            },
            0o600,
        )
    if read_v1_records(identifier, root, document) != (installation, ledger):
        raise ValueError("managed v1 initial records differ")


def read_v1_records(identifier: str, root: Path, document: dict) -> tuple[dict, dict]:
    """Validate the complete owner-local policy seal and native root identities."""
    config = BridgeConfig.from_document(document)
    _verify_identity(identifier, root, config)
    installation = _read(root, INSTALLATION, 0o400)
    ledger = _read(root, LEDGER, 0o600)
    expected = {
        "schema_version": 1,
        "owner_id": identifier,
        "protocol_mode": "v1",
        "bridge_mode": "owned",
    }
    if (
        installation != expected
        or type(installation["schema_version"]) is not int
        or set(ledger)
        != {
            *expected,
            "prepared_generation",
            "configuration_sha256",
            "retained_scope",
            "prepared_scope",
        }
        or any(ledger[key] != value for key, value in expected.items())
        or type(ledger["schema_version"]) is not int
        or ledger["prepared_generation"] != config.managed_generation
        or ledger["configuration_sha256"] != _digest(document)
    ):
        raise ValueError("managed v1 policy seal differs")
    retained = {e.alias: e for e in _scope(ledger["retained_scope"], 1024)}
    prepared = _scope(ledger["prepared_scope"], 16)
    if (
        prepared != _current_scope(config)
        or any(retained.get(e.alias) != e for e in prepared)
        or _read(root, INSTALLATION, 0o400) != installation
        or _read(root, LEDGER, 0o600) != ledger
        or _read(root, "bridge.json", 0o600) != document
    ):
        raise ValueError("managed v1 policy scope differs")
    return installation, ledger


def v1_owner_admission(config: BridgeConfig):
    """Bind live v1 RPC to its exact loaded named installation and generation."""
    if config.protocol_mode != "v1":
        raise ValueError("managed v1 protocol required")
    root = config.state_dir.parent
    if config.managed_generation is None:
        if any(os.path.lexists(root / name) for name in (INSTALLATION, LEDGER)):
            raise ValueError("managed owner requires a generation")
        return owner_admission(config.state_dir, None)

    identifier = root.parent.parent.parent.name
    document = _read(root, "bridge.json", 0o600)
    actual = BridgeConfig.from_document(document)
    if (
        replace(config, policies=actual.policies) != actual
        or config.policies._by_alias != actual.policies._by_alias
    ):
        raise ValueError("managed v1 loaded configuration differs")
    initial = read_v1_records(identifier, root, document)
    active = owner_admission(config.state_dir, config.managed_generation)
    if active is None:
        raise ValueError("managed v1 owner activation is unverified")

    def current() -> bool:
        try:
            return active() and read_v1_records(identifier, root, document) == initial and active()
        except (OSError, ValueError, TypeError, KeyError, BridgeError):
            return False

    if not current():
        raise ValueError("managed v1 owner activation is unverified")
    return current


def check_v1_attachment(
    identifier: str,
    root: Path,
    request: dict,
    *,
    staged: bool,
    allow_test_fake: bool = False,
) -> dict:
    """Verify the initial fence or the admitted owner without changing its state."""
    from .macos_owned_config import check_named_owned_config
    from .managed_owner_gate import _directory
    from .managed_owner_gate import _read as read_gate
    from .store import TaskStore

    document = _read(root, "bridge.json", 0o600)
    config = BridgeConfig.from_document(document)
    records = read_v1_records(identifier, root, document)
    result = check_named_owned_config(identifier, root, request, allow_test_fake=allow_test_fake)
    generation = config.managed_generation
    with _directory(config.state_dir) as parent:
        gate = read_gate(parent)
        if staged:
            if (
                gate != ("blocked", generation_revision(generation), generation)
                or records[1]["retained_scope"] != records[1]["prepared_scope"]
                or TaskStore.inspect_owned_v1_transition_blockers(
                    config.state_dir, changed_aliases=()
                )
                or os.path.lexists(config.socket_path.parent)
            ):
                raise ValueError("managed v1 initial state differs")
        else:
            active = v1_owner_admission(config)
            if active is None or not active():
                raise ValueError("managed v1 owner admission is unverified")
        if read_v1_records(identifier, root, document) != records or read_gate(parent) != gate:
            raise ValueError("managed v1 attachment changed")
    return {**result, "generation": generation}


def _capture_update(
    identifier: str,
    root: Path,
    request: dict,
    *,
    transaction: str | None = None,
    leases_held: bool = False,
    allow_test_fake: bool = False,
    observation_only: bool = False,
):
    """Prepare a stopped-owner publication from the same private durable state."""
    from contextlib import nullcontext

    from .leases import hold_existing_owner_leases
    from .macos_owned_config import _config_document
    from .managed_owner_gate import _directory
    from .managed_owner_gate import _read as read_gate
    from .managed_owner_state import require_blocked_owner
    from .store import TaskStore
    from .sync_config import _merge_derived_policy, _policy_matches

    old = _read(root, "bridge.json", 0o600)
    config = BridgeConfig.from_document(old)
    installation, ledger = read_v1_records(identifier, root, old)
    generation = _digest(
        {
            "domain": "serverfs-managed-owned-v1-update",
            "previous": config.managed_generation,
            "request": request,
        }
    )[:32]
    if generation == config.managed_generation:
        raise ValueError("managed v1 generation did not advance")
    with _directory(config.state_dir) as parent:
        gate = read_gate(parent)
    if transaction is None:
        if gate[:2] != ("applied", generation_revision(config.managed_generation)):
            raise ValueError("managed v1 owner is not applied")
    else:
        require_blocked_owner(config.state_dir, generation=generation, transaction=transaction)

    # Preserve the v2 owner's existing conservative process-exit boundary.
    # An empty durable task table alone cannot prove an external provider or
    # arbitrary repository action is stopped.
    if (
        config.codex.enabled
        or config.acp_profiles
        or (config.enable_fake_runtime and not allow_test_fake)
        or any(p.repo_ops_enabled for p in config.policies._by_alias.values())
    ):
        raise ValueError("managed v1 execution quiescence requires separate proof")
    derived = _config_document(identifier, root, request, allow_test_fake=allow_test_fake)
    candidate = _merge_derived_policy(old, derived)
    candidate["managed_generation"] = generation
    next_config = BridgeConfig.from_document(candidate)
    _verify_identity(identifier, root, next_config)
    if next_config.acp_profiles != config.acp_profiles or not _policy_matches(candidate, request):
        raise ValueError("managed v1 derived policy differs")

    previous = {e.alias: e for e in _scope(ledger["prepared_scope"], 16)}
    retained = {e.alias: e for e in _scope(ledger["retained_scope"], 1024)}
    scope = _current_scope(next_config)
    selected = {e.alias: e for e in scope}
    if any(
        alias in retained and retained[alias].root_digest != entry.root_digest
        for alias, entry in selected.items()
    ):
        raise ValueError("managed v1 historical root replacement refused")
    # A retired/re-added alias, permission change or global runtime/limit
    # change cannot inherit unbound task/session history.
    changed = {
        alias
        for alias in previous.keys() | selected.keys()
        if previous.get(alias) != selected.get(alias)
    }
    ignore = {"workdirs", "managed_generation"}
    if {k: v for k, v in old.items() if k not in ignore} != {
        k: v for k, v in candidate.items() if k not in ignore
    }:
        changed |= previous.keys() | selected.keys()
    retained.update(selected)
    if len(retained) > 1024:
        raise ValueError("managed v1 retained scope limit exceeded")
    prepared = {
        **ledger,
        "prepared_generation": generation,
        "configuration_sha256": _digest(candidate),
        "retained_scope": _encode_scope(tuple(retained[k] for k in sorted(retained))),
        "prepared_scope": _encode_scope(scope),
    }
    with (
        nullcontext()
        if leases_held or observation_only
        else hold_existing_owner_leases(config.lock_dir, previous)
    ):
        blockers = TaskStore.inspect_owned_v1_transition_blockers(
            config.state_dir, changed_aliases=tuple(sorted(changed))
        )
        if blockers:
            raise ManagedTaskStateBlocked(
                blockers, "managed v1 durable task history blocks publication"
            )
        if read_v1_records(identifier, root, old) != (installation, ledger):
            raise ValueError("managed v1 installed scope changed")
        with _directory(config.state_dir) as parent:
            if read_gate(parent) != gate:
                raise ValueError("managed v1 activation changed")
    receipt = {
        "previous_generation": config.managed_generation,
        "generation": generation,
        "revision": _digest([installation, ledger, prepared]),
        "aliases": sorted(selected),
    }
    return old, installation, ledger, candidate, prepared, receipt


def prepare_v1_update(
    identifier: str,
    root: Path,
    request: dict,
    *,
    allow_test_fake: bool = False,
    observation_only: bool = False,
) -> dict:
    return _capture_update(
        identifier,
        root,
        request,
        allow_test_fake=allow_test_fake,
        observation_only=observation_only,
    )[-1]


def publish_v1_update(
    identifier: str,
    root: Path,
    envelope: dict,
    *,
    require_stopped,
    allow_test_fake: bool = False,
) -> dict:
    """Publish only under both manager locks and the caller's native stop proof."""
    from .leases import hold_existing_owner_leases
    from .managed_owner_state import (
        replace_private_record,
        require_blocked_owner,
        require_blocked_record,
    )

    if set(envelope) != {"request", "receipt", "transaction", "core_revision"}:
        raise ValueError("invalid managed v1 publication request")
    request, receipt, transaction = (
        envelope["request"],
        envelope["receipt"],
        envelope["transaction"],
    )
    captured = _capture_update(
        identifier,
        root,
        request,
        transaction=transaction,
        allow_test_fake=allow_test_fake,
    )
    old, installation, ledger, candidate, prepared, observed = captured
    if observed != receipt:
        raise ValueError("managed v1 publication receipt differs")

    def fenced():
        require_blocked_owner(
            root / "state", generation=observed["generation"], transaction=transaction
        )
        require_blocked_record(
            root.parent.parent, revision=envelope["core_revision"], transaction=transaction
        )
        if os.path.lexists(Path(old["socket_path"])):
            raise ValueError("managed v1 owner socket remains present")
        require_stopped()

    fenced()
    with hold_existing_owner_leases(
        Path(old["lock_dir"]), (entry.alias for entry in _scope(ledger["prepared_scope"], 16))
    ):
        if (
            _capture_update(
                identifier,
                root,
                request,
                transaction=transaction,
                leases_held=True,
                allow_test_fake=allow_test_fake,
            )
            != captured
        ):
            raise ValueError("managed v1 publication candidate changed")
        fenced()
        replace_private_record(root, LEDGER, previous=ledger, document=prepared)
        fenced()
        replace_private_record(root, "bridge.json", previous=old, document=candidate)
        if read_v1_records(identifier, root, candidate) != (installation, prepared):
            raise ValueError("managed v1 publication not verified")
        fenced()
    return {"generation": observed["generation"], "aliases": observed["aliases"]}
