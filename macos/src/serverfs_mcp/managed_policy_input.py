"""Capture a named instance's private administrator TOML without following links.

Only a caller-pinned private policy directory is accepted. This is not an
activation transaction or protection against arbitrary same-user code.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import re
import stat
import sys
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field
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


def _check_darwin_acl(fd: int) -> None:
    """Refuse extra ACL grants; mode bits alone do not bound Darwin ACLs.

    Apple's Libc sys/acl.h, posix1e/acl_file.c and gen/filesec.c define
    ACL_TYPE_EXTENDED, deny tags and ENOENT for an absent FILESEC_ACL.
    Existing deny-only ACLs (e.g. a home directory's delete denial) are safe.
    Unknown retrieval failures are never treated as absence.
    """
    if sys.platform != "darwin":
        raise PolicyInputError("native Darwin ACL verification required")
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
        raise PolicyInputError("Darwin ACL verification unavailable")
    if acl == ctypes.c_void_p(-1).value:
        raise PolicyInputError("unexpected Darwin ACL representation")
    try:
        selector = 0  # ACL_FIRST_ENTRY
        for _ in range(129):  # ACL_MAX_ENTRIES (128) plus end check
            entry = ctypes.c_void_p()
            ctypes.set_errno(0)
            result = get_entry(acl, selector, ctypes.byref(entry))
            if result == -1 and ctypes.get_errno() == errno.EINVAL:
                return
            if result != 0 or not entry.value:
                raise PolicyInputError("Darwin ACL verification unavailable")
            tag = ctypes.c_int()
            if get_tag(entry, ctypes.byref(tag)) != 0 or tag.value != 2:
                raise PolicyInputError("extra ACL grants on private policy path")
            selector = -1  # ACL_NEXT_ENTRY
        raise PolicyInputError("Darwin ACL exceeds supported entry count")
    finally:
        free_acl(acl)


@contextmanager
def _directory(path: Path):
    if not path.is_absolute() or ".." in path.parts or path == Path(path.anchor):
        raise PolicyInputError("private policy directory must be absolute and explicit")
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
            # Root-owned sticky ancestors (e.g. a temporary fixture parent)
            # prevent other users from replacing our owned child.
            sticky_root = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
            if info.st_uid not in (0, os.getuid()) or (info.st_mode & 0o022 and not sticky_root):
                raise PolicyInputError("unsafe policy directory ancestor")
            if index == len(path.parts) - 2 and (
                info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700
            ):
                raise PolicyInputError("policy directory must be current-user mode 0700")
        yield fd


def capture_policy(directory: Path) -> PolicySnapshot:
    """Read only serverfs.toml directly under the pinned private directory.

    The read is anchored to the opened file. An editor's atomic replacement
    before the next capture is allowed, but a change during capture refuses.
    Re-capture and compare before activation; this does not lock the editor.
    """
    return _capture_private_file(directory, "serverfs.toml")


def _capture_private_file(directory: Path, name: str) -> PolicySnapshot:
    if name not in {
        "serverfs.toml",
        "services.json",
        "services.v0270.json",
        "http-origin-environment.json",
        "attachments.json",
        "owned-bridge-v2-binding.json",
        "shared-bridge-binding.json",
    } and not (
        name.startswith(".migration-")
        and len(name) == 43
        and all(c in "0123456789abcdef" for c in name[11:])
    ):
        raise PolicyInputError("unsupported private policy artifact")
    try:
        with _directory(directory) as parent:
            directory_id = _identity(os.fstat(parent))
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
            fd = os.open(name, flags, dir_fd=parent)
            try:
                before = os.fstat(fd)
                _check_darwin_acl(fd)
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
                _check_darwin_acl(fd)
                if len(raw) != before.st_size or _stamp(before) != _stamp(after):
                    raise PolicyInputError("policy changed during capture")
                with _directory(directory) as current:
                    named = os.stat(name, dir_fd=current, follow_symlinks=False)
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


def file_core_revision(candidate: PolicyCandidate) -> str:
    """Local-only normalized revision of the loaded file-only policy.

    Never hash provider credentials, auth environment or unused Agent settings.
    The native root identity and effective policy matter; TOML whitespace and
    replacement of the config file by an editor do not change the revision.
    Do not expose this digest via MCP tools or remote HTTP headers.
    """
    if candidate.settings.bridge_required:
        raise PolicyInputError("file-only revision requires no Bridge")
    return _core_revision(candidate)


def owned_core_revision(candidate: PolicyCandidate, generation: str) -> str:
    """Bind the loaded native policy to its independently verified owner generation."""
    if (
        not candidate.settings.bridge_required
        or not isinstance(generation, str)
        or not re.fullmatch(r"[0-9a-f]{32}", generation)
    ):
        raise PolicyInputError("owned revision requires a verified Bridge generation")
    return _core_revision(candidate, generation=generation)


def _core_revision(candidate: PolicyCandidate, *, generation: str | None = None) -> str:
    entries = []
    for workdir, chain in zip(candidate.workdirs, candidate.root_chains, strict=True):
        policy = asdict(workdir.policy)
        policy["agent_runtimes"] = sorted(workdir.policy.agent_runtimes)
        entries.append(
            {
                "alias": workdir.alias,
                "root": str(workdir.root),
                "root_chain": chain,
                "description": workdir.description,
                "read_only": workdir.read_only,
                "policy": policy,
            }
        )
    payload = {
        "schema": 1,
        "log_level": candidate.settings.log_level,
        "workdirs": entries,
    }
    if generation is not None:
        from .agent_lifecycle import render_request_from_config

        payload.update(
            owner_policy=render_request_from_config(candidate.workdirs, candidate.settings),
            schema=2,
            owner_generation=generation,
            agent_apps_enabled=candidate.settings.agent_apps_enabled,
            agent_elicitation_enabled=candidate.settings.agent_elicitation_enabled,
        )
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()
