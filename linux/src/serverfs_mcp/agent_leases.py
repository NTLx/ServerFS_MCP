"""Linux Core reader of Bridge-owned writer leases and persistent recovery guards.

Core opens existing lease artifacts read-only and never creates them.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import stat
from collections.abc import Iterator
from pathlib import Path

from .errors import AgentLeaseError, WorkdirBusyError, WorkdirRecoveryRequiredError
from .lease_identity import (
    alias_lease_id,
    guard_artifact_name,
    lock_artifact_name,
    validate_lease_id,
)


@contextlib.contextmanager
def mutation_agent_lease(lock_dir: Path, lease_id: str, *, enabled: bool) -> Iterator[None]:
    """Take the same per-workdir exclusive lock used by workspace-write Agent tasks.

    When Agent Bridge integration is disabled this is a no-op, preserving the v0.2 mutation
    contract. When enabled, the artifact must already exist and is opened read-only; ServerFS never
    creates or modifies it.
    """
    if not enabled:
        yield
        return
    lease_id = validate_lease_id(lease_id)
    if not lock_dir.is_absolute():
        raise AgentLeaseError("shared Agent lock directory is invalid")

    hold = _flock_hold(lock_dir, lease_id)
    with hold:
        # A live workspace-write task holds both the lock and the persistent guard. Only an
        # available lock plus a remaining guard is recovery state, so the lock is taken first.
        _refuse_unrecovered_workdir(lock_dir, lease_id)
        yield


@contextlib.contextmanager
def _flock_hold(lock_dir: Path, lease_id: str) -> Iterator[None]:
    path = lock_dir / lock_artifact_name(lease_id)
    flags = os.O_RDONLY | os.O_CLOEXEC | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise AgentLeaseError from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise AgentLeaseError("shared Agent lock path is not a regular file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise WorkdirBusyError from exc
        yield
    finally:
        os.close(fd)


def _refuse_unrecovered_workdir(lock_dir: Path, lease_id: str) -> None:
    guard_path = lock_dir / "active" / guard_artifact_name(lease_id)
    state = _posix_guard_state(guard_path)
    if state is None:
        return
    if not state:
        raise AgentLeaseError("shared Agent recovery guard is unsafe")
    raise WorkdirRecoveryRequiredError


def _posix_guard_state(guard_path: Path) -> bool | None:
    try:
        guard_stat = os.lstat(guard_path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise AgentLeaseError("shared Agent recovery guard is unavailable") from exc
    return bool(stat.S_ISREG(guard_stat.st_mode))


def observe_guard_presence(lock_dir: Path, aliases) -> dict:
    """Sample only verified attachment aliases; never open guards or acquire a lease."""
    try:
        from .managed_policy_input import _directory, _stamp

        selected = tuple(aliases)
        if not selected:
            return {"availability": "not_applicable"}
        if len(selected) > 16 or len(set(selected)) != len(selected):
            raise ValueError("invalid guard scope")
        names = [guard_artifact_name(alias_lease_id(alias)) for alias in selected]
        if len(set(names)) != len(names):
            raise ValueError("ambiguous guard scope")
        directory = lock_dir / "active"
        with _directory(directory, socket_parent=True) as parent:
            before = _stamp(os.fstat(parent))
            present = 0
            for name in names:
                try:
                    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid()
                    or info.st_nlink != 1
                    or info.st_size > 1024 * 1024
                    or stat.S_IMODE(info.st_mode) not in (0o600, 0o640)
                ):
                    raise ValueError("unsafe guard metadata")
                present += 1
            with _directory(directory, socket_parent=True) as current:
                if _stamp(os.fstat(current)) != before or _stamp(os.fstat(parent)) != before:
                    raise ValueError("guard directory changed")
        return {"availability": "known", "checked": len(names), "present": present}
    except Exception:  # noqa: BLE001 - guard names, paths and payloads stay private
        return {"availability": "not_verified"}


_MAX_OWNER_GUARD_ARTIFACTS = 512
_MAX_OWNER_GUARD_DIRECTORY_ENTRIES = 2048


def _owner_guard_directory_entries(directory) -> tuple[str, ...]:
    """Enumerate a bounded metadata-only directory snapshot."""
    names = []
    with os.scandir(directory) as entries:
        for entry in entries:
            if len(names) >= _MAX_OWNER_GUARD_DIRECTORY_ENTRIES:
                raise ValueError("Owner guard directory exceeds entry budget")
            names.append(entry.name)
    return tuple(sorted(names))


def observe_owner_guard_inventory(lock_dir: Path, aliases) -> dict:
    """Count all recognized Owner guard artifacts using metadata only."""
    try:
        from .lease_identity import is_guard_artifact_name
        from .managed_policy_input import _directory, _stamp

        if isinstance(aliases, (str, bytes)):
            raise ValueError("invalid Owner guard scope")
        selected = tuple(aliases)
        if len(selected) > 16 or len(set(selected)) != len(selected):
            raise ValueError("invalid Owner guard scope")
        expected = {guard_artifact_name(alias_lease_id(alias)) for alias in selected}
        if len(expected) != len(selected):
            raise ValueError("ambiguous Owner guard scope")
        directory = lock_dir / "active"

        def sample(parent):
            entries = _owner_guard_directory_entries(parent)
            names = tuple(name for name in entries if is_guard_artifact_name(name))
            if len(names) > _MAX_OWNER_GUARD_ARTIFACTS:
                raise ValueError("Owner guard inventory exceeds budget")
            metadata = []
            for name in names:
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid()
                    or info.st_nlink != 1
                    or info.st_size > 1024 * 1024
                    or stat.S_IMODE(info.st_mode) not in {0o600, 0o640}
                ):
                    raise ValueError("unsafe Owner guard metadata")
                metadata.append(
                    (
                        name,
                        info.st_dev,
                        info.st_ino,
                        info.st_mode,
                        info.st_uid,
                        info.st_nlink,
                        info.st_size,
                        info.st_mtime_ns,
                        info.st_ctime_ns,
                    )
                )
            return entries, names, tuple(metadata)

        with _directory(directory, socket_parent=True) as parent:
            before = _stamp(os.fstat(parent))
            first = sample(parent)
            second = sample(parent)
            with _directory(directory, socket_parent=True) as current:
                if (
                    _stamp(os.fstat(current)) != before
                    or _stamp(os.fstat(parent)) != before
                    or first != second
                ):
                    raise ValueError("Owner guard directory changed")
        present = set(first[1])
        matched = len(present & expected)
        return {
            "availability": "known",
            "configured_alias_count": len(expected),
            "recognized_guard_artifact_count": len(present),
            "matched_guard_artifact_count": matched,
            "unmatched_guard_artifact_count": len(present) - matched,
        }
    except Exception:  # noqa: BLE001 - guard names, paths and payloads stay private
        return {"availability": "not_verified"}
