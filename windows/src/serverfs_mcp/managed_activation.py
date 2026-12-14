"""Windows managed file-only activation journal.

Use native no-delete-share directory/file handles, existing private DACL
validation and MoveFileExW write-through publication. No Scheduler authority
is inferred from this artifact. Only the local administrator writes it.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import secrets
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

from .managed_policy_input import (
    _GENERIC_READ,
    _INVALID_HANDLE,
    _OPEN_EXISTING,
    _OPEN_REPARSE_POINT,
    _REPARSE_POINT,
    _SHARE_READ,
    _capture_private_file,
    _NativeHandles,
)
from .windows_private_artifacts import protect_new_file
from .windows_v25 import storage

GATE_NAME = "activation.json"
SHARED_COMMIT_NAME = "shared-commit.json"
SHARED_PROBE_NAME = "shared-probe.json"
SHARED_COMMIT_REQUIRED_NAME = "shared-commit.required"
_LOCK_NAME = "activation.lock"
_ADMISSION_NAME = "admission.lock"
_PHASES = frozenset({"blocked", "authorized", "applied", "failed", "stopped"})


class ActivationError(ValueError):
    """Redacted activation refusal."""


class ActivationBusy(ActivationError):
    """Another local manager owns the instance lock."""


class ActivationChanged(ActivationError):
    """Candidate changed after preflight."""


class ActivationFailed(ActivationError):
    """Application or verified recovery failed."""


@dataclass(frozen=True)
class ActivationRecord:
    phase: str
    revision: str
    transaction: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.phase, str)
            or self.phase not in _PHASES
            or not isinstance(self.revision, str)
            or not re.fullmatch(r"[0-9a-f]{64}", self.revision)
            or not isinstance(self.transaction, str)
            or not re.fullmatch(r"[0-9a-f]{32}", self.transaction)
        ):
            raise ActivationError("invalid activation record")


@dataclass(frozen=True)
class SharedCommitRecord:
    phase: str
    owner_revision: str
    core_ids: tuple[str, ...]
    transaction: str

    def __post_init__(self) -> None:
        if (
            self.phase not in {"pending", "committed", "failed"}
            or not isinstance(self.owner_revision, str)
            or not re.fullmatch(r"[0-9a-f]{64}", self.owner_revision)
            or not isinstance(self.transaction, str)
            or not re.fullmatch(r"[0-9a-f]{32}", self.transaction)
            or not isinstance(self.core_ids, tuple)
            or not 1 <= len(self.core_ids) <= 32
            or len(set(self.core_ids)) != len(self.core_ids)
            or tuple(sorted(self.core_ids)) != self.core_ids
            or any(
                not isinstance(core_id, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", core_id)
                for core_id in self.core_ids
            )
        ):
            raise ActivationError("invalid Shared commit record")


def owner_generation_revision(generation: str) -> str:
    import hashlib

    if not isinstance(generation, str) or not re.fullmatch(r"[0-9a-f]{32}", generation):
        raise ActivationError("invalid owner generation")
    return hashlib.sha256(b"serverfs-owner-generation-v1\0" + bytes.fromhex(generation)).hexdigest()


def _shared_pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ActivationError("invalid Shared commit record")
        result[key] = value
    return result


def read_shared_commit(directory: Path, *, sid: str) -> SharedCommitRecord:
    try:
        raw = _capture_private_file(directory, SHARED_COMMIT_NAME, sid=sid).raw
        if not 0 < len(raw) <= 16_384:
            raise ActivationError("invalid Shared commit record size")
        document = json.loads(raw, object_pairs_hook=_shared_pairs)
        if (
            not isinstance(document, dict)
            or set(document) != {"schema", "phase", "owner_revision", "core_ids", "transaction"}
            or type(document["schema"]) is not int
            or document["schema"] != 1
            or not isinstance(document["core_ids"], list)
        ):
            raise ActivationError("invalid Shared commit record")
        return SharedCommitRecord(
            document["phase"],
            document["owner_revision"],
            tuple(document["core_ids"]),
            document["transaction"],
        )
    except (OSError, ValueError, TypeError, storage.StorageError):
        raise ActivationError("Shared commit record unavailable or invalid") from None


def write_shared_commit(directory: Path, record: SharedCommitRecord, *, sid: str) -> None:
    document = {
        "schema": 1,
        "phase": record.phase,
        "owner_revision": record.owner_revision,
        "core_ids": list(record.core_ids),
        "transaction": record.transaction,
    }
    raw = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
    storage.check_private(directory, directory=True, sid=sid)
    target = directory / SHARED_COMMIT_NAME
    previous = None
    if target.exists() or target.is_symlink():
        previous = _capture_private_file(directory, SHARED_COMMIT_NAME, sid=sid).raw
    temp = directory / (".shared-commit-" + secrets.token_hex(16))
    try:
        with temp.open("xb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        protect_new_file(temp, sid)
        if _capture_private_file(directory, temp.name, sid=sid).raw != raw:
            raise ActivationError("Shared commit candidate changed before publication")
        if (
            previous is not None
            and _capture_private_file(directory, SHARED_COMMIT_NAME, sid=sid).raw != previous
        ):
            raise ActivationChanged("Shared commit record changed before publication")
        _write_through(temp, target, replace_existing=previous is not None)
        if read_shared_commit(directory, sid=sid) != record:
            raise ActivationError("Shared commit publication not verified")
    finally:
        temp.unlink(missing_ok=True)


def require_shared_owner_commit_admission(
    commit_directory: Path,
    owner_directory: Path,
    owner_revision: str,
    *,
    sid: str,
) -> SharedCommitRecord | None:
    owner = read_record(owner_directory, sid=sid)
    try:
        record = read_shared_commit(commit_directory, sid=sid)
    except ActivationError:
        if _shared_commit_required(commit_directory, sid=sid) or _shared_commit_exists(
            commit_directory, sid=sid
        ):
            raise
        if owner.phase == "applied" and owner.revision == owner_revision:
            return None
        raise ActivationError("legacy Shared owner is not applied") from None
    if (
        record.phase != "committed"
        or record.owner_revision != owner_revision
        or owner.phase != "applied"
        or owner.revision != owner_revision
        or owner.transaction != record.transaction
        or read_shared_commit(commit_directory, sid=sid) != record
        or read_record(owner_directory, sid=sid) != owner
    ):
        raise ActivationError("Shared owner topology is not committed")
    return record


def require_shared_commit_admission(
    commit_directory: Path,
    owner_directory: Path,
    core_directory: Path,
    core_id: str,
    owner_revision: str,
    core_revision: str,
    *,
    sid: str,
) -> SharedCommitRecord | None:
    """Ordinary admission requires a committed topology and exact applied Core."""
    topology = require_shared_topology(commit_directory, core_id, owner_revision, sid=sid)
    owner = require_shared_owner_commit_admission(
        commit_directory, owner_directory, owner_revision, sid=sid
    )
    if owner != topology:
        raise ActivationError("Shared owner admission changed")
    core = read_record(core_directory, sid=sid)
    # The loaded Core revision includes the Owner generation. A Core-only
    # transaction may advance its local revision without rewriting the Owner.
    if (
        core.phase != "applied"
        or core.revision != core_revision
        or require_shared_topology(commit_directory, core_id, owner_revision, sid=sid) != topology
        or read_record(core_directory, sid=sid) != core
        or (
            require_shared_owner_commit_admission(
                commit_directory, owner_directory, owner_revision, sid=sid
            )
            != topology
        )
    ):
        raise ActivationError("Shared Core revision is not applied")
    return topology


def ensure_shared_commit_required(directory: Path, *, sid: str) -> bool:
    storage.check_private(directory, directory=True, sid=sid)
    try:
        (directory / SHARED_COMMIT_REQUIRED_NAME).lstat()
    except FileNotFoundError:
        raw = None
    else:
        raw = _capture_private_file(directory, SHARED_COMMIT_REQUIRED_NAME, sid=sid).raw
    if raw is not None:
        if raw != b"1":
            raise ActivationError("invalid Shared commit requirement marker")
        return False
    temp = directory / (".shared-commit-required-" + secrets.token_hex(16))
    target = directory / SHARED_COMMIT_REQUIRED_NAME
    try:
        with temp.open("xb") as stream:
            stream.write(b"1")
            stream.flush()
            os.fsync(stream.fileno())
        protect_new_file(temp, sid)
        if _capture_private_file(directory, temp.name, sid=sid).raw != b"1":
            raise ActivationError("Shared commit requirement candidate changed")
        try:
            _write_through(temp, target, replace_existing=False)
        except OSError:
            if _capture_private_file(directory, SHARED_COMMIT_REQUIRED_NAME, sid=sid).raw != b"1":
                raise
            return False
        if not _shared_commit_required(directory, sid=sid):
            raise ActivationError("Shared commit requirement publication not verified")
        return True
    finally:
        temp.unlink(missing_ok=True)


def remove_shared_commit_required(directory: Path, *, sid: str) -> None:
    try:
        (directory / SHARED_COMMIT_REQUIRED_NAME).lstat()
    except FileNotFoundError:
        return
    if not _shared_commit_required(directory, sid=sid):
        raise ActivationError("Shared commit requirement marker unavailable")
    (directory / SHARED_COMMIT_REQUIRED_NAME).unlink()


def _shared_commit_required(directory: Path, *, sid: str) -> bool:
    try:
        (directory / SHARED_COMMIT_REQUIRED_NAME).lstat()
    except FileNotFoundError:
        return False
    raw = _capture_private_file(directory, SHARED_COMMIT_REQUIRED_NAME, sid=sid).raw
    if raw != b"1":
        raise ActivationError("invalid Shared commit requirement marker")
    return True


def _shared_commit_exists(directory: Path, *, sid: str) -> bool:
    try:
        (directory / SHARED_COMMIT_NAME).lstat()
    except FileNotFoundError:
        return False
    _capture_private_file(directory, SHARED_COMMIT_NAME, sid=sid)
    return True


def write_shared_probe_token(directory: Path, transaction: str, *, sid: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{32}", transaction):
        raise ActivationError("invalid Shared probe transaction")
    token = secrets.token_hex(32)
    raw = json.dumps(
        {"schema": 1, "transaction": transaction, "token": token},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    storage.check_private(directory, directory=True, sid=sid)
    target = directory / SHARED_PROBE_NAME
    previous = None
    if target.exists() or target.is_symlink():
        previous = _capture_private_file(directory, SHARED_PROBE_NAME, sid=sid).raw
    temp = directory / (".shared-probe-" + secrets.token_hex(16))
    try:
        with temp.open("xb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        protect_new_file(temp, sid)
        if _capture_private_file(directory, temp.name, sid=sid).raw != raw:
            raise ActivationError("Shared probe token candidate changed")
        if (
            previous is not None
            and _capture_private_file(directory, SHARED_PROBE_NAME, sid=sid).raw != previous
        ):
            raise ActivationChanged("Shared probe token changed before publication")
        _write_through(temp, target, replace_existing=previous is not None)
        if read_shared_probe_token(directory, sid=sid) != (transaction, token):
            raise ActivationError("Shared probe token publication not verified")
    finally:
        temp.unlink(missing_ok=True)
    return token


def read_shared_probe_token(directory: Path, *, sid: str) -> tuple[str, str]:
    try:
        raw = _capture_private_file(directory, SHARED_PROBE_NAME, sid=sid).raw
        if not 0 < len(raw) <= 4096:
            raise ActivationError("invalid Shared probe token size")
        document = json.loads(raw, object_pairs_hook=_shared_pairs)
        if (
            not isinstance(document, dict)
            or set(document) != {"schema", "transaction", "token"}
            or type(document["schema"]) is not int
            or document["schema"] != 1
            or not isinstance(document["transaction"], str)
            or not re.fullmatch(r"[0-9a-f]{32}", document["transaction"])
            or not isinstance(document["token"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", document["token"])
        ):
            raise ActivationError("invalid Shared probe token")
        return document["transaction"], document["token"]
    except (OSError, ValueError, TypeError, storage.StorageError):
        raise ActivationError("Shared probe token unavailable or invalid") from None


def remove_shared_probe_token(directory: Path, *, sid: str) -> None:
    try:
        (directory / SHARED_PROBE_NAME).lstat()
    except FileNotFoundError:
        return
    _capture_private_file(directory, SHARED_PROBE_NAME, sid=sid)
    (directory / SHARED_PROBE_NAME).unlink()


def _shared_marker_or_legacy(directory: Path, *, sid: str) -> SharedCommitRecord | None:
    try:
        return read_shared_commit(directory, sid=sid)
    except ActivationError:
        if _shared_commit_required(directory, sid=sid) or _shared_commit_exists(directory, sid=sid):
            raise
        return None


def require_shared_topology(
    commit_directory: Path,
    core_id: str,
    owner_revision: str,
    *,
    sid: str,
) -> SharedCommitRecord | None:
    """Check the owner generation and membership, independent of local Core edits."""
    record = _shared_marker_or_legacy(commit_directory, sid=sid)
    if record is not None and (
        record.phase != "committed"
        or record.owner_revision != owner_revision
        or core_id not in record.core_ids
    ):
        raise ActivationError("Shared topology is not committed")
    return record


def require_shared_probe_admission(
    commit_directory: Path,
    owner_directory: Path,
    core_directory: Path,
    core_id: str,
    owner_revision: str,
    core_revision: str,
    token: str,
    *,
    sid: str,
) -> None:
    record = _shared_marker_or_legacy(commit_directory, sid=sid)
    core = require_activation(core_directory, core_revision, sid=sid)
    if core.phase != "authorized":
        raise ActivationError("Shared readiness Core is not authorized")
    if record is not None and record.phase == "pending":
        if (
            record.owner_revision != owner_revision
            or core_id not in record.core_ids
            or core.transaction != record.transaction
        ):
            raise ActivationError("Shared readiness transaction differs")
        owner = require_activation(owner_directory, owner_revision, sid=sid)
        if owner.phase != "authorized" or owner.transaction != record.transaction:
            raise ActivationError("Shared readiness owner is not authorized")
        token_directory = commit_directory
    else:
        # Core-only restart must leave the committed Owner and peer Cores intact.
        topology = require_shared_topology(commit_directory, core_id, owner_revision, sid=sid)
        if topology != record:
            raise ActivationError("Shared topology changed")
        if (
            require_shared_owner_commit_admission(
                commit_directory, owner_directory, owner_revision, sid=sid
            )
            != topology
        ):
            raise ActivationError("Shared owner admission changed")
        token_directory = core_directory
    probe_transaction, expected_token = read_shared_probe_token(token_directory, sid=sid)
    if (
        probe_transaction != core.transaction
        or not secrets.compare_digest(token, expected_token)
        or _shared_marker_or_legacy(commit_directory, sid=sid) != record
        or require_activation(core_directory, core_revision, sid=sid) != core
    ):
        raise ActivationError("Shared readiness probe is not authorized")
    if record is not None and record.phase == "pending":
        if require_activation(owner_directory, owner_revision, sid=sid) != owner:
            raise ActivationError("Shared readiness owner changed")
    elif (
        require_shared_owner_commit_admission(
            commit_directory, owner_directory, owner_revision, sid=sid
        )
        != record
    ):
        raise ActivationError("Shared owner admission changed")


def read_record(directory: Path, *, sid: str) -> ActivationRecord:
    try:
        raw = _capture_private_file(directory, GATE_NAME, sid=sid).raw
        if len(raw) > 4096:
            raise ActivationError("invalid activation record size")
        doc = json.loads(raw)
        if not isinstance(doc, dict) or set(doc) != {"schema", "phase", "revision", "transaction"}:
            raise ActivationError("invalid activation record")
        if type(doc["schema"]) is not int or doc["schema"] != 1:
            raise ActivationError("unsupported activation record")
        return ActivationRecord(doc["phase"], doc["revision"], doc["transaction"])
    except (OSError, ValueError, TypeError, storage.StorageError):
        raise ActivationError("private activation record unavailable or invalid") from None


def lock_active(directory: Path, *, sid: str, admission: bool = False) -> bool:
    """Observe sharing denial of an existing validated lock, without writing."""
    path = directory / (_ADMISSION_NAME if admission else _LOCK_NAME)
    try:
        storage.check_private(directory, directory=True, sid=sid)
        storage.check_private(path, directory=False, sid=sid)
        if path.lstat().st_nlink != 1:
            return False
        native = _NativeHandles()
        handle = native.open(
            str(path),
            _GENERIC_READ,
            _SHARE_READ,
            None,
            _OPEN_EXISTING,
            _OPEN_REPARSE_POINT,
            None,
        )
        if handle is None or handle == _INVALID_HANDLE:
            return ctypes.get_last_error() == 32
        native.close(handle)
        return False
    except (OSError, ValueError, storage.StorageError):
        return False


def require_activation(directory: Path, revision: str, *, sid: str) -> ActivationRecord:
    record = read_record(directory, sid=sid)
    if record.phase not in {"authorized", "applied"} or record.revision != revision:
        raise ActivationError("Core policy generation is not authorized")
    if record.phase == "authorized" and (
        not lock_active(directory, sid=sid, admission=True)
        or read_record(directory, sid=sid) != record
    ):
        raise ActivationError("interrupted activation is not authorized")
    return record


def require_shared_owner_admission(
    owner_directory: Path,
    owner_revision: str,
    core_directory: Path,
    core_revision: str,
    *,
    sid: str,
    allow_coordinated: bool = False,
) -> ActivationRecord:
    """Verify a Shared owner without granting Core-side owner authority.

    Normal operations require an applied owner. A Core starting inside an
    owner-coordinated update may use the temporary owner authorization only
    when its own exact revision is authorized in the same live transaction.
    Interrupted or unrelated transactions cannot start another Core.
    """
    if owner_directory == core_directory:
        raise ActivationError("Shared owner must be independent")
    owner = require_activation(owner_directory, owner_revision, sid=sid)
    if owner.phase == "authorized":
        if not allow_coordinated:
            raise ActivationError("Shared owner is not applied")
        core = require_activation(core_directory, core_revision, sid=sid)
        if core.phase != "authorized" or core.transaction != owner.transaction:
            raise ActivationError("Shared activation transaction differs")
        if require_activation(core_directory, core_revision, sid=sid) != core:
            raise ActivationError("Shared Core admission changed")
    if require_activation(owner_directory, owner_revision, sid=sid) != owner:
        raise ActivationError("Shared owner admission changed")
    return owner


def _write_through(source: Path, destination: Path, *, replace_existing: bool = True) -> None:
    """Publish atomically; newly introduced authority records are create-only."""
    move = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
    move.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
    move.restype = wintypes.BOOL
    flags = 0x8 | (0x1 if replace_existing else 0)
    if not move(str(source), str(destination), flags):
        error = ctypes.get_last_error()
        if not replace_existing and error in {80, 183}:
            raise FileExistsError(error, "activation target already exists", str(destination))
        raise ActivationError("activation write-through replacement failed")


@contextmanager
def hold_activation(
    directory: Path, *, sid: str, _lock_name: str = _LOCK_NAME
) -> Iterator[Callable[[ActivationRecord], None]]:
    """Serialize cooperating managers through an existing persistent lock inode."""
    if (
        not directory.is_absolute()
        or not re.fullmatch(r"[A-Za-z]:", directory.drive)
        or directory == Path(directory.anchor)
        or any(part in (".", "..") or ":" in part for part in directory.parts[1:])
    ):
        raise ActivationError("invalid activation directory")
    native = _NativeHandles()
    with ExitStack() as stack:
        current = Path(directory.anchor)
        native.acquire(stack, current, directory=True)
        for part in directory.parts[1:]:
            current = current / part
            native.acquire(stack, current, directory=True)
        storage.check_private(directory, directory=True, sid=sid)
        lock = directory / _lock_name
        try:
            with lock.open("xb"):
                pass
        except FileExistsError:
            pass
        else:
            protect_new_file(lock, sid)
        storage.check_private(lock, directory=False, sid=sid)
        # A second writer cannot open this object while we hold it. No delete
        # sharing means it cannot be renamed out from under the lock.
        handle = native.open(
            str(lock),
            _GENERIC_READ | 0x40000000,
            _SHARE_READ,
            None,
            _OPEN_EXISTING,
            _OPEN_REPARSE_POINT,
            None,
        )
        if handle is None or handle == _INVALID_HANDLE:
            if ctypes.get_last_error() == 32:
                raise ActivationBusy("instance activation is busy")
            raise ActivationError("activation lock unavailable")
        stack.callback(native.close, handle)
        info = native.details(handle)
        if info.attributes & (_REPARSE_POINT | 0x10) or info.links != 1:
            raise ActivationError("unsafe activation lock")
        storage.check_private(lock, directory=False, sid=sid)

        def write(record: ActivationRecord) -> None:
            if _lock_name != _LOCK_NAME:
                raise ActivationError("admission lease cannot publish")
            if record.phase == "authorized":
                if read_record(directory, sid=sid) != ActivationRecord(
                    "blocked", record.revision, record.transaction
                ):
                    raise ActivationError("activation must be blocked before authorization")
                stack.enter_context(hold_activation(directory, sid=sid, _lock_name=_ADMISSION_NAME))
            target = directory / GATE_NAME

            def previous_snapshot():
                if target.exists() or target.is_symlink():
                    return _capture_private_file(directory, GATE_NAME, sid=sid)
                return None

            previous = previous_snapshot()
            raw = json.dumps(
                {
                    "schema": 1,
                    "phase": record.phase,
                    "revision": record.revision,
                    "transaction": record.transaction,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            temp = directory / (".activation-" + secrets.token_hex(16))
            try:
                with temp.open("xb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                protect_new_file(temp, sid)
                if previous_snapshot() != previous:
                    raise ActivationError("activation record changed before publication")
                if _capture_private_file(directory, temp.name, sid=sid).raw != raw:
                    raise ActivationError("activation candidate changed before publication")
                _write_through(temp, target, replace_existing=previous is not None)
                if read_record(directory, sid=sid) != record:
                    raise ActivationError("activation publication not verified")
            finally:
                temp.unlink(missing_ok=True)

        yield write


@dataclass(frozen=True)
class ActivationResult:
    revision: str
    configuration_changed: bool


def apply_activation(
    directory: Path,
    *,
    sid: str,
    capture: Callable[[], object],
    revision_of: Callable[[object], str],
    stop: Callable[[], None],
    publish: Callable[[object], None],
    start: Callable[[], None],
    verify: Callable[[str], bool],
    unchanged_owner_directory: Path | None = None,
    shared_probe: bool = False,
    after_commit: Callable[[], None] | None = None,
) -> ActivationResult:
    """Local manager transaction. Callbacks must address only the pinned instance.

    Capture is read-only. Stop must prove quiescence, publish must finish the
    complete derived generation, and verify must include native identity and
    authenticated MCP. No rollback to older authority is attempted.
    """
    with ExitStack() as stack:
        write = stack.enter_context(hold_activation(directory, sid=sid))
        if unchanged_owner_directory is not None:
            if unchanged_owner_directory == directory:
                raise ActivationError("owner activation directory must be independent")
            stack.enter_context(hold_activation(unchanged_owner_directory, sid=sid))
        candidate = capture()
        revision = revision_of(candidate)
        transaction = secrets.token_hex(16)
        # Even a failed native replacement/read-back can have published
        # the block. Include the first write in the fail-closed boundary.
        try:
            write(ActivationRecord("blocked", revision, transaction))
            stop()
            if capture() != candidate:
                raise ActivationChanged("configuration changed before publication")
            publish(candidate)
            if capture() != candidate:
                raise ActivationChanged("configuration changed during publication")
            if shared_probe:
                write_shared_probe_token(directory, transaction, sid=sid)
            write(ActivationRecord("authorized", revision, transaction))
            start()
            if not verify(revision):
                raise ActivationFailed("new Core readiness or generation is unverified")
            if shared_probe:
                remove_shared_probe_token(directory, sid=sid)
            write(ActivationRecord("applied", revision, transaction))
        except Exception as exc:
            if os.environ.get("SERVERFS_V0280_DIAGNOSTICS") == "1":
                import sys
                import traceback

                frames = [
                    (Path(frame.filename).name, frame.name, frame.lineno)
                    for frame in traceback.extract_tb(exc.__traceback__)
                ]
                print(
                    "SERVERFS_ACTIVATION_EXCEPTION",
                    type(exc).__name__,
                    frames,
                    file=sys.stderr,
                    flush=True,
                )
            # Try both safeguards even if one fails. A failed stop cannot be
            # treated as a completed revocation; the operator must recover.
            journal_safe = False
            stopped = False
            try:
                write(ActivationRecord("failed", revision, transaction))
                journal_safe = True
            except Exception:  # noqa: BLE001 - preserve and report uncertain recovery
                pass
            try:
                stop()
                stopped = True
            except Exception:  # noqa: BLE001 - no direct process kill or rollback
                pass
            if shared_probe:
                try:
                    remove_shared_probe_token(directory, sid=sid)
                except Exception:  # noqa: BLE001 - failed journal still fences admission
                    pass
            if not journal_safe or not stopped:
                raise ActivationFailed("activation failed; recovery is unverified") from None
            if isinstance(exc, (ActivationChanged, ActivationFailed)):
                raise
            raise ActivationFailed("activation failed; Core stopped") from None

        # External ingress recovery must not revoke a committed Core.
        if after_commit is not None:
            after_commit()
        # A later edit does not make the observed generation false. Do not
        # claim success for the newer disk policy; it has not been applied.
        try:
            changed = capture() != candidate
        except Exception:  # noqa: BLE001 - invalid/newer edit is still unapplied
            changed = True
        return ActivationResult(revision, changed)


def apply_shared_activation(
    core_directories: dict[str, Path],
    owner_directory: Path,
    *,
    sid: str,
    commit_directory: Path | None = None,
    capture: Callable[[], object],
    revisions_of: Callable[[object], tuple[dict[str, str], str]],
    stop_core: Callable[[str], None],
    stop_owner: Callable[[], None],
    publish: Callable[[object, str], None],
    start_owner: Callable[[], None],
    verify_owner: Callable[[str], bool],
    start_core: Callable[[str], None],
    verify_core: Callable[[str, str], bool],
    after_commit: Callable[[], None] | None = None,
) -> dict[str, ActivationResult]:
    """Coordinate the complete, independently authenticated Shared topology.

    The local owner manager supplies verified native service callbacks and
    must prove the full attachment inventory, provider containment and exact
    captured policy. This journal primitive grants no service authority.
    Acquire all Core locks before the owner, in stable Core ID order.
    """
    ids = tuple(sorted(core_directories))
    if (
        not 1 <= len(ids) <= 32
        or len(set(core_directories.values())) != len(ids)
        or owner_directory in core_directories.values()
    ):
        raise ActivationError("invalid Shared activation topology")

    with ExitStack() as stack:
        writers = {
            core_id: stack.enter_context(hold_activation(core_directories[core_id], sid=sid))
            for core_id in ids
        }
        write_owner = stack.enter_context(hold_activation(owner_directory, sid=sid))
        candidate = capture()
        core_revisions, owner_revision = revisions_of(candidate)
        if set(core_revisions) != set(ids):
            raise ActivationError("Shared activation Core inventory differs")

        transaction = secrets.token_hex(16)
        blocks = {
            core_id: ActivationRecord("blocked", core_revisions[core_id], transaction)
            for core_id in ids
        }
        owner_block = ActivationRecord("blocked", owner_revision, transaction)
        commit_directory = commit_directory or owner_directory
        sentinel_created = ensure_shared_commit_required(commit_directory, sid=sid)
        try:
            write_shared_probe_token(commit_directory, transaction, sid=sid)
            write_shared_commit(
                commit_directory,
                SharedCommitRecord("pending", owner_revision, ids, transaction),
                sid=sid,
            )
        except Exception:
            try:
                remove_shared_probe_token(commit_directory, sid=sid)
            except Exception:
                pass
            if sentinel_created:
                try:
                    if not _shared_commit_exists(commit_directory, sid=sid):
                        remove_shared_commit_required(commit_directory, sid=sid)
                except Exception:
                    pass
            raise

        try:
            for core_id in ids:
                writers[core_id](blocks[core_id])
            write_owner(owner_block)
            for core_id in ids:
                stop_core(core_id)
            stop_owner()
            if capture() != candidate:
                raise ActivationChanged("Shared configuration changed before publication")
            publish(candidate, transaction)
            if capture() != candidate:
                raise ActivationChanged("Shared configuration changed during publication")

            write_owner(ActivationRecord("authorized", owner_revision, transaction))
            start_owner()
            if not verify_owner(owner_revision):
                raise ActivationFailed("Shared owner readiness is unverified")
            for core_id in ids:
                revision = core_revisions[core_id]
                writers[core_id](ActivationRecord("authorized", revision, transaction))
                start_core(core_id)
                if not verify_core(core_id, revision):
                    raise ActivationFailed("Shared Core readiness is unverified")
            if not verify_owner(owner_revision) or not all(
                verify_core(core_id, core_revisions[core_id]) for core_id in ids
            ):
                raise ActivationFailed("Shared final readiness is unverified")
            if capture() != candidate:
                raise ActivationChanged("Shared configuration changed before commit")

            # Keep the owner's admission lease necessary until all verified
            # Core journals have been committed. No old generation is restored.
            for core_id in ids:
                writers[core_id](ActivationRecord("applied", core_revisions[core_id], transaction))
            write_owner(ActivationRecord("applied", owner_revision, transaction))
            write_shared_commit(
                commit_directory,
                SharedCommitRecord("committed", owner_revision, ids, transaction),
                sid=sid,
            )
            remove_shared_probe_token(commit_directory, sid=sid)
        except Exception as exc:
            safe = True
            for write, revision in (
                *((writers[i], core_revisions[i]) for i in ids),
                (write_owner, owner_revision),
            ):
                try:
                    write(ActivationRecord("failed", revision, transaction))
                except Exception:  # noqa: BLE001 - report uncertain recovery
                    safe = False
            for core_id in ids:
                try:
                    stop_core(core_id)
                except Exception:  # noqa: BLE001
                    safe = False
            try:
                stop_owner()
            except Exception:  # noqa: BLE001
                safe = False
            try:
                write_shared_commit(
                    commit_directory,
                    SharedCommitRecord("failed", owner_revision, ids, transaction),
                    sid=sid,
                )
            except Exception:  # noqa: BLE001 - pending remains a safe refusal
                safe = False
            try:
                remove_shared_probe_token(commit_directory, sid=sid)
            except Exception:  # noqa: BLE001 - failed/pending marker still refuses
                pass
            if not safe:
                raise ActivationFailed("Shared activation failed; recovery unverified") from None
            if isinstance(exc, (ActivationChanged, ActivationFailed)):
                raise
            raise ActivationFailed("Shared activation failed; topology stopped") from None
        # External ingress is independent of the committed Core/Owner.
        # Restore it only after full admission, while retaining the locks.
        # An ingress failure must not revoke an already committed topology.
        if after_commit is not None:
            after_commit()
        try:
            changed = capture() != candidate
        except Exception:  # noqa: BLE001 - newer input remains pending
            changed = True
        return {i: ActivationResult(core_revisions[i], changed) for i in ids}
