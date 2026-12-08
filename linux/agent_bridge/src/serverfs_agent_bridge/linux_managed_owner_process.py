"""Read-only native Linux evidence for an exact running Bridge generation.

The local manager must fence admission and serialize start/stop operations.
A cgroup exit proof is not a task/session/lease proof or a guarantee against
arbitrary same-user code moving processes outside the service cgroup.
"""

from __future__ import annotations

import os
import re
import select
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .core_grants import _id

_CGROUP = Path("/sys/fs/cgroup")
_FIELDS = (
    "Id",
    "LoadState",
    "ActiveState",
    "SubState",
    "MainPID",
    "ControlPID",
    "Job",
    "ControlGroup",
    "InvocationID",
    "KillMode",
    "SendSIGKILL",
    "Delegate",
)


class OwnerProcessError(ValueError):
    """Redacted process containment refusal."""


def _show(unit: str) -> dict[str, str]:
    result = subprocess.run(
        [
            "systemctl",
            "--user",
            "show",
            "--all",
            "--no-pager",
            "--property=" + ",".join(_FIELDS),
            unit,
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    fields = {}
    for line in result.stdout.splitlines():
        name, separator, value = line.partition("=")
        if not separator or name not in _FIELDS or name in fields:
            raise OwnerProcessError("invalid native owner state")
        fields[name] = value
    if (
        set(fields) != set(_FIELDS)
        or fields["Id"] != unit
        or (result.returncode != 0 and fields["LoadState"] != "not-found")
    ):
        raise OwnerProcessError("native owner state unavailable")
    # An inactive snapshot with a queued start/stop job is not stable.
    # This check is evidence only, not a fence against a later job enqueue.
    if fields["Job"] not in {"", "0"}:
        raise OwnerProcessError("native owner lifecycle job remains pending")
    return fields


def _cgroup_path(raw: str, unit: str) -> Path:
    relative = Path(raw)
    if (
        not raw.startswith("/")
        or relative == Path("/")
        or ".." in relative.parts
        or relative.name != unit
        or not (_CGROUP / "cgroup.controllers").is_file()
    ):
        raise OwnerProcessError("native owner cgroup unavailable")
    # Reject redirected components, not just an unexpected final name.
    path = _CGROUP / relative.relative_to("/")
    if path.resolve(strict=False) != path:
        raise OwnerProcessError("native owner cgroup redirected")
    return path


def _identity(path: Path) -> tuple[int, int]:
    info = path.stat()
    return info.st_dev, info.st_ino


def _populated(path: Path) -> bool:
    fields = {}
    for line in (path / "cgroup.events").read_text(encoding="ascii").splitlines():
        name, separator, value = line.partition(" ")
        if not separator or name in fields:
            raise OwnerProcessError("invalid native cgroup events")
        fields[name] = value
    if fields.get("populated") not in {"0", "1"}:
        raise OwnerProcessError("native cgroup population unavailable")
    return fields["populated"] == "1"


def _open_pidfd(pid: int) -> int:
    """Open the same kernel PID handle even on CPython builds lacking its wrapper."""
    native = getattr(os, "pidfd_open", None)
    if native is not None:
        return native(pid, 0)
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    open_pidfd = libc.pidfd_open
    open_pidfd.argtypes = [ctypes.c_int, ctypes.c_uint]
    open_pidfd.restype = ctypes.c_int
    fd = open_pidfd(pid, 0)
    if fd < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return fd


def _exited(pidfd: int) -> bool:
    poller = select.poll()
    poller.register(pidfd, select.POLLIN)
    return any(mask & select.POLLIN for _, mask in poller.poll(0))


@dataclass(frozen=True)
class RunningOwner:
    unit: str
    invocation: str
    cgroup: Path = field(repr=False)
    cgroup_identity: tuple[int, int] = field(repr=False)
    main_pid: int
    pidfd: int = field(repr=False)


@contextmanager
def _capture(unit: str):
    """Pin a running invocation; caller must not retain this after context exit."""
    pidfd = None
    try:
        fields = _show(unit)
        invocation = fields["InvocationID"]
        if (
            fields["LoadState"] != "loaded"
            or fields["ActiveState"] != "active"
            or fields["SubState"] != "running"
            or fields["KillMode"] != "control-group"
            or fields["SendSIGKILL"] != "yes"
            or fields["Delegate"] != "no"
            or fields["ControlPID"] != "0"
            or not re.fullmatch(r"[0-9a-f]{32}", invocation)
            or invocation == "0" * 32
            or not fields["MainPID"].isdigit()
            or int(fields["MainPID"]) <= 1
        ):
            raise OwnerProcessError("owner process containment is not verified")
        pid = int(fields["MainPID"])
        path = _cgroup_path(fields["ControlGroup"], unit)
        identity = _identity(path)
        pidfd = _open_pidfd(pid)
        memberships = Path(f"/proc/{pid}/cgroup").read_text(encoding="ascii").splitlines()
        if (
            "0::" + fields["ControlGroup"] not in memberships
            or not _populated(path)
            or _exited(pidfd)
            or _identity(path) != identity
            or _show(unit) != fields
        ):
            raise OwnerProcessError("owner process identity changed")
        evidence = RunningOwner(unit, invocation, path, identity, pid, pidfd)
    except (OSError, ValueError, subprocess.SubprocessError, AttributeError):
        if pidfd is not None:
            os.close(pidfd)
        raise OwnerProcessError("running owner containment unavailable") from None
    try:
        yield evidence
    finally:
        os.close(pidfd)


def owner_unit_name(bridge_id: str) -> str:
    _id(bridge_id)
    if bridge_id == "default":
        raise OwnerProcessError("named owner required")
    return f"serverfs-agent-bridge@{bridge_id}.service"


def capture_running_owner(bridge_id: str):
    """Capture the named, nondefault installed Bridge service before stopping."""
    return _capture(owner_unit_name(bridge_id))


def require_inactive_owner(bridge_id: str) -> None:
    """Observe a previously committed dormant owner, not prove a live exit.

    The caller must independently verify the empty installed scope and its
    activation journal. This is never a substitute for captured pidfd/cgroup
    evidence when revoking an active generation.
    """
    unit = owner_unit_name(bridge_id)
    fields = _show(unit)
    if (
        fields["LoadState"] not in {"loaded", "not-found"}
        or fields["ActiveState"] != "inactive"
        or fields["SubState"] != "dead"
        or fields["MainPID"] != "0"
        or fields["ControlPID"] != "0"
    ):
        raise OwnerProcessError("dormant owner is not inactive")
    if fields["ControlGroup"]:
        path = _cgroup_path(fields["ControlGroup"], unit)
        try:
            if _populated(path):
                raise OwnerProcessError("dormant owner cgroup is populated")
        except FileNotFoundError:
            if path.exists() or path.is_symlink():
                raise OwnerProcessError("dormant owner cgroup is unverified") from None
    if _show(unit) != fields:
        raise OwnerProcessError("dormant owner state changed")


def require_owner_stopped(evidence: RunningOwner) -> None:
    """Require the old main process and its exact service cgroup to be gone.

    A successful stop command alone cannot satisfy this function.
    A removed cgroup is acceptable only after capturing its active identity.
    The manager must additionally verify installed service identity, durable
    tasks, guards and provider-specific constraints before publication.
    """
    try:
        fields = _show(evidence.unit)
        if (
            fields["LoadState"] not in {"loaded", "not-found"}
            or fields["ActiveState"] != "inactive"
            or fields["SubState"] != "dead"
            or fields["MainPID"] != "0"
            or fields["ControlPID"] != "0"
            or fields["InvocationID"] not in {"", "0" * 32, evidence.invocation}
            or fields["ControlGroup"] not in {"", "/" + str(evidence.cgroup.relative_to(_CGROUP))}
            or not _exited(evidence.pidfd)
        ):
            raise OwnerProcessError("old owner still active or replaced")
        try:
            identity = _identity(evidence.cgroup)
        except FileNotFoundError:
            if evidence.cgroup.is_symlink():
                raise OwnerProcessError("owner cgroup redirected") from None
        else:
            if identity != evidence.cgroup_identity or _populated(evidence.cgroup):
                raise OwnerProcessError("old owner cgroup is not empty")
        if _show(evidence.unit) != fields:
            raise OwnerProcessError("owner state changed during stop verification")
    except (OSError, ValueError, subprocess.SubprocessError, AttributeError):
        raise OwnerProcessError("owner process stop is not verified") from None
