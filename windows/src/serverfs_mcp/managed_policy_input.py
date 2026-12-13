"""Native NTFS policy snapshot capture for a pinned instance directory.

Hold directory and file handles without delete sharing during validation.
Read the validated file handle, never reopen the TOML by name to parse it.
The owner/manager must still recheck the snapshot at activation.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import sys
from contextlib import ExitStack
from ctypes import wintypes
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .native_config import NativeServerSettings, parse_managed_config
from .windows_v25 import storage
from .workdirs import Workdir

MAX_POLICY_BYTES = 1024 * 1024
_READ_ATTRIBUTES = 0x80
_GENERIC_READ = 0x80000000
_SHARE_READ = 1
_SHARE_WRITE = 2
_SHARE_DELETE = 4
_OPEN_EXISTING = 3
_BACKUP_SEMANTICS = 0x02000000
_OPEN_REPARSE_POINT = 0x00200000
_DIRECTORY = 0x10
_REPARSE_POINT = 0x400
_INVALID_HANDLE = ctypes.c_void_p(-1).value


class PolicyInputError(ValueError):
    """Redacted unsafe or unavailable administrator input."""


@dataclass(frozen=True)
class PolicySnapshot:
    raw: bytes = field(repr=False)
    directory_id: tuple[int, int]
    file_id: tuple[int, int]


class _FileInfo(ctypes.Structure):
    _fields_ = [
        ("attributes", wintypes.DWORD),
        ("creation", wintypes.FILETIME),
        ("access", wintypes.FILETIME),
        ("write", wintypes.FILETIME),
        ("volume", wintypes.DWORD),
        ("size_high", wintypes.DWORD),
        ("size_low", wintypes.DWORD),
        ("links", wintypes.DWORD),
        ("index_high", wintypes.DWORD),
        ("index_low", wintypes.DWORD),
    ]

    @property
    def identity(self) -> tuple[int, int]:
        return self.volume, (self.index_high << 32) | self.index_low

    @property
    def size(self) -> int:
        return (self.size_high << 32) | self.size_low


class _NativeHandles:
    def __init__(self) -> None:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.open = kernel.CreateFileW
        self.open.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        self.open.restype = wintypes.HANDLE
        self.close = kernel.CloseHandle
        self.close.argtypes = [wintypes.HANDLE]
        self.close.restype = wintypes.BOOL
        self.info = kernel.GetFileInformationByHandle
        self.info.argtypes = [wintypes.HANDLE, ctypes.POINTER(_FileInfo)]
        self.info.restype = wintypes.BOOL
        self.read = kernel.ReadFile
        self.read.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        self.read.restype = wintypes.BOOL

    def details(self, handle: int) -> _FileInfo:
        info = _FileInfo()
        if not self.info(handle, ctypes.byref(info)):
            raise PolicyInputError("policy file identity unavailable")
        return info

    def observe_file_metadata(self, path: Path) -> _FileInfo | None:
        """Read attributes only, allowing concurrent writer/delete operations.

        Unlike policy capture, this handle cannot read file contents or take a
        writer lock, and does not prevent atomic replacement of a guard.
        The caller must already have pinned the private parent directory.
        """
        handle = self.open(
            str(path),
            _READ_ATTRIBUTES,
            _SHARE_READ | _SHARE_WRITE | _SHARE_DELETE,
            None,
            _OPEN_EXISTING,
            _OPEN_REPARSE_POINT | _BACKUP_SEMANTICS,
            None,
        )
        if handle is None or handle == _INVALID_HANDLE:
            if ctypes.get_last_error() == 2:  # ERROR_FILE_NOT_FOUND
                return None
            raise PolicyInputError("guard metadata unavailable")
        try:
            info = self.details(handle)
            if info.attributes & (_DIRECTORY | _REPARSE_POINT) or info.links != 1:
                raise PolicyInputError("unsafe guard metadata")
            return info
        finally:
            self.close(handle)

    def acquire(self, stack: ExitStack, path: Path, *, directory: bool) -> int:
        handle = self.open(
            str(path),
            _READ_ATTRIBUTES if directory else _GENERIC_READ,
            _SHARE_READ | _SHARE_WRITE if directory else _SHARE_READ,
            None,
            _OPEN_EXISTING,
            _OPEN_REPARSE_POINT | (_BACKUP_SEMANTICS if directory else 0),
            None,
        )
        if handle is None or handle == _INVALID_HANDLE:
            raise PolicyInputError("private policy input unavailable")
        stack.callback(self.close, handle)
        info = self.details(handle)
        if info.attributes & _REPARSE_POINT or bool(info.attributes & _DIRECTORY) != directory:
            raise PolicyInputError("redirected or invalid policy input")
        return handle


def capture_policy(directory: Path, *, sid: str) -> PolicySnapshot:
    return _capture_private_file(directory, "serverfs.toml", sid=sid)


def _capture_private_file(directory: Path, name: str, *, sid: str) -> PolicySnapshot:
    """Capture an internally named direct child of an independently pinned directory.

    Only ordinary local drive paths are supported by this new NTFS entry point.
    The existing owner/DACL validator is reused while path components are held
    open. This does not protect against arbitrary same-user or administrator code.
    """
    if name not in {
        "serverfs.toml",
        "activation.json",
        "shared-commit.json",
        "shared-probe.json",
        "shared-commit.required",
        "service.json",
        "service.v0270.json",
        "bridge-binding.json",
        "bridge.json",
        "core-grants.json",
    } and not re.fullmatch(
        r"\.(?:activation|shared-commit|shared-probe|shared-commit-required|migration)-[0-9a-f]{32}",
        name,
    ):
        raise PolicyInputError("unsupported private policy artifact")
    if sys.platform != "win32" or os.name != "nt":
        raise PolicyInputError("native Windows policy capture required")
    if (
        not directory.is_absolute()
        or not re.fullmatch(r"[A-Za-z]:", directory.drive)
        or directory == Path(directory.anchor)
        or any(part in (".", "..") or ":" in part for part in directory.parts[1:])
    ):
        raise PolicyInputError("private policy directory must be an explicit local path")
    try:
        native = _NativeHandles()
        with ExitStack() as stack:
            current = Path(directory.anchor)
            parent = native.acquire(stack, current, directory=True)
            for part in directory.parts[1:]:
                current = current / part
                parent = native.acquire(stack, current, directory=True)
            storage.check_private(directory, directory=True, sid=sid)
            path = directory / name
            handle = native.acquire(stack, path, directory=False)
            storage.check_private(path, directory=False, sid=sid)
            before = native.details(handle)
            if before.links != 1 or not 0 < before.size <= MAX_POLICY_BYTES:
                raise PolicyInputError("unsafe private policy file")
            buffer = ctypes.create_string_buffer(before.size + 1)
            count = wintypes.DWORD()
            if not native.read(handle, buffer, len(buffer), ctypes.byref(count), None):
                raise PolicyInputError("private policy read failed")
            after = native.details(handle)
            if (
                count.value != before.size
                or after.identity != before.identity
                or after.size != before.size
                or after.links != 1
                or after.write.dwHighDateTime != before.write.dwHighDateTime
                or after.write.dwLowDateTime != before.write.dwLowDateTime
            ):
                raise PolicyInputError("policy changed during capture")
            return PolicySnapshot(
                buffer.raw[: count.value], native.details(parent).identity, after.identity
            )
    except PolicyInputError:
        raise
    except (OSError, ValueError, storage.StorageError):
        raise PolicyInputError("unsafe private policy input") from None


@dataclass(frozen=True)
class PolicyCandidate:
    snapshot: PolicySnapshot
    workdirs: tuple[Workdir, ...] = field(repr=False)
    settings: NativeServerSettings = field(repr=False)
    root_chains: tuple[tuple[tuple[int, int], ...], ...] = field(repr=False)
    protected_chains: tuple[tuple[tuple[int, int], ...], ...] = field(repr=False)


def _root_chain(path: Path) -> tuple[tuple[int, int], ...]:
    """Capture native local-directory identities without traversing reparse points."""
    if (
        not path.is_absolute()
        or not re.fullmatch(r"[A-Za-z]:", path.drive)
        or any(part in (".", "..") or ":" in part for part in path.parts[1:])
    ):
        raise PolicyInputError("workdir must be an absolute local Windows directory")
    native = _NativeHandles()
    with ExitStack() as stack:
        current = Path(path.anchor)
        handle = native.acquire(stack, current, directory=True)
        chain = [native.details(handle).identity]
        for part in path.parts[1:]:
            current = current / part
            handle = native.acquire(stack, current, directory=True)
            chain.append(native.details(handle).identity)
        return tuple(chain)


def capture_candidate(
    directory: Path, *, protected_directories: tuple[Path, ...], sid: str
) -> PolicyCandidate:
    """Preflight input and native roots; no writes, grants, or service operations.

    The manager supplies every existing private/control-plane directory from
    trusted installation metadata. Re-capture before activation and compare
    the candidate, under lifecycle and owner coordination. Native root
    identities supplement (not replace) the installed owner/mount inventory.
    """
    snapshot = capture_policy(directory, sid=sid)
    workdirs, settings = parse_managed_config(snapshot.raw)
    protected = tuple(_root_chain(path) for path in (directory, *protected_directories))
    if protected[0][-1] != snapshot.directory_id:
        raise PolicyInputError("policy directory changed during preflight")
    roots = tuple(_root_chain(item.root) for item in workdirs)
    for chain in roots:
        for private in protected:
            if private[-1] in chain or chain[-1] in private:
                raise PolicyInputError("workdir overlaps private control plane")
    if capture_policy(directory, sid=sid) != snapshot:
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
    """Bind the normalized Core policy to the independently verified owner generation."""
    if not candidate.settings.bridge_required or not re.fullmatch(r"[0-9a-f]{32}", generation):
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
        payload.update(
            schema=2,
            owner_generation=generation,
            agent_apps_enabled=candidate.settings.agent_apps_enabled,
            agent_elicitation_enabled=candidate.settings.agent_elicitation_enabled,
        )
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()
