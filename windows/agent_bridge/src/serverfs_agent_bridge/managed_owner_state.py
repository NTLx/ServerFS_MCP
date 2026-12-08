"""Windows owned-v2 installation identity and retained native-root ledger.

The private Bridge home uses Windows owner SID, DACL and no-reparse handles.
These records are separate from the active grants and Core-facing binding.
Only the local owner stages them; no service or provider is started here.
"""

from __future__ import annotations

import ctypes
import json
import re
import secrets
from contextlib import ExitStack
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path

from .core_grants import CoreGrant, _id
from .errors import BridgeError
from .managed_owner_gate import _directory, _pairs, generation_revision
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


def _read_raw(directory: Path, name: str) -> bytes:
    with _directory(directory) as (native, _), ExitStack() as stack:
        path = directory / name
        handle = native.acquire(stack, path)
        native.private(path, protected=True)
        before = native.details(handle)
        if not 0 < before.size <= _LIMIT:
            raise ValueError("unsafe owner record")
        buffer = ctypes.create_string_buffer(before.size + 1)
        count = wintypes.DWORD()
        if not native.read(handle, buffer, len(buffer), ctypes.byref(count), None):
            raise ValueError("owner record read failed")
        if count.value != before.size or native.details(handle).stamp != before.stamp:
            raise ValueError("owner record changed")
        native.private(path, protected=True)
        return buffer.raw[: count.value]


def _read(directory: Path, name: str) -> dict:
    result = json.loads(_read_raw(directory, name), object_pairs_hook=_pairs)
    if not isinstance(result, dict):
        raise ValueError("invalid owner record")
    return result


def read_owner_state(root: Path, *, bridge_id: str, core_id: str) -> OwnerState:
    """Read installed identity independently from the current grant document."""
    try:
        installation = _read(root, INSTALLATION)
        ledger = _read(root, LEDGER)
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
            or core_id != bridge_id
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
    except (OSError, ValueError, TypeError, KeyError, AttributeError, BridgeError):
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


def require_blocked_owner(state_dir: Path, *, generation: str, transaction: str) -> None:
    """Check the exact blocked generation and native manager-lock ownership state.

    This is a consistency fence, not proof of caller authority or quiescence.
    """
    require_blocked_record(
        state_dir, revision=generation_revision(generation), transaction=transaction
    )


def require_blocked_record(directory: Path, *, revision: str, transaction: str) -> None:
    """Native manager fence shared by the Core and its local owner publisher."""
    generation_revision(transaction)
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision):
        raise ValueError("invalid activation revision")
    with _directory(directory) as (native, _):
        _require_manager_lock(native, directory)
        if _read_activation(native, directory) != ("blocked", revision, transaction):
            raise ValueError("owner activation is not blocked for publication")


def _require_manager_lock(native, directory: Path) -> None:
    """Check the native manager lock even before the first journal exists."""
    with ExitStack() as stack:
        path = directory / "activation.lock"
        native.acquire(stack, path, attributes=True)
        native.private(path, protected=True)
        handle = native.open(str(path), 0x80000000, 1, None, 3, 0x00200000, None)
        if handle is not None and handle != native.security.INVALID_HANDLE_VALUE:
            native.close(handle)
            raise ValueError("owner activation manager lock is not held")
        if native.security.last_error() != 32:
            raise ValueError("owner activation manager lock is unavailable")


def publish_prepared_ledger(
    root: Path,
    *,
    previous: OwnerState,
    plan: ReconciliationPlan,
    generation: str,
    transaction: str,
) -> OwnerState:
    """Publish under the blocked native manager transaction, never activate.

    The trusted caller holds the activation lock and proves quiescence.
    The sharing-violation probe checks consistency, not caller authority.
    """
    prepared = prepare_owner_state(previous, plan=plan, generation=generation)
    bridge_id, core_id = previous.bridge_id, previous.credential.core_id

    require_blocked_owner(root / "state", generation=generation, transaction=transaction)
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
    with _directory(root):
        _create_json(root, name, document)
        try:
            require_blocked_owner(root / "state", generation=generation, transaction=transaction)
            if read_owner_state(root, bridge_id=bridge_id, core_id=core_id) != previous:
                raise ValueError("installed owner state changed")
            if _read(root, name) != document:
                raise ValueError("prepared owner ledger candidate changed")
            move = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
            move.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
            move.restype = wintypes.BOOL
            if not move(str(root / name), str(root / LEDGER), 0x1 | 0x8):
                raise ValueError("owner ledger write-through replacement failed")
        finally:
            (root / name).unlink(missing_ok=True)
    observed = read_owner_state(root, bridge_id=bridge_id, core_id=core_id)
    require_blocked_owner(root / "state", generation=generation, transaction=transaction)
    if observed != prepared:
        raise ValueError("prepared owner ledger publication not verified")
    return observed


def _create_json(directory: Path, name: str, document: dict) -> None:
    raw = json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    _create_raw(directory, name, raw)
    if _read(directory, name) != document:
        raise ValueError("owner record publication not verified")


def _create_raw(directory: Path, name: str, raw: bytes) -> None:
    """Create exact bytes exclusively with the protected native DACL."""
    from . import windows_security as security

    if not 0 < len(raw) <= _LIMIT:
        raise ValueError("invalid owner record size")
    with _directory(directory) as (native, _):
        path = directory / name
        # Create and write through the same native handle: there is no
        # close/reopen window in which a redirected file could be substituted.
        attributes = security.security_attributes(
            security.private_state_sddl(security.current_user_sid())
        )
        free = security.KERNEL32.LocalFree
        free.argtypes = [ctypes.c_void_p]
        free.restype = ctypes.c_void_p
        try:
            handle = native.open(
                str(path), 0x40000000, 1, ctypes.byref(attributes), 1, 0x00200000, None
            )
        finally:
            free(attributes.lpSecurityDescriptor)
        if handle is None or handle == security.INVALID_HANDLE_VALUE:
            raise FileExistsError("owner record creation refused")
        try:
            info = native.details(handle)
            if info.attributes & (0x400 | 0x10) or info.links != 1 or info.size != 0:
                raise ValueError("unsafe owner record")
            native.private(path, protected=True)
            write = security.KERNEL32.WriteFile
            write.argtypes = [
                wintypes.HANDLE,
                ctypes.c_void_p,
                wintypes.DWORD,
                ctypes.POINTER(wintypes.DWORD),
                ctypes.c_void_p,
            ]
            write.restype = wintypes.BOOL
            flush = security.KERNEL32.FlushFileBuffers
            flush.argtypes = [wintypes.HANDLE]
            flush.restype = wintypes.BOOL
            count = wintypes.DWORD()
            buffer = ctypes.create_string_buffer(raw)
            if (
                not write(handle, buffer, len(raw), ctypes.byref(count), None)
                or count.value != len(raw)
                or not flush(handle)
            ):
                raise ValueError("owner record write failed")
        finally:
            native.close(handle)
        if _read_raw(directory, name) != raw:
            raise ValueError("owner record publication not verified")


def replace_private_record(directory: Path, name: str, *, previous: dict, document: dict) -> None:
    """Replace one existing verified record with a write-through native rename.

    The caller owns the serialized manager transaction. No creation of a
    missing target, DACL repair, activation, or rollback is performed.
    """
    if name not in {"bridge.json", "core-grants.json", "bridge-binding.json", LEDGER}:
        raise ValueError("invalid owner record target")
    temporary = ".owner-record-" + secrets.token_hex(16)
    with _directory(directory):
        if _read(directory, name) != previous:
            raise ValueError("owner record changed")
        _create_json(directory, temporary, document)
        try:
            if _read(directory, name) != previous:
                raise ValueError("owner record changed")
            if _read(directory, temporary) != document:
                raise ValueError("owner record candidate changed")
            move = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
            move.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
            move.restype = wintypes.BOOL
            if not move(str(directory / temporary), str(directory / name), 0x1 | 0x8):
                raise ValueError("owner record write-through replacement failed")
        finally:
            (directory / temporary).unlink(missing_ok=True)
        if _read(directory, name) != document:
            raise ValueError("owner record replacement not verified")


def stage_owner_state(root: Path, *, bridge_id: str, grant: dict, generation: str) -> None:
    """Only call while constructing a new unpublished private instance tree."""
    core_id = grant["core_id"]
    if core_id != bridge_id:
        raise ValueError("owned Bridge requires its own Core identity")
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
    )
    # The installation is staged, never silently marked applied.
    _create_json(
        root / "state",
        "activation.json",
        {
            "schema": 1,
            "phase": "blocked",
            "revision": revision,
            "transaction": generation,
        },
    )
    read_owner_state(root, bridge_id=bridge_id, core_id=core_id)


def stage_managed_owned_grants(root: Path, config, document: dict) -> OwnerState:
    """Stage the exact signed grant set for a new private Windows owner.

    The controller must already have verified installation identity, policy
    and isolation. This helper does not register, start or activate services.
    """
    from .core_grants_private import (
        _parse_grants,
        _read_private_grants,
        provision_private_core_grants,
    )
    from .store import TaskStore

    generation = config.managed_generation
    bridge_id = config.bridge_id
    if (
        not config.core_grants_enabled
        or config.lease_key != "alias"
        or not isinstance(bridge_id, str)
        or config.state_dir != root / "state"
        or config.lock_dir != root / "locks"
        or document.get("schema_version") != 3
        or document.get("generation") != generation
    ):
        raise ValueError("invalid managed owner staging identity")
    generation_revision(generation)
    parsed = _parse_grants(document, bridge_id, config.policies)
    expected_aliases = {
        alias
        for alias, policy in config.policies._by_alias.items()
        if policy.mode.value != "disabled" or policy.repo_ops_enabled
    }
    if (
        len(parsed) != 1
        or parsed[0].core_id != bridge_id
        or set(dict(parsed[0].workdirs)) != expected_aliases
        or "bridge.ping" not in parsed[0].methods
    ):
        raise ValueError("invalid managed owner grant scope")
    # Never adopt or overwrite an existing active grant or task database.
    with _directory(config.state_dir):
        if any(config.state_dir.iterdir()):
            raise ValueError("managed owner state already exists")
    stage_owner_state(root, bridge_id=bridge_id, grant=document["grants"][0], generation=generation)
    state = read_owner_state(root, bridge_id=bridge_id, core_id=bridge_id)
    verify_prepared_grants(state, generation=generation, grants=parsed)
    store = TaskStore(config.state_dir)
    provision_private_core_grants(
        store=store, bridge_id=bridge_id, policies=config.policies, document=document
    )
    persisted = json.loads(_read_private_grants(store), object_pairs_hook=_pairs)
    verify_prepared_grants(
        state, generation=generation, grants=_parse_grants(persisted, bridge_id, config.policies)
    )
    return state
