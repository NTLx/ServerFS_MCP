"""Read-only macOS Bridge side of the local managed activation journal.

The host owner manager writes the existing managed_activation journal in
the private Bridge state directory. The Bridge never acquires a manager
lock for writing, repairs a journal, or grants itself startup permission.
"""

from __future__ import annotations

import ctypes
import errno
import fcntl
import hashlib
import hmac
import json
import os
import re
import stat
import sys
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from pathlib import Path


def generation_revision(generation: str) -> str:
    if not isinstance(generation, str) or not re.fullmatch(r"[0-9a-f]{32}", generation):
        raise ValueError("invalid owner generation")
    return hashlib.sha256(b"serverfs-owner-generation-v1\0" + bytes.fromhex(generation)).hexdigest()


def _check_darwin_acl(fd: int) -> None:
    """Refuse extra ACL grants; mode bits alone do not bound Darwin ACLs.

    Apple's Libc sys/acl.h, posix1e/acl_file.c and gen/filesec.c define
    ACL_TYPE_EXTENDED, deny tags and ENOENT for an absent FILESEC_ACL.
    Existing deny-only ACLs (e.g. a home directory's delete denial) are safe.
    Unknown retrieval failures are never treated as absence.
    """
    if sys.platform != "darwin":
        raise ValueError("native Darwin ACL verification required")
    libc = ctypes.CDLL(None, use_errno=True)
    get_acl = libc.acl_get_fd_np
    get_acl.argtypes = [ctypes.c_int, ctypes.c_int]
    get_acl.restype = ctypes.c_void_p
    free_acl = libc.acl_free
    free_acl.argtypes = [ctypes.c_void_p]
    free_acl.restype = ctypes.c_int
    get_entry = libc.acl_get_entry
    get_entry.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
    get_entry.restype = ctypes.c_int
    get_tag = libc.acl_get_tag_type
    get_tag.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
    get_tag.restype = ctypes.c_int

    ctypes.set_errno(0)
    acl = get_acl(fd, 0x100)  # ACL_TYPE_EXTENDED
    if not acl:
        if ctypes.get_errno() == errno.ENOENT:
            return
        raise ValueError("Darwin ACL verification unavailable")
    if acl == ctypes.c_void_p(-1).value:
        raise ValueError("unexpected Darwin ACL representation")
    try:
        selector = 0  # ACL_FIRST_ENTRY
        for _ in range(129):  # ACL_MAX_ENTRIES (128) plus end check
            entry = ctypes.c_void_p()
            ctypes.set_errno(0)
            result = get_entry(acl, selector, ctypes.byref(entry))
            if result == -1 and ctypes.get_errno() == errno.EINVAL:
                return
            if result != 0 or not entry.value:
                raise ValueError("Darwin ACL verification unavailable")
            tag = ctypes.c_int()
            if get_tag(entry, ctypes.byref(tag)) != 0 or tag.value != 2:
                raise ValueError("extra ACL grants on private policy path")
            selector = -1  # ACL_NEXT_ENTRY
        raise ValueError("Darwin ACL exceeds supported entry count")
    finally:
        free_acl(acl)


@contextmanager
def _directory(path: Path):
    if not path.is_absolute() or ".." in path.parts or path == Path(path.anchor):
        raise ValueError("unsafe owner activation directory")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    with ExitStack() as stack:
        fd = os.open(path.anchor, flags)
        stack.callback(os.close, fd)
        _check_darwin_acl(fd)
        for index, part in enumerate(path.parts[1:]):
            fd = os.open(part, flags, dir_fd=fd)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            _check_darwin_acl(fd)
            sticky_root = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
            if info.st_uid not in (0, os.getuid()) or (info.st_mode & 0o022 and not sticky_root):
                raise ValueError("unsafe owner activation directory")
            if index == len(path.parts) - 2 and (
                info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700
            ):
                raise ValueError("unsafe owner activation directory")
        yield fd


def _private_file(fd: int) -> os.stat_result:
    info = os.fstat(fd)
    _check_darwin_acl(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
    ):
        raise ValueError("unsafe owner activation artifact")
    return info


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("invalid owner activation record")
        result[key] = value
    return result


def _read(parent: int) -> tuple[str, str, str]:
    fd = os.open(
        "activation.json",
        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
        dir_fd=parent,
    )
    with os.fdopen(fd, "rb") as stream:
        before = _private_file(stream.fileno())
        if not 0 < before.st_size <= 4096:
            raise ValueError("invalid owner activation record")
        raw = stream.read(4097)
        after = _private_file(stream.fileno())
        named = os.stat("activation.json", dir_fd=parent, follow_symlinks=False)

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
            raise ValueError("owner activation record changed")
    record = json.loads(raw, object_pairs_hook=_pairs)
    if (
        not isinstance(record, dict)
        or set(record) != {"schema", "phase", "revision", "transaction"}
        or type(record["schema"]) is not int
        or record["schema"] != 1
        or not isinstance(record["phase"], str)
        or record["phase"] not in {"blocked", "authorized", "applied", "failed"}
        or not isinstance(record["revision"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", record["revision"])
        or not isinstance(record["transaction"], str)
        or not re.fullmatch(r"[0-9a-f]{32}", record["transaction"])
    ):
        raise ValueError("invalid owner activation record")
    return record["phase"], record["revision"], record["transaction"]


def _admission_active(parent: int) -> bool:
    fd = os.open(
        "admission.lock",
        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
        dir_fd=parent,
    )
    try:
        _private_file(fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    finally:
        os.close(fd)


def _owner_record(directory: Path, revision: str):
    with _directory(directory) as parent:
        record = _read(parent)
        phase, observed, transaction = record
        if observed != revision or phase not in {"authorized", "applied"}:
            raise ValueError("owner generation is not authorized")
        if phase == "authorized" and (not _admission_active(parent) or _read(parent) != record):
            raise ValueError("interrupted owner activation is not authorized")
        info = os.fstat(parent)
        return record, (info.st_dev, info.st_ino)


def _admitted(directory: Path, revision: str) -> tuple[str, tuple[int, int]]:
    record, identity = _owner_record(directory, revision)
    return record[2], identity


def _read_private_artifact(parent: int, name: str, maximum: int) -> bytes:
    fd = os.open(
        name,
        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
        dir_fd=parent,
    )
    with os.fdopen(fd, "rb") as stream:
        before = _private_file(stream.fileno())
        if not 0 < before.st_size <= maximum:
            raise ValueError("invalid Shared commit artifact")
        raw = stream.read(maximum + 1)
        after = _private_file(stream.fileno())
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
            or len(raw) > maximum
            or stamp(before) != stamp(after)
            or stamp(after) != stamp(named)
        ):
            raise ValueError("Shared commit artifact changed")
        return raw


def _shared_commit_record(directory: Path):
    with _directory(directory) as parent:
        try:
            os.stat("shared-commit.required", dir_fd=parent, follow_symlinks=False)
            sentinel_exists = True
        except FileNotFoundError:
            sentinel_exists = False
        try:
            os.stat("shared-commit.json", dir_fd=parent, follow_symlinks=False)
            marker_exists = True
        except FileNotFoundError:
            marker_exists = False
        if not sentinel_exists and not marker_exists:
            return None
        if not sentinel_exists or not marker_exists:
            raise ValueError("Shared commit fence is incomplete")
        if _read_private_artifact(parent, "shared-commit.required", 16) != b"1":
            raise ValueError("invalid Shared commit requirement")
        raw = _read_private_artifact(parent, "shared-commit.json", 16_384)
    record = json.loads(raw, object_pairs_hook=_pairs)
    if (
        not isinstance(record, dict)
        or set(record) != {"schema", "phase", "owner_revision", "core_ids", "transaction"}
        or type(record["schema"]) is not int
        or record["schema"] != 1
        or record["phase"] not in {"pending", "committed", "failed"}
        or not isinstance(record["owner_revision"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", record["owner_revision"])
        or not isinstance(record["core_ids"], list)
        or not 1 <= len(record["core_ids"]) <= 32
        or any(
            not isinstance(core_id, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", core_id)
            for core_id in record["core_ids"]
        )
        or record["core_ids"] != sorted(set(record["core_ids"]))
        or not isinstance(record["transaction"], str)
        or not re.fullmatch(r"[0-9a-f]{32}", record["transaction"])
    ):
        raise ValueError("invalid Shared commit record")
    return (
        record["phase"],
        record["owner_revision"],
        tuple(record["core_ids"]),
        record["transaction"],
    )


def _shared_probe_token(directory: Path) -> tuple[str, str]:
    with _directory(directory) as parent:
        raw = _read_private_artifact(parent, "shared-probe.json", 4096)
    document = json.loads(raw, object_pairs_hook=_pairs)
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
        raise ValueError("invalid Shared readiness token")
    return document["transaction"], document["token"]


def owner_admission(
    directory: Path,
    generation: str | None,
    *,
    shared_commit_directory: Path | None = None,
) -> Callable[..., bool] | None:
    """Fence ordinary RPCs until commit; allow only a transaction-bound ping."""
    if generation is None:
        # Legacy startup can precede creation of the state directory. Any
        # retained managed marker still fences generation-less admission.
        markers = [directory / "activation.json"]
        if shared_commit_directory is not None:
            markers.extend(
                shared_commit_directory / name
                for name in ("shared-commit.required", "shared-commit.json", "shared-probe.json")
            )
        for marker in markers:
            try:
                marker.lstat()
            except FileNotFoundError:
                continue
            raise ValueError("managed owner requires a generation")
        return None
    try:
        revision = generation_revision(generation)
        initial_record, initial_identity = _owner_record(directory, revision)
        expected = (initial_record[2], initial_identity)
    except (OSError, ValueError, TypeError):
        raise ValueError("owner activation is not authorized") from None

    def current(*, allow_pending: bool = False, probe: tuple[str, str] | None = None) -> bool:
        try:
            observed_record, observed_identity = _owner_record(directory, revision)
            if (observed_record[2], observed_identity) != expected:
                return False
            if shared_commit_directory is None:
                return probe is None
            marker = _shared_commit_record(shared_commit_directory)
            if marker is None:
                return probe is None
            if marker[1] != revision or marker[3] != observed_record[2]:
                return False
            if marker[0] == "committed":
                return (
                    probe is None
                    and observed_record[0] == "applied"
                    and _shared_commit_record(shared_commit_directory) == marker
                    and _owner_record(directory, revision) == (observed_record, observed_identity)
                )
            if marker[0] != "pending" or observed_record[0] != "authorized":
                return False
            probe_transaction, expected_token = _shared_probe_token(shared_commit_directory)
            if probe_transaction != marker[3]:
                return False
            if allow_pending:
                if probe is not None:
                    return False
            else:
                if probe is None:
                    return False
                core_id, supplied_token = probe
                if (
                    core_id not in marker[2]
                    or not isinstance(supplied_token, str)
                    or not re.fullmatch(r"[0-9a-f]{64}", supplied_token)
                    or not hmac.compare_digest(supplied_token, expected_token)
                ):
                    return False
            return (
                _shared_commit_record(shared_commit_directory) == marker
                and _shared_probe_token(shared_commit_directory)
                == (probe_transaction, expected_token)
                and _owner_record(directory, revision) == (observed_record, observed_identity)
            )
        except (OSError, ValueError, TypeError):
            return False

    if not current(allow_pending=True):
        raise ValueError("owner activation is not authorized")
    return current
