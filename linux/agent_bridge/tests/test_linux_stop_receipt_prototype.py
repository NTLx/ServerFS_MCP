"""Bounded stop-receipt experiment; test pass is not recovery acceptance."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

import _linux_stop_receipt_prototype as receipt
from serverfs_agent_bridge.linux_managed_owner_process import _exited, _open_pidfd

UNIT = "serverfs-v28-receipt-012345abcdef.service"
HELPER = Path(receipt.__file__).resolve()


def journal(directory, transaction="a" * 32):
    path = directory / "activation.json"
    path.write_text(
        json.dumps(
            {
                "schema": 1,
                "phase": "failed",
                "revision": "b" * 64,
                "transaction": transaction,
            }
        )
    )
    path.chmod(0o600)
    return path


@pytest.fixture
def private(tmp_path):
    directory = tmp_path.resolve() / "state"
    directory.mkdir(mode=0o700)
    journal(directory)
    return directory


def fake_record(directory):
    info = directory.stat()
    fields = {key: "1" for key in receipt.STOP_FIELDS}
    fields.update(
        {
            "Id": UNIT,
            "LoadState": "loaded",
            "ActiveState": "inactive",
            "SubState": "dead",
            "MainPID": "0",
            "ControlPID": "0",
            "ExecMainPID": "42",
            "ExecMainCode": "1",
            "ExecMainStatus": "0",
            "ControlGroup": "/fixture/" + UNIT,
            "ControlGroupId": "12",
            "InvocationID": "c" * 32,
            "NRestarts": "0",
            "CollectMode": "inactive",
            "UnitFileState": "transient",
        }
    )
    return {
        "schema": 1,
        "directory": [info.st_dev, info.st_ino],
        "journal": ["failed", "b" * 64, "a" * 32],
        "unit": UNIT,
        "invocation": "c" * 32,
        "cgroup": "/fixture/" + UNIT,
        "identity": [11, 12],
        "stop": {
            "manager": ["fixture"],
            "object": "/org/freedesktop/systemd1/unit/serverfs_v28_receipt",
            "registration": "d" * 64,
            "job": ["(uo)", "0", "/"],
            "list_jobs": [],
            "fields": fields,
        },
    }


def test_stopped_requires_exact_nonzero_invocation(tmp_path, monkeypatch):
    cgroup = tmp_path / "cgroup"
    cgroup.mkdir()
    monkeypatch.setattr(receipt, "_cgroup_path", lambda *_: cgroup)
    monkeypatch.setattr(receipt, "_identity", lambda _: (11, 12))
    monkeypatch.setattr(receipt, "_populated", lambda _: False)
    stop = fake_record(tmp_path)["stop"]
    receipt._stopped(stop, UNIT, "/fixture/" + UNIT, [11, 12], "c" * 32)
    for invocation in ("", "0" * 32, "e" * 32):
        stop["fields"]["InvocationID"] = invocation
        with pytest.raises(receipt.Refused, match="stopped native history"):
            receipt._stopped(stop, UNIT, "/fixture/" + UNIT, [11, 12], "c" * 32)


def test_safe_snapshot_hashes_registration_without_persisting_raw_values():
    fields = {key: "value" for key in receipt.FIELDS}
    fields.update(
        {
            "InvocationID": "a" * 32,
            "NRestarts": "0",
            "CollectMode": "inactive",
            "UnitFileState": "transient",
            "Environment": "API_TOKEN=do-not-persist",
            "ExecStart": "{ path=/private/worker }",
        }
    )
    safe = receipt._safe_snapshot(
        ["manager"],
        "/org/freedesktop/systemd1/unit/fixture",
        fields,
        ["(uo)", "0", "/"],
        [],
    )
    encoded = json.dumps(safe)
    assert "do-not-persist" not in encoded
    assert "/private/worker" not in encoded
    assert "Environment" not in safe["fields"]
    assert len(safe["registration"]) == 64


def test_optional_empty_systemd_properties_can_be_omitted():
    fields = {key: "value" for key in receipt.FIELDS}
    fields["Id"] = UNIT
    for key in receipt.OPTIONAL_OMITTED_FIELDS:
        fields.pop(key)
    completed = receipt._complete_fields(fields, UNIT)
    assert set(completed) == set(receipt.FIELDS)
    assert all(completed[key] == "" for key in receipt.OPTIONAL_OMITTED_FIELDS)

    fields.pop("InvocationID")
    with pytest.raises(receipt.Refused, match="InvocationID"):
        receipt._complete_fields(fields, UNIT)


def test_registration_fingerprint_tracks_restart_and_collect_policy():
    fields = {key: "value" for key in receipt.REGISTRATION_FIELDS}
    first = receipt._registration_fingerprint(fields)
    fields["NRestarts"] = "1"
    second = receipt._registration_fingerprint(fields)
    fields["CollectMode"] = "inactive-or-failed"
    third = receipt._registration_fingerprint(fields)
    assert len({first, second, third}) == 3


def test_list_jobs_parser_is_bounded_and_detects_target():
    assert receipt._parse_target_jobs("a(usssoo) 0", UNIT) == []
    raw = (
        f'a(usssoo) 1 7 "{UNIT}" "stop" "running" '
        '"/org/freedesktop/systemd1/job/7" '
        '"/org/freedesktop/systemd1/unit/serverfs_v28_receipt"'
    )
    assert receipt._parse_target_jobs(raw, UNIT) == [["7", "stop", "running"]]
    with pytest.raises(receipt.Refused, match="inventory incomplete"):
        receipt._parse_target_jobs("a(usssoo) 1 7", UNIT)


def write(directory, record):
    with receipt._directory(directory) as parent:
        receipt._write_receipt(parent, record)


def test_private_roundtrip_and_binding_refusal(private, monkeypatch):
    record = fake_record(private)
    monkeypatch.setattr(receipt, "snapshot", lambda _: record["stop"])
    monkeypatch.setattr(receipt, "_stopped", lambda *args: None)
    write(private, record)
    receipt.verify(private, UNIT)
    proof = private / receipt.NAME
    before = proof.read_bytes()
    with pytest.raises(ValueError, match="binding"):
        receipt.verify(private, "serverfs-v28-receipt-111111abcdef.service")
    journal(private, "d" * 32)
    with pytest.raises(ValueError, match="binding"):
        receipt.verify(private, UNIT)
    assert proof.read_bytes() == before
    assert (private / "activation.json").read_text().find("d" * 32) >= 0


@pytest.mark.parametrize("damage", ["missing", "duplicate", "oversized", "mode", "link", "symlink"])
def test_bad_receipt_refuses_without_mutation(private, damage, monkeypatch):
    write(private, fake_record(private))
    proof = private / receipt.NAME
    if damage == "missing":
        proof.unlink()
    elif damage == "duplicate":
        proof.write_text('{"schema":1,"schema":1}')
    elif damage == "oversized":
        proof.write_bytes(b"x" * (receipt.LIMIT + 1))
    elif damage == "mode":
        proof.chmod(0o644)
    elif damage == "link":
        os.link(proof, private / "hardlink")
    elif damage == "symlink":
        proof.rename(private / "target")
        proof.symlink_to("target")
    journal_before = (private / "activation.json").read_bytes()
    monkeypatch.setattr(
        receipt, "snapshot", lambda _: pytest.fail("bad receipt queried native state")
    )
    with pytest.raises((ValueError, OSError)):
        receipt.verify(private, UNIT)
    assert (private / "activation.json").read_bytes() == journal_before


def test_changed_history_and_consumed_receipt_refuse(private, monkeypatch):
    record = fake_record(private)
    write(private, record)
    monkeypatch.setattr(receipt, "snapshot", lambda _: {"manager": ["changed"], "fields": {}})
    with pytest.raises(ValueError, match="history changed"):
        receipt.verify(private, UNIT)
    with receipt._directory(private) as parent:
        receipt._invalidate(parent)
    with pytest.raises(FileNotFoundError):
        receipt.verify(private, UNIT)


def test_failure_before_atomic_publication(private, monkeypatch):
    def failed_fsync(_):
        raise OSError("injected fsync failure")

    with receipt._directory(private) as parent:
        monkeypatch.setattr(os, "fsync", failed_fsync)
        with pytest.raises(OSError):
            receipt._write_receipt(parent, fake_record(private))
    assert not (private / receipt.NAME).exists()
    assert sorted(p.name for p in private.iterdir()) == ["activation.json"]


@pytest.mark.parametrize("registration", ["transient", "runtime-file"])
def test_native_stop_receipt_independent_processes(private, registration):
    if os.environ.get("SERVERFS_STOP_RECEIPT_EXPERIMENT") != "1":
        pytest.skip("opt-in isolated systemd stop receipt experiment")
    if not all(shutil.which(cmd) for cmd in ("systemctl", "systemd-run", "busctl")):
        pytest.skip("native systemd tools unavailable")
    if not Path("/sys/fs/cgroup/cgroup.controllers").is_file():
        pytest.skip("unified cgroup unavailable")
    unit = "serverfs-v28-receipt-" + uuid.uuid4().hex[:12] + ".service"
    child_file = private / "child"
    script = private / "fixture.py"
    script.write_text(
        "import pathlib, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'],"
        " start_new_session=True)\n"
        "pathlib.Path(sys.argv[1]).write_text(str(child.pid))\n"
        "time.sleep(120)\n"
    )

    def run(*args):
        return subprocess.run(args, capture_output=True, text=True, timeout=45, close_fds=True)

    def ctl(*args):
        return run("systemctl", "--user", *args)

    def independent(operation):
        result = run(sys.executable, "-B", str(HELPER), operation, str(private), unit)
        print(
            f"{registration}:{operation}:exit={result.returncode}:{result.stdout.strip()}",
            flush=True,
        )
        assert result.returncode in {0, 3}, result.stderr
        return result

    if ctl("show", "--property=Version").returncode:
        pytest.skip("user manager unavailable")
    # GetUnit is a non-loading query, unlike show/LoadUnit.
    assert (
        run(
            "busctl",
            "--user",
            "call",
            "org.freedesktop.systemd1",
            "/org/freedesktop/systemd1",
            "org.freedesktop.systemd1.Manager",
            "GetUnit",
            "s",
            unit,
        ).returncode
        != 0
    )
    runtime_file = None
    created_directory = None
    child_fd = None
    launched = False
    try:
        if registration == "transient":
            result = run(
                "systemd-run",
                "--user",
                "--unit",
                unit,
                "--property=Type=exec",
                "--property=KillMode=control-group",
                "--property=SendSIGKILL=yes",
                "--property=Delegate=no",
                "--property=Restart=on-failure",
                "--property=RestartSec=2s",
                sys.executable,
                str(script),
                str(child_file),
            )
        else:
            runtime = Path(f"/run/user/{os.getuid()}/systemd/user")
            parent = runtime.parent
            if (
                not parent.is_dir()
                or parent.resolve() != parent
                or parent.stat().st_uid != os.getuid()
                or parent.stat().st_mode & 0o022
            ):
                pytest.skip("trusted runtime unit parent unavailable; no global reload")
            # Only an empty runtime directory may be created, and only if
            # its trusted parent already exists. Never edit persistent units.
            try:
                runtime.mkdir(mode=0o700)
            except FileExistsError:
                pass
            else:
                info = runtime.stat()
                created_directory = (runtime, info.st_dev, info.st_ino)
            if (
                not runtime.is_dir()
                or runtime.resolve() != runtime
                or runtime.stat().st_uid != os.getuid()
                or runtime.stat().st_mode & 0o022
            ):
                pytest.skip("runtime unit directory is not trusted")
            target = runtime / unit
            # Unique runtime file only, no daemon-reload, enable, or production template edit.
            with target.open("x") as stream:
                runtime_file = target
                stream.write(
                    "[Service]\nType=simple\nRestart=on-failure\nRestartSec=2s\n"
                    "KillMode=control-group\nSendSIGKILL=yes\nDelegate=no\nExecStart="
                    + " ".join(
                        json.dumps(s) for s in (sys.executable, str(script), str(child_file))
                    )
                    + "\n"
                )
            result = ctl("start", unit)
            if result.returncode and "not found" in result.stderr.lower():
                pytest.skip("runtime fixture not discoverable without global reload")
        assert result.returncode == 0, result.stderr
        launched = True
        deadline = time.monotonic() + 10
        while not child_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert child_file.is_file()
        child_fd = _open_pidfd(int(child_file.read_text()))
        assert not _exited(child_fd)
        before = (private / "activation.json").read_bytes()
        a = independent("issue")
        assert "LIVE_PIDFD_CGROUP_STOP=PASS" in a.stdout, a.stdout
        assert _exited(child_fd)
        # A has exited, and subprocess.run(close_fds=True) passed no live proof.
        immediate = independent("observe")
        b = independent("verify")
        time.sleep(65)  # No unit handle/helper is held across the >60s GC observation window.
        delayed = independent("observe")
        c = independent("verify")
        if a.returncode != 0:
            assert b.returncode == c.returncode == 3
            assert not (private / receipt.NAME).exists()
        if immediate.returncode == 3:
            assert b.returncode == 3
        if delayed.returncode == 3:
            assert c.returncode == 3
        available = a.returncode == b.returncode == c.returncode == 0
        verdict = "AVAILABLE" if available else "NOT_VERIFIED"
        print(f"{registration}:CROSS_PROCESS_CONTINUITY={verdict}", flush=True)
        assert (private / "activation.json").read_bytes() == before
        print(f"{registration}:REFUSAL_OR_PROOF_TEST=PASS", flush=True)
    finally:
        if launched or runtime_file is not None:
            result = ctl("stop", unit)
            if result.returncode:
                assert ctl("show", unit, "--property=LoadState", "--value").stdout.strip() == (
                    "not-found"
                )
        if child_fd is not None:
            try:
                assert _exited(child_fd)
            finally:
                os.close(child_fd)
        if runtime_file is not None:
            runtime_file.unlink()
        if created_directory is not None:
            directory, dev, ino = created_directory
            info = directory.lstat()
            assert (info.st_dev, info.st_ino) == (dev, ino)
            # Never remove another actor's files or an occupied directory.
            if not any(directory.iterdir()):
                directory.rmdir()
        if launched:
            print(f"{registration}:FIXTURE_CLEANUP=PASS", flush=True)
