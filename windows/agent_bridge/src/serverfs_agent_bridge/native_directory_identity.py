"""Windows native directory identity using Win32 file identity from Python stat."""

from __future__ import annotations

import stat
from pathlib import Path

from .errors import BridgeError


def directory_identity(path: Path) -> tuple[int, int, str]:
    """Stable volume/file identity and creation time, with reparse-point refusal.

    Python 3.12 provides the Windows volume serial, file index and creation
    timestamp; do not use st_ctime (Windows semantics are changing).
    """
    try:
        if path.resolve(strict=True) != path:
            raise ValueError("noncanonical directory")
        info = path.stat(follow_symlinks=False)
        observed = path.stat(follow_symlinks=False)
        for item in (info, observed):
            if (
                not stat.S_ISDIR(item.st_mode)
                or item.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or not item.st_ino
                or item.st_birthtime_ns <= 0
            ):
                raise ValueError("not an identifiable directory")
        identity = (info.st_dev, info.st_ino, info.st_birthtime_ns)
        if path.resolve(strict=True) != path or identity != (
            observed.st_dev,
            observed.st_ino,
            observed.st_birthtime_ns,
        ):
            raise ValueError("directory changed during measurement")
        return identity[0], identity[1], str(identity[2])
    except (OSError, ValueError, RuntimeError, AttributeError) as exc:
        raise BridgeError("CORE_NOT_AUTHORIZED", "Core directory identity is unavailable") from exc
