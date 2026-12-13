"""Capture a named instance's private administrator TOML without following links.

Only a caller-pinned private policy directory is accepted. This is not an
activation transaction or protection against arbitrary same-user code.
"""

from __future__ import annotations

import os
import stat
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .native_config import NativeServerSettings, parse_managed_config
from .workdirs import Workdir

MAX_POLICY_BYTES = 1024 * 1024


class PolicyInputError(ValueError):
    """Redacted unsafe or unavailable administrator input."""


@dataclass(frozen=True)
class PolicySnapshot:
    raw: bytes = field(repr=False)
    directory_id: tuple[int, int]
    file_id: tuple[int, int]


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _stamp(info: os.stat_result) -> tuple[int, ...]:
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


@contextmanager
def _directory(path: Path, *, socket_parent: bool = False):
    if not path.is_absolute() or ".." in path.parts or path == Path(path.anchor):
        raise PolicyInputError("private policy directory must be absolute and explicit")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    with ExitStack() as stack:
        fd = os.open(path.anchor, flags)
        stack.callback(os.close, fd)
        for index, part in enumerate(path.parts[1:]):
            fd = os.open(part, flags, dir_fd=fd)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            # Root-owned sticky ancestors (e.g. a temporary fixture parent)
            # prevent other users from replacing our owned child.
            sticky_root = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
            if info.st_uid not in (0, os.getuid()) or (info.st_mode & 0o022 and not sticky_root):
                raise PolicyInputError("unsafe policy directory ancestor")
            if index == len(path.parts) - 2 and (
                info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) not in ((0o700, 0o750) if socket_parent else (0o700,))
            ):
                raise PolicyInputError(
                    "unsafe private socket parent"
                    if socket_parent
                    else "policy directory must be current-user mode 0700"
                )
        yield fd


def capture_policy(directory: Path) -> PolicySnapshot:
    """Read only serverfs.toml directly under the pinned private directory.

    The read is anchored to the opened file. An editor's atomic replacement
    before the next capture is allowed, but a change during capture refuses.
    Re-capture and compare before activation; this does not lock the editor.
    """
    try:
        with _directory(directory) as parent:
            directory_id = _identity(os.fstat(parent))
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
            fd = os.open("serverfs.toml", flags, dir_fd=parent)
            try:
                before = os.fstat(fd)
                if (
                    not stat.S_ISREG(before.st_mode)
                    or before.st_uid != os.getuid()
                    or stat.S_IMODE(before.st_mode) != 0o600
                    or before.st_nlink != 1
                    or not 0 < before.st_size <= MAX_POLICY_BYTES
                ):
                    raise PolicyInputError("unsafe private policy file")
                with os.fdopen(os.dup(fd), "rb") as stream:
                    raw = stream.read(MAX_POLICY_BYTES + 1)
                after = os.fstat(fd)
                if len(raw) != before.st_size or _stamp(before) != _stamp(after):
                    raise PolicyInputError("policy changed during capture")
                with _directory(directory) as current:
                    named = os.stat("serverfs.toml", dir_fd=current, follow_symlinks=False)
                    if _identity(os.fstat(current)) != directory_id or _stamp(named) != _stamp(
                        after
                    ):
                        raise PolicyInputError("policy changed during capture")
                return PolicySnapshot(raw, directory_id, _identity(after))
            finally:
                os.close(fd)
    except OSError:
        raise PolicyInputError("private policy input unavailable") from None


@dataclass(frozen=True)
class PolicyCandidate:
    snapshot: PolicySnapshot
    workdirs: tuple[Workdir, ...] = field(repr=False)
    settings: NativeServerSettings = field(repr=False)
    root_chains: tuple[tuple[tuple[int, int], ...], ...] = field(repr=False)
    protected_chains: tuple[tuple[tuple[int, int], ...], ...] = field(repr=False)


def _root_chain(path: Path) -> tuple[tuple[int, int], ...]:
    """Capture actual directory identities, refusing redirected components."""
    if not path.is_absolute() or ".." in path.parts:
        raise PolicyInputError("workdir must be an absolute native directory")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        with ExitStack() as stack:
            fd = os.open(path.anchor, flags)
            stack.callback(os.close, fd)
            chain = [_identity(os.fstat(fd))]
            for part in path.parts[1:]:
                fd = os.open(part, flags, dir_fd=fd)
                stack.callback(os.close, fd)
                chain.append(_identity(os.fstat(fd)))
            return tuple(chain)
    except OSError:
        raise PolicyInputError("workdir root unavailable or redirected") from None


def capture_candidate(
    directory: Path, *, protected_directories: tuple[Path, ...]
) -> PolicyCandidate:
    """Preflight input and native roots; no writes, grants, or service operations.

    The manager supplies every existing private/control-plane directory from
    trusted installation metadata. Re-capture before activation and compare
    the candidate, under lifecycle and owner coordination. Native root
    identities supplement (not replace) the installed owner/mount inventory.
    """
    snapshot = capture_policy(directory)
    workdirs, settings = parse_managed_config(snapshot.raw)
    protected = tuple(_root_chain(path) for path in (directory, *protected_directories))
    if protected[0][-1] != snapshot.directory_id:
        raise PolicyInputError("policy directory changed during preflight")
    roots = tuple(_root_chain(item.root) for item in workdirs)
    for chain in roots:
        for private in protected:
            if private[-1] in chain or chain[-1] in private:
                raise PolicyInputError("workdir overlaps private control plane")
    if capture_policy(directory) != snapshot:
        raise PolicyInputError("policy changed during preflight")
    return PolicyCandidate(snapshot, tuple(workdirs), settings, roots, protected)
