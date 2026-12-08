"""Real process interruptions against the fixture-only admission ordering."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest
from serverfs_mcp.managed_activation import ActivationRecord, hold_activation, read_record

import _linux_admission_continuity_prototype as prototype
from _linux_stop_receipt_prototype import NAME
from serverfs_agent_bridge.managed_owner_gate import generation_revision

HELPER = Path(prototype.__file__).resolve()


def run(directory, operation, *args):
    return subprocess.run(
        [sys.executable, "-B", str(HELPER), operation, str(directory), *args],
        capture_output=True,
        text=True,
        timeout=15,
        close_fds=True,
    )


@pytest.fixture
def state(tmp_path):
    directory = tmp_path.resolve() / "state"
    directory.mkdir(mode=0o700)
    result = run(directory, "init")
    assert result.returncode == 0, result.stderr
    return directory


def test_old_receipt_is_not_native_stop_proof(state):
    assert run(state, "candidate").returncode == 0
    for generation in (prototype.OLD, prototype.NEW):
        assert run(state, "probe", generation).returncode == 3


@pytest.mark.parametrize(
    ("point", "phase", "receipt_present", "candidate", "new_admission"),
    [
        ("before-invalidate", "failed", True, 0, 3),
        ("unlink-before-fsync", "failed", False, 3, 3),
        ("fsync-fails", "failed", False, 3, 3),
        ("after-invalidate", "failed", False, 3, 3),
        ("after-block", "blocked", False, 3, 3),
        ("after-authorize", "authorized", False, 3, 3),
        ("after-admission", "authorized", False, 3, 3),
        ("after-apply", "applied", False, 3, 0),
        ("complete", "applied", False, 3, 0),
    ],
)
def test_interruption_order(state, point, phase, receipt_present, candidate, new_admission):
    old_receipt = (state / NAME).read_bytes()
    result = run(state, "advance", point)
    expected_exit = 0 if point == "complete" else 3 if point == "fsync-fails" else -signal.SIGKILL
    assert result.returncode == expected_exit, result.stderr
    assert read_record(state).phase == phase
    assert (state / NAME).exists() == receipt_present
    if receipt_present:
        assert (state / NAME).read_bytes() == old_receipt
    if point in {"before-invalidate", "unlink-before-fsync", "fsync-fails"}:
        assert "INVALIDATION_FSYNC_RETURNED" not in result.stdout
    else:
        assert "INVALIDATION_FSYNC_RETURNED" in result.stdout
    if point in {"after-admission", "after-apply", "complete"}:
        assert result.stdout.splitlines() == [
            "INVALIDATION_FSYNC_RETURNED",
            "NEW_GENERATION_ADMITTED",
        ]
    else:
        assert "NEW_GENERATION_ADMITTED" not in result.stdout
    journal_before = (state / "activation.json").read_bytes()
    assert run(state, "candidate").returncode == candidate
    assert run(state, "probe", prototype.OLD).returncode == 3
    assert run(state, "probe", prototype.NEW).returncode == new_admission
    assert (state / "activation.json").read_bytes() == journal_before
    print(f"CRASH_POINT={point}:PHASE={phase}:CANDIDATE={candidate}:NEW={new_admission}")


def test_existing_gate_does_not_enforce_receipt_invalidation(state):
    revision = generation_revision(prototype.NEW)
    with hold_activation(state) as write:
        write(ActivationRecord("blocked", revision, prototype.TX_NEW))
        write(ActivationRecord("authorized", revision, prototype.TX_NEW))
        assert (state / NAME).exists()
        assert run(state, "baseline", prototype.NEW).returncode == 0
        assert run(state, "probe", prototype.NEW).returncode == 3
    assert run(state, "baseline", prototype.NEW).returncode == 3
    assert run(state, "candidate").returncode == 3
    print("BASELINE_RECEIPT_BLIND=CONFIRMED")


def test_stale_receipt_replay_and_busy_manager(state):
    proof = state / NAME
    old_receipt = proof.read_bytes()
    with hold_activation(state):
        assert run(state, "candidate").returncode == 3
        assert run(state, "advance", "complete").returncode == 3
        assert proof.read_bytes() == old_receipt
    assert run(state, "advance", "complete").returncode == 0
    proof.write_bytes(old_receipt)
    proof.chmod(0o600)
    # Old evidence cannot match the next transaction, even if a later failure occurs.
    with hold_activation(state) as write:
        write(ActivationRecord("failed", generation_revision(prototype.NEW), prototype.TX_NEW))
    assert run(state, "candidate").returncode == 3
    assert run(state, "probe", prototype.NEW).returncode == 3


def test_missing_journal_is_not_recreated(state):
    (state / "activation.json").unlink()
    before = (state / NAME).read_bytes()
    assert run(state, "candidate").returncode == 3
    assert run(state, "advance", "complete").returncode == 3
    assert not (state / "activation.json").exists()
    assert (state / NAME).read_bytes() == before
    assert run(state, "probe", prototype.OLD).returncode == 3


def test_real_fsync_error_refuses_before_authorization(state, monkeypatch):
    def fail(_):
        raise OSError("injected persistence failure")

    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(OSError, match="persistence"):
        prototype.advance(state, "complete")
    assert read_record(state).phase == "failed"
    assert not (state / NAME).exists()
    assert run(state, "probe", prototype.NEW).returncode == 3


def test_native_stop_then_independent_admission_continuity(tmp_path):
    import shutil
    import time
    import uuid

    from serverfs_agent_bridge.linux_managed_owner_process import _capture, _exited, _open_pidfd

    if os.environ.get("SERVERFS_STOP_RECEIPT_EXPERIMENT") != "1":
        pytest.skip("opt-in isolated systemd experiment")
    if not all(shutil.which(cmd) for cmd in ("systemctl", "systemd-run", "busctl")):
        pytest.skip("native systemd tools unavailable")
    if not Path("/sys/fs/cgroup/cgroup.controllers").is_file():
        pytest.skip("unified cgroup unavailable")

    def command(*args):
        return subprocess.run(args, capture_output=True, text=True, timeout=45, close_fds=True)

    def ctl(*args):
        return command("systemctl", "--user", *args)

    if ctl("show", "--property=Version").returncode:
        pytest.skip("user manager unavailable")

    directory = tmp_path.resolve() / "state"
    directory.mkdir(mode=0o700)
    with hold_activation(directory) as write:
        write(ActivationRecord("applied", generation_revision(prototype.OLD), prototype.TX_OLD))
    unit = "serverfs-v28-receipt-" + uuid.uuid4().hex[:12] + ".service"
    assert ctl("show", unit, "--property=LoadState", "--value").stdout.strip() == "not-found"
    linux = HELPER.parents[2]
    pythonpath = str(linux / "src") + ":" + str(linux / "agent_bridge/src")
    fd = None
    attempted = False
    try:
        attempted = True
        started = command(
            "systemd-run",
            "--user",
            "--unit",
            unit,
            "--property=Type=exec",
            "--property=KillMode=control-group",
            "--property=SendSIGKILL=yes",
            "--property=Delegate=no",
            "--property=Restart=on-failure",
            "--setenv=PYTHONPATH=" + pythonpath,
            sys.executable,
            "-B",
            str(HELPER),
            "fixture-service",
            str(directory),
            prototype.OLD,
        )
        assert started.returncode == 0, started.stderr
        marker = directory / "admitted"
        deadline = time.monotonic() + 10
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.read_text() == prototype.OLD
        with _capture(unit) as running:
            fd = _open_pidfd(running.main_pid)
        a = run(directory, "stop-fact", unit)
        print(a.stdout, end="")
        assert a.returncode == 0, a.stderr
        assert _exited(fd)
        assert read_record(directory).phase == "failed"
        proof = (directory / NAME).read_bytes()
        journal = (directory / "activation.json").read_bytes()
        # New processes do not inherit A's pidfd or activation lock.
        b = run(directory, "native-candidate", unit)
        print(b.stdout, end="")
        assert b.returncode in {0, 3}, b.stderr
        for generation in (prototype.OLD, prototype.NEW):
            assert run(directory, "probe", generation).returncode == 3
        time.sleep(3)
        c = run(directory, "native-candidate", unit)
        print(c.stdout, end="")
        assert c.returncode in {0, 3}, c.stderr
        assert (directory / NAME).read_bytes() == proof
        assert (directory / "activation.json").read_bytes() == journal
        assert marker.read_text() == prototype.OLD
        verdict = "AVAILABLE" if b.returncode == c.returncode == 0 else "NOT_VERIFIED"
        print("NATIVE_CONDITIONAL_CANDIDATE=" + verdict)
    finally:
        if attempted:
            result = ctl("stop", unit)
            if result.returncode:
                assert ctl("show", unit, "--property=LoadState", "--value").stdout.strip() == (
                    "not-found"
                )
        if fd is not None:
            try:
                assert _exited(fd)
            finally:
                os.close(fd)
        print("NATIVE_ADMISSION_FIXTURE_CLEANUP=PASS")
