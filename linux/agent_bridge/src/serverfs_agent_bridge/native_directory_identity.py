"""Linux native directory identity: opened directory + statx birth timestamp."""

from __future__ import annotations

import ctypes
import os
import stat
from pathlib import Path

from .errors import BridgeError


class _Timestamp(ctypes.Structure):
    _fields_ = [
        ("seconds", ctypes.c_int64),
        ("nanoseconds", ctypes.c_uint32),
        ("reserved", ctypes.c_int32),
    ]


class _Statx(ctypes.Structure):
    # Linux UAPI struct statx, fixed 256-byte ABI. Only mask and btime are
    # consumed; fstat supplies the device, inode and type from the same fd.
    _fields_ = [
        ("mask", ctypes.c_uint32),
        ("before_btime", ctypes.c_ubyte * 76),
        ("btime", _Timestamp),
        ("remaining", ctypes.c_ubyte * 160),
    ]


_AT_EMPTY_PATH = 0x1000
_STATX_BTIME = 0x800


def directory_identity(path: Path) -> tuple[int, int, str]:
    """Stable local object identity, or a redacted fail-closed refusal."""
    try:
        if path.resolve(strict=True) != path:
            raise ValueError("noncanonical directory")
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            info = os.fstat(fd)
            if not stat.S_ISDIR(info.st_mode) or not info.st_ino:
                raise ValueError("not an identifiable directory")
            statx = ctypes.CDLL(None, use_errno=True).statx
            statx.argtypes = [
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_int,
                ctypes.c_uint,
                ctypes.POINTER(_Statx),
            ]
            statx.restype = ctypes.c_int
            result = _Statx()
            if (
                ctypes.sizeof(_Statx) != 256
                or _Statx.btime.offset != 80
                or statx(fd, b"", _AT_EMPTY_PATH, _STATX_BTIME, ctypes.byref(result)) != 0
                or not result.mask & _STATX_BTIME
                or not 0 <= result.btime.nanoseconds < 1_000_000_000
            ):
                raise ValueError("birth identity unavailable")
            observed = path.stat(follow_symlinks=False)
            if (
                path.resolve(strict=True) != path
                or not stat.S_ISDIR(observed.st_mode)
                or (observed.st_dev, observed.st_ino) != (info.st_dev, info.st_ino)
            ):
                raise ValueError("directory changed during measurement")
            return info.st_dev, info.st_ino, f"{result.btime.seconds}:{result.btime.nanoseconds}"
        finally:
            os.close(fd)
    except (OSError, ValueError, RuntimeError, AttributeError) as exc:
        raise BridgeError("CORE_NOT_AUTHORIZED", "Core directory identity is unavailable") from exc
