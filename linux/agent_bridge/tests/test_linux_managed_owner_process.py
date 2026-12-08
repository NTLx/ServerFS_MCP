"""Native cgroup-v2 proof against a uniquely named synthetic user service."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
import uuid

import pytest

from serverfs_agent_bridge.linux_managed_owner_process import (
    OwnerProcessError,
    _capture,
    _cgroup_path,
    _exited,
    _open_pidfd,
    require_owner_stopped,
)


def test_native_owner_snapshot_refuses_queued_job(monkeypatch):
    from serverfs_agent_bridge import linux_managed_owner_process as process

    fields = dict.fromkeys(process._FIELDS, "")
    fields.update(
        Id="fixture.service",
        LoadState="loaded",
        ActiveState="inactive",
        SubState="dead",
        MainPID="0",
        ControlPID="0",
        Job="42",
    )

    def show(*args, **kwargs):
        return subprocess.CompletedProcess(
            args, 0, stdout="".join(f"{key}={value}\n" for key, value in fields.items())
        )

    monkeypatch.setattr(process.subprocess, "run", show)
    with pytest.raises(OwnerProcessError, match="lifecycle job remains pending"):
        process._show("fixture.service")
    for idle in ("", "0"):
        fields["Job"] = idle
        assert process._show("fixture.service") == fields
    del fields["Job"]
    with pytest.raises(OwnerProcessError, match="state unavailable"):
        process._show("fixture.service")


@pytest.mark.parametrize("raw", ["", "/", "/other.service", "/../fixture.service"])
def test_cgroup_path_refuses_foreign_or_ambiguous_unit(raw):
    with pytest.raises(OwnerProcessError):
        _cgroup_path(raw, "fixture.service")


def test_pidfd_native_wrapper_and_libc_fallback(monkeypatch):
    fd = _open_pidfd(os.getpid())
    try:
        assert not _exited(fd)
        assert not os.get_inheritable(fd)
    finally:
        os.close(fd)

    monkeypatch.delattr(os, "pidfd_open", raising=False)
    fd = _open_pidfd(os.getpid())
    try:
        assert not _exited(fd)
        assert not os.get_inheritable(fd)
    finally:
        os.close(fd)


def test_native_owner_stop_proves_main_and_detached_child_exit(tmp_path, monkeypatch):
    systemctl = shutil.which("systemctl")
    systemd_run = shutil.which("systemd-run")
    if not systemctl or not systemd_run or not os.path.exists("/sys/fs/cgroup/cgroup.controllers"):
        pytest.skip("systemd and unified cgroup required")
    monkeypatch.setenv(
        "XDG_RUNTIME_DIR", os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    )

    def ctl(*args):
        return subprocess.run(
            [systemctl, "--user", *args],
            capture_output=True,
            text=True,
            timeout=20,
        )

    if ctl("show", "--property=Version").returncode:
        pytest.skip("native user systemd manager unavailable")
    unit = "serverfs-v28-process-fixture-" + uuid.uuid4().hex[:12] + ".service"
    assert ctl("show", unit, "--property=LoadState", "--value").stdout.strip() == "not-found"
    pid_path = tmp_path / "child-pid"
    script = """
import pathlib, subprocess, sys, time
child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True
)
pathlib.Path(sys.argv[1]).write_text(str(child.pid))
time.sleep(120)
"""
    result = subprocess.run(
        [
            systemd_run,
            "--user",
            "--unit",
            unit,
            "--property=Type=exec",
            "--property=KillMode=control-group",
            "--property=SendSIGKILL=yes",
            "--property=Delegate=no",
            sys.executable,
            "-c",
            script,
            str(pid_path),
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    child_fd = None
    try:
        deadline = time.monotonic() + 10
        while not pid_path.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert pid_path.is_file()
        child_fd = _open_pidfd(int(pid_path.read_text()))
        assert not _exited(child_fd)
        with _capture(unit) as evidence:
            with pytest.raises(OwnerProcessError):
                require_owner_stopped(evidence)
            assert ctl("stop", unit).returncode == 0
            require_owner_stopped(evidence)
            assert _exited(child_fd)
    finally:
        if child_fd is not None:
            os.close(child_fd)
        ctl("stop", unit)
