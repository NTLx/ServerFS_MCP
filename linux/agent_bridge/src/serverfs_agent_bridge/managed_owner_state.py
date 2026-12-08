"""Installed Linux owned-Bridge identity and retained native-root ledger.

These records are outside the Core's mounted binding directory. Initial
creation is only part of a new, unpublished instance tree; no adoption,
credential rotation, implicit repair or activation occurs here.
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
from .managed_owner_gate import _directory, _pairs, _private_file, generation_revision
from .managed_owner_gate import _read as _read_activation
from .managed_reconciliation import ReconciliationPlan, ScopeEntry

INSTALLATION = "owner-installation.json"
LEDGER = "owner-scope.json"
_LIMIT = 128 * 1024


@dataclass(frozen=True)
class OwnerState:
    bridge_id: str
    credential: CoreGrant = field(repr=False)
    retained_scope: tuple[ScopeEntry, ...] = field(repr=False)
    prepared_scope: tuple[ScopeEntry, ...] = field(repr=False)
    prepared_generation: str
    prepared_methods: frozenset[str]


def _scope(raw, *, limit):
    if not isinstance(raw, list) or len(raw) > limit:
        raise ValueError("invalid owner scope")
    result = []
    names = set()
    for item in raw:
        if not isinstance(item, dict) or set(item) != {"alias", "policy_sha256", "root_sha256"}:
            raise ValueError("invalid owner scope")
        alias = item["alias"]
        if (
            not isinstance(alias, str)
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", alias)
            or alias in names
            or any(
                not isinstance(item[k], str) or not re.fullmatch(r"[0-9a-f]{64}", item[k])
                for k in ("policy_sha256", "root_sha256")
            )
        ):
            raise ValueError("invalid owner scope")
        names.add(alias)
        result.append(ScopeEntry(alias, item["policy_sha256"], item["root_sha256"]))
    return tuple(sorted(result, key=lambda entry: entry.alias))


def _read(directory: Path, name: str, mode: int):
    with _directory(directory) as parent:
        return _read_at(parent, name, mode)


def _read_at(parent: int, name: str, mode: int):
    result = json.loads(_read_raw_at(parent, name, mode), object_pairs_hook=_pairs)
    if not isinstance(result, dict):
        raise ValueError("invalid owner record")
    return result


def _read_raw_at(parent: int, name: str, mode: int) -> bytes:
    fd = os.open(
        name,
        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
        dir_fd=parent,
    )
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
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
    return raw


def read_owner_state(root: Path, *, bridge_id: str, core_id: str) -> OwnerState:
    """Read installed identity independently from the current grant document."""
    try:
        installation = _read(root, INSTALLATION, 0o400)
        ledger = _read(root, LEDGER, 0o600)
        if set(installation) != {
            "schema_version",
            "bridge_mode",
            "bridge_id",
            "core_id",
            "key_id",
            "secret_hex",
            "methods",
            "initial_scope",
        } or set(ledger) != {
            "schema_version",
            "bridge_id",
            "core_id",
            "retained_scope",
            "prepared_scope",
            "prepared_generation",
            "prepared_methods",
        }:
            raise ValueError
        if (
            any(
                type(doc["schema_version"]) is not int
                or doc["schema_version"] != 1
                or doc["bridge_id"] != _id(bridge_id)
                or doc["core_id"] != _id(core_id)
                for doc in (installation, ledger)
            )
            or installation["bridge_mode"] != "owned"
            or core_id == bridge_id
        ):
            raise ValueError
        initial = _scope(installation["initial_scope"], limit=16)
        retained = _scope(ledger["retained_scope"], limit=1024)
        prepared = _scope(ledger["prepared_scope"], limit=16)
        secret = installation["secret_hex"]
        if not isinstance(secret, str) or not re.fullmatch(r"[0-9a-f]{64}", secret):
            raise ValueError
        for methods in (installation["methods"], ledger["prepared_methods"]):
            if not isinstance(methods, list) or any(not isinstance(m, str) for m in methods):
                raise ValueError
            if len(set(methods)) != len(methods):
                raise ValueError
        credential = CoreGrant(
            core_id,
            installation["key_id"],
            bytes.fromhex(secret),
            tuple((e.alias, e.policy_revision) for e in initial),
            frozenset(installation["methods"]),
            tuple((e.alias, e.root_digest) for e in initial),
        )
        roots = {e.alias: e.root_digest for e in retained}
        entries = {e.alias: e for e in retained}
        prepared_methods = frozenset(ledger["prepared_methods"])
        generation_revision(ledger["prepared_generation"])
        if (
            any(roots.get(e.alias) != e.root_digest for e in initial)
            or any(entries.get(e.alias) != e for e in prepared)
            or not prepared_methods <= credential.methods
            or bool(prepared) != bool(prepared_methods)
            or (prepared and "bridge.ping" not in prepared_methods)
            or ("task.list" in prepared_methods and "task.get" not in prepared_methods)
        ):
            raise ValueError
        return OwnerState(
            bridge_id,
            credential,
            retained,
            prepared,
            ledger["prepared_generation"],
            prepared_methods,
        )
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        raise ValueError("installed owner state is unavailable or invalid") from None


def verify_prepared_grants(
    state: OwnerState, *, generation: str, grants: tuple[CoreGrant, ...]
) -> None:
    """Check a prepared generation against stable installation authority.

    This is not an activation or quiescence proof. A blocked transaction may
    still have a valid prepared grant set, but cannot admit signed requests.
    """
    if generation != state.prepared_generation:
        raise ValueError("prepared owner grants do not match installed state")
    if not state.prepared_scope:
        if grants:
            raise ValueError("prepared owner grants do not match installed state")
        return
    credential = state.credential
    expected_scope = tuple((e.alias, e.policy_revision) for e in state.prepared_scope)
    expected_pins = tuple((e.alias, e.root_digest) for e in state.prepared_scope)
    if (
        len(grants) != 1
        or grants[0].core_id != credential.core_id
        or grants[0].key_id != credential.key_id
        or grants[0].secret != credential.secret
        or grants[0].methods != state.prepared_methods
        or tuple(sorted(grants[0].workdirs)) != expected_scope
        or tuple(sorted(grants[0].root_pins)) != expected_pins
    ):
        raise ValueError("prepared owner grants do not match installed state")


def prepare_owner_state(
    state: OwnerState, *, plan: ReconciliationPlan, generation: str
) -> OwnerState:
    """Derive the next ledger without touching grants, services or installed keys.

    Historical root pins survive removed aliases. Rebinding an existing
    native root remains refused until a separately verified epoch transition.
    """
    generation_revision(generation)
    if generation == state.prepared_generation:
        raise ValueError("owner generation must be new")
    scope = tuple(sorted(plan.scope, key=lambda entry: entry.alias))
    if len(scope) > 16 or len({e.alias for e in scope}) != len(scope):
        raise ValueError("invalid prepared owner scope")
    retained = {entry.alias: entry for entry in state.retained_scope}
    for entry in scope:
        old = retained.get(entry.alias)
        if old is not None and old.root_digest != entry.root_digest:
            raise ValueError("owner root replacement requires verified transition")
        retained[entry.alias] = entry
    if len(retained) > 1024:
        raise ValueError("owner retained scope exceeds limit")
    methods = plan.grants[0].methods if len(plan.grants) == 1 else frozenset()
    if (
        not methods <= state.credential.methods
        or bool(methods) != bool(scope)
        or (methods and "bridge.ping" not in methods)
    ):
        raise ValueError("invalid prepared owner methods")
    prepared = OwnerState(
        state.bridge_id,
        state.credential,
        tuple(sorted(retained.values(), key=lambda entry: entry.alias)),
        scope,
        generation,
        methods,
    )
    verify_prepared_grants(prepared, generation=generation, grants=plan.grants)
    return prepared


def _require_manager_lock(parent: int) -> None:
    fd = os.open(
        "activation.lock",
        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
        dir_fd=parent,
    )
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


def require_owner_transaction(
    state_dir: Path, *, generation: str, transaction: str, phase: str
) -> None:
    if phase not in {"blocked", "authorized", "failed"}:
        raise ValueError("invalid owner transaction phase")
    revision = generation_revision(generation)
    generation_revision(transaction)
    with _directory(state_dir) as parent:
        _require_manager_lock(parent)
        if _read_activation(parent) != (phase, revision, transaction):
            raise ValueError("owner activation transaction differs")


def require_blocked_owner(state_dir: Path, *, generation: str, transaction: str) -> None:
    require_owner_transaction(
        state_dir, generation=generation, transaction=transaction, phase="blocked"
    )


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
    """Publish only while the trusted manager holds the blocked transaction.

    The caller must hold the existing activation lock and prove the required
    native quiescence before calling. The lock probe is a consistency check,
    not proof of caller authority or process termination. Never activate here.
    """
    bridge_id, core_id = previous.bridge_id, previous.credential.core_id
    prepared = prepare_owner_state(previous, plan=plan, generation=generation)
    state_dir = root / "bridge/state"

    require_blocked_owner(state_dir, generation=generation, transaction=transaction)
    if read_owner_state(root, bridge_id=bridge_id, core_id=core_id) != previous:
        raise ValueError("installed owner state changed")

    def encode_scope(entries):
        return [
            {"alias": e.alias, "policy_sha256": e.policy_revision, "root_sha256": e.root_digest}
            for e in entries
        ]

    document = {
        "schema_version": 1,
        "bridge_id": bridge_id,
        "core_id": core_id,
        "retained_scope": encode_scope(prepared.retained_scope),
        "prepared_scope": encode_scope(prepared.prepared_scope),
        "prepared_generation": generation,
        "prepared_methods": sorted(prepared.prepared_methods),
    }
    name = ".owner-scope-" + secrets.token_hex(16)
    with _directory(root) as parent:
        _create_at(parent, name, document, mode=0o600)
        try:
            require_blocked_owner(state_dir, generation=generation, transaction=transaction)
            if read_owner_state(root, bridge_id=bridge_id, core_id=core_id) != previous:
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
    observed = read_owner_state(root, bridge_id=bridge_id, core_id=core_id)
    require_blocked_owner(state_dir, generation=generation, transaction=transaction)
    if observed != prepared:
        raise ValueError("prepared owner ledger publication not verified")
    return observed


def _create_json(directory: Path, name: str, document: dict, *, mode: int) -> None:
    with _directory(directory) as parent:
        _create_at(parent, name, document, mode=mode)


def _create_at(parent: int, name: str, document: dict, *, mode: int) -> None:
    raw = json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    _create_raw_at(parent, name, raw, mode=mode)


def _create_raw_at(parent: int, name: str, raw: bytes, *, mode: int) -> None:
    if len(raw) > _LIMIT:
        raise ValueError("owner record too large")
    fd = os.open(
        name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
        dir_fd=parent,
    )
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fchmod(stream.fileno(), mode)
        os.fsync(stream.fileno())
    os.fsync(parent)


def stage_owner_state(root: Path, *, bridge_id: str, grant: dict, generation: str) -> None:
    """Only call while constructing a new unpublished private instance tree."""
    core_id = grant["core_id"]
    scope = grant["workdirs"]
    _scope(scope, limit=16)
    revision = generation_revision(generation)
    _create_json(
        root,
        INSTALLATION,
        {
            "schema_version": 1,
            "bridge_mode": "owned",
            "bridge_id": bridge_id,
            "core_id": core_id,
            "key_id": grant["key_id"],
            "secret_hex": grant["secret_hex"],
            "methods": grant["methods"],
            "initial_scope": scope,
        },
        mode=0o400,
    )
    _create_json(
        root,
        LEDGER,
        {
            "schema_version": 1,
            "bridge_id": bridge_id,
            "core_id": core_id,
            "retained_scope": scope,
            "prepared_scope": scope,
            "prepared_generation": generation,
            "prepared_methods": grant["methods"],
        },
        mode=0o600,
    )
    # The installation is staged, never silently marked applied.
    _create_json(
        root / "bridge/state",
        "activation.json",
        {
            "schema": 1,
            "phase": "blocked",
            "revision": revision,
            "transaction": generation,
        },
        mode=0o600,
    )
    read_owner_state(root, bridge_id=bridge_id, core_id=core_id)
