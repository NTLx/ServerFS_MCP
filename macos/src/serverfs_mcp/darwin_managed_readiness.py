"""Local macOS managed Core policy receipt; never a lifecycle authority.

The stamp binds the loaded revision to a Darwin kernel process creation time.
Status must separately prove that launchd owns that same PID and HTTP listener.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import secrets
import sys
from pathlib import Path

from .managed_policy_input import PolicyInputError, _check_darwin_acl, _directory

_STAMP = "managed-core-loaded.json"


class _BSDInfo(ctypes.Structure):
    # Apple XNU bsd/sys/proc_info.h: struct proc_bsdinfo, MAXCOMLEN=16.
    _fields_ = [
        ("flags", ctypes.c_uint32),
        ("status", ctypes.c_uint32),
        ("xstatus", ctypes.c_uint32),
        ("pid", ctypes.c_uint32),
        ("ppid", ctypes.c_uint32),
        ("uid", ctypes.c_uint32),
        ("gid", ctypes.c_uint32),
        ("ruid", ctypes.c_uint32),
        ("rgid", ctypes.c_uint32),
        ("svuid", ctypes.c_uint32),
        ("svgid", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32),
        ("comm", ctypes.c_char * 16),
        ("name", ctypes.c_char * 32),
        ("nfiles", ctypes.c_uint32),
        ("pgid", ctypes.c_uint32),
        ("pjobc", ctypes.c_uint32),
        ("tdev", ctypes.c_uint32),
        ("tpgid", ctypes.c_uint32),
        ("nice", ctypes.c_int32),
        ("start_seconds", ctypes.c_uint64),
        ("start_microseconds", ctypes.c_uint64),
    ]


def process_birth(pid: int) -> tuple[int, int] | None:
    if sys.platform != "darwin" or type(pid) is not int or pid <= 0:
        return None
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    query = libproc.proc_pidinfo
    query.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint64,
        ctypes.c_void_p,
        ctypes.c_int,
    ]
    query.restype = ctypes.c_int
    info = _BSDInfo()
    size = ctypes.sizeof(info)
    if (
        query(pid, 3, 0, ctypes.byref(info), size) != size  # PROC_PIDTBSDINFO
        or info.pid != pid
        or info.uid != os.getuid()
        or info.start_seconds <= 0
        or info.start_microseconds >= 1_000_000
    ):
        return None
    return info.start_seconds, info.start_microseconds


def _valid_revision(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _read_stamp(root: Path) -> dict:
    import stat

    with _directory(root) as parent:
        fd = os.open(
            _STAMP, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent
        )
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            _check_darwin_acl(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_nlink != 1
                or not 0 < info.st_size <= 4096
            ):
                raise PolicyInputError("unsafe managed Core receipt")
            data = stream.read(4097)
            if len(data) != info.st_size:
                raise PolicyInputError("managed Core receipt changed")
        document = json.loads(data)
    if not isinstance(document, dict) or set(document) != {"schema", "pid", "birth", "revision"}:
        raise PolicyInputError("invalid managed Core receipt")
    if (
        type(document["schema"]) is not int
        or document["schema"] != 1
        or type(document["pid"]) is not int
        or not isinstance(document["birth"], list)
        or len(document["birth"]) != 2
        or any(type(value) is not int for value in document["birth"])
        or not _valid_revision(document["revision"])
    ):
        raise PolicyInputError("invalid managed Core receipt")
    return document


def publish(root: Path, revision: str) -> None:
    birth = process_birth(os.getpid())
    if birth is None or not _valid_revision(revision):
        raise PolicyInputError("managed Core identity is unverified")
    record = {"schema": 1, "pid": os.getpid(), "birth": birth, "revision": revision}
    data = json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf-8")
    with _directory(root) as parent:
        if (root / _STAMP).exists() or (root / _STAMP).is_symlink():
            _read_stamp(root)
        name = ".managed-core-" + secrets.token_hex(16)
        fd = os.open(
            name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent
        )
        try:
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                _check_darwin_acl(stream.fileno())
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, _STAMP, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            try:
                os.unlink(name, dir_fd=parent)
            except FileNotFoundError:
                pass


def effective_revision(root: Path, pid: int) -> str | None:
    """Only a matching live process may attest this receipt."""
    try:
        document = _read_stamp(root)
        birth = process_birth(pid)
        if birth is None or document["pid"] != pid or tuple(document["birth"]) != birth:
            return None
        return document["revision"]
    except (OSError, ValueError, TypeError):
        return None
