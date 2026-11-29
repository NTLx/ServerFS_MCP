"""macOS native directory identity using the opened filesystem object."""

from __future__ import annotations

import math
import os
import stat
from pathlib import Path

from .errors import BridgeError


def directory_identity(path: Path) -> tuple[int, int, str]:
    """Stable local object identity, or a redacted fail-closed refusal."""
    try:
        if path.resolve(strict=True) != path:
            raise ValueError("noncanonical directory")
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            info = os.fstat(fd)
            birth = info.st_birthtime
            if not stat.S_ISDIR(info.st_mode) or not info.st_ino or not math.isfinite(birth):
                raise ValueError("not an identifiable directory")
            observed = path.stat(follow_symlinks=False)
            if (
                path.resolve(strict=True) != path
                or not stat.S_ISDIR(observed.st_mode)
                or (observed.st_dev, observed.st_ino, observed.st_birthtime)
                != (info.st_dev, info.st_ino, birth)
            ):
                raise ValueError("directory changed during measurement")
            return info.st_dev, info.st_ino, float(birth).hex()
        finally:
            os.close(fd)
    except (OSError, ValueError, RuntimeError, AttributeError) as exc:
        raise BridgeError("CORE_NOT_AUTHORIZED", "Core directory identity is unavailable") from exc
