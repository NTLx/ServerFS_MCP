"""Read-only native Windows Bridge side of the managed activation journal."""

from __future__ import annotations

import ctypes
import hashlib
import hmac
import json
import re
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from pathlib import Path

from .errors import BridgeError


def generation_revision(generation: str) -> str:
    if not isinstance(generation, str) or not re.fullmatch(r"[0-9a-f]{32}", generation):
        raise ValueError("invalid owner generation")
    return hashlib.sha256(b"serverfs-owner-generation-v1\0" + bytes.fromhex(generation)).hexdigest()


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
    def identity(self):
        return self.volume, (self.index_high << 32) | self.index_low

    @property
    def size(self):
        return (self.size_high << 32) | self.size_low

    @property
    def stamp(self):
        return (
            self.identity,
            self.attributes,
            self.links,
            self.size,
            self.creation.dwHighDateTime,
            self.creation.dwLowDateTime,
            self.write.dwHighDateTime,
            self.write.dwLowDateTime,
        )


class _Handles:
    def __init__(self):
        from . import windows_security as security

        self.security = security
        self.open = security.KERNEL32.CreateFileW
        self.close = security.KERNEL32.CloseHandle
        self.info = security.KERNEL32.GetFileInformationByHandle
        self.info.argtypes = [wintypes.HANDLE, ctypes.POINTER(_FileInfo)]
        self.info.restype = wintypes.BOOL
        self.read = security.KERNEL32.ReadFile
        self.read.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        self.read.restype = wintypes.BOOL

    def details(self, handle):
        result = _FileInfo()
        if not self.info(handle, ctypes.byref(result)):
            raise ValueError("owner activation identity unavailable")
        return result

    def acquire(self, stack, path, *, directory=False, attributes=False):
        # Hold each component without delete sharing; a grant record's read
        # handle also excludes write sharing. An attribute-only lock handle
        # is used to inspect the admission lock held by the native manager.
        handle = self.open(
            str(path),
            0x80 if directory or attributes else 0x80000000,
            3 if directory or attributes else 1,
            None,
            3,
            0x00200000 | (0x02000000 if directory else 0),
            None,
        )
        if handle is None or handle == self.security.INVALID_HANDLE_VALUE:
            raise ValueError("owner activation artifact unavailable")
        stack.callback(self.close, handle)
        info = self.details(handle)
        if info.attributes & 0x400 or bool(info.attributes & 0x10) != directory:
            raise ValueError("redirected owner activation artifact")
        if not directory and info.links != 1:
            raise ValueError("unsafe owner activation artifact")
        return handle

    def private(self, path, *, protected):
        from .private_state import _assert_windows_private

        sec = self.security
        _assert_windows_private(
            sec.read_object_security(path),
            sec.current_token_owner_sid(),
            sec.current_user_sid(),
            protected=protected,
        )


@contextmanager
def _directory(path: Path):
    if (
        not path.is_absolute()
        or not re.fullmatch(r"[A-Za-z]:", path.drive)
        or path == Path(path.anchor)
        or any(part in (".", "..") or ":" in part for part in path.parts[1:])
    ):
        raise ValueError("unsafe owner activation directory")
    native = _Handles()
    with ExitStack() as stack:
        current = Path(path.anchor)
        parent = native.acquire(stack, current, directory=True)
        for part in path.parts[1:]:
            current /= part
            parent = native.acquire(stack, current, directory=True)
        native.private(path, protected=False)
        yield native, parent


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("invalid owner activation record")
        result[key] = value
    return result


def _read(native, directory):
    path = directory / "activation.json"
    with ExitStack() as stack:
        handle = native.acquire(stack, path)
        native.private(path, protected=True)
        before = native.details(handle)
        if not 0 < before.size <= 4096:
            raise ValueError("invalid owner activation record")
        buffer = ctypes.create_string_buffer(before.size + 1)
        count = wintypes.DWORD()
        if not native.read(handle, buffer, len(buffer), ctypes.byref(count), None):
            raise ValueError("owner activation read failed")
        after = native.details(handle)
        if count.value != before.size or before.stamp != after.stamp:
            raise ValueError("owner activation record changed")
        raw = buffer.raw[: count.value]
    record = json.loads(raw, object_pairs_hook=_pairs)
    if (
        not isinstance(record, dict)
        or set(record) != {"schema", "phase", "revision", "transaction"}
        or type(record["schema"]) is not int
        or record["schema"] != 1
        or not isinstance(record["phase"], str)
        or record["phase"] not in {"blocked", "authorized", "applied", "failed", "stopped"}
        or not isinstance(record["revision"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", record["revision"])
        or not isinstance(record["transaction"], str)
        or not re.fullmatch(r"[0-9a-f]{32}", record["transaction"])
    ):
        raise ValueError("invalid owner activation record")
    return record["phase"], record["revision"], record["transaction"]


def _admission_active(native, directory):
    path = directory / "admission.lock"
    with ExitStack() as stack:
        inspected = native.acquire(stack, path, attributes=True)
        native.private(path, protected=True)
        handle = native.open(str(path), 0x80000000, 1, None, 3, 0x00200000, None)
        if handle is None or handle == native.security.INVALID_HANDLE_VALUE:
            return native.security.last_error() == 32
        native.close(handle)
        # Retain the checked object's handle until the probe completes.
        assert inspected is not None
        return False


def _owner_record(directory: Path, revision: str):
    with _directory(directory) as (native, parent):
        record = _read(native, directory)
        phase, observed, transaction = record
        if observed != revision or phase not in {"authorized", "applied"}:
            raise ValueError("owner generation is not authorized")
        if phase == "authorized" and (
            not _admission_active(native, directory) or _read(native, directory) != record
        ):
            raise ValueError("interrupted owner activation is not authorized")
        return record, native.details(parent).identity


def _admitted(directory: Path, revision: str):
    record, identity = _owner_record(directory, revision)
    return record[2], identity


def _read_private_artifact(native, directory: Path, name: str, maximum: int) -> bytes:
    path = directory / name
    with ExitStack() as stack:
        handle = native.acquire(stack, path)
        native.private(path, protected=True)
        before = native.details(handle)
        if not 0 < before.size <= maximum:
            raise ValueError("invalid Shared commit artifact")
        buffer = ctypes.create_string_buffer(before.size + 1)
        count = wintypes.DWORD()
        if not native.read(handle, buffer, len(buffer), ctypes.byref(count), None):
            raise ValueError("Shared commit artifact read failed")
        after = native.details(handle)
        if count.value != before.size or before.stamp != after.stamp:
            raise ValueError("Shared commit artifact changed")
        return buffer.raw[: count.value]


def _shared_commit_record(directory: Path):
    with _directory(directory) as (native, _):
        try:
            (directory / "shared-commit.required").lstat()
            sentinel_exists = True
        except FileNotFoundError:
            sentinel_exists = False
        try:
            (directory / "shared-commit.json").lstat()
            marker_exists = True
        except FileNotFoundError:
            marker_exists = False
        if not sentinel_exists and not marker_exists:
            return None
        if not sentinel_exists or not marker_exists:
            raise ValueError("Shared commit fence is incomplete")
        if _read_private_artifact(native, directory, "shared-commit.required", 16) != b"1":
            raise ValueError("invalid Shared commit requirement")
        raw = _read_private_artifact(native, directory, "shared-commit.json", 16_384)
    record = json.loads(raw, object_pairs_hook=_pairs)
    if (
        not isinstance(record, dict)
        or set(record) != {"schema", "phase", "owner_revision", "core_ids", "transaction"}
        or type(record["schema"]) is not int
        or record["schema"] != 1
        or record["phase"] not in {"pending", "committed", "failed"}
        or not isinstance(record["owner_revision"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", record["owner_revision"])
        or not isinstance(record["core_ids"], list)
        or not 1 <= len(record["core_ids"]) <= 32
        or any(
            not isinstance(core_id, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", core_id)
            for core_id in record["core_ids"]
        )
        or record["core_ids"] != sorted(set(record["core_ids"]))
        or not isinstance(record["transaction"], str)
        or not re.fullmatch(r"[0-9a-f]{32}", record["transaction"])
    ):
        raise ValueError("invalid Shared commit record")
    return (
        record["phase"],
        record["owner_revision"],
        tuple(record["core_ids"]),
        record["transaction"],
    )


def _shared_probe_token(directory: Path) -> tuple[str, str]:
    with _directory(directory) as (native, _):
        raw = _read_private_artifact(native, directory, "shared-probe.json", 4096)
    document = json.loads(raw, object_pairs_hook=_pairs)
    if (
        not isinstance(document, dict)
        or set(document) != {"schema", "transaction", "token"}
        or type(document["schema"]) is not int
        or document["schema"] != 1
        or not isinstance(document["transaction"], str)
        or not re.fullmatch(r"[0-9a-f]{32}", document["transaction"])
        or not isinstance(document["token"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", document["token"])
    ):
        raise ValueError("invalid Shared readiness token")
    return document["transaction"], document["token"]


def owner_admission(
    directory: Path,
    generation: str | None,
    *,
    shared_commit_directory: Path | None = None,
) -> Callable[..., bool] | None:
    """Fence ordinary RPCs until commit; allow only a transaction-bound ping."""
    if generation is None:
        # Legacy startup may create its state directory after this check.
        # Existing managed artifacts (including malformed ones) forbid downgrade.
        markers = [directory / "activation.json"]
        if shared_commit_directory is not None:
            markers.extend(
                shared_commit_directory / name
                for name in ("shared-commit.required", "shared-commit.json", "shared-probe.json")
            )
        for marker in markers:
            try:
                marker.lstat()
            except FileNotFoundError:
                continue
            raise ValueError("managed owner requires a generation")
        return None
    try:
        revision = generation_revision(generation)
        initial_record, initial_identity = _owner_record(directory, revision)
        expected = (initial_record[2], initial_identity)
    except (OSError, ValueError, TypeError, BridgeError):
        raise ValueError("owner activation is not authorized") from None

    def current(*, allow_pending: bool = False, probe: tuple[str, str] | None = None) -> bool:
        try:
            observed_record, observed_identity = _owner_record(directory, revision)
            if (observed_record[2], observed_identity) != expected:
                return False
            if shared_commit_directory is None:
                return probe is None
            marker = _shared_commit_record(shared_commit_directory)
            if marker is None:
                return probe is None
            if marker[1] != revision or marker[3] != observed_record[2]:
                return False
            if marker[0] == "committed":
                return (
                    probe is None
                    and observed_record[0] == "applied"
                    and _shared_commit_record(shared_commit_directory) == marker
                    and _owner_record(directory, revision) == (observed_record, observed_identity)
                )
            if marker[0] != "pending" or observed_record[0] != "authorized":
                return False
            probe_transaction, expected_token = _shared_probe_token(shared_commit_directory)
            if probe_transaction != marker[3]:
                return False
            if allow_pending:
                if probe is not None:
                    return False
            else:
                if probe is None:
                    return False
                core_id, supplied_token = probe
                if (
                    core_id not in marker[2]
                    or not isinstance(supplied_token, str)
                    or not re.fullmatch(r"[0-9a-f]{64}", supplied_token)
                    or not hmac.compare_digest(supplied_token, expected_token)
                ):
                    return False
            return (
                _shared_commit_record(shared_commit_directory) == marker
                and _shared_probe_token(shared_commit_directory)
                == (probe_transaction, expected_token)
                and _owner_record(directory, revision) == (observed_record, observed_identity)
            )
        except (OSError, ValueError, TypeError, BridgeError):
            return False

    if not current(allow_pending=True):
        raise ValueError("owner activation is not authorized")
    return current
