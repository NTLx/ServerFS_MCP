"""Private native Owner stop attestation; no recovery authority or public command.

A proof records a stop already witnessed with the original pidfd and cgroup.
A later process must independently revalidate systemd manager/unit history,
the start generation, activation transaction and private Owner artifacts.
It is not a capability and does not prove Core/container/provider quiescence.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .config import BridgeConfig
from .linux_managed_owner_process import (
    RunningOwner,
    _cgroup_path,
    _identity,
    _populated,
    capture_running_owner,
    require_owner_stopped,
)
from .linux_managed_start_fence import (
    OWNER_STOP_PROOF,
    hold_start_fence,
    read_start_generation,
)
from .managed_owner_gate import (
    _directory,
    _pairs,
    _private_file,
    _read_private_artifact,
    generation_revision,
)
from .managed_owner_gate import _read as _read_activation
from .managed_owner_state import _read as _read_owner
from .managed_owner_state import _read_raw_at

_LIMIT = 32_768
_HISTORY = (
    "StateChangeTimestampMonotonic",
    "InactiveExitTimestampMonotonic",
    "ActiveEnterTimestampMonotonic",
    "ActiveExitTimestampMonotonic",
    "InactiveEnterTimestampMonotonic",
    "ExecMainStartTimestampMonotonic",
    "ExecMainExitTimestampMonotonic",
)
_FIELDS = (
    "Id",
    "Type",
    "LoadState",
    "ActiveState",
    "SubState",
    "MainPID",
    "ControlPID",
    "ExecMainPID",
    "ExecMainCode",
    "ExecMainStatus",
    "ControlGroup",
    "ControlGroupId",
    "InvocationID",
    "KillMode",
    "SendSIGKILL",
    "Delegate",
    "Restart",
    "RestartUSec",
    "RestartMode",
    "TimeoutStopUSec",
    "NRestarts",
    "CollectMode",
    "UnitFileState",
    "UnitFilePreset",
    "Transient",
    "Markers",
    "TriggeredBy",
    "Triggers",
    "OnFailure",
    "OnSuccess",
    "Refs",
    "Requires",
    "Wants",
    "BindsTo",
    "PartOf",
    "WantedBy",
    "StopWhenUnneeded",
    "RefuseManualStart",
    "RefuseManualStop",
    "ActivationDetails",
    "FragmentPath",
    "SourcePath",
    "DropInPaths",
    "NeedDaemonReload",
    "ExecStart",
    "ExecStartPre",
    "ExecStartPost",
    "ExecStop",
    "ExecStopPost",
    "WorkingDirectory",
    "RootDirectory",
    "Environment",
    "EnvironmentFiles",
    "User",
    "Group",
    *_HISTORY,
)
_REGISTRATION_FIELDS = (
    "FragmentPath",
    "SourcePath",
    "DropInPaths",
    "ActivationDetails",
    "ExecStart",
    "ExecStartPre",
    "ExecStartPost",
    "ExecStop",
    "ExecStopPost",
    "WorkingDirectory",
    "RootDirectory",
    "Environment",
    "EnvironmentFiles",
    "User",
    "Group",
    "Type",
    "KillMode",
    "SendSIGKILL",
    "Delegate",
    "Restart",
    "RestartUSec",
    "RestartMode",
    "TimeoutStopUSec",
    "NRestarts",
    "CollectMode",
    "UnitFileState",
    "UnitFilePreset",
    "Transient",
    "Markers",
    "TriggeredBy",
    "Triggers",
    "OnFailure",
    "OnSuccess",
    "Refs",
    "Requires",
    "Wants",
    "BindsTo",
    "PartOf",
    "WantedBy",
    "StopWhenUnneeded",
    "RefuseManualStart",
    "RefuseManualStop",
)
_OPTIONAL_FIELDS = frozenset(
    {"EnvironmentFiles", "ExecStartPost", "ExecStartPre", "ExecStop", "ExecStopPost"}
)
_STOP_FIELDS = (
    "Id",
    "LoadState",
    "ActiveState",
    "SubState",
    "MainPID",
    "ControlPID",
    "ExecMainPID",
    "ExecMainCode",
    "ExecMainStatus",
    "ControlGroup",
    "ControlGroupId",
    "InvocationID",
    "NRestarts",
    "Transient",
    "FragmentPath",
    "ExecStart",
    "DropInPaths",
    "NeedDaemonReload",
    "CollectMode",
    "UnitFileState",
    *_HISTORY,
)


class OwnerStopProofError(ValueError):
    """Redacted refusal to issue or independently verify an Owner stop proof."""


@dataclass(frozen=True)
class OwnerStopContext:
    bridge_id: str
    unit: str
    root: Path = field(repr=False)
    state_dir: Path = field(repr=False)
    transaction: str
    gate_revision: str
    previous_generation: str
    generation: str
    start_generation: dict = field(repr=False)
    before: dict = field(repr=False)
    unit_file: dict = field(repr=False)
    main_pid_start: str = field(repr=False)
    running: RunningOwner = field(repr=False)


def _require_manager_lock(parent: int) -> None:
    fd = os.open(
        "activation.lock",
        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
        dir_fd=parent,
    )
    try:
        opened = _private_file(fd)
        named = os.stat("activation.lock", dir_fd=parent, follow_symlinks=False)
        if (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino):
            raise OwnerStopProofError("Owner manager lock changed")
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        fcntl.flock(fd, fcntl.LOCK_UN)
        raise OwnerStopProofError("Owner manager lock is absent")
    finally:
        os.close(fd)


def _require_live_start_fence(state_dir: Path) -> None:
    try:
        with hold_start_fence(state_dir):
            raise OwnerStopProofError("live Owner execution fence is absent")
    except ValueError as exc:
        if str(exc) != "owner start fence busy":
            raise


def _run(*args: str) -> str:
    result = subprocess.run(args, capture_output=True, text=True, timeout=15, check=False)
    if result.returncode:
        operation = args[3] if len(args) > 3 else "command"
        if (
            args[0] == "busctl"
            and len(args) > 7
            and operation
            in {
                "call",
                "get-property",
            }
        ):
            operation = f"{operation} {args[7]}"
        raise OwnerStopProofError(f"native Owner stop evidence unavailable ({args[0]} {operation})")
    return result.stdout.strip()


def _bus(*args: str) -> list[str]:
    return shlex.split(_run("busctl", "--user", "--no-pager", *args))


def _proc_start_ticks(pid: int) -> str:
    fields = Path(f"/proc/{pid}/stat").read_text(encoding="ascii").rpartition(") ")[2].split()
    if len(fields) <= 19 or not re.fullmatch(r"[0-9]{1,24}", fields[19]):
        raise OwnerStopProofError("native process identity unavailable")
    return fields[19]


def _property(destination: str, path: str, interface: str, name: str) -> list[str]:
    return shlex.split(
        _run(
            "busctl",
            "--user",
            "--no-pager",
            "get-property",
            destination,
            path,
            interface,
            name,
        )
    )


def _manager_identity() -> list:
    bus = _bus(
        "call",
        "org.freedesktop.DBus",
        "/org/freedesktop/DBus",
        "org.freedesktop.DBus",
        "GetId",
    )
    owner = _bus(
        "call",
        "org.freedesktop.DBus",
        "/org/freedesktop/DBus",
        "org.freedesktop.DBus",
        "GetNameOwner",
        "s",
        "org.freedesktop.systemd1",
    )
    if (
        len(bus) != 2
        or bus[0] != "s"
        or not re.fullmatch(r"[0-9a-f]{32}", bus[1])
        or len(owner) != 2
        or owner[0] != "s"
        or not re.fullmatch(r":[0-9]+\.[0-9]+", owner[1])
    ):
        raise OwnerStopProofError("native manager identity unavailable")
    pid = _bus(
        "call",
        "org.freedesktop.DBus",
        "/org/freedesktop/DBus",
        "org.freedesktop.DBus",
        "GetConnectionUnixProcessID",
        "s",
        owner[1],
    )
    if len(pid) != 2 or pid[0] != "u" or not pid[1].isdigit() or int(pid[1]) <= 1:
        raise OwnerStopProofError("native manager process unavailable")
    proc = Path("/proc") / pid[1]
    info = proc.stat()
    if info.st_uid != os.getuid():
        raise OwnerStopProofError("native manager user differs")
    start = _proc_start_ticks(int(pid[1]))
    boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", boot):
        raise OwnerStopProofError("native boot identity unavailable")
    try:
        version = _property(
            owner[1],
            "/org/freedesktop/systemd1",
            "org.freedesktop.systemd1.Manager",
            "Version",
        )
        version_value = version[1] if len(version) == 2 and version[0] == "s" else None
    except OwnerStopProofError:
        version_value = None
    try:
        timestamp = _property(
            owner[1],
            "/org/freedesktop/systemd1",
            "org.freedesktop.systemd1.Manager",
            "UserspaceTimestampMonotonic",
        )
        timestamp_value = (
            int(timestamp[1])
            if len(timestamp) == 2 and timestamp[0] == "t" and timestamp[1].isdigit()
            else None
        )
        if timestamp_value == 0:
            timestamp_value = None
    except OwnerStopProofError:
        timestamp_value = None
    observed = [
        boot,
        os.getuid(),
        bus[1],
        owner[1],
        int(pid[1]),
        start,
        version_value,
        timestamp_value,
    ]
    if (
        _bus(
            "call",
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "GetId",
        )
        != bus
        or _bus(
            "call",
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "GetNameOwner",
            "s",
            "org.freedesktop.systemd1",
        )
        != owner
        or _proc_start_ticks(int(pid[1])) != start
    ):
        raise OwnerStopProofError("native manager identity changed")
    return observed


def _unit_object(manager: str, unit: str) -> str | None:
    result = subprocess.run(
        [
            "busctl",
            "--user",
            "--no-pager",
            "call",
            manager,
            "/org/freedesktop/systemd1",
            "org.freedesktop.systemd1.Manager",
            "GetUnit",
            "s",
            unit,
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
        env={**os.environ, "LC_ALL": "C"},
    )
    if result.returncode:
        if result.stderr.strip() == f"Call failed: Unit {unit} not loaded.":
            return None
        raise OwnerStopProofError("native Owner unit query unavailable")
    values = shlex.split(result.stdout)
    if (
        len(values) != 2
        or values[0] != "o"
        or not values[1].startswith("/org/freedesktop/systemd1/unit/")
    ):
        raise OwnerStopProofError("native Owner unit identity malformed")
    return values[1]


def _owner_unit_template_path(bridge_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", bridge_id) or bridge_id == "default":
        raise OwnerStopProofError("named Owner required")
    return Path.home() / ".config/systemd/user/serverfs-agent-bridge@.service"


def _unit_file_evidence(path: Path) -> dict:
    if not path.is_absolute() or path.name in {"", ".", ".."}:
        raise OwnerStopProofError("Owner unit template path is invalid")
    with _directory(path.parent) as parent:
        try:
            fd = os.open(
                path.name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=parent,
            )
        except OSError:
            raise OwnerStopProofError("Owner unit template is unavailable") from None
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_uid != os.getuid()
                or before.st_nlink != 1
                or before.st_mode & 0o022
                or not 0 < before.st_size <= 65_536
            ):
                raise OwnerStopProofError("Owner unit template is unsafe")
            raw = stream.read(65_537)
            after = os.fstat(stream.fileno())
            named = os.stat(path.name, dir_fd=parent, follow_symlinks=False)

            def stamp(info):
                return (
                    info.st_dev,
                    info.st_ino,
                    info.st_mode,
                    info.st_uid,
                    info.st_gid,
                    info.st_nlink,
                    info.st_size,
                    info.st_mtime_ns,
                    info.st_ctime_ns,
                )

            if (
                len(raw) != before.st_size
                or stamp(before) != stamp(after)
                or stamp(after) != stamp(named)
            ):
                raise OwnerStopProofError("Owner unit template changed during capture")
    return {
        "path": str(path),
        "identity": [before.st_dev, before.st_ino],
        "stamp": list(stamp(before)),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def _unit_state_if_loaded(
    manager: str,
    unit: str,
    *,
    cgroup: str,
    object_before: str,
    registration_before: str,
) -> None:
    obj = _unit_object(manager, unit)
    if obj is None:
        return
    if obj != object_before:
        raise OwnerStopProofError("loaded Owner unit object changed")
    fields = _unit_fields(unit)
    if _registration(fields) != registration_before:
        raise OwnerStopProofError("loaded Owner unit registration changed")
    if (
        fields["ActiveState"] != "inactive"
        or fields["SubState"] != "dead"
        or fields["MainPID"] != "0"
        or fields["ControlPID"] != "0"
        or fields["ControlGroup"] not in {"", cgroup}
    ):
        raise OwnerStopProofError("loaded Owner unit is not stopped")


def _pid_start_ticks_if_present(pid: int) -> str | None:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
    except FileNotFoundError:
        return None
    fields = raw.rpartition(") ")[2].split()
    if len(fields) <= 19 or not re.fullmatch(r"[0-9]{1,24}", fields[19]):
        raise OwnerStopProofError("Owner process identity is unavailable")
    return fields[19]


def _cgroup_stopped(cgroup: str, identity: list[int], unit: str) -> None:
    path = _cgroup_path(cgroup, unit)
    if path.is_symlink():
        raise OwnerStopProofError("Owner cgroup was redirected")
    try:
        current = list(_identity(path))
    except FileNotFoundError:
        if path.is_symlink() or not path.parent.is_dir():
            raise OwnerStopProofError("Owner cgroup absence is not verified") from None
    else:
        if current != identity or _populated(path):
            raise OwnerStopProofError("Owner cgroup is changed or populated")


def _stop_evidence(
    *,
    unit: str,
    manager_before: list,
    unit_object_before: str,
    registration_before: str,
    main_pid: int,
    main_pid_start: str,
    cgroup: str,
    cgroup_identity: list[int],
) -> dict:
    manager = _manager_identity()
    if manager != manager_before:
        raise OwnerStopProofError("native systemd manager changed after Owner stop")
    jobs = _target_jobs(manager[3], unit)
    if jobs:
        raise OwnerStopProofError("native Owner stop job remains pending")
    _unit_state_if_loaded(
        manager[3],
        unit,
        cgroup=cgroup,
        object_before=unit_object_before,
        registration_before=registration_before,
    )
    _cgroup_stopped(cgroup, cgroup_identity, unit)
    if _pid_start_ticks_if_present(main_pid) == main_pid_start:
        raise OwnerStopProofError("captured Owner process is still present")
    return {
        "manager": manager,
        "jobs": jobs,
        "cgroup": cgroup,
        "cgroup_identity": cgroup_identity,
        "main_pid_start": main_pid_start,
    }


def _unit_fields(unit: str) -> dict[str, str]:
    raw = _run(
        "systemctl",
        "--user",
        "show",
        "--all",
        "--no-pager",
        "--property=" + ",".join(_FIELDS),
        unit,
    )
    fields = {}
    for line in raw.splitlines():
        name, separator, value = line.partition("=")
        if not separator or name not in _FIELDS or name in fields:
            raise OwnerStopProofError("native Owner unit properties malformed")
        fields[name] = value
    missing = set(_FIELDS) - set(fields)
    if missing - _OPTIONAL_FIELDS or fields.get("Id") != unit:
        raise OwnerStopProofError("native Owner unit properties incomplete")
    for name in missing:
        fields[name] = ""
    return fields


def _unit_job(manager: str, obj: str) -> list[str]:
    return _bus(
        "get-property",
        manager,
        obj,
        "org.freedesktop.systemd1.Unit",
        "Job",
    )


def _target_jobs(manager: str, unit: str) -> list[list[str]]:
    values = _bus(
        "call",
        manager,
        "/org/freedesktop/systemd1",
        "org.freedesktop.systemd1.Manager",
        "ListJobs",
    )
    if len(values) < 2 or values[0] != "a(usssoo)" or not values[1].isdigit():
        raise OwnerStopProofError("native Owner job inventory unavailable")
    count = int(values[1])
    if len(values) != 2 + count * 6:
        raise OwnerStopProofError("native Owner job inventory incomplete")
    selected = []
    for offset in range(2, len(values), 6):
        job_id, name, kind, state, job_path, unit_path = values[offset : offset + 6]
        if (
            not job_id.isdigit()
            or not name
            or not kind
            or not state
            or not job_path.startswith("/org/freedesktop/systemd1/job/")
            or not unit_path.startswith("/org/freedesktop/systemd1/unit/")
        ):
            raise OwnerStopProofError("native Owner job inventory malformed")
        if name == unit:
            selected.append([job_id, kind, state])
    return selected


def _registration(fields: dict[str, str]) -> str:
    selected = {key: fields[key] for key in _REGISTRATION_FIELDS}
    raw = json.dumps(selected, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(b"serverfs-systemd-registration-v1\0" + raw).hexdigest()


def _snapshot(unit: str) -> dict:
    manager = _manager_identity()
    obj = _unit_object(manager[3], unit)
    if obj is None:
        raise OwnerStopProofError("native Owner unit is not loaded before stop")
    fields = _unit_fields(unit)
    job = _unit_job(manager[3], obj)
    jobs = _target_jobs(manager[3], unit)
    if (
        fields["LoadState"] != "loaded"
        or fields["KillMode"] != "control-group"
        or fields["SendSIGKILL"] != "yes"
        or fields["Delegate"] != "no"
        or fields["Restart"] != "on-failure"
        or fields["Transient"] != "no"
        or fields["DropInPaths"]
        or fields["NeedDaemonReload"] != "no"
        or not re.fullmatch(r"[0-9a-f]{32}", fields["InvocationID"])
        or fields["InvocationID"] == "0" * 32
        or not fields["NRestarts"].isdigit()
        or not fields["CollectMode"]
        or not fields["UnitFileState"]
        or any(not fields[key].isdigit() for key in _HISTORY)
        or job != ["(uo)", "0", "/"]
        or jobs
    ):
        raise OwnerStopProofError("native Owner unit registration or jobs unverified")
    observed = {
        "manager": manager,
        "object": obj,
        "registration": _registration(fields),
        "job": job,
        "list_jobs": jobs,
        "fields": {key: fields[key] for key in _STOP_FIELDS},
    }
    if (
        _unit_fields(unit) != fields
        or _unit_object(manager[3], unit) != obj
        or _manager_identity() != manager
        or _unit_job(manager[3], obj) != job
        or _target_jobs(manager[3], unit) != jobs
    ):
        raise OwnerStopProofError("native Owner snapshot changed")
    return observed


def _validate_snapshot_shape(value: object) -> bool:
    return (
        isinstance(value, dict)
        and set(value) == {"manager", "object", "registration", "job", "list_jobs", "fields"}
        and isinstance(value["manager"], list)
        and len(value["manager"]) == 8
        and isinstance(value["manager"][0], str)
        and re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value["manager"][0])
        is not None
        and type(value["manager"][1]) is int
        and value["manager"][1] >= 0
        and isinstance(value["manager"][2], str)
        and re.fullmatch(r"[0-9a-f]{32}", value["manager"][2]) is not None
        and isinstance(value["manager"][3], str)
        and re.fullmatch(r":[0-9]+\.[0-9]+", value["manager"][3]) is not None
        and type(value["manager"][4]) is int
        and value["manager"][4] > 1
        and isinstance(value["manager"][5], str)
        and re.fullmatch(r"[0-9]{1,24}", value["manager"][5]) is not None
        and (value["manager"][6] is None or isinstance(value["manager"][6], str))
        and (
            value["manager"][7] is None
            or (type(value["manager"][7]) is int and value["manager"][7] > 0)
        )
        and isinstance(value["object"], str)
        and value["object"].startswith("/org/freedesktop/systemd1/unit/")
        and isinstance(value["registration"], str)
        and re.fullmatch(r"[0-9a-f]{64}", value["registration"]) is not None
        and value["job"] == ["(uo)", "0", "/"]
        and value["list_jobs"] == []
        and isinstance(value["fields"], dict)
        and set(value["fields"]) == set(_STOP_FIELDS)
        and all(isinstance(item, str) for item in value["fields"].values())
    )


def _artifact_hashes(root: Path, state_dir: Path) -> dict[str, str]:
    result = {}
    with _directory(root) as parent:
        root_info = os.fstat(parent)
        for name, mode in (
            ("config.json", 0o600),
            ("owner-installation.json", 0o400),
            ("owner-scope.json", 0o600),
        ):
            result[name] = hashlib.sha256(_read_raw_at(parent, name, mode)).hexdigest()
        with _directory(root / "core-bindings") as binding_parent:
            binding_info = os.fstat(binding_parent)
            binding_identity = (binding_info.st_dev, binding_info.st_ino)
            names = sorted(os.listdir(binding_parent))
        if not 1 <= len(names) <= 32:
            raise OwnerStopProofError("Owner binding inventory is unavailable")
        for core_id in names:
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", core_id):
                raise OwnerStopProofError("Owner binding inventory is malformed")
            directory = root / "core-bindings" / core_id
            with _directory(directory) as binding_parent:
                raw = _read_raw_at(binding_parent, "core-bridge-binding.json", 0o400)
            result[f"core-bindings/{core_id}/core-bridge-binding.json"] = hashlib.sha256(
                raw
            ).hexdigest()
        with _directory(root / "core-bindings") as binding_parent:
            current_info = os.fstat(binding_parent)
            if (current_info.st_dev, current_info.st_ino) != binding_identity or sorted(
                os.listdir(binding_parent)
            ) != names:
                raise OwnerStopProofError("Owner binding inventory changed during capture")
        if (root_info.st_dev, root_info.st_ino) != _directory_identity(root):
            raise OwnerStopProofError("Owner root changed during artifact capture")
    with _directory(state_dir) as parent:
        state_info = os.fstat(parent)
        result["bridge/state/core-grants.json"] = hashlib.sha256(
            _read_raw_at(parent, "core-grants.json", 0o600)
        ).hexdigest()
        if (state_info.st_dev, state_info.st_ino) != _directory_identity(state_dir):
            raise OwnerStopProofError("Owner state changed during artifact capture")
    return result


def _directory_identity(path: Path) -> tuple[int, int]:
    with _directory(path) as parent:
        info = os.fstat(parent)
        return info.st_dev, info.st_ino


def _owner_inputs(root: Path, state_dir: Path, bridge_id: str, generation: str):
    document = _read_owner(root, "config.json", 0o600)
    config = BridgeConfig.from_document(document)
    if (
        config.bridge_id != bridge_id
        or config.state_dir != state_dir
        or config.managed_generation != generation
    ):
        raise OwnerStopProofError("prepared Owner configuration differs")
    installation = _read_owner(root, "owner-installation.json", 0o400)
    if not isinstance(installation, dict):
        raise OwnerStopProofError("Owner installation identity is unavailable")
    from .core_grants_private import _parse_grants

    grant_document = _read_owner(state_dir, "core-grants.json", 0o600)
    actual = _parse_grants(grant_document, bridge_id, config.policies)
    if installation.get("bridge_mode") == "shared":
        from .managed_shared_owner_state import read_shared_owner_state
        from .managed_shared_reconciliation import verify_shared_grants

        state = read_shared_owner_state(root, bridge_id=bridge_id)
        if state.prepared_generation != generation:
            raise OwnerStopProofError("prepared Shared Owner state differs")
        verify_shared_grants(state.expected_grants(), actual)
    elif installation.get("bridge_mode") == "owned":
        from .managed_owner_state import read_owner_state, verify_prepared_grants

        core_id = installation.get("core_id")
        if not isinstance(core_id, str):
            raise OwnerStopProofError("Owner installation identity unavailable")
        state = read_owner_state(root, bridge_id=bridge_id, core_id=core_id)
        verify_prepared_grants(state, generation=generation, grants=actual)
    else:
        raise OwnerStopProofError("Owner installation mode is unavailable")
    return config


@contextmanager
def capture_owner_stop_context(
    bridge_id: str,
    state_dir: Path,
    *,
    generation: str,
    transaction: str,
):
    """Pin one actual managed Owner invocation before the coordinator stops it."""
    from .linux_managed_owner_process import owner_unit_name

    unit = owner_unit_name(bridge_id)
    root = Path.home() / ".config/serverfs-agent-bridge/instances" / bridge_id
    if (
        not re.fullmatch(r"[0-9a-f]{32}", generation)
        or not re.fullmatch(r"[0-9a-f]{32}", transaction)
        or state_dir != root / "bridge/state"
    ):
        raise OwnerStopProofError("Owner stop identity is invalid")
    try:
        with capture_running_owner(bridge_id) as running:
            with _directory(state_dir) as parent:
                _require_manager_lock(parent)
                _require_live_start_fence(state_dir)
                phase, revision, observed_transaction = _read_activation(parent)
                start = read_start_generation(parent)
                state_info = os.fstat(parent)
            config_document = _read_owner(root, "config.json", 0o600)
            config = BridgeConfig.from_document(config_document)
            if (
                phase not in {"blocked", "failed"}
                or revision != generation_revision(generation)
                or observed_transaction != transaction
                or config.bridge_id != bridge_id
                or config.state_dir != state_dir
                or config.managed_generation is None
            ):
                raise OwnerStopProofError("Owner activation transaction differs")
            start_ticks = _proc_start_ticks(running.main_pid)
            boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
            unit_file_path = _owner_unit_template_path(bridge_id)
            unit_file = _unit_file_evidence(unit_file_path)
            if (
                start["pid"] != running.main_pid
                or start["start_ticks"] != start_ticks
                or start["boot_id"] != boot_id
            ):
                raise OwnerStopProofError("Owner start generation differs from native process")
            before = _snapshot(unit)
            fields = before["fields"]
            if (
                before["manager"][0] != start["boot_id"]
                or before["manager"][1] != os.getuid()
                or fields["MainPID"] != str(running.main_pid)
                or fields["InvocationID"] != running.invocation
                or fields["ControlGroup"]
                != "/" + str(running.cgroup.relative_to(Path("/sys/fs/cgroup")))
                or fields["FragmentPath"] != str(unit_file_path)
                or fields["Transient"] != "no"
                or fields["DropInPaths"] != ""
                or fields["NeedDaemonReload"] != "no"
                or not fields["ExecStart"].startswith(
                    "{ path="
                    + str(
                        Path.home()
                        / ".local/share/serverfs-agent-bridge/instances"
                        / bridge_id
                        / "current/.venv/bin/serverfs-agent-bridge"
                    )
                    + " ; argv[]="
                    + str(
                        Path.home()
                        / ".local/share/serverfs-agent-bridge/instances"
                        / bridge_id
                        / "current/.venv/bin/serverfs-agent-bridge"
                    )
                    + " --config "
                    + str(root / "config.json")
                    + " ;"
                )
                or fields["ExecStart"].count("argv[]=") != 1
            ):
                raise OwnerStopProofError("Owner native start identity differs")
            if (state_info.st_dev, state_info.st_ino) != _directory_identity(state_dir):
                raise OwnerStopProofError("Owner state directory changed")
            yield OwnerStopContext(
                bridge_id=bridge_id,
                unit=unit,
                root=root,
                state_dir=state_dir,
                transaction=transaction,
                gate_revision=revision,
                previous_generation=config.managed_generation,
                generation=generation,
                start_generation=start,
                before=before,
                unit_file=unit_file,
                main_pid_start=start_ticks,
                running=running,
            )
    except OwnerStopProofError:
        raise
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        raise OwnerStopProofError(
            f"Owner stop context unavailable ({type(exc).__name__})"
        ) from None


def _read_proof(parent: int) -> dict:
    raw = _read_private_artifact(parent, OWNER_STOP_PROOF, _LIMIT)
    record = json.loads(raw, object_pairs_hook=_pairs)
    fields = {
        "schema",
        "bridge_id",
        "unit",
        "transaction",
        "gate_revision",
        "gate_phase",
        "previous_generation",
        "generation",
        "start_generation",
        "root_identity",
        "state_identity",
        "invocation",
        "main_pid",
        "cgroup",
        "cgroup_identity",
        "before",
        "unit_file",
        "main_pid_start",
        "stop_evidence",
        "artifacts",
    }
    if (
        not isinstance(record, dict)
        or set(record) != fields
        or type(record["schema"]) is not int
        or record["schema"] != 1
        or not isinstance(record["bridge_id"], str)
        or not isinstance(record["unit"], str)
        or not re.fullmatch(r"[0-9a-f]{32}", record["transaction"])
        or not re.fullmatch(r"[0-9a-f]{64}", record["gate_revision"])
        or record["gate_phase"] not in {"blocked", "failed"}
        or not re.fullmatch(r"[0-9a-f]{32}", record["previous_generation"])
        or not re.fullmatch(r"[0-9a-f]{32}", record["generation"])
        or not isinstance(record["start_generation"], dict)
        or not isinstance(record["root_identity"], list)
        or len(record["root_identity"]) != 2
        or not isinstance(record["state_identity"], list)
        or len(record["state_identity"]) != 2
        or not re.fullmatch(r"[0-9a-f]{32}", record["invocation"])
        or type(record["main_pid"]) is not int
        or record["main_pid"] <= 1
        or not isinstance(record["cgroup"], str)
        or not record["cgroup"].startswith("/")
        or not isinstance(record["cgroup_identity"], list)
        or len(record["cgroup_identity"]) != 2
        or not _validate_snapshot_shape(record["before"])
        or not isinstance(record["unit_file"], dict)
        or set(record["unit_file"]) != {"path", "identity", "stamp", "sha256"}
        or not isinstance(record["unit_file"]["path"], str)
        or not Path(record["unit_file"]["path"]).is_absolute()
        or not isinstance(record["unit_file"]["identity"], list)
        or len(record["unit_file"]["identity"]) != 2
        or not isinstance(record["unit_file"]["stamp"], list)
        or len(record["unit_file"]["stamp"]) != 9
        or any(type(value) is not int or value < 0 for value in record["unit_file"]["stamp"])
        or not re.fullmatch(r"[0-9a-f]{64}", record["unit_file"]["sha256"])
        or not isinstance(record["main_pid_start"], str)
        or re.fullmatch(r"[0-9]{1,24}", record["main_pid_start"]) is None
        or not isinstance(record["stop_evidence"], dict)
        or set(record["stop_evidence"])
        != {"manager", "jobs", "cgroup", "cgroup_identity", "main_pid_start"}
        or record["stop_evidence"]["manager"] != record["before"]["manager"]
        or record["stop_evidence"]["jobs"] != []
        or record["stop_evidence"]["cgroup"] != record["cgroup"]
        or record["stop_evidence"]["cgroup_identity"] != record["cgroup_identity"]
        or record["stop_evidence"]["main_pid_start"] != record["main_pid_start"]
        or record["before"]["fields"]["FragmentPath"] != record["unit_file"]["path"]
        or record["before"]["fields"]["Transient"] != "no"
        or record["before"]["fields"]["MainPID"] != str(record["main_pid"])
        or record["before"]["fields"]["InvocationID"] != record["invocation"]
        or record["before"]["fields"]["ControlGroup"] != record["cgroup"]
        or not isinstance(record["artifacts"], dict)
        or not record["artifacts"]
        or any(
            not isinstance(name, str)
            or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
            for name, digest in record["artifacts"].items()
        )
        or any(
            type(value) is not int or value <= 0
            for value in (
                *record["root_identity"],
                *record["state_identity"],
                *record["cgroup_identity"],
                *record["unit_file"]["identity"],
            )
        )
    ):
        raise OwnerStopProofError("Owner stop proof is malformed")
    start = record["start_generation"]
    if (
        set(start) != {"schema", "token", "boot_id", "pid", "start_ticks"}
        or type(start["schema"]) is not int
        or start["schema"] != 1
        or not isinstance(start["token"], str)
        or re.fullmatch(r"[0-9a-f]{32}", start["token"]) is None
        or not isinstance(start["boot_id"], str)
        or re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", start["boot_id"]) is None
        or type(start["pid"]) is not int
        or start["pid"] <= 1
        or not isinstance(start["start_ticks"], str)
        or re.fullmatch(r"[0-9]{1,24}", start["start_ticks"]) is None
        or start["pid"] != record["main_pid"]
        or start["start_ticks"] != record["main_pid_start"]
        or start["boot_id"] != record["before"]["manager"][0]
        or record["before"]["fields"]["MainPID"] != str(record["main_pid"])
    ):
        raise OwnerStopProofError("Owner stop proof start identity is malformed")
    return record


def _write_proof(parent: int, record: dict) -> None:
    raw = json.dumps(record, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    if not 0 < len(raw) <= _LIMIT:
        raise OwnerStopProofError("Owner stop proof is oversized")
    temporary = ".owner-stop-proof-" + os.urandom(12).hex()
    from .managed_owner_state import _create_raw_at

    _create_raw_at(parent, temporary, raw, mode=0o600)
    published = False
    try:
        os.replace(temporary, OWNER_STOP_PROOF, src_dir_fd=parent, dst_dir_fd=parent)
        published = True
        os.fsync(parent)
        if _read_proof(parent) != record:
            raise OwnerStopProofError("Owner stop proof readback differs")
    except BaseException:
        if published:
            try:
                os.unlink(OWNER_STOP_PROOF, dir_fd=parent)
                os.fsync(parent)
            except FileNotFoundError:
                pass
        raise
    finally:
        try:
            os.unlink(temporary, dir_fd=parent)
        except FileNotFoundError:
            pass


def _issue_owner_stop_proof(context: OwnerStopContext) -> None:
    """Persist the original pidfd/cgroup stop observation under the start fence."""
    require_owner_stopped(context.running)
    with hold_start_fence(context.state_dir) as parent:
        _require_manager_lock(parent)
        if read_start_generation(parent) != context.start_generation:
            raise OwnerStopProofError("Owner start generation changed after stop")
        phase, revision, transaction = _read_activation(parent)
        if (
            phase not in {"blocked", "failed"}
            or revision != context.gate_revision
            or transaction != context.transaction
        ):
            raise OwnerStopProofError("Owner activation changed after stop")
        _owner_inputs(context.root, context.state_dir, context.bridge_id, context.generation)
        cgroup = "/" + str(context.running.cgroup.relative_to(Path("/sys/fs/cgroup")))
        cgroup_identity = list(context.running.cgroup_identity)
        unit_file = _unit_file_evidence(_owner_unit_template_path(context.bridge_id))
        if unit_file != context.unit_file:
            raise OwnerStopProofError("Owner unit template changed after start")
        stop_evidence = _stop_evidence(
            unit=context.unit,
            manager_before=context.before["manager"],
            unit_object_before=context.before["object"],
            registration_before=context.before["registration"],
            main_pid=context.running.main_pid,
            main_pid_start=context.main_pid_start,
            cgroup=cgroup,
            cgroup_identity=cgroup_identity,
        )
        artifacts = _artifact_hashes(context.root, context.state_dir)
        root_identity = list(_directory_identity(context.root))
        state_identity = list(_directory_identity(context.state_dir))
        record = {
            "schema": 1,
            "bridge_id": context.bridge_id,
            "unit": context.unit,
            "transaction": transaction,
            "gate_revision": revision,
            "gate_phase": phase,
            "previous_generation": context.previous_generation,
            "generation": context.generation,
            "start_generation": context.start_generation,
            "root_identity": root_identity,
            "state_identity": state_identity,
            "invocation": context.running.invocation,
            "main_pid": context.running.main_pid,
            "main_pid_start": context.main_pid_start,
            "cgroup": cgroup,
            "cgroup_identity": cgroup_identity,
            "before": context.before,
            "unit_file": unit_file,
            "stop_evidence": stop_evidence,
            "artifacts": artifacts,
        }
        _write_proof(parent, record)
        try:
            _require_manager_lock(parent)
            stable = (
                read_start_generation(parent) == context.start_generation
                and _read_activation(parent) == (phase, revision, transaction)
                and _unit_file_evidence(_owner_unit_template_path(context.bridge_id)) == unit_file
                and _stop_evidence(
                    unit=context.unit,
                    manager_before=context.before["manager"],
                    unit_object_before=context.before["object"],
                    registration_before=context.before["registration"],
                    main_pid=context.running.main_pid,
                    main_pid_start=context.main_pid_start,
                    cgroup=cgroup,
                    cgroup_identity=cgroup_identity,
                )
                == stop_evidence
                and _artifact_hashes(context.root, context.state_dir) == artifacts
                and _directory_identity(context.root) == tuple(root_identity)
                and _directory_identity(context.state_dir) == tuple(state_identity)
            )
            if not stable:
                raise OwnerStopProofError("Owner stop proof changed during publication")
        except BaseException:
            try:
                os.unlink(OWNER_STOP_PROOF, dir_fd=parent)
                os.fsync(parent)
            except FileNotFoundError:
                pass
            raise


def _verify_owner_stop_proof(
    state_dir: Path,
    bridge_id: str,
    *,
    generation: str,
    transaction: str,
) -> dict:
    """Independently revalidate a previously witnessed stop without Unit history."""
    from .linux_managed_owner_process import owner_unit_name

    root = Path.home() / ".config/serverfs-agent-bridge/instances" / bridge_id
    unit = owner_unit_name(bridge_id)
    if state_dir != root / "bridge/state":
        raise OwnerStopProofError("Owner stop proof state directory differs")
    with hold_start_fence(state_dir) as parent:
        _require_manager_lock(parent)
        record = _read_proof(parent)
        if (
            record["before"]["manager"][0] != record["start_generation"]["boot_id"]
            or record["before"]["manager"][1] != os.getuid()
            or record["bridge_id"] != bridge_id
            or record["unit"] != unit
            or record["transaction"] != transaction
            or record["generation"] != generation
            or record["gate_revision"] != generation_revision(generation)
            or record["gate_phase"] not in {"blocked", "failed"}
            or record["root_identity"] != list(_directory_identity(root))
            or record["state_identity"] != list(_directory_identity(state_dir))
            or record["start_generation"] != read_start_generation(parent)
        ):
            raise OwnerStopProofError("Owner stop proof binding differs")
        phase, revision, observed_transaction = _read_activation(parent)
        if (
            phase != "failed"
            or revision != record["gate_revision"]
            or observed_transaction != transaction
        ):
            raise OwnerStopProofError("Owner transaction is not durably failed")
        _owner_inputs(root, state_dir, bridge_id, generation)
        unit_file = _unit_file_evidence(_owner_unit_template_path(bridge_id))
        if unit_file != record["unit_file"]:
            raise OwnerStopProofError("Owner unit template changed after stop")
        stop_evidence = _stop_evidence(
            unit=unit,
            manager_before=record["before"]["manager"],
            unit_object_before=record["before"]["object"],
            registration_before=record["before"]["registration"],
            main_pid=record["main_pid"],
            main_pid_start=record["main_pid_start"],
            cgroup=record["cgroup"],
            cgroup_identity=record["cgroup_identity"],
        )
        if stop_evidence != record["stop_evidence"]:
            raise OwnerStopProofError("native Owner stop evidence changed")
        artifacts = _artifact_hashes(root, state_dir)
        if artifacts != record["artifacts"]:
            raise OwnerStopProofError("Owner artifacts changed after stop")
        _require_manager_lock(parent)
        if (
            _read_proof(parent) != record
            or read_start_generation(parent) != record["start_generation"]
            or _read_activation(parent) != (phase, revision, transaction)
            or _unit_file_evidence(_owner_unit_template_path(bridge_id)) != unit_file
            or _stop_evidence(
                unit=unit,
                manager_before=record["before"]["manager"],
                unit_object_before=record["before"]["object"],
                registration_before=record["before"]["registration"],
                main_pid=record["main_pid"],
                main_pid_start=record["main_pid_start"],
                cgroup=record["cgroup"],
                cgroup_identity=record["cgroup_identity"],
            )
            != stop_evidence
            or _artifact_hashes(root, state_dir) != artifacts
        ):
            raise OwnerStopProofError("Owner stop proof changed during verification")
        return record


def issue_owner_stop_proof(context: OwnerStopContext) -> None:
    try:
        _issue_owner_stop_proof(context)
    except OwnerStopProofError:
        raise
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        raise OwnerStopProofError("Owner stop proof issuance refused") from None


def verify_owner_stop_proof(
    state_dir: Path,
    bridge_id: str,
    *,
    generation: str,
    transaction: str,
) -> dict:
    try:
        return _verify_owner_stop_proof(
            state_dir,
            bridge_id,
            generation=generation,
            transaction=transaction,
        )
    except OwnerStopProofError:
        raise
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        raise OwnerStopProofError("Owner stop proof verification refused") from None
