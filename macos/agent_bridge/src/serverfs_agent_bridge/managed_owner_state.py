"""Darwin owned-v2 installation credentials and retained alias ledger.

Only the trusted local owner stages these records in a new private Bridge
home. The ledger is independent of active grants, including revoke-all.
This module does not authorize startup or claim provider quiescence.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import stat
from dataclasses import dataclass, field
from pathlib import Path

from .core_grants import CoreGrant, _id
from .managed_owner_gate import (
    _check_darwin_acl,
    _directory,
    _pairs,
    _private_file,
    generation_revision,
)
from .managed_owner_gate import _read as _read_activation
from .managed_reconciliation import ReconciliationPlan, ScopeEntry

INSTALLATION = "owner-installation.json"
LEDGER = "owner-scope.json"
_LIMIT = 256 * 1024


@dataclass(frozen=True)
class OwnerState:
    owner_id: str
    credentials: tuple[CoreGrant, ...] = field(repr=False)
    retained_scope: tuple[ScopeEntry, ...] = field(repr=False)
    prepared_scope: tuple[ScopeEntry, ...] = field(repr=False)
    prepared_generation: str
    prepared_grants: tuple[CoreGrant, ...] = field(repr=False)


def _read(root: Path, name: str, mode: int) -> dict:
    with _directory(root) as parent:
        return _read_at(parent, name, mode)


def _read_at(parent: int, name: str, mode: int) -> dict:
    result = json.loads(_read_raw_at(parent, name, mode), object_pairs_hook=_pairs)
    if not isinstance(result, dict):
        raise ValueError("invalid owner record")
    return result


def _read_raw_at(parent: int, name: str, mode: int) -> bytes:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        _check_darwin_acl(stream.fileno())
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != os.getuid()
            or stat.S_IMODE(before.st_mode) != mode
            or before.st_nlink != 1
            or not 0 < before.st_size <= _LIMIT
        ):
            raise ValueError("unsafe owner record")
        raw = stream.read(_LIMIT + 1)
        after = os.fstat(stream.fileno())
        named = os.stat(name, dir_fd=parent, follow_symlinks=False)

        def stamp(info):
            return (
                info.st_dev,
                info.st_ino,
                info.st_mode,
                info.st_uid,
                info.st_nlink,
                info.st_size,
                info.st_mtime_ns,
                info.st_ctime_ns,
            )

        if (
            len(raw) != before.st_size
            or stamp(before) != stamp(after)
            or stamp(after) != stamp(named)
        ):
            raise ValueError("owner record changed")
        _check_darwin_acl(stream.fileno())
    return raw


def _create(root: Path, name: str, doc: dict, mode: int) -> None:
    with _directory(root) as parent:
        _create_at(parent, name, doc, mode)


def _create_at(parent: int, name: str, doc: dict, mode: int) -> None:
    raw = json.dumps(doc, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    _create_raw_at(parent, name, raw, mode)


def _create_raw_at(parent: int, name: str, raw: bytes, mode: int) -> None:
    if not 0 < len(raw) <= _LIMIT:
        raise ValueError("invalid owner record size")
    fd = os.open(
        name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
        dir_fd=parent,
    )
    with os.fdopen(fd, "wb") as stream:
        _check_darwin_acl(stream.fileno())
        stream.write(raw)
        stream.flush()
        os.fchmod(stream.fileno(), mode)
        os.fsync(stream.fileno())
    os.fsync(parent)


def _entry(raw) -> ScopeEntry:
    if not isinstance(raw, dict) or set(raw) != {"alias", "policy_sha256", "root_sha256"}:
        raise ValueError("invalid owner scope")
    if (
        not isinstance(raw["alias"], str)
        or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", raw["alias"])
        or any(
            not isinstance(raw[k], str) or not re.fullmatch(r"[0-9a-f]{64}", raw[k])
            for k in ("policy_sha256", "root_sha256")
        )
    ):
        raise ValueError("invalid owner scope")
    return ScopeEntry(raw["alias"], raw["policy_sha256"], raw["root_sha256"])


def _scope(raw, limit: int) -> tuple[ScopeEntry, ...]:
    if not isinstance(raw, list) or len(raw) > limit:
        raise ValueError("invalid owner scope")
    entries = tuple(sorted((_entry(item) for item in raw), key=lambda e: e.alias))
    if len({e.alias for e in entries}) != len(entries):
        raise ValueError("duplicate owner scope")
    return entries


def _methods(raw) -> frozenset[str]:
    if (
        not isinstance(raw, list)
        or any(not isinstance(m, str) for m in raw)
        or len(set(raw)) != len(raw)
    ):
        raise ValueError("invalid owner methods")
    return frozenset(raw)


def _encode_scope(entries) -> list[dict]:
    return [
        {"alias": e.alias, "policy_sha256": e.policy_revision, "root_sha256": e.root_digest}
        for e in entries
    ]


def _decode(installation: dict, ledger: dict, owner_id: str) -> OwnerState:
    _id(owner_id)
    if (
        set(installation) != {"schema_version", "owner_id", "credentials"}
        or set(ledger)
        != {
            "schema_version",
            "owner_id",
            "retained_scope",
            "prepared_scope",
            "prepared_generation",
            "prepared_methods",
        }
        or any(
            type(doc["schema_version"]) is not int
            or doc["schema_version"] != 1
            or doc["owner_id"] != owner_id
            for doc in (installation, ledger)
        )
    ):
        raise ValueError("invalid owner identity")
    retained = _scope(ledger["retained_scope"], 1024)
    prepared = _scope(ledger["prepared_scope"], 16)
    retained_by_alias = {e.alias: e for e in retained}
    raw = installation["credentials"]
    if not isinstance(raw, list) or not 1 <= len(raw) <= 1024:
        raise ValueError("invalid installed credentials")
    credentials = {}
    keys = set()
    secrets = set()
    for item in raw:
        if not isinstance(item, dict) or set(item) != {
            "key_id",
            "secret_hex",
            "methods",
            "initial_scope",
        }:
            raise ValueError("invalid installed credential")
        entry = _entry(item["initial_scope"])
        secret = item["secret_hex"]
        if (
            not isinstance(secret, str)
            or not re.fullmatch(r"[0-9a-f]{64}", secret)
            or entry.alias in credentials
            or item["key_id"] in keys
            or secret in secrets
            or entry.alias not in retained_by_alias
            or retained_by_alias[entry.alias].root_digest != entry.root_digest
        ):
            raise ValueError("invalid installed credential")
        grant = CoreGrant(
            owner_id,
            item["key_id"],
            bytes.fromhex(secret),
            ((entry.alias, entry.policy_revision),),
            _methods(item["methods"]),
            ((entry.alias, entry.root_digest),),
        )
        credentials[entry.alias] = grant
        keys.add(grant.key_id)
        secrets.add(secret)
    generation = ledger["prepared_generation"]
    generation_revision(generation)
    methods = ledger["prepared_methods"]
    if (
        set(credentials) != set(retained_by_alias)
        or not isinstance(methods, dict)
        or set(methods) != {e.alias for e in prepared}
    ):
        raise ValueError("invalid retained authorization")
    grants = []
    for entry in prepared:
        credential = credentials[entry.alias]
        allowed = _methods(methods[entry.alias])
        if (
            retained_by_alias[entry.alias] != entry
            or not allowed <= credential.methods
            or "bridge.ping" not in allowed
        ):
            raise ValueError("invalid prepared authorization")
        grants.append(
            CoreGrant(
                owner_id,
                credential.key_id,
                credential.secret,
                ((entry.alias, entry.policy_revision),),
                allowed,
                ((entry.alias, entry.root_digest),),
            )
        )
    return OwnerState(
        owner_id,
        tuple(credentials[a] for a in sorted(credentials)),
        retained,
        prepared,
        generation,
        tuple(grants),
    )


def read_owner_state(root: Path, *, owner_id: str) -> OwnerState:
    try:
        return _decode(_read(root, INSTALLATION, 0o400), _read(root, LEDGER, 0o600), owner_id)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        raise ValueError("installed owner state is unavailable or invalid") from None


def verify_prepared_grants(
    state: OwnerState, *, generation: str, grants: tuple[CoreGrant, ...]
) -> None:
    if (
        generation != state.prepared_generation
        or len(grants) != len(state.prepared_grants)
        or set(grants) != set(state.prepared_grants)
    ):
        raise ValueError("prepared owner grants do not match installed state")


def prepare_owner_state(
    state: OwnerState, *, plan: ReconciliationPlan, generation: str
) -> OwnerState:
    """Prepare a new scope without modifying any installed alias credential."""
    generation_revision(generation)
    if generation == state.prepared_generation:
        raise ValueError("owner generation must be new")
    scope = _scope(_encode_scope(plan.scope), 16)
    retained = {e.alias: e for e in state.retained_scope}
    installed = {g.workdirs[0][0]: g for g in state.credentials}
    prepared = {g.workdirs[0][0]: g for g in plan.grants if len(g.workdirs) == 1}
    if len(prepared) != len(plan.grants) or set(prepared) != {e.alias for e in scope}:
        raise ValueError("invalid prepared owner grants")
    for entry in scope:
        alias = entry.alias
        credential = installed.get(alias)
        if credential is None or alias not in retained:
            raise ValueError("owner credential allocation required")
        if retained[alias].root_digest != entry.root_digest:
            raise ValueError("owner root replacement requires verified transition")
        grant = prepared[alias]
        if (
            grant.core_id != state.owner_id
            or grant.key_id != credential.key_id
            or grant.secret != credential.secret
            or not grant.methods <= credential.methods
            or "bridge.ping" not in grant.methods
            or grant.workdirs != ((alias, entry.policy_revision),)
            or grant.root_pins != ((alias, entry.root_digest),)
        ):
            raise ValueError("invalid prepared owner grants")
        retained[alias] = entry
    return OwnerState(
        state.owner_id,
        state.credentials,
        tuple(sorted(retained.values(), key=lambda e: e.alias)),
        scope,
        generation,
        tuple(prepared[e.alias] for e in scope),
    )


def require_blocked_owner(state_dir: Path, *, generation: str, transaction: str) -> None:
    """Check the exact blocked generation and native manager-lock ownership state.

    This is a consistency fence, not proof of caller authority or quiescence.
    """
    require_blocked_record(
        state_dir, revision=generation_revision(generation), transaction=transaction
    )


def require_blocked_record(directory: Path, *, revision: str, transaction: str) -> None:
    generation_revision(transaction)
    with _directory(directory) as parent:
        _require_manager_lock(parent)
        if _read_activation(parent) != ("blocked", revision, transaction):
            raise ValueError("owner activation is not blocked for publication")


def _require_manager_lock(parent: int) -> None:
    try:
        fd = os.open(
            "activation.lock",
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            dir_fd=parent,
        )
    except FileNotFoundError:
        raise ValueError("owner activation manager lock is missing") from None
    try:
        _private_file(fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            raise ValueError("owner activation manager lock is not held")
    finally:
        os.close(fd)


def _require_current_directory(path: Path, parent: int) -> None:
    with _directory(path) as current:
        original, named = os.fstat(parent), os.fstat(current)
        if (original.st_dev, original.st_ino) != (named.st_dev, named.st_ino):
            raise ValueError("owner directory changed")


def publish_prepared_ledger(
    root: Path,
    *,
    previous: OwnerState,
    plan: ReconciliationPlan,
    generation: str,
    transaction: str,
) -> OwnerState:
    """Publish under the existing blocked manager transaction, never activate.

    The trusted caller owns the manager lock and proves native quiescence.
    Observing the lock is only a consistency check, not a process proof.
    """
    prepared = prepare_owner_state(previous, plan=plan, generation=generation)
    owner_id = previous.owner_id

    require_blocked_owner(root / "state", generation=generation, transaction=transaction)
    if read_owner_state(root, owner_id=owner_id) != previous:
        raise ValueError("installed owner state changed")
    document = {
        "schema_version": 1,
        "owner_id": owner_id,
        "retained_scope": _encode_scope(prepared.retained_scope),
        "prepared_scope": _encode_scope(prepared.prepared_scope),
        "prepared_generation": generation,
        "prepared_methods": {g.workdirs[0][0]: sorted(g.methods) for g in prepared.prepared_grants},
    }
    name = ".owner-scope-" + secrets.token_hex(16)
    with _directory(root) as parent:
        _create_at(parent, name, document, 0o600)
        try:
            require_blocked_owner(root / "state", generation=generation, transaction=transaction)
            if read_owner_state(root, owner_id=owner_id) != previous:
                raise ValueError("installed owner state changed")
            _require_current_directory(root, parent)
            if _read_at(parent, name, 0o600) != document:
                raise ValueError("prepared owner ledger candidate changed")
            os.replace(name, LEDGER, src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(parent)
            _require_current_directory(root, parent)
        finally:
            try:
                os.unlink(name, dir_fd=parent)
            except FileNotFoundError:
                pass
    observed = read_owner_state(root, owner_id=owner_id)
    require_blocked_owner(root / "state", generation=generation, transaction=transaction)
    if observed != prepared:
        raise ValueError("prepared owner ledger publication not verified")
    return observed


def replace_private_record(directory: Path, name: str, *, previous: dict, document: dict) -> None:
    """Replace an existing private record under the caller's manager fence."""
    if name not in {
        "bridge.json",
        "core-grants.json",
        "owned-bridge-v2-binding.json",
        "shared-bridge-binding.json",
        LEDGER,
    }:
        raise ValueError("invalid owner record target")
    temporary = ".owner-record-" + secrets.token_hex(16)
    with _directory(directory) as parent:
        if _read_at(parent, name, 0o600) != previous:
            raise ValueError("owner record changed")
        _create_at(parent, temporary, document, 0o600)
        try:
            if _read_at(parent, name, 0o600) != previous:
                raise ValueError("owner record changed")
            _require_current_directory(directory, parent)
            if _read_at(parent, temporary, 0o600) != document:
                raise ValueError("owner record candidate changed")
            os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(parent)
            _require_current_directory(directory, parent)
        finally:
            try:
                os.unlink(temporary, dir_fd=parent)
            except FileNotFoundError:
                pass
        if _read_at(parent, name, 0o600) != document:
            raise ValueError("owner record replacement not verified")


def stage_owner_state(
    root: Path, *, owner_id: str, grants: tuple[CoreGrant, ...], generation: str
) -> OwnerState:
    """Create initial records only; caller owns a new unpublished Bridge home."""
    generation_revision(generation)
    entries = []
    credentials = []
    methods = {}
    for grant in grants:
        if grant.core_id != owner_id or len(grant.workdirs) != 1 or len(grant.root_pins) != 1:
            raise ValueError("invalid installed credential")
        alias, revision = grant.workdirs[0]
        entry = ScopeEntry(alias, revision, dict(grant.root_pins)[alias])
        raw = _encode_scope((entry,))[0]
        entries.append(raw)
        credentials.append(
            {
                "key_id": grant.key_id,
                "secret_hex": grant.secret.hex(),
                "methods": sorted(grant.methods),
                "initial_scope": raw,
            }
        )
        methods[alias] = sorted(grant.methods)
    installation = {"schema_version": 1, "owner_id": owner_id, "credentials": credentials}
    ledger = {
        "schema_version": 1,
        "owner_id": owner_id,
        "retained_scope": entries,
        "prepared_scope": entries,
        "prepared_generation": generation,
        "prepared_methods": methods,
    }
    expected = _decode(installation, ledger, owner_id)
    _create(root, INSTALLATION, installation, 0o400)
    _create(root, LEDGER, ledger, 0o600)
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
    observed = read_owner_state(root, owner_id=owner_id)
    if observed != expected:
        raise ValueError("owner installation publication not verified")
    return observed
