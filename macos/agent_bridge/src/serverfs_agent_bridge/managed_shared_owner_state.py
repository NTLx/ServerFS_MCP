"""Durable installation authority and prepared ledger for a named Shared owner.

The same two owner-private record names as Owned are used, with an explicit
Shared schema. Initial staging is create-only. A later ledger replacement
requires the native blocked owner transaction; it never activates a service.
"""

from __future__ import annotations

import os
import re
import secrets
from dataclasses import dataclass, field, replace
from pathlib import Path

from .core_grants import CoreGrant
from .managed_owner_gate import _directory, generation_revision
from .managed_owner_state import (
    INSTALLATION,
    LEDGER,
    _create,
    _create_at,
    _read,
    _read_at,
    _require_current_directory,
    _scope,
    require_blocked_owner,
)
from .managed_reconciliation import ScopeEntry
from .managed_shared_reconciliation import (
    SharedAttachment,
    SharedOwnerPlan,
    expected_shared_grants,
    verify_shared_grants,
)


@dataclass(frozen=True)
class SharedOwnerState:
    bridge_id: str
    credentials: tuple[CoreGrant, ...] = field(repr=False)
    retained_scope: tuple[ScopeEntry, ...] = field(repr=False)
    prepared_scope: tuple[ScopeEntry, ...] = field(repr=False)
    prepared_attachments: tuple[SharedAttachment, ...] = field(repr=False)
    prepared_generation: str

    def expected_grants(self) -> tuple[CoreGrant, ...]:
        return expected_shared_grants(
            bridge_id=self.bridge_id,
            installed_credentials=self.credentials,
            retained_scope=self.retained_scope,
            applied_scope=self.prepared_scope,
            applied_attachments=self.prepared_attachments,
        )


def _encode_scope(entries):
    return [
        {"alias": e.alias, "policy_sha256": e.policy_revision, "root_sha256": e.root_digest}
        for e in entries
    ]


def _methods(value):
    if (
        not isinstance(value, list)
        or len(value) > 16
        or any(not isinstance(m, str) for m in value)
        or len(set(value)) != len(value)
    ):
        raise ValueError("invalid Shared methods")
    return frozenset(value)


def _installation(state):
    return {
        "schema_version": 1,
        "bridge_mode": "shared",
        "bridge_id": state.bridge_id,
        "credentials": [
            {
                "core_id": grant.core_id,
                "key_id": grant.key_id,
                "secret_hex": grant.secret.hex(),
                "methods": sorted(grant.methods),
                "initial_scope": _encode_scope(
                    ScopeEntry(alias, revision, dict(grant.root_pins)[alias])
                    for alias, revision in sorted(grant.workdirs)
                ),
            }
            for grant in state.credentials
        ],
    }


def _ledger(state):
    return {
        "schema_version": 1,
        "bridge_mode": "shared",
        "bridge_id": state.bridge_id,
        "retained_scope": _encode_scope(state.retained_scope),
        "prepared_scope": _encode_scope(state.prepared_scope),
        "prepared_generation": state.prepared_generation,
        "attachments": [
            {
                "core_id": item.core_id,
                "aliases": list(item.aliases),
                "methods": sorted(item.methods),
            }
            for item in state.prepared_attachments
        ],
    }


def _decode(installation: dict, ledger: dict, bridge_id: str) -> SharedOwnerState:
    if set(installation) != {"schema_version", "bridge_mode", "bridge_id", "credentials"} or set(
        ledger
    ) != {
        "schema_version",
        "bridge_mode",
        "bridge_id",
        "retained_scope",
        "prepared_scope",
        "prepared_generation",
        "attachments",
    }:
        raise ValueError("invalid Shared owner record fields")
    for document in (installation, ledger):
        if (
            type(document["schema_version"]) is not int
            or document["schema_version"] != 1
            or document["bridge_mode"] != "shared"
            or document["bridge_id"] != bridge_id
        ):
            raise ValueError("invalid Shared owner identity")
    generation_revision(ledger["prepared_generation"])
    raw = installation["credentials"]
    if not isinstance(raw, list) or not 1 <= len(raw) <= 32:
        raise ValueError("invalid Shared owner inventory")
    credentials = []
    for item in raw:
        if not isinstance(item, dict) or set(item) != {
            "core_id",
            "key_id",
            "secret_hex",
            "methods",
            "initial_scope",
        }:
            raise ValueError("invalid Shared installation credential")
        secret = item["secret_hex"]
        if not isinstance(secret, str) or not re.fullmatch(r"[0-9a-f]{64}", secret):
            raise ValueError("invalid Shared installation credential")
        initial = _scope(item["initial_scope"], limit=16)
        credentials.append(
            CoreGrant(
                item["core_id"],
                item["key_id"],
                bytes.fromhex(secret),
                tuple((e.alias, e.policy_revision) for e in initial),
                _methods(item["methods"]),
                tuple((e.alias, e.root_digest) for e in initial),
            )
        )
    raw = ledger["attachments"]
    if not isinstance(raw, list) or len(raw) != len(credentials):
        raise ValueError("invalid Shared owner attachment inventory")
    attachments = []
    for item in raw:
        if not isinstance(item, dict) or set(item) != {"core_id", "aliases", "methods"}:
            raise ValueError("invalid Shared attachment")
        aliases = item["aliases"]
        if (
            not isinstance(item["core_id"], str)
            or not isinstance(aliases, list)
            or any(not isinstance(alias, str) for alias in aliases)
        ):
            raise ValueError("invalid Shared attachment")
        attachments.append(
            SharedAttachment(item["core_id"], tuple(sorted(aliases)), _methods(item["methods"]))
        )
    state = SharedOwnerState(
        bridge_id,
        tuple(sorted(credentials, key=lambda g: g.core_id)),
        _scope(ledger["retained_scope"], limit=1024),
        _scope(ledger["prepared_scope"], limit=1024),
        tuple(sorted(attachments, key=lambda a: a.core_id)),
        ledger["prepared_generation"],
    )
    state.expected_grants()
    return state


def read_shared_owner_state(root: Path, *, bridge_id: str) -> SharedOwnerState:
    """Read independently retained inventory, not the active grant document."""
    try:
        return _decode(_read(root, INSTALLATION, 0o400), _read(root, LEDGER, 0o600), bridge_id)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        raise ValueError("installed Shared owner state unavailable or invalid") from None


def discover_shared_attachments(root: Path, *, bridge_id: str) -> tuple[SharedAttachment, ...]:
    """Capture the administrator request for an installed fixed Shared topology.

    The caller must pin root to the native owner installation. The immutable
    credential inventory defines membership; aliases may only narrow from
    the last applied generation. An empty attachment explicitly revokes one
    Core without deleting its retained installation credential.
    No binding or service operations are performed.
    """
    with _directory(root) as parent:
        previous = read_shared_owner_state(root, bridge_id=bridge_id)
        document = _read_at(parent, "attachments.json", 0o600)
        if set(document) != {"attachments"} or not isinstance(document["attachments"], list):
            raise ValueError("invalid Shared attachment request")
        installed = {g.core_id: g for g in previous.credentials}
        prior = {a.core_id: a.aliases for a in previous.prepared_attachments}
        selected = {}
        for row in document["attachments"]:
            if not isinstance(row, dict) or set(row) != {"core_id", "aliases", "methods"}:
                raise ValueError("invalid Shared attachment request")
            core_id = row["core_id"]
            aliases = row["aliases"]
            methods = _methods(row["methods"])
            if (
                not isinstance(core_id, str)
                or core_id not in installed
                or core_id in selected
                or not isinstance(aliases, list)
                or len(aliases) > 16
                or any(not isinstance(alias, str) for alias in aliases)
                or len(set(aliases)) != len(aliases)
                or not set(aliases) <= set(prior[core_id])
                or (bool(aliases) != ("bridge.ping" in methods))
                or (not aliases and methods)
                or not methods <= installed[core_id].methods
                or ("task.list" in methods and "task.get" not in methods)
            ):
                raise ValueError("Shared attachment request exceeds installed authority")
            selected[core_id] = SharedAttachment(core_id, tuple(sorted(aliases)), methods)
        if set(selected) != set(installed):
            raise ValueError("Shared attachment inventory incomplete")
        if (
            read_shared_owner_state(root, bridge_id=bridge_id) != previous
            or _read_at(parent, "attachments.json", 0o600) != document
        ):
            raise ValueError("Shared attachment request changed")
        _require_current_directory(root, parent)
        return tuple(selected[key] for key in sorted(selected))


def require_applied_shared_attachments(root: Path, *, bridge_id: str) -> SharedOwnerState:
    """Require the trusted owner request to match the already applied ledger.

    Startup never applies administrator edits. A changed request remains
    pending until an independent native Owner transaction publishes the
    corresponding generation and grants.
    """
    state = read_shared_owner_state(root, bridge_id=bridge_id)
    requested = discover_shared_attachments(root, bridge_id=bridge_id)
    if requested != state.prepared_attachments:
        raise ValueError("Shared owner attachment request is pending reconciliation")
    if read_shared_owner_state(root, bridge_id=bridge_id) != state:
        raise ValueError("Shared owner state changed during attachment validation")
    return state


def _attachments(credentials, grants):
    active = {grant.core_id: grant for grant in grants}
    if len(active) != len(grants) or not set(active) <= {g.core_id for g in credentials}:
        raise ValueError("invalid Shared grant inventory")
    return tuple(
        SharedAttachment(
            credential.core_id,
            tuple(sorted(alias for alias, _ in active[credential.core_id].workdirs))
            if credential.core_id in active
            else (),
            active[credential.core_id].methods if credential.core_id in active else frozenset(),
        )
        for credential in sorted(credentials, key=lambda g: g.core_id)
    )


def stage_shared_owner_state(
    root: Path,
    *,
    bridge_id: str,
    grants: tuple[CoreGrant, ...],
    scope: tuple[ScopeEntry, ...],
    generation: str,
) -> SharedOwnerState:
    """Stage in a new unpublished private owner home; no adoption or startup."""
    state = SharedOwnerState(
        bridge_id,
        tuple(sorted(grants, key=lambda g: g.core_id)),
        tuple(sorted(scope, key=lambda e: e.alias)),
        tuple(sorted(scope, key=lambda e: e.alias)),
        _attachments(grants, grants),
        generation,
    )
    installation, ledger = _installation(state), _ledger(state)
    expected = _decode(installation, ledger, bridge_id)
    verify_shared_grants(expected.expected_grants(), grants)
    _create(root, INSTALLATION, installation, 0o400)
    _create(root, LEDGER, ledger, 0o600)
    _create(
        root,
        "attachments.json",
        {
            "attachments": [
                {
                    "core_id": item.core_id,
                    "aliases": list(item.aliases),
                    "methods": sorted(item.methods),
                }
                for item in state.prepared_attachments
            ]
        },
        0o600,
    )
    _create(
        root / "state",
        "activation.json",
        {
            "schema": 1,
            "phase": "blocked",
            "revision": generation_revision(generation),
            "transaction": generation,
        },
        0o600,
    )
    observed = read_shared_owner_state(root, bridge_id=bridge_id)
    if observed != expected:
        raise ValueError("Shared installation publication not verified")
    return observed


def stage_managed_shared_grants(root: Path, config, document: dict) -> SharedOwnerState:
    """Stage a fresh signed owner using the installed Bridge parser and store.

    The local controller must verify the owner identity, private configuration
    and complete installation inventory before calling. No native registration,
    service start, existing state adoption or credential rotation occurs.
    """
    import json

    from .core_grants_private import (
        _parse_grants,
        _read_private_grants,
        provision_private_core_grants,
    )
    from .managed_owner_gate import _pairs
    from .managed_shared_reconciliation import capture_shared_scope
    from .store import TaskStore

    bridge_id, generation = config.bridge_id, config.managed_generation
    if (
        config.protocol_mode != "v2"
        or config.core_grants_enabled
        or config.lease_key != "alias"
        or not isinstance(bridge_id, str)
        or config.state_dir != root / "state"
        or config.lock_dir != root / "locks"
        or document.get("schema_version") != 3
        or document.get("generation") != generation
    ):
        raise ValueError("invalid managed Shared owner staging identity")
    generation_revision(generation)
    grants = _parse_grants(document, bridge_id, config.policies)
    policies = tuple(config.policies._by_alias.values())
    scope = capture_shared_scope(policies)
    # Retain the existing Darwin Shared Agent-only product boundary.
    if any(p.repo_ops_enabled or p.mode.value == "disabled" for p in policies):
        raise ValueError("unsupported Darwin Shared policy")
    # The manager's create-only staging attempt is never retried into an
    # existing task store, activation record or owner credential inventory.
    with _directory(root), _directory(config.state_dir), _directory(config.lock_dir):
        if (
            any(config.state_dir.iterdir())
            or any(config.lock_dir.iterdir())
            or any(
                os.path.lexists(root / name) for name in (INSTALLATION, LEDGER, "attachments.json")
            )
        ):
            raise ValueError("managed Shared owner state already exists")
    state = stage_shared_owner_state(
        root,
        bridge_id=bridge_id,
        grants=grants,
        scope=scope,
        generation=generation,
    )
    store = TaskStore(config.state_dir)
    provision_private_core_grants(
        store=store,
        bridge_id=bridge_id,
        policies=config.policies,
        document=document,
    )
    persisted = json.loads(_read_private_grants(store), object_pairs_hook=_pairs)
    if persisted.get("generation") != generation:
        raise ValueError("Shared owner grant generation differs")
    verify_shared_grants(
        state.expected_grants(),
        _parse_grants(persisted, bridge_id, config.policies),
    )
    return state


def prepare_shared_owner_state(
    previous: SharedOwnerState,
    *,
    plan: SharedOwnerPlan,
    generation: str,
) -> SharedOwnerState:
    """Retain revoked clients and historical native roots in the next generation."""
    generation_revision(generation)
    if generation == previous.prepared_generation or not plan.owner_restart:
        raise ValueError("Shared owner generation transition required")
    retained = {entry.alias: entry for entry in previous.retained_scope}
    for entry in plan.scope:
        if entry.alias in retained and retained[entry.alias].root_digest != entry.root_digest:
            raise ValueError("Shared owner root replacement refused")
        retained[entry.alias] = entry
    attachments = _attachments(previous.credentials, plan.grants)
    old = {item.core_id: item for item in previous.prepared_attachments}
    affected = tuple(
        sorted(
            {item.core_id for item in attachments if item.aliases}
            | {item.core_id for item in previous.prepared_attachments if item.aliases}
        )
    )
    rebound = tuple(
        (item.core_id, tuple(sorted(set(item.aliases) - set(old[item.core_id].aliases))))
        for item in attachments
        if set(item.aliases) - set(old[item.core_id].aliases)
    )
    if plan.affected_core_ids != affected or plan.rebound_aliases != rebound:
        raise ValueError("Shared owner plan scope differs")
    prepared = replace(
        previous,
        retained_scope=tuple(sorted(retained.values(), key=lambda e: e.alias)),
        prepared_scope=tuple(sorted(plan.scope, key=lambda e: e.alias)),
        prepared_attachments=attachments,
        prepared_generation=generation,
    )
    expected = _decode(_installation(prepared), _ledger(prepared), previous.bridge_id)
    verify_shared_grants(expected.expected_grants(), plan.grants)
    return expected


def publish_shared_owner_ledger(
    root: Path,
    *,
    previous: SharedOwnerState,
    plan: SharedOwnerPlan,
    generation: str,
    transaction: str,
) -> SharedOwnerState:
    """Replace only the prepared ledger under the existing blocked native fence.

    The trusted caller must serialize the owner and affected Cores and prove
    quiescence before this operation. Neither a ledger nor a lock probe alone
    is authority to start or admit a request.
    """
    prepared = prepare_shared_owner_state(previous, plan=plan, generation=generation)
    state_dir = root / "state"

    def require_previous():
        require_blocked_owner(state_dir, generation=generation, transaction=transaction)
        if read_shared_owner_state(root, bridge_id=previous.bridge_id) != previous:
            raise ValueError("Shared owner state changed")

    require_previous()
    document = _ledger(prepared)
    name = ".owner-scope-" + secrets.token_hex(16)
    with _directory(root) as parent:
        _create_at(parent, name, document, 0o600)
        try:
            require_previous()
            _require_current_directory(root, parent)
            if _read_at(parent, name, 0o600) != document:
                raise ValueError("Shared owner ledger candidate changed")
            os.replace(name, LEDGER, src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(parent)
            _require_current_directory(root, parent)
        finally:
            try:
                os.unlink(name, dir_fd=parent)
            except FileNotFoundError:
                pass
    observed = read_shared_owner_state(root, bridge_id=previous.bridge_id)
    require_blocked_owner(state_dir, generation=generation, transaction=transaction)
    if observed != prepared:
        raise ValueError("Shared owner ledger publication not verified")
    return observed
