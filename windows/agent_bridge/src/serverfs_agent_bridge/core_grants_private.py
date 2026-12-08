"""Owner-private Bridge v2 Core grant storage in an existing protected state home.

No implicit creation, repair, environment-variable secrets, key generation,
remote fetch or service activation. Explicit owner provisioning is a separate
operation from read-only startup. This file carries HMAC secrets: never log
its contents or include them in failures.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import stat
from collections.abc import Callable
from typing import Any

from . import private_state
from .core_grants import CoreGrant, CoreGrantVerifier, _id, core_workdir_policy_digest
from .errors import BridgeError
from .policy import PolicyRegistry
from .store import TaskStore
from .submission_identity import measure_root_identity

_GRANTS_FILENAME = "core-grants.json"
_MAX_BYTES = 128 * 1024
_MAX_GRANTS = 32
_MAX_WORKDIRS = 16
_FIELDS = frozenset({"schema_version", "bridge_id", "grants"})
_MANAGED_FIELDS = _FIELDS | {"generation"}
_GRANT_FIELDS = frozenset({"core_id", "key_id", "secret_hex", "methods", "workdirs"})
_WORKDIR_FIELDS = frozenset({"alias", "policy_sha256"})
_PINNED_WORKDIR_FIELDS = _WORKDIR_FIELDS | {"root_sha256"}


def _deny() -> ValueError:
    # Neither key material, arbitrary JSON, path nor input values are shown.
    return ValueError("Bridge Core grants file is invalid or not private")


def _pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in items:
        if key in result:
            raise _deny()
        result[key] = value
    return result


def _object(value: Any, keys: frozenset[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != keys:
        raise _deny()
    return value


def _parse_grants(data: Any, bridge_id: str, policies: PolicyRegistry) -> tuple[CoreGrant, ...]:
    if not isinstance(data, dict) or type(data.get("schema_version")) is not int:
        raise _deny()
    version = data["schema_version"]
    if version not in (1, 2, 3):
        raise _deny()
    root = _object(data, _MANAGED_FIELDS if version == 3 else _FIELDS)
    if version == 3 and (
        not isinstance(root["generation"], str)
        or not re.fullmatch(r"[0-9a-f]{32}", root["generation"])
    ):
        raise _deny()
    pinned = version in (2, 3)
    if root["bridge_id"] != bridge_id:
        raise _deny()
    entries = root["grants"]
    # An explicit empty array is the owner-persisted "revoke all" state.
    if not isinstance(entries, list) or len(entries) > _MAX_GRANTS:
        raise _deny()
    grants: list[CoreGrant] = []
    identities: set[tuple[str, str]] = set()
    try:
        for raw in entries:
            item = _object(raw, _GRANT_FIELDS)
            core_id = _id(item["core_id"])
            key_id = _id(item["key_id"])
            identity = (core_id, key_id)
            if identity in identities:
                raise _deny()
            identities.add(identity)
            secret_hex = item["secret_hex"]
            if (
                not isinstance(secret_hex, str)
                or len(secret_hex) != 64
                or any(ch not in "0123456789abcdef" for ch in secret_hex)
            ):
                raise _deny()
            methods = item["methods"]
            if (
                not isinstance(methods, list)
                or not 1 <= len(methods) <= 16
                or any(not isinstance(m, str) for m in methods)
                or len(set(methods)) != len(methods)
            ):
                raise _deny()
            dirs = item["workdirs"]
            if not isinstance(dirs, list) or not 1 <= len(dirs) <= _MAX_WORKDIRS:
                raise _deny()
            workdirs: list[tuple[str, str]] = []
            root_pins: list[tuple[str, str]] = []
            for d in dirs:
                mapping = _object(d, _PINNED_WORKDIR_FIELDS if pinned else _WORKDIR_FIELDS)
                alias = mapping["alias"]
                supplied = mapping["policy_sha256"]
                if not isinstance(alias, str) or not isinstance(supplied, str):
                    raise _deny()
                policy = policies.get(alias)
                actual = core_workdir_policy_digest(policy)
                if supplied != actual:
                    raise _deny()
                if pinned:
                    root_digest = measure_root_identity(policy.host_path)
                    if mapping["root_sha256"] != root_digest:
                        raise _deny()
                    root_pins.append((alias, root_digest))
                workdirs.append((alias, actual))
            grants.append(
                CoreGrant(
                    core_id=core_id,
                    key_id=key_id,
                    secret=bytes.fromhex(secret_hex),
                    methods=frozenset(methods),
                    workdirs=tuple(workdirs),
                    root_pins=tuple(root_pins),
                )
            )
    except (TypeError, KeyError, ValueError, AttributeError, BridgeError):
        raise _deny() from None
    return tuple(grants)


def _read_private_grants(store: TaskStore) -> bytes:
    """Capture one bounded, private, non-reparse grant file."""
    path = store.state_dir / _GRANTS_FILENAME
    private_state.require_regular_file(path, not_regular="unsafe private Core grants")
    fd = os.open(path, private_state.open_flags("read") | getattr(os, "O_NONBLOCK", 0))
    try:
        before = os.fstat(fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or not before.st_ino
            or before.st_birthtime_ns <= 0
            or before.st_nlink != 1
            or not 2 <= before.st_size <= _MAX_BYTES
            or not private_state.opened_file_is_private(path, before)
        ):
            raise _deny()
        raw = bytearray()
        while len(raw) <= _MAX_BYTES:
            part = os.read(fd, min(4096, _MAX_BYTES + 1 - len(raw)))
            if not part:
                break
            raw.extend(part)
        after = os.fstat(fd)
        named = path.lstat()

        def stamp(info):
            return (
                info.st_dev,
                info.st_ino,
                info.st_size,
                info.st_mtime_ns,
                # Windows fstat and path stat expose different ctime
                # semantics after NTFS replacement. Use creation time.
                info.st_birthtime_ns,
                info.st_nlink,
            )

        if (
            len(raw) != before.st_size
            or len(raw) > _MAX_BYTES
            or stamp(before) != stamp(after)
            or stamp(after) != stamp(named)
            or not private_state.state_entry_is_regular(named)
            or not private_state.opened_file_is_private(path, after)
        ):
            raise _deny()
        return bytes(raw)
    finally:
        os.close(fd)


def load_private_core_grants(
    *,
    store: TaskStore,
    bridge_id: str,
    policies: PolicyRegistry,
    require_root_pins: bool = False,
    managed_generation: str | None = None,
    match_generation: bool = False,
    owner_current: Callable[..., bool] | None = None,
) -> CoreGrantVerifier:
    """Build a v2 verifier from a private, already-existing operator grant file.

    The file may be installed/rotated by the separate instance owner only.
    This function verifies it; it never generates, rewrites or repairs it.
    """
    try:
        _id(bridge_id)
        raw = _read_private_grants(store)
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs)
        grants = _parse_grants(document, bridge_id, policies)
        pinned = document["schema_version"] in (2, 3)
        generation = document.get("generation")
        if require_root_pins and not pinned:
            raise _deny()
        if (
            match_generation or managed_generation is not None
        ) and generation != managed_generation:
            raise _deny()
        if managed_generation is not None and not grants:
            raise _deny()
        if owner_current is not None and (
            generation is None or owner_current(allow_pending=True) is not True
        ):
            raise _deny()
        installed_state = None
        if owner_current is not None:
            # Select the explicit installed topology, never infer ownership
            # from grant count or fall back after an invalid Shared record.
            from .managed_owner_state import (
                INSTALLATION,
                _read,
                read_owner_state,
                verify_prepared_grants,
            )
            from .managed_shared_owner_state import read_shared_owner_state
            from .managed_shared_reconciliation import capture_shared_scope, verify_shared_grants

            if not grants or generation is None:
                raise _deny()
            root = store.state_dir.parent
            if _read(root, INSTALLATION).get("bridge_mode") == "shared":

                def read_installed():
                    return read_shared_owner_state(root, bridge_id=bridge_id)

                installed_state = read_installed()
                if (
                    installed_state.prepared_generation != generation
                    or installed_state.prepared_scope
                    != capture_shared_scope(tuple(policies._by_alias.values()))
                ):
                    raise _deny()
                verify_shared_grants(installed_state.expected_grants(), grants)
            else:

                def read_installed():
                    return read_owner_state(root, bridge_id=bridge_id, core_id=bridge_id)

                installed_state = read_installed()
                verify_prepared_grants(installed_state, generation=generation, grants=grants)
    except (OSError, UnicodeError, ValueError, TypeError, AttributeError, BridgeError):
        raise _deny() from None

    def root_identity(alias: str) -> str:
        return measure_root_identity(policies.get(alias).host_path)

    def generation_current() -> bool:
        # Ordinary requests require the fully committed Owner generation.
        if not (owner_current is None or owner_current() is True):
            return False
        if _read_private_grants(store) != raw:
            return False
        if installed_state is not None:
            return read_installed() == installed_state
        return True

    def generation_probe(core_id: str, token: str) -> bool:
        # During a pending Shared transaction, only the exact signed ping may
        # use the transaction-bound readiness token. Recheck grants and installed
        # attachment state as well as the native Owner journal.
        if owner_current is None or owner_current(probe=(core_id, token)) is not True:
            return False
        if _read_private_grants(store) != raw:
            return False
        if installed_state is not None:
            return read_installed() == installed_state
        return True

    return CoreGrantVerifier(
        bridge_id,
        grants,
        nonce_claim=store.claim_core_nonce,
        root_identity=root_identity if pinned else None,
        generation=generation,
        generation_current=generation_current if generation is not None else None,
        generation_probe=generation_probe if generation is not None else None,
    )


def provision_private_core_grants(
    *, store: TaskStore, bridge_id: str, policies: PolicyRegistry, document: dict[str, Any]
) -> None:
    """Explicit owner-only atomic file installation; existing v1 is untouched.

    This does not activate or reload a running Bridge. An operator-controlled
    restart is required to consume new persisted grants. Concurrent writers
    require higher-level owner serialization; no central manager is added.
    """
    try:
        _id(bridge_id)
        _parse_grants(document, bridge_id, policies)
        raw = json.dumps(
            document, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
        ).encode("utf-8")
        if len(raw) > _MAX_BYTES:
            raise _deny()
        target = store.state_dir / _GRANTS_FILENAME
        # Replacing an existing foreign or reparse file is not an ACL repair.
        replace_existing = False
        try:
            previous = os.open(target, private_state.open_flags("read"))
        except FileNotFoundError:
            pass
        else:
            try:
                previous_info = os.fstat(previous)
                if not private_state.opened_file_is_private(target, previous_info):
                    raise _deny()
            finally:
                os.close(previous)
            replace_existing = True
    except (OSError, ValueError, TypeError, UnicodeError, BridgeError):
        raise _deny() from None

    staging = store.state_dir / (".core-grants-" + secrets.token_hex(16) + ".tmp")
    try:
        # Existing private-state primitives provide Windows explicit owner DACL
        # at creation and POSIX 0600; the candidate is random and same-dir.
        private_state.ensure_private_file(
            staging, mode=0o600, not_regular="private Core grants staging is unsafe"
        )
        fd = os.open(staging, private_state.open_flags("write"))
        try:
            opened = os.fstat(fd)
            if opened.st_size != 0 or not private_state.opened_file_is_private(staging, opened):
                raise _deny()
            view = memoryview(raw)
            while view:
                count = os.write(fd, view)
                if count <= 0:
                    raise _deny()
                view = view[count:]
            os.fsync(fd)
        finally:
            os.close(fd)
        # A first grant publication is create-only; an update replaces the
        # previously validated private record.
        if replace_existing:
            os.replace(staging, target)
        else:
            if os.name == "nt":
                os.link(staging, target)
            else:
                os.link(staging, target, follow_symlinks=False)
            staging.unlink()
        load_private_core_grants(store=store, bridge_id=bridge_id, policies=policies)
    except (OSError, ValueError, TypeError, BridgeError):
        raise _deny() from None
    finally:
        try:
            staging.unlink(missing_ok=True)
        except OSError:
            pass
