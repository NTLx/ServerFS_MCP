"""Private managed file-only activation journal (Linux).

The manager alone writes this journal. The Core only reads it. A missing,
unsafe, blocked, failed or mismatched journal cannot authorize a startup.
This is an admission gate, not process termination or provider containment.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .managed_policy_input import _directory

GATE_NAME = "activation.json"
SHARED_COMMIT_NAME = "shared-commit.json"
SHARED_PROBE_NAME = "shared-probe.json"
SHARED_COMMIT_REQUIRED_NAME = "shared-commit.required"
_LOCK_NAME = "activation.lock"
_ADMISSION_NAME = "admission.lock"
_PHASES = frozenset({"blocked", "authorized", "applied", "failed"})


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


def owner_generation_revision(generation: str) -> str:
    if not isinstance(generation, str) or not re.fullmatch(r"[0-9a-f]{32}", generation):
        raise ActivationError("invalid owner generation")
    return hashlib.sha256(b"serverfs-owner-generation-v1\0" + bytes.fromhex(generation)).hexdigest()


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


def _shared_pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ActivationError("invalid Shared commit record")
        result[key] = value
    return result


def _read_shared_commit(parent: int) -> SharedCommitRecord:
    fd = os.open(
        SHARED_COMMIT_NAME,
        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
        dir_fd=parent,
    )
    with os.fdopen(fd, "rb") as stream:
        before = _check_file(stream.fileno())
        if not 0 < before.st_size <= 16_384:
            raise ActivationError("invalid Shared commit record size")
        raw = stream.read(16_385)
        after = _check_file(stream.fileno())
        named = os.stat(SHARED_COMMIT_NAME, dir_fd=parent, follow_symlinks=False)
        if (
            len(raw) != before.st_size
            or before.st_mtime_ns != after.st_mtime_ns
            or before.st_ctime_ns != after.st_ctime_ns
            or (after.st_dev, after.st_ino) != (named.st_dev, named.st_ino)
        ):
            raise ActivationError("Shared commit record changed during read")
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


def read_shared_commit(directory: Path) -> SharedCommitRecord:
    try:
        with _directory(directory, socket_parent=True) as parent:
            return _read_shared_commit(parent)
    except (OSError, ValueError, TypeError):
        raise ActivationError("Shared commit record unavailable or invalid") from None


def write_shared_commit(directory: Path, record: SharedCommitRecord) -> None:
    document = {
        "schema": 1,
        "phase": record.phase,
        "owner_revision": record.owner_revision,
        "core_ids": list(record.core_ids),
        "transaction": record.transaction,
    }
    raw = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
    with _directory(directory, socket_parent=True) as parent:
        replace_existing = False
        try:
            existing = os.open(
                SHARED_COMMIT_NAME,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=parent,
            )
        except FileNotFoundError:
            pass
        else:
            try:
                _check_file(existing)
            finally:
                os.close(existing)
            replace_existing = True
        name = ".shared-commit-" + secrets.token_hex(16)
        fd = os.open(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=parent,
        )
        try:
            with os.fdopen(fd, "wb") as stream:
                _check_file(stream.fileno())
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            if replace_existing:
                os.replace(name, SHARED_COMMIT_NAME, src_dir_fd=parent, dst_dir_fd=parent)
            else:
                os.link(
                    name,
                    SHARED_COMMIT_NAME,
                    src_dir_fd=parent,
                    dst_dir_fd=parent,
                    follow_symlinks=False,
                )
                os.unlink(name, dir_fd=parent)
            os.fsync(parent)
            if _read_shared_commit(parent) != record:
                raise ActivationError("Shared commit publication not verified")
        finally:
            try:
                os.unlink(name, dir_fd=parent)
            except FileNotFoundError:
                pass


def ensure_shared_commit_required(directory: Path) -> bool:
    with _directory(directory, socket_parent=True) as parent:
        try:
            fd = os.open(
                SHARED_COMMIT_REQUIRED_NAME,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=parent,
            )
        except FileNotFoundError:
            fd = os.open(
                SHARED_COMMIT_REQUIRED_NAME,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=parent,
            )
            with os.fdopen(fd, "wb") as stream:
                _check_file(stream.fileno())
                stream.write(b"1")
                stream.flush()
                os.fsync(stream.fileno())
            os.fsync(parent)
            if not _shared_commit_required(directory):
                raise ActivationError(
                    "Shared commit requirement publication not verified"
                ) from None
            return True
        with os.fdopen(fd, "rb") as stream:
            info = _check_file(stream.fileno())
            if info.st_size != 1 or stream.read(2) != b"1":
                raise ActivationError("invalid Shared commit requirement marker")
        return False


def remove_shared_commit_required(directory: Path) -> None:
    with _directory(directory, socket_parent=True) as parent:
        try:
            fd = os.open(
                SHARED_COMMIT_REQUIRED_NAME,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=parent,
            )
        except FileNotFoundError:
            return
        with os.fdopen(fd, "rb") as stream:
            info = _check_file(stream.fileno())
            if info.st_size != 1 or stream.read(2) != b"1":
                raise ActivationError("invalid Shared commit requirement marker")
        os.unlink(SHARED_COMMIT_REQUIRED_NAME, dir_fd=parent)
        os.fsync(parent)


def _shared_commit_required(directory: Path) -> bool:
    try:
        with _directory(directory, socket_parent=True) as parent:
            fd = os.open(
                SHARED_COMMIT_REQUIRED_NAME,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=parent,
            )
    except FileNotFoundError:
        return False
    with os.fdopen(fd, "rb") as stream:
        info = _check_file(stream.fileno())
        if info.st_size != 1 or stream.read(2) != b"1":
            raise ActivationError("invalid Shared commit requirement marker")
    return True


def _shared_commit_exists(directory: Path) -> bool:
    with _directory(directory, socket_parent=True) as parent:
        try:
            os.stat(SHARED_COMMIT_NAME, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return False
        return True


def write_shared_probe_token(directory: Path, transaction: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{32}", transaction):
        raise ActivationError("invalid Shared probe transaction")
    token = secrets.token_hex(32)
    raw = json.dumps(
        {"schema": 1, "transaction": transaction, "token": token},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    with _directory(directory, socket_parent=True) as parent:
        replace_existing = False
        try:
            existing = os.open(
                SHARED_PROBE_NAME,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=parent,
            )
        except FileNotFoundError:
            pass
        else:
            try:
                _check_file(existing)
            finally:
                os.close(existing)
            replace_existing = True
        name = ".shared-probe-" + secrets.token_hex(16)
        fd = os.open(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=parent,
        )
        try:
            with os.fdopen(fd, "wb") as stream:
                _check_file(stream.fileno())
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            if replace_existing:
                os.replace(name, SHARED_PROBE_NAME, src_dir_fd=parent, dst_dir_fd=parent)
            else:
                os.link(
                    name,
                    SHARED_PROBE_NAME,
                    src_dir_fd=parent,
                    dst_dir_fd=parent,
                    follow_symlinks=False,
                )
                os.unlink(name, dir_fd=parent)
            os.fsync(parent)
            if read_shared_probe_token(directory) != (transaction, token):
                raise ActivationError("Shared probe token publication not verified")
        finally:
            try:
                os.unlink(name, dir_fd=parent)
            except FileNotFoundError:
                pass
    return token


def read_shared_probe_token(directory: Path) -> tuple[str, str]:
    try:
        with _directory(directory, socket_parent=True) as parent:
            fd = os.open(
                SHARED_PROBE_NAME,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=parent,
            )
            with os.fdopen(fd, "rb") as stream:
                before = _check_file(stream.fileno())
                if not 0 < before.st_size <= 4096:
                    raise ActivationError("invalid Shared probe token size")
                raw = stream.read(4097)
                after = _check_file(stream.fileno())
                named = os.stat(SHARED_PROBE_NAME, dir_fd=parent, follow_symlinks=False)
                if (
                    len(raw) != before.st_size
                    or before.st_mtime_ns != after.st_mtime_ns
                    or before.st_ctime_ns != after.st_ctime_ns
                    or (after.st_dev, after.st_ino) != (named.st_dev, named.st_ino)
                ):
                    raise ActivationError("Shared probe token changed")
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
    except (OSError, ValueError, TypeError):
        raise ActivationError("Shared probe token unavailable or invalid") from None


def remove_shared_probe_token(directory: Path) -> None:
    with _directory(directory, socket_parent=True) as parent:
        try:
            os.unlink(SHARED_PROBE_NAME, dir_fd=parent)
        except FileNotFoundError:
            return
        os.fsync(parent)


def _shared_marker_or_legacy(directory: Path) -> SharedCommitRecord | None:
    try:
        return read_shared_commit(directory)
    except ActivationError:
        if _shared_commit_required(directory) or _shared_commit_exists(directory):
            raise
        return None


def require_shared_topology(
    commit_directory: Path,
    core_id: str,
    owner_revision: str,
) -> SharedCommitRecord | None:
    """Check the owner generation and membership, independent of local Core edits."""
    record = _shared_marker_or_legacy(commit_directory)
    if record is not None and (
        record.phase != "committed"
        or record.owner_revision != owner_revision
        or core_id not in record.core_ids
    ):
        raise ActivationError("Shared topology is not committed")
    return record


def require_shared_probe_admission(
    commit_directory: Path,
    core_directory: Path,
    core_id: str,
    owner_revision: str,
    core_revision: str,
    token: str,
) -> None:
    record = _shared_marker_or_legacy(commit_directory)
    core = require_activation(core_directory, core_revision)
    if core.phase != "authorized":
        raise ActivationError("Shared readiness Core is not authorized")
    if record is not None and record.phase == "pending":
        if (
            record.owner_revision != owner_revision
            or core_id not in record.core_ids
            or core.transaction != record.transaction
        ):
            raise ActivationError("Shared readiness transaction differs")
        token_directory = commit_directory
    else:
        # Core-only restart must leave the committed Owner and peer Cores intact.
        topology = require_shared_topology(commit_directory, core_id, owner_revision)
        if topology != record:
            raise ActivationError("Shared topology changed")
        token_directory = core_directory
    probe_transaction, expected_token = read_shared_probe_token(token_directory)
    if (
        probe_transaction != core.transaction
        or not secrets.compare_digest(token, expected_token)
        or _shared_marker_or_legacy(commit_directory) != record
        or require_activation(core_directory, core_revision) != core
    ):
        raise ActivationError("Shared readiness probe is not authorized")


def require_shared_commit_admission(
    commit_directory: Path,
    core_directory: Path,
    core_id: str,
    owner_revision: str,
    core_revision: str,
) -> SharedCommitRecord | None:
    """Ordinary admission requires a committed topology and exact applied Core."""
    topology = require_shared_topology(commit_directory, core_id, owner_revision)
    core = read_record(core_directory)
    # The loaded Core revision includes the Owner generation. A Core-only
    # transaction may advance its local revision without rewriting the Owner.
    if (
        core.phase != "applied"
        or core.revision != core_revision
        or require_shared_topology(commit_directory, core_id, owner_revision) != topology
        or read_record(core_directory) != core
    ):
        raise ActivationError("Shared Core revision is not applied")
    return topology


def require_shared_owner_commit_admission(
    commit_directory: Path,
    owner_directory: Path,
    owner_revision: str,
) -> SharedCommitRecord | None:
    owner = read_record(owner_directory)
    try:
        record = read_shared_commit(commit_directory)
    except ActivationError:
        if _shared_commit_required(commit_directory) or _shared_commit_exists(commit_directory):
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
        or read_shared_commit(commit_directory) != record
        or read_record(owner_directory) != owner
    ):
        raise ActivationError("Shared owner topology is not committed")
    return record


def _check_file(fd: int) -> os.stat_result:
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
    ):
        raise ActivationError("unsafe private activation artifact")
    return info


def _read(parent: int) -> ActivationRecord:
    fd = os.open(
        GATE_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent
    )
    with os.fdopen(fd, "rb") as stream:
        before = _check_file(stream.fileno())
        if not 0 < before.st_size <= 4096:
            raise ActivationError("invalid activation record size")
        raw = stream.read(4097)
        after = _check_file(stream.fileno())
        named = os.stat(GATE_NAME, dir_fd=parent, follow_symlinks=False)
        if (
            len(raw) != before.st_size
            or before.st_mtime_ns != after.st_mtime_ns
            or before.st_ctime_ns != after.st_ctime_ns
            or (after.st_dev, after.st_ino) != (named.st_dev, named.st_ino)
        ):
            raise ActivationError("activation record changed during read")
    doc = json.loads(raw)
    if not isinstance(doc, dict) or set(doc) != {"schema", "phase", "revision", "transaction"}:
        raise ActivationError("invalid activation record")
    if type(doc["schema"]) is not int or doc["schema"] != 1:
        raise ActivationError("unsupported activation record")
    return ActivationRecord(doc["phase"], doc["revision"], doc["transaction"])


def read_record(directory: Path) -> ActivationRecord:
    try:
        with _directory(directory) as parent:
            return _read(parent)
    except (OSError, ValueError, TypeError):
        raise ActivationError("private activation record unavailable or invalid") from None


def lock_active(directory: Path, *, admission: bool = False) -> bool:
    """Read-only native probe; never create a lock or revive interrupted authority."""
    name = _ADMISSION_NAME if admission else _LOCK_NAME
    try:
        with _directory(directory) as parent:
            fd = os.open(
                name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=parent,
            )
            try:
                _check_file(fd)
                try:
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
                return False
            finally:
                os.close(fd)
    except (OSError, ValueError):
        return False


def require_activation(directory: Path, revision: str) -> ActivationRecord:
    record = read_record(directory)
    if record.phase not in {"authorized", "applied"} or record.revision != revision:
        raise ActivationError("Core policy generation is not authorized")
    if record.phase == "authorized" and (
        not lock_active(directory, admission=True) or read_record(directory) != record
    ):
        raise ActivationError("interrupted activation is not authorized")
    return record


@contextmanager
def hold_activation(
    directory: Path, *, _lock_name: str = _LOCK_NAME, _create: bool = True
) -> Iterator[Callable[[ActivationRecord], None]]:
    """Serialize cooperating managers; keep the lock inode, never unlink it."""
    with _directory(directory) as parent:
        fd = os.open(
            _lock_name,
            os.O_RDWR
            | (os.O_CREAT if _create else 0)
            | os.O_NOFOLLOW
            | os.O_NONBLOCK
            | os.O_CLOEXEC,
            0o600,
            dir_fd=parent,
        )
        leases = ExitStack()
        try:
            _check_file(fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ActivationBusy("instance activation is busy") from None

            def write(record: ActivationRecord) -> None:
                if _lock_name != _LOCK_NAME:
                    raise ActivationError("admission lease cannot publish")
                if record.phase == "authorized":
                    previous = _read(parent)
                    if previous != ActivationRecord("blocked", record.revision, record.transaction):
                        raise ActivationError("activation must be blocked before authorization")
                    leases.enter_context(hold_activation(directory, _lock_name=_ADMISSION_NAME))
                # Check an existing artifact before replacing it, never follow it.
                replace_existing = False
                try:
                    existing = os.open(
                        GATE_NAME,
                        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                        dir_fd=parent,
                    )
                except FileNotFoundError:
                    pass
                else:
                    try:
                        _check_file(existing)
                    finally:
                        os.close(existing)
                    replace_existing = True
                name = ".activation-" + secrets.token_hex(16)
                temp = os.open(
                    name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=parent,
                )
                try:
                    with os.fdopen(temp, "wb") as stream:
                        _check_file(stream.fileno())
                        stream.write(
                            json.dumps(
                                {
                                    "schema": 1,
                                    "phase": record.phase,
                                    "revision": record.revision,
                                    "transaction": record.transaction,
                                },
                                sort_keys=True,
                                separators=(",", ":"),
                            ).encode("utf-8")
                        )
                        stream.flush()
                        os.fsync(stream.fileno())
                    if replace_existing:
                        os.replace(name, GATE_NAME, src_dir_fd=parent, dst_dir_fd=parent)
                    else:
                        os.link(
                            name,
                            GATE_NAME,
                            src_dir_fd=parent,
                            dst_dir_fd=parent,
                            follow_symlinks=False,
                        )
                        os.unlink(name, dir_fd=parent)
                    os.fsync(parent)
                    if _read(parent) != record:
                        raise ActivationError("activation publication not verified")
                finally:
                    try:
                        os.unlink(name, dir_fd=parent)
                    except FileNotFoundError:
                        pass

            yield write
        finally:
            leases.close()
            os.close(fd)


@dataclass(frozen=True)
class ActivationResult:
    revision: str
    configuration_changed: bool


def apply_activation(
    directory: Path,
    *,
    capture: Callable[[], object],
    revision_of: Callable[[object], str],
    stop: Callable[[], None],
    publish: Callable[[object], None],
    start: Callable[[], None],
    verify: Callable[[str], bool],
    unchanged_owner_directory: Path | None = None,
    shared_probe: bool = False,
) -> ActivationResult:
    """Local manager transaction. Callbacks must address only the pinned instance.

    Capture is read-only. Stop must prove quiescence, publish must finish the
    complete derived generation, and verify must include native identity and
    authenticated MCP. No rollback to older authority is attempted.
    """
    with hold_activation(directory) as write, ExitStack() as locks:
        if unchanged_owner_directory is not None:
            if unchanged_owner_directory == directory:
                raise ActivationError("owner and Core journals must be distinct")
            # Same lock order as apply_owned_activation; no owner journal writes.
            locks.enter_context(hold_activation(unchanged_owner_directory))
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
                write_shared_probe_token(directory, transaction)
            write(ActivationRecord("authorized", revision, transaction))
            start()
            if not verify(revision):
                raise ActivationFailed("new Core readiness or generation is unverified")
            if shared_probe:
                remove_shared_probe_token(directory)
            write(ActivationRecord("applied", revision, transaction))
        except Exception as exc:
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
                    remove_shared_probe_token(directory)
                except Exception:  # noqa: BLE001 - failed journal still fences admission
                    pass
            if not journal_safe or not stopped:
                raise ActivationFailed("activation failed; recovery is unverified") from None
            if isinstance(exc, (ActivationChanged, ActivationFailed)):
                raise
            raise ActivationFailed("activation failed; Core stopped") from None

        # A later edit does not make the observed generation false. Do not
        # claim success for the newer disk policy; it has not been applied.
        try:
            changed = capture() != candidate
        except Exception:  # noqa: BLE001 - invalid/newer edit is still unapplied
            changed = True
        return ActivationResult(revision, changed)


def apply_owned_activation(
    core_directory: Path,
    owner_directory: Path,
    *,
    capture: Callable[[], object],
    revisions_of: Callable[[object], tuple[str, str]],
    stop_core: Callable[[], None],
    stop_owner: Callable[[], None],
    publish: Callable[[object, str], None],
    start_owner: Callable[[], None],
    verify_owner: Callable[[str], bool],
    start_core: Callable[[], None],
    verify_core: Callable[[str], bool],
) -> ActivationResult:
    """Coordinate one owned pair, using the existing local activation journals.

    Lock order is Core then owner. Capture must validate topology and exact
    administrator input without touching generated artifacts; stop callbacks
    must prove native quiescence. The caller must hold any additional writer
    inventory locks and use pinned installed service identities. Shared
    owners must never enter this operation. No old-authority rollback.

    Commit owner first: an interrupted final Core commit cannot leave an
    applied Core depending on an uncommitted owner. Both components are
    verified before either commit; the Core remains fenced if interrupted.
    """
    if core_directory == owner_directory:
        raise ActivationError("owned pair requires independent journals")
    with hold_activation(core_directory) as write_core:
        with hold_activation(owner_directory) as write_owner:
            candidate = capture()
            core_revision, owner_revision = revisions_of(candidate)
            transaction = secrets.token_hex(16)
            core_block = ActivationRecord("blocked", core_revision, transaction)
            owner_block = ActivationRecord("blocked", owner_revision, transaction)
            # Begin failure handling before the first write: even a failed
            # atomic replace/fsync can have published a new journal.
            try:
                write_core(core_block)
                write_owner(owner_block)
                stop_core()
                stop_owner()
                if capture() != candidate:
                    raise ActivationChanged("configuration changed before publication")
                publish(candidate, transaction)
                if capture() != candidate:
                    raise ActivationChanged("configuration changed during publication")
                write_owner(ActivationRecord("authorized", owner_revision, transaction))
                start_owner()
                if not verify_owner(owner_revision):
                    raise ActivationFailed("owned Bridge readiness is unverified")
                write_core(ActivationRecord("authorized", core_revision, transaction))
                start_core()
                if not verify_core(core_revision) or not verify_owner(owner_revision):
                    raise ActivationFailed("owned pair readiness is unverified")
                write_owner(ActivationRecord("applied", owner_revision, transaction))
                write_core(ActivationRecord("applied", core_revision, transaction))
            except Exception as exc:
                safe = True
                # Fence both before attempting either stop; always attempt
                # every safeguard, even when a different safeguard fails.
                for write, revision in ((write_core, core_revision), (write_owner, owner_revision)):
                    try:
                        write(ActivationRecord("failed", revision, transaction))
                    except Exception:  # noqa: BLE001
                        safe = False
                for stop in (stop_core, stop_owner):
                    try:
                        stop()
                    except Exception:  # noqa: BLE001
                        safe = False
                if not safe:
                    raise ActivationFailed(
                        "owned activation failed; recovery is unverified"
                    ) from None
                if isinstance(exc, (ActivationChanged, ActivationFailed)):
                    raise
                raise ActivationFailed("owned activation failed; pair stopped") from None
            try:
                changed = capture() != candidate
            except Exception:  # noqa: BLE001
                changed = True
            return ActivationResult(core_revision, changed)


def apply_shared_activation(
    core_directories: dict[str, Path],
    owner_directory: Path,
    *,
    commit_directory: Path,
    capture: Callable[[], object],
    revisions_of: Callable[[object], tuple[dict[str, str], str]],
    stop_core: Callable[[str], None],
    stop_owner: Callable[[], None],
    publish: Callable[[object, str], None],
    start_owner: Callable[[], None],
    verify_owner: Callable[[str], bool],
    start_core: Callable[[str], None],
    verify_core: Callable[[str, str], bool],
) -> dict[str, ActivationResult]:
    """One local Shared owner transaction across its complete affected Core set.

    The owner coordinator must independently authenticate the entire topology,
    exact admin input and native process/lease evidence. This primitive never
    discovers services or grants authority from a Core request. Acquire Core
    locks in stable order before the owner, matching Core-only lock ordering.
    All failed or partially published generations remain fenced.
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
            core_id: stack.enter_context(hold_activation(core_directories[core_id]))
            for core_id in ids
        }
        write_owner = stack.enter_context(hold_activation(owner_directory))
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
        # The shared marker directory is already mounted read-only into every
        # attached Linux Core. The one-way sentinel preserves v0.27 compatibility
        # until the first coordinated transaction, then makes a missing marker
        # fail closed.
        sentinel_created = ensure_shared_commit_required(commit_directory)
        try:
            write_shared_probe_token(commit_directory, transaction)
            write_shared_commit(
                commit_directory,
                SharedCommitRecord("pending", owner_revision, ids, transaction),
            )
        except Exception:
            try:
                remove_shared_probe_token(commit_directory)
            except Exception:
                pass
            if sentinel_created:
                try:
                    if not _shared_commit_exists(commit_directory):
                        remove_shared_commit_required(commit_directory)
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
                writers[core_id](
                    ActivationRecord("authorized", core_revisions[core_id], transaction)
                )
                start_core(core_id)
                if not verify_core(core_id, core_revisions[core_id]):
                    raise ActivationFailed("Shared Core readiness is unverified")
            if not verify_owner(owner_revision) or not all(
                verify_core(core_id, core_revisions[core_id]) for core_id in ids
            ):
                raise ActivationFailed("Shared final readiness is unverified")
            if capture() != candidate:
                raise ActivationChanged("Shared configuration changed before commit")
            write_owner(ActivationRecord("applied", owner_revision, transaction))
            for core_id in ids:
                writers[core_id](ActivationRecord("applied", core_revisions[core_id], transaction))
            # This atomic publication is the Shared topology commit point.
            write_shared_commit(
                commit_directory,
                SharedCommitRecord("committed", owner_revision, ids, transaction),
            )
            remove_shared_probe_token(commit_directory)
        except Exception as exc:
            safe = True
            for write, revision in (
                *((writers[i], core_revisions[i]) for i in ids),
                (write_owner, owner_revision),
            ):
                try:
                    write(ActivationRecord("failed", revision, transaction))
                except Exception:  # noqa: BLE001 - preserve uncertain recovery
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
                )
            except Exception:  # noqa: BLE001 - pending remains a safe refusal if publication fails
                safe = False
            try:
                remove_shared_probe_token(commit_directory)
            except Exception:  # noqa: BLE001 - failed/pending marker still refuses
                pass
            if not safe:
                raise ActivationFailed("Shared activation failed; recovery unverified") from None
            if isinstance(exc, (ActivationChanged, ActivationFailed)):
                raise
            raise ActivationFailed("Shared activation failed; topology stopped") from None
        try:
            changed = capture() != candidate
        except Exception:  # noqa: BLE001
            changed = True
        return {i: ActivationResult(core_revisions[i], changed) for i in ids}
