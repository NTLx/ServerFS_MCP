"""macOS Core reader of Bridge-owned writer leases and persistent recovery guards.

Core opens existing lease artifacts read-only and never creates them.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import stat
from collections.abc import Callable, Iterator
from pathlib import Path

from .errors import AgentLeaseError, WorkdirBusyError, WorkdirRecoveryRequiredError
from .lease_identity import (
    alias_lease_id,
    guard_artifact_name,
    lock_artifact_name,
    validate_lease_id,
)


@contextlib.contextmanager
def mutation_agent_lease(
    lock_dir: Path, lease_id: str, *, enabled: bool, verify: Callable[[int], None] | None = None
) -> Iterator[None]:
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
    with hold as fd:
        if verify is not None:
            verify(fd)
        # A live workspace-write task holds both the lock and the persistent guard. Only an
        # available lock plus a remaining guard is recovery state, so the lock is taken first.
        _refuse_unrecovered_workdir(lock_dir, lease_id)
        yield


@contextlib.contextmanager
def _flock_hold(lock_dir: Path, lease_id: str) -> Iterator[int]:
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
        yield fd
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
    """Sample attached aliases through the private Darwin directory, without taking locks."""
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
        with _directory(directory) as parent:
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
                    or stat.S_IMODE(info.st_mode) != 0o600
                ):
                    raise ValueError("unsafe guard metadata")
                present += 1
            with _directory(directory) as current:
                if _stamp(os.fstat(current)) != before or _stamp(os.fstat(parent)) != before:
                    raise ValueError("guard directory changed")
        return {"availability": "known", "checked": len(names), "present": present}
    except Exception:  # noqa: BLE001 - guard metadata and paths stay private
        return {"availability": "not_verified"}


def observe_owned_guard_presence(resources, clients) -> dict:
    """Confirm the alias-keyed owner configuration before sampling its fixed lock directory."""
    try:
        from .darwin_owned_v2_bootstrap import _read_private_json

        owner = _read_private_json(resources.config_path, max_bytes=1_048_576)
        generation = owner.get("managed_generation")
        if (
            owner.get("lease_key") != "alias"
            or owner.get("bridge_id") != resources.bridge_id
            or owner.get("lock_dir") != str(resources.lock_dir)
            or not generation
            or any(client._managed_generation != generation for client in clients.values())
        ):
            return {"availability": "not_verified"}
        result = observe_guard_presence(resources.lock_dir, clients)
        if _read_private_json(resources.config_path, max_bytes=1_048_576) != owner:
            return {"availability": "not_verified"}
        return result
    except Exception:  # noqa: BLE001 - independent guard evidence stays unknown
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
                    or stat.S_IMODE(info.st_mode) not in {0o600}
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

        with _directory(directory) as parent:
            before = _stamp(os.fstat(parent))
            first = sample(parent)
            second = sample(parent)
            with _directory(directory) as current:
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


def _configured_owner_aliases(owner: dict) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Validate every Owner workdir and separately derive its Agent/Repo Ops subset."""
    from .lease_identity import alias_lease_id

    rows = owner.get("workdirs") if isinstance(owner, dict) else None
    if not isinstance(rows, list) or len(rows) > 16:
        raise ValueError("Owner workdir inventory is invalid")
    all_aliases, agent_aliases = [], []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Owner workdir inventory is invalid")
        alias = row.get("alias")
        if (
            not isinstance(alias, str)
            or re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", alias) is None
        ):
            raise ValueError("Owner workdir identity is invalid")
        alias_lease_id(alias)
        mode = row.get("agent_mode", "disabled")
        repo_ops = row.get("repo_ops_enabled", False)
        if not isinstance(mode, str) or type(repo_ops) is not bool:
            raise ValueError("Owner workdir policy is invalid")
        all_aliases.append(alias)
        if mode != "disabled" or repo_ops:
            agent_aliases.append(alias)
    if len(set(all_aliases)) != len(all_aliases):
        raise ValueError("Owner workdir aliases are ambiguous")
    return tuple(sorted(all_aliases)), tuple(sorted(agent_aliases))


def configured_guard_aliases(owner: dict) -> tuple[str, ...]:
    """Return every configured Owner workdir, including Agent-disabled workdirs."""
    return _configured_owner_aliases(owner)[0]


def configured_agent_aliases(owner: dict) -> tuple[str, ...]:
    """Return only aliases expected to have an Agent RPC client."""
    return _configured_owner_aliases(owner)[1]


def observe_owned_guard_inventory(resources, clients) -> dict:
    """Inventory the complete named-Owned Bridge scope, not only one Core projection."""
    try:
        from .darwin_owned_v2_bootstrap import _read_private_json

        owner = _read_private_json(resources.config_path, max_bytes=1_048_576)
        generation = owner.get("managed_generation")
        aliases = configured_guard_aliases(owner)
        agent_aliases = configured_agent_aliases(owner)
        if (
            owner.get("lease_key") != "alias"
            or owner.get("bridge_id") != resources.bridge_id
            or owner.get("lock_dir") != str(resources.lock_dir)
            or not generation
            or set(clients) != set(agent_aliases)
            or any(client._managed_generation != generation for client in clients.values())
        ):
            return {"availability": "not_verified"}
        result = observe_owner_guard_inventory(resources.lock_dir, aliases)
        if _read_private_json(resources.config_path, max_bytes=1_048_576) != owner:
            return {"availability": "not_verified"}
        return result
    except Exception:  # noqa: BLE001 - independent Owner evidence remains unknown
        return {"availability": "not_verified"}
