"""Read-only Windows kernel proof of a Bridge v2 named Job's pipe server PID.

A Core opens the existing named Job with QUERY-only access. It never creates,
configures, assigns a process to, closes the owner handle or kills a Job.
The HMAC Core grant is a separate, mandatory authorization boundary.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable
from contextlib import contextmanager

from .bridge_resources import WindowsBridgeResources

_JOB_NAME = re.compile(r"Global\\serverfs-agent-bridge-job-v25-[0-9a-f]{32}\Z")
_QUERY_JOB = 0x0004


class BridgePeerJobError(ValueError):
    """No OS-backed proof of this specific independent Bridge generation."""


def job_member_read_only(job_name: str, process_id: int) -> bool:
    """Ask the Windows kernel if the peer belongs to an existing named Job.

    False when the owner has not started yet; exceptions also fail closed in
    the Core's existing AgentBridgeClient._exchange_pipe transport.
    """
    if (
        sys.platform != "win32"
        or not isinstance(job_name, str)
        or not _JOB_NAME.fullmatch(job_name)
        or type(process_id) is not int
        or process_id <= 0
    ):
        raise BridgePeerJobError("independent Bridge owner identity is invalid")
    import ctypes
    from ctypes import wintypes

    from serverfs_mcp.windows_job import _process_in_job

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenJobObjectW.restype = wintypes.HANDLE
    kernel.OpenJobObjectW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenJobObjectW(_QUERY_JOB, False, job_name)
    if not handle:
        return False
    try:
        return _process_in_job(int(handle), process_id)
    finally:
        kernel.CloseHandle(handle)


def _open_existing(job_name: str, access: int):
    """Return a handle or exact absence; access denial is not absence."""
    if sys.platform != "win32" or not _JOB_NAME.fullmatch(job_name):
        raise BridgePeerJobError("independent Bridge owner identity is invalid")
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenJobObjectW.restype = wintypes.HANDLE
    kernel.OpenJobObjectW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    handle = kernel.OpenJobObjectW(access, False, job_name)
    if not handle:
        if ctypes.get_last_error() == 2:  # ERROR_FILE_NOT_FOUND
            return None
        raise BridgePeerJobError("independent Bridge Job cannot be opened")
    return int(handle)


def require_job_absent(job_name: str) -> None:
    from serverfs_mcp.windows_job import _close_handle

    handle = _open_existing(job_name, _QUERY_JOB)
    if handle is not None:
        _close_handle(handle)
        raise BridgePeerJobError("previous owner Job remains present")


class CapturedOwnerJob:
    """A manager-held native handle, not a new Job or name-based kill.

    The caller must authenticate the live pipe against contains_pid before
    fencing and draining. Closing this extra handle alone is not exit proof.
    """

    def __init__(self, handle: int):
        self._handle = handle
        self._authenticated = False

    def contains_pid(self, pid: int) -> bool:
        from serverfs_mcp.windows_job import _process_in_job

        if self._handle is None:
            raise BridgePeerJobError("captured Job is closed")
        member = _process_in_job(self._handle, pid)
        self._authenticated |= member
        return member

    def drain(self) -> None:
        import time

        from serverfs_mcp.windows_job import (
            _active_processes,
            _terminate_job,
            require_contained_job,
        )

        if self._handle is None or not self._authenticated:
            raise BridgePeerJobError("captured Job lacks live peer proof")
        require_contained_job(self._handle)
        if _active_processes(self._handle):
            _terminate_job(self._handle)
        deadline = time.monotonic() + 15
        while _active_processes(self._handle):
            if time.monotonic() >= deadline:
                raise BridgePeerJobError("captured Job did not drain")
            time.sleep(0.05)


@contextmanager
def capture_owner_job(job_name: str, *, allow_terminate: bool = True):
    from serverfs_mcp.windows_job import _close_handle, require_contained_job

    access = _QUERY_JOB | 0x0008 if allow_terminate else _QUERY_JOB
    handle = _open_existing(job_name, access)
    if handle is None:
        raise BridgePeerJobError("live owner Job is absent")
    job = CapturedOwnerJob(handle)
    try:
        require_contained_job(handle)
        yield job
    finally:
        job._handle = None
        _close_handle(handle)


def make_bridge_peer_validator(
    *,
    bridge_id: str,
    user_sid: str,
    job_member: Callable[[str, int], bool] = job_member_read_only,
) -> Callable[[int], bool]:
    """Bind the validator to an OS/SID-derived name, never client JSON."""
    from serverfs_mcp.instance_identity import DEFAULT_INSTANCE_ID

    if bridge_id == DEFAULT_INSTANCE_ID:
        raise BridgePeerJobError("protocol-v2 peer cannot select the legacy Bridge")
    resources = WindowsBridgeResources(user_sid, bridge_id)
    job_name = resources.job_name
    if not callable(job_member):
        raise BridgePeerJobError("kernel Job membership verifier is unavailable")

    def validate(process_id: int) -> bool:
        if type(process_id) is not int or process_id <= 0:
            return False
        return job_member(job_name, process_id) is True

    return validate
