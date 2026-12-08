"""Fixture-only stop receipt experiment. No product entry or recovery authority.

Use only random synthetic unit names and private test state. This deliberately
does not certify Core topology, provider containment or transactional recovery.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shlex
import subprocess
import sys
from pathlib import Path

from serverfs_agent_bridge.linux_managed_owner_process import (
    _capture,
    _cgroup_path,
    _identity,
    _populated,
    require_owner_stopped,
)
from serverfs_agent_bridge.managed_owner_gate import _directory, _pairs, _private_file, _read

NAME = "recovery-stop.json"
LIMIT = 16384
HISTORY = (
    "StateChangeTimestampMonotonic",
    "InactiveExitTimestampMonotonic",
    "ActiveEnterTimestampMonotonic",
    "ActiveExitTimestampMonotonic",
    "InactiveEnterTimestampMonotonic",
    "ExecMainStartTimestampMonotonic",
    "ExecMainExitTimestampMonotonic",
)
FIELDS = (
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
    *HISTORY,
)
HASH_FIELDS = (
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
)
STOP_FIELDS = (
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
    "CollectMode",
    "UnitFileState",
    *HISTORY,
)
REGISTRATION_FIELDS = (
    *HASH_FIELDS,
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
OPTIONAL_OMITTED_FIELDS = frozenset(
    {
        "EnvironmentFiles",
        "ExecStartPost",
        "ExecStartPre",
        "ExecStop",
        "ExecStopPost",
    }
)


class Refused(ValueError):
    pass


def _run(*args):
    result = subprocess.run(args, capture_output=True, text=True, timeout=15, check=False)
    if result.returncode:
        raise Refused("native query unavailable")
    return result.stdout.strip()


def _bus(method, *args):
    return shlex.split(
        _run(
            "busctl",
            "--user",
            "--no-pager",
            "call",
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            method,
            *args,
        )
    )


def _property(destination, path, interface, name):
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


def manager():
    bus = _bus("GetId")
    name = _bus("GetNameOwner", "s", "org.freedesktop.systemd1")
    if len(bus) != 2 or bus[0] != "s" or not re.fullmatch(r"[0-9a-f]{32}", bus[1]):
        raise Refused("bus identity unavailable")
    if len(name) != 2 or name[0] != "s" or not name[1].startswith(":"):
        raise Refused("manager identity unavailable")
    pid = _bus("GetConnectionUnixProcessID", "s", name[1])
    if len(pid) != 2 or pid[0] != "u" or not pid[1].isdigit() or int(pid[1]) <= 1:
        raise Refused("manager process unavailable")
    proc = Path("/proc") / pid[1]
    start = (proc / "stat").read_text().rpartition(") ")[2].split()[19]
    if not start.isdigit() or proc.stat().st_uid != os.getuid():
        raise Refused("manager process identity differs")
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    if not re.fullmatch(r"[0-9a-f-]{36}", boot):
        raise Refused("boot identity unavailable")
    try:
        version = _property(
            name[1], "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager", "Version"
        )
        if len(version) != 2 or version[0] != "s":
            raise Refused("manager version unavailable")
        version_value = version[1]
    except Refused:
        version_value = None
    try:
        timestamp = _property(
            name[1],
            "/org/freedesktop/systemd1",
            "org.freedesktop.systemd1.Manager",
            "UserspaceTimestampMonotonic",
        )
        if len(timestamp) != 2 or timestamp[0] != "t" or not timestamp[1].isdigit():
            raise Refused("manager startup timestamp unavailable")
        timestamp_value = int(timestamp[1]) or None
    except Refused:
        timestamp_value = None
    if _bus("GetId") != bus or _bus("GetNameOwner", "s", "org.freedesktop.systemd1") != name:
        raise Refused("manager changed")
    return [
        boot,
        os.getuid(),
        bus[1],
        name[1],
        int(pid[1]),
        start,
        version_value,
        timestamp_value,
    ]


def fixture_unit(unit):
    if not re.fullmatch(r"serverfs-v28-receipt-[0-9a-f]{12}\.service", unit):
        raise Refused("not an isolated fixture unit")
    return unit


def _registration_fingerprint(fields):
    if any(key not in fields for key in REGISTRATION_FIELDS):
        raise Refused("unit registration fields unavailable")
    selected = {key: fields[key] for key in REGISTRATION_FIELDS}
    raw = json.dumps(selected, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(b"serverfs-systemd-registration-v1\\0" + raw).hexdigest()


def _parse_target_jobs(raw, unit):
    values = shlex.split(raw)
    if len(values) < 2 or values[0] != "a(usssoo)" or not values[1].isdigit():
        raise Refused("manager job inventory unavailable")
    count = int(values[1])
    if len(values) != 2 + count * 6:
        raise Refused("manager job inventory incomplete")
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
            raise Refused("manager job inventory malformed")
        if name == unit:
            selected.append([job_id, kind, state])
    return selected


def _complete_fields(fields, unit):
    missing = set(FIELDS) - set(fields)
    if missing - OPTIONAL_OMITTED_FIELDS:
        raise Refused("unit fields unavailable:" + ",".join(sorted(missing)))
    for key in missing:
        fields[key] = ""
    if set(fields) != set(FIELDS) or fields["Id"] != unit:
        raise Refused("unit identity unavailable")
    return fields


def _safe_snapshot(manager_identity, object_path, fields, unit_job, unit_jobs):
    if set(fields) != set(FIELDS) or set(STOP_FIELDS) - set(fields):
        raise Refused("unit fields unavailable")
    if unit_job != ["(uo)", "0", "/"] or unit_jobs:
        raise Refused("unit job present or unverified")
    return {
        "manager": manager_identity,
        "object": object_path,
        "registration": _registration_fingerprint(fields),
        "job": unit_job,
        "list_jobs": unit_jobs,
        "fields": {key: fields[key] for key in STOP_FIELDS},
    }


def snapshot(unit):
    fixture_unit(unit)
    m = manager()

    def get_unit():
        try:
            return shlex.split(
                _run(
                    "busctl",
                    "--user",
                    "--no-pager",
                    "call",
                    m[3],
                    "/org/freedesktop/systemd1",
                    "org.freedesktop.systemd1.Manager",
                    "GetUnit",
                    "s",
                    unit,
                )
            )
        except Refused:
            raise Refused("unit history unavailable") from None

    # GetUnit does not load a discarded unit. Never use LoadUnit to reconstruct history.
    obj = get_unit()
    if len(obj) != 2 or obj[0] != "o" or not obj[1].startswith("/org/freedesktop/systemd1/unit/"):
        raise Refused("unit history unavailable")

    def fields():
        raw = _run(
            "systemctl",
            "--user",
            "show",
            "--all",
            "--no-pager",
            "--property=" + ",".join(FIELDS),
            unit,
        )
        result = _pairs(line.split("=", 1) for line in raw.splitlines())
        return _complete_fields(result, unit)

    def job():
        return shlex.split(
            _run(
                "busctl",
                "--user",
                "--no-pager",
                "get-property",
                m[3],
                obj[1],
                "org.freedesktop.systemd1.Unit",
                "Job",
            )
        )

    def list_jobs():
        return _parse_target_jobs(
            _run(
                "busctl",
                "--user",
                "--no-pager",
                "call",
                m[3],
                "/org/freedesktop/systemd1",
                "org.freedesktop.systemd1.Manager",
                "ListJobs",
            ),
            unit,
        )

    first = fields()
    unit_job = job()
    unit_jobs = list_jobs()
    if (
        first["LoadState"] != "loaded"
        or first["KillMode"] != "control-group"
        or first["SendSIGKILL"] != "yes"
        or first["Delegate"] != "no"
        or first["Restart"] != "on-failure"
        or first["DropInPaths"]
        or first["NeedDaemonReload"] != "no"
        or not re.fullmatch(r"[0-9a-f]{32}", first["InvocationID"])
        or first["InvocationID"] == "0" * 32
        or not first["NRestarts"].isdigit()
        or not first["CollectMode"]
        or not first["UnitFileState"]
        or any(not first[key].isdigit() for key in HISTORY)
    ):
        raise Refused("unit registration or history unverified")
    safe = _safe_snapshot(m, obj[1], first, unit_job, unit_jobs)
    if first != fields() or get_unit() != obj or manager() != m:
        raise Refused("native snapshot changed")
    if job() != unit_job or list_jobs() != unit_jobs:
        raise Refused("native job inventory changed")
    return safe


def _stopped(snap, unit, cgroup, identity, invocation):
    f = snap["fields"]
    if (
        not isinstance(invocation, str)
        or not re.fullmatch(r"[0-9a-f]{32}", invocation)
        or invocation == "0" * 32
        or f["InvocationID"] != invocation
        or f["Id"] != unit
        or f["ActiveState"] != "inactive"
        or f["SubState"] != "dead"
        or f["MainPID"] != "0"
        or f["ControlPID"] != "0"
        or not f["ExecMainPID"].isdigit()
        or int(f["ExecMainPID"]) <= 1
        or not f["ControlGroupId"].isdigit()
        or int(f["ControlGroupId"]) <= 0
        or any(int(f[key]) <= 0 for key in HISTORY)
        or f["ControlGroup"] not in {"", cgroup}
    ):
        raise Refused("stopped native history unverified")
    path = _cgroup_path(cgroup, unit)
    try:
        current = _identity(path)
    except FileNotFoundError:
        if path.is_symlink() or not path.parent.is_dir():
            raise Refused("cgroup absence unverified") from None
    else:
        if list(current) != identity or _populated(path):
            raise Refused("cgroup changed or populated")


def _read_receipt(parent):
    fd = os.open(NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        before = _private_file(stream.fileno())
        raw = stream.read(LIMIT + 1)
        after = _private_file(stream.fileno())
        named = os.stat(NAME, dir_fd=parent, follow_symlinks=False)

        def stamp(info):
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

        if (
            not 0 < len(raw) == before.st_size <= LIMIT
            or stamp(before) != stamp(after)
            or stamp(after) != stamp(named)
        ):
            raise Refused("receipt changed or oversized")
    record = json.loads(raw, object_pairs_hook=_pairs)
    if (
        not isinstance(record, dict)
        or set(record)
        != {
            "schema",
            "directory",
            "journal",
            "unit",
            "invocation",
            "cgroup",
            "identity",
            "stop",
        }
        or type(record["schema"]) is not int
        or record["schema"] != 1
    ):
        raise Refused("receipt schema invalid")
    return record


def _write_receipt(parent, record):
    raw = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
    if not 0 < len(raw) <= LIMIT:
        raise Refused("receipt oversized")
    name = ".receipt-" + secrets.token_hex(12)
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, NAME, src_dir_fd=parent, dst_dir_fd=parent)
        os.fsync(parent)
        if _read_receipt(parent) != record:
            raise Refused("receipt readback differs")
    finally:
        try:
            os.unlink(name, dir_fd=parent)
        except FileNotFoundError:
            pass


def _invalidate(parent):
    try:
        os.unlink(NAME, dir_fd=parent)
    except FileNotFoundError:
        pass
    os.fsync(parent)


def _directory_id(parent):
    info = os.fstat(parent)
    return [info.st_dev, info.st_ino]


def issue(directory, unit):
    """Test A only: operate on the random fixture, never a named product Owner."""
    fixture_unit(unit)
    with _directory(directory) as parent:
        _invalidate(parent)
        journal = list(_read(parent))
        if journal[0] != "failed":
            raise Refused("fixture journal not failed")
        with _capture(unit) as old:
            before = snapshot(unit)
            f = before["fields"]
            if f["InvocationID"] != old.invocation or f["MainPID"] != str(old.main_pid):
                raise Refused("running identity changed")
            _run("systemctl", "--user", "stop", unit)
            require_owner_stopped(old)
            print("LIVE_PIDFD_CGROUP_STOP=PASS", flush=True)
            stopped = snapshot(unit)
            cgroup = f["ControlGroup"]
            identity = list(old.cgroup_identity)
            _stopped(stopped, unit, cgroup, identity, old.invocation)
            end = stopped["fields"]
            if (
                before["manager"] != stopped["manager"]
                or before["object"] != stopped["object"]
                or before["registration"] != stopped["registration"]
                or before["job"] != stopped["job"]
                or before["list_jobs"] != stopped["list_jobs"]
                or end["InvocationID"] != old.invocation
                or end["ExecMainPID"] != str(old.main_pid)
                or end["ControlGroupId"] != f["ControlGroupId"]
                or end["NRestarts"] != f["NRestarts"]
                or any(
                    f[k] != end[k] or int(f[k]) <= 0
                    for k in (
                        "ExecMainStartTimestampMonotonic",
                        "ActiveEnterTimestampMonotonic",
                        "InactiveExitTimestampMonotonic",
                    )
                )
                or int(end["ExecMainExitTimestampMonotonic"])
                <= int(f["ExecMainStartTimestampMonotonic"])
                or list(_read(parent)) != journal
                or snapshot(unit) != stopped
            ):
                raise Refused("stop continuity unverified")
            require_owner_stopped(old)
            _write_receipt(
                parent,
                {
                    "schema": 1,
                    "directory": _directory_id(parent),
                    "journal": journal,
                    "unit": unit,
                    "invocation": old.invocation,
                    "cgroup": cgroup,
                    "identity": identity,
                    "stop": stopped,
                },
            )


def verify(directory, unit):
    """Test B only: re-observe native history without any old process handle."""
    fixture_unit(unit)
    with _directory(directory) as parent:
        record = _read_receipt(parent)
        journal = list(_read(parent))
        if (
            record["unit"] != unit
            or record["directory"] != _directory_id(parent)
            or journal[0] != "failed"
            or record["journal"] != journal
            or not isinstance(record["invocation"], str)
            or not re.fullmatch(r"[0-9a-f]{32}", record["invocation"])
            or record["invocation"] == "0" * 32
            or not isinstance(record["cgroup"], str)
            or not isinstance(record["identity"], list)
            or len(record["identity"]) != 2
            or any(type(i) is not int or i <= 0 for i in record["identity"])
        ):
            raise Refused("receipt binding differs")
        stop = record["stop"]
        if (
            not isinstance(stop, dict)
            or set(stop) != {"manager", "object", "registration", "job", "list_jobs", "fields"}
            or not isinstance(stop["fields"], dict)
            or set(stop["fields"]) != set(STOP_FIELDS)
            or not isinstance(stop["registration"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", stop["registration"])
            or not isinstance(stop["manager"], list)
            or not isinstance(stop["object"], str)
        ):
            raise Refused("receipt stop snapshot malformed")
        observed = snapshot(unit)
        if observed != stop:
            raise Refused("native history changed")
        _stopped(observed, unit, record["cgroup"], record["identity"], record["invocation"])
        if (
            _read_receipt(parent) != record
            or list(_read(parent)) != journal
            or snapshot(unit) != observed
        ):
            raise Refused("verification changed")


def observe(directory, unit):
    """Read-only independent observation; absence never recreates a unit."""
    with _directory(directory):
        value = snapshot(unit)["fields"]
        if (
            value["ActiveState"] != "inactive"
            or value["SubState"] != "dead"
            or any(int(value[key]) <= 0 for key in HISTORY)
        ):
            raise Refused("stopped native history unverified")


if __name__ == "__main__":
    try:
        operation, directory, unit = sys.argv[1:]
        {"issue": issue, "verify": verify, "observe": observe}[operation](Path(directory), unit)
    except Refused as exc:
        print("REFUSED:" + str(exc), flush=True)
        raise SystemExit(3) from None
    except (OSError, ValueError, TypeError, KeyError, IndexError, subprocess.SubprocessError):
        print("REFUSED:incomplete native or private evidence", flush=True)
        raise SystemExit(3) from None
    print(
        "NATIVE_STOP_RECEIPT="
        + {
            "issue": "ISSUED",
            "verify": "VERIFIED",
            "observe": "HISTORY_AVAILABLE",
        }[operation],
        flush=True,
    )
