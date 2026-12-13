"""Managed Linux Owner startup fence; no recovery authority or mutation entry.

A future recovery coordinator must hold this same fence from verification
through durable consumption and re-blocking. The startup path only records
an attempted invocation and invalidates a prior stop receipt; it never
authorizes a generation, proves native stop, or changes grants.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
from contextlib import contextmanager
from pathlib import Path

from .managed_owner_gate import _directory, _pairs, _private_file, _read_private_artifact
from .managed_owner_state import _create_at, _require_current_directory

LOCK = "start-fence.lock"
GENERATION = "start-generation.json"
RECEIPT = "recovery-stop.json"
OWNER_STOP_PROOF = "owner-stop-proof.json"


def _exists(parent: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _check_lock(parent: int, fd: int) -> None:
    opened = _private_file(fd)
    named = os.stat(LOCK, dir_fd=parent, follow_symlinks=False)
    if (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino):
        raise ValueError("owner start fence changed")


@contextmanager
def hold_start_fence(directory: Path, *, initialize: bool = False):
    """Separate from activation/admission locks; never unlink its lock inode."""
    with _directory(directory) as parent:
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        try:
            fd = os.open(LOCK, flags, dir_fd=parent)
        except FileNotFoundError:
            if (
                not initialize
                or _exists(parent, GENERATION)
                or _exists(parent, RECEIPT)
                or _exists(parent, OWNER_STOP_PROOF)
            ):
                raise ValueError("owner start fence missing") from None
            try:
                fd = os.open(LOCK, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
            except FileExistsError:
                fd = os.open(LOCK, flags, dir_fd=parent)
        try:
            _check_lock(parent, fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("owner start fence busy") from None
            _check_lock(parent, fd)
            _require_current_directory(directory, parent)
            # Persist a newly created lock before publishing any record.
            os.fsync(parent)
            yield parent
            _check_lock(parent, fd)
            _require_current_directory(directory, parent)
        finally:
            os.close(fd)


def read_start_generation(parent: int) -> dict:
    """Read an exact, bounded private record; caller holds the start fence."""
    record = json.loads(_read_private_artifact(parent, GENERATION, 4096), object_pairs_hook=_pairs)
    if (
        not isinstance(record, dict)
        or set(record) != {"schema", "token", "boot_id", "pid", "start_ticks"}
        or type(record["schema"]) is not int
        or record["schema"] != 1
        or not isinstance(record["token"], str)
        or not re.fullmatch(r"[0-9a-f]{32}", record["token"])
        or not isinstance(record["boot_id"], str)
        or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", record["boot_id"])
        or type(record["pid"]) is not int
        or record["pid"] <= 1
        or not isinstance(record["start_ticks"], str)
        or not re.fullmatch(r"[0-9]{1,24}", record["start_ticks"])
    ):
        raise ValueError("invalid owner start generation")
    return record


def _current_generation() -> dict:
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    # comm can contain spaces and closing parentheses; use the final delimiter.
    fields = Path("/proc/self/stat").read_text(encoding="ascii").rpartition(") ")[2].split()
    if (
        not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", boot_id)
        or len(fields) <= 19
        or not re.fullmatch(r"[0-9]{1,24}", fields[19])
        or os.getpid() <= 1
    ):
        raise ValueError("owner start process identity unavailable")
    return {
        "schema": 1,
        "token": secrets.token_hex(16),
        "boot_id": boot_id,
        "pid": os.getpid(),
        "start_ticks": fields[19],
    }


def advance_start_generation(parent: int) -> None:
    """Advance before admission; failure must prevent startup.

    Publish the new identity before unlinking the receipt. A failure between
    those operations leaves the previous receipt stale, not reusable.
    """
    try:
        previous = read_start_generation(parent)
    except FileNotFoundError:
        if any(_exists(parent, name) for name in (RECEIPT, OWNER_STOP_PROOF)):
            raise ValueError("owner stop receipt has no start generation") from None
        previous = None
    if any(_exists(parent, name) for name in (RECEIPT, OWNER_STOP_PROOF)):
        for name in (RECEIPT, OWNER_STOP_PROOF):
            if _exists(parent, name):
                fd = os.open(
                    name,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                    dir_fd=parent,
                )
                try:
                    _private_file(fd)
                finally:
                    os.close(fd)
    record = _current_generation()
    if previous is not None and record["token"] == previous["token"]:
        raise ValueError("owner start generation repeated")
    temporary = ".start-generation-" + secrets.token_hex(16)
    try:
        _create_at(parent, temporary, record, mode=0o600)
        os.replace(temporary, GENERATION, src_dir_fd=parent, dst_dir_fd=parent)
        os.fsync(parent)
        if read_start_generation(parent) != record:
            raise ValueError("owner start generation publication unverified")
        for name in (RECEIPT, OWNER_STOP_PROOF):
            try:
                os.unlink(name, dir_fd=parent)
            except FileNotFoundError:
                pass
        os.fsync(parent)
        if any(_exists(parent, name) for name in (RECEIPT, OWNER_STOP_PROOF)):
            raise ValueError("owner stop evidence invalidation unverified")
    finally:
        try:
            os.unlink(temporary, dir_fd=parent)
        except FileNotFoundError:
            pass
