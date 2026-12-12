"""Windows Core reader of Bridge-owned writer leases and persistent recovery guards.

Core opens existing lease artifacts read-only and never creates them.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Iterator
from pathlib import Path

from .errors import AgentLeaseError, WorkdirRecoveryRequiredError
from .lease_identity import alias_lease_id, guard_artifact_name, validate_lease_id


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

    hold = _windows_hold(lock_dir, lease_id)
    with hold:
        # A live workspace-write task holds both the lock and the persistent guard. Only an
        # available lock plus a remaining guard is recovery state, so the lock is taken first.
        _refuse_unrecovered_workdir(lock_dir, lease_id)
        yield


@contextlib.contextmanager
def _windows_hold(lock_dir: Path, lease_id: str) -> Iterator[None]:
    from . import windows_lease

    with windows_lease.hold(lock_dir, lease_id):
        yield


def _refuse_unrecovered_workdir(lock_dir: Path, lease_id: str) -> None:
    guard_path = lock_dir / "active" / guard_artifact_name(lease_id)
    from . import windows_lease

    state = windows_lease.guard_state(guard_path)
    if state is None:
        return
    if not state:
        raise AgentLeaseError("shared Agent recovery guard is unsafe")
    raise WorkdirRecoveryRequiredError


def observe_guard_presence(lock_dir: Path, aliases, *, sid: str) -> dict:
    """Sample NTFS guard metadata under pinned private directories, without locking files."""
    try:
        import re
        from contextlib import ExitStack

        from .managed_policy_input import _DIRECTORY, _REPARSE_POINT, _NativeHandles
        from .windows_v25 import storage

        selected = tuple(aliases)
        if not selected:
            return {"availability": "not_applicable"}
        if len(selected) > 16 or len(set(selected)) != len(selected):
            raise ValueError("invalid guard scope")
        names = [guard_artifact_name(alias_lease_id(alias)) for alias in selected]
        if len(set(names)) != len(names):
            raise ValueError("ambiguous guard scope")
        directory = lock_dir / "active"
        if (
            not directory.is_absolute()
            or not re.fullmatch(r"[A-Za-z]:", directory.drive)
            or any(part in (".", "..") or ":" in part for part in directory.parts[1:])
        ):
            raise ValueError("invalid private directory")

        def sample():
            observed = []
            for name in names:
                info = native.observe_file_metadata(directory / name)
                if info is None:
                    observed.append(None)
                    continue
                if (
                    info.attributes & (_DIRECTORY | _REPARSE_POINT)
                    or info.links != 1
                    or info.size > 1024 * 1024
                ):
                    raise ValueError("guard artifact metadata is unsafe")
                storage.check_private(directory / name, directory=False, sid=sid)
                observed.append(
                    (
                        info.identity,
                        info.attributes,
                        info.size,
                        info.links,
                        info.write.dwHighDateTime,
                        info.write.dwLowDateTime,
                    )
                )
            return observed

        native = _NativeHandles()
        with ExitStack() as stack:
            current = Path(directory.anchor)
            parent = native.acquire(stack, current, directory=True)
            for part in directory.parts[1:]:
                current = current / part
                parent = native.acquire(stack, current, directory=True)
            storage.check_private(lock_dir, directory=True, sid=sid)
            storage.check_private(directory, directory=True, sid=sid)
            before = native.details(parent)
            first = sample()
            second = sample()
            after = native.details(parent)
            storage.check_private(directory, directory=True, sid=sid)
            if (
                first != second
                or before.identity != after.identity
                or before.write.dwHighDateTime != after.write.dwHighDateTime
                or before.write.dwLowDateTime != after.write.dwLowDateTime
            ):
                raise ValueError("guard directory changed")
        return {
            "availability": "known",
            "checked": len(names),
            "present": sum(item is not None for item in first),
        }
    except Exception:  # noqa: BLE001 - guard metadata and paths stay private
        return {"availability": "not_verified"}


def observe_bound_guard_presence(binding, *, sid: str) -> dict:
    """Use only the verified managed binding and an unchanged alias-keyed owner config."""
    try:
        import json
        import ntpath

        from .managed_policy_input import _capture_private_file

        root = binding.lock_dir.parent
        snapshot = _capture_private_file(root, "bridge.json", sid=sid)
        owner = json.loads(snapshot.raw)
        lock_dir = owner.get("lock_dir")
        if (
            owner.get("lease_key") != "alias"
            or owner.get("bridge_id") != binding.bridge_id
            or owner.get("managed_generation") != binding.managed_generation
            or not isinstance(lock_dir, str)
            or ntpath.normcase(ntpath.normpath(lock_dir))
            != ntpath.normcase(ntpath.normpath(str(binding.lock_dir)))
        ):
            return {"availability": "not_verified"}
        aliases = [alias for alias, _ in binding.policy_revisions]
        result = observe_guard_presence(binding.lock_dir, aliases, sid=sid)
        if _capture_private_file(root, "bridge.json", sid=sid) != snapshot:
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


def observe_owner_guard_inventory(lock_dir: Path, aliases, *, sid: str) -> dict:
    """Count all recognized Owner guard artifacts using pinned NTFS metadata only."""
    try:
        import re
        from contextlib import ExitStack

        from .lease_identity import is_guard_artifact_name
        from .managed_policy_input import _DIRECTORY, _REPARSE_POINT, _NativeHandles
        from .windows_v25 import storage

        if isinstance(aliases, (str, bytes)):
            raise ValueError("invalid Owner guard scope")
        selected = tuple(aliases)
        if len(selected) > 16 or len(set(selected)) != len(selected):
            raise ValueError("invalid Owner guard scope")
        expected = {guard_artifact_name(alias_lease_id(alias)) for alias in selected}
        if len(expected) != len(selected):
            raise ValueError("ambiguous Owner guard scope")
        directory = lock_dir / "active"
        if (
            not directory.is_absolute()
            or not re.fullmatch(r"[A-Za-z]:", directory.drive)
            or any(part in (".", "..") or ":" in part for part in directory.parts[1:])
        ):
            raise ValueError("invalid private directory")

        def sample(native):
            entries = _owner_guard_directory_entries(directory)
            names = tuple(name for name in entries if is_guard_artifact_name(name))
            if len(names) > _MAX_OWNER_GUARD_ARTIFACTS:
                raise ValueError("Owner guard inventory exceeds budget")
            metadata = []
            for name in names:
                path = directory / name
                info = native.observe_file_metadata(path)
                if (
                    info is None
                    or info.attributes & (_DIRECTORY | _REPARSE_POINT)
                    or info.links != 1
                    or info.size > 1024 * 1024
                ):
                    raise ValueError("unsafe Owner guard metadata")
                storage.check_private(path, directory=False, sid=sid)
                metadata.append(
                    (
                        name,
                        info.identity,
                        info.attributes,
                        info.size,
                        info.links,
                        info.write.dwHighDateTime,
                        info.write.dwLowDateTime,
                    )
                )
            return entries, names, tuple(metadata)

        native = _NativeHandles()
        with ExitStack() as stack:
            current = Path(directory.anchor)
            parent = native.acquire(stack, current, directory=True)
            for part in directory.parts[1:]:
                current = current / part
                parent = native.acquire(stack, current, directory=True)
            storage.check_private(lock_dir, directory=True, sid=sid)
            storage.check_private(directory, directory=True, sid=sid)
            before = native.details(parent)
            first = sample(native)
            second = sample(native)
            after = native.details(parent)
            storage.check_private(directory, directory=True, sid=sid)
            if (
                first != second
                or before.identity != after.identity
                or before.write.dwHighDateTime != after.write.dwHighDateTime
                or before.write.dwLowDateTime != after.write.dwLowDateTime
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


def observe_bound_guard_inventory(binding, *, sid: str) -> dict:
    """Use the verified Owner config to inventory every configured workdir alias."""
    try:
        import json
        import ntpath
        import re

        from .managed_policy_input import _capture_private_file

        root = binding.lock_dir.parent
        snapshot = _capture_private_file(root, "bridge.json", sid=sid)
        owner = json.loads(snapshot.raw)
        lock_dir = owner.get("lock_dir")
        rows = owner.get("workdirs")
        if (
            owner.get("lease_key") != "alias"
            or owner.get("bridge_id") != binding.bridge_id
            or owner.get("managed_generation") != binding.managed_generation
            or not isinstance(lock_dir, str)
            or ntpath.normcase(ntpath.normpath(lock_dir))
            != ntpath.normcase(ntpath.normpath(str(binding.lock_dir)))
            or not isinstance(rows, list)
            or len(rows) > 16
        ):
            return {"availability": "not_verified"}
        aliases = []
        for row in rows:
            if not isinstance(row, dict):
                return {"availability": "not_verified"}
            alias = row.get("alias")
            mode = row.get("agent_mode", "disabled")
            repo_ops = row.get("repo_ops_enabled", False)
            if (
                not isinstance(alias, str)
                or re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", alias) is None
                or not isinstance(mode, str)
                or type(repo_ops) is not bool
            ):
                return {"availability": "not_verified"}
            # Every configured workdir has a lease identity, even when Agent is disabled.
            aliases.append(alias)
        if len(set(aliases)) != len(aliases):
            return {"availability": "not_verified"}
        result = observe_owner_guard_inventory(binding.lock_dir, aliases, sid=sid)
        if _capture_private_file(root, "bridge.json", sid=sid) != snapshot:
            return {"availability": "not_verified"}
        return result
    except Exception:  # noqa: BLE001 - independent Owner evidence remains unknown
        return {"availability": "not_verified"}
