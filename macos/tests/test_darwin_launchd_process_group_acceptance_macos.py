"""Opt-in live proof for launchd process-group cleanup and KeepAlive ordering.

A disposable LaunchAgent's first invocation starts a same-process-group child
and exits unsuccessfully. KeepAlive starts a second invocation, which checks
the old child immediately on entry. This proves launchd cleans the old job
group before the replacement generation begins. No ServerFS Login Item or
installed service is registered or modified.
"""

from __future__ import annotations

import json
import os
import plistlib
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

if sys.platform != "darwin" or os.environ.get("SERVERFS_LAUNCHD_PROCESS_GROUP_ACCEPTANCE") != "1":
    pytest.skip(
        "explicit disposable launchd process-group acceptance required",
        allow_module_level=True,
    )

is_github_hosted = (
    os.environ.get("GITHUB_ACTIONS") == "true"
    and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
)
if not is_github_hosted:
    pytest.fail(
        "live launchd process-group acceptance is restricted to a disposable GitHub-hosted runner"
    )


def _process_state(pid: int) -> str | None:
    result = subprocess.run(
        ["/bin/ps", "-p", str(pid), "-o", "stat="],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    value = result.stdout.strip()
    return value or None


def _wait_process_gone(pid: int, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = _process_state(pid)
        if state is None or state.startswith("Z"):
            return True
        time.sleep(0.05)
    state = _process_state(pid)
    return state is None or state.startswith("Z")


def _job_is_loaded(domain: str, label: str) -> bool:
    result = subprocess.run(
        ["launchctl", "print", f"{domain}/{label}"],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    return result.returncode == 0


def test_launchd_cleans_old_group_before_keepalive_restart(tmp_path: Path) -> None:
    uid = os.getuid()
    domain = f"gui/{uid}"
    label = f"com.ntlx.serverfs.ci-process-group.{secrets.token_hex(12)}"
    plist_path = tmp_path / f"{label}.plist"
    first_path = tmp_path / "first.json"
    restart_path = tmp_path / "restart.json"
    stop_path = tmp_path / "stop"
    stdout_path = tmp_path / "launchd.stdout.log"
    stderr_path = tmp_path / "launchd.stderr.log"
    process_pids: set[int] = set()
    child_pid: int | None = None

    script = """
import json
import os
import subprocess
import sys
import time
from pathlib import Path

root = Path(sys.argv[1])
first_path = root / "first.json"
restart_path = root / "restart.json"
stop_path = root / "stop"

if not first_path.exists():
    child = subprocess.Popen(["/bin/sleep", "120"])
    record = {
        "main_pid": os.getpid(),
        "main_pgid": os.getpgrp(),
        "child_pid": child.pid,
        "child_pgid": os.getpgid(child.pid),
    }
    with first_path.open("x", encoding="utf-8") as stream:
        json.dump(record, stream)
    raise SystemExit(1)

first = json.loads(first_path.read_text(encoding="utf-8"))
probe = subprocess.run(
    ["/bin/ps", "-p", str(first["child_pid"]), "-o", "stat="],
    capture_output=True,
    text=True,
    timeout=5,
    check=False,
)
state = probe.stdout.strip() or None
record = {
    "main_pid": os.getpid(),
    "main_pgid": os.getpgrp(),
    "previous_child_pid": first["child_pid"],
    "previous_child_state": state,
}
with restart_path.open("x", encoding="utf-8") as stream:
    json.dump(record, stream)

while not stop_path.exists():
    time.sleep(0.05)
raise SystemExit(0)
"""
    document = {
        "Label": label,
        "ProgramArguments": [sys.executable, "-c", script, str(tmp_path)],
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "AbandonProcessGroup": False,
        "ProcessType": "Background",
        "ThrottleInterval": 1,
        "StandardOutPath": str(stdout_path),
        "StandardErrorPath": str(stderr_path),
    }
    plist_path.write_bytes(plistlib.dumps(document))

    try:
        bootstrapped = subprocess.run(
            ["launchctl", "bootstrap", domain, str(plist_path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert bootstrapped.returncode == 0, bootstrapped.stderr

        deadline = time.monotonic() + 45
        first = None
        restarted = None
        while time.monotonic() < deadline:
            if first_path.is_file() and first is None:
                try:
                    first = json.loads(first_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    pass
            if restart_path.is_file():
                try:
                    restarted = json.loads(restart_path.read_text(encoding="utf-8"))
                    break
                except (OSError, json.JSONDecodeError):
                    pass
            time.sleep(0.05)

        assert isinstance(first, dict), (
            "first launchd generation did not publish its process identity"
        )
        assert set(first) == {"main_pid", "main_pgid", "child_pid", "child_pgid"}
        assert type(first["main_pid"]) is int and first["main_pid"] > 1
        assert type(first["main_pgid"]) is int and first["main_pgid"] > 1
        assert first["main_pgid"] != os.getpgrp(), (
            "launchd job inherited the test runner process group"
        )
        assert type(first["child_pid"]) is int and first["child_pid"] > 1
        assert first["child_pgid"] == first["main_pgid"], (
            "fixture child escaped the first launchd job process group"
        )
        process_pids.add(first["main_pid"])
        child_pid = first["child_pid"]

        assert isinstance(restarted, dict), "KeepAlive did not start a replacement generation"
        assert set(restarted) == {
            "main_pid",
            "main_pgid",
            "previous_child_pid",
            "previous_child_state",
        }
        assert type(restarted["main_pid"]) is int and restarted["main_pid"] > 1
        assert type(restarted["main_pgid"]) is int and restarted["main_pgid"] > 1
        process_pids.add(restarted["main_pid"])
        assert restarted["previous_child_pid"] == child_pid
        state = restarted["previous_child_state"]
        assert state is None or state.startswith("Z"), (
            f"launchd restarted the job before cleaning its previous process group: {state!r}"
        )

        stop_path.touch()
        assert _wait_process_gone(restarted["main_pid"]), "replacement launchd job did not exit"
        assert _wait_process_gone(child_pid), "old launchd child remained alive after replacement"
    finally:
        stop_path.touch(exist_ok=True)
        subprocess.run(
            ["launchctl", "bootout", f"{domain}/{label}"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        cleanup_pids = process_pids | ({child_pid} if child_pid is not None else set())
        for pid in cleanup_pids:
            if _wait_process_gone(pid, timeout=1):
                continue
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            if not _wait_process_gone(pid, timeout=3):
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                assert _wait_process_gone(pid, timeout=3), (
                    f"temporary launchd process {pid} could not be cleaned up"
                )
        assert not _job_is_loaded(domain, label), "temporary launchd job remained registered"
