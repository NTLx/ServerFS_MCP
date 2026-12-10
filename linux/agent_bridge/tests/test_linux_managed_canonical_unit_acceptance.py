"""Opt-in acceptance of the installed canonical Linux Bridge unit template.

This fixture starts only a uniquely named disposable instance. It uses the
installed template and the production service-action/stop-proof code, but a
small helper that starts a new-session descendant instead of a Bridge runtime.
Other tests cover the real Bridge process, signed IPC and policy lifecycle.
"""

from __future__ import annotations

import os
import pwd
import shlex
import shutil
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from serverfs_agent_bridge.linux_managed_owner_process import (
    capture_running_owner,
    require_inactive_owner,
    require_owner_stopped,
)


def _ctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["systemctl", "--user", *args],
        capture_output=True,
        text=True,
        timeout=25,
        check=False,
    )


def _value(unit: str, property_name: str) -> str:
    result = _ctl("show", unit, f"--property={property_name}", "--value")
    if result.returncode:
        raise RuntimeError("native fixture unit state unavailable")
    return result.stdout.strip()


def _wait_active(unit: str, expected: str) -> None:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            if _value(unit, "ActiveState") == expected:
                return
        except RuntimeError:
            pass
        time.sleep(0.1)
    pytest.fail(f"canonical fixture unit did not become {expected}")


def _wait_child_pid(path: Path, timeout: float = 15.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            pid = int(path.read_text(encoding="ascii").strip())
            if pid > 1 and Path(f"/proc/{pid}/stat").is_file():
                return pid
        except (OSError, ValueError):
            pass
        time.sleep(0.05)
    pytest.fail("canonical fixture descendant did not publish a live PID")


def _proc_state(pid: int) -> str | None:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
    except FileNotFoundError:
        return None
    tail = raw[raw.rfind(")") + 2 :]
    fields = tail.split()
    return fields[0] if fields else None


def _assert_process_exited(pid: int, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _proc_state(pid) in {None, "Z", "X"}:
            return
        time.sleep(0.05)
    pytest.fail(f"canonical fixture descendant {pid} survived Owner stop")


def _assert_child_in_owner_cgroup(owner, pid: int) -> None:
    relative = "/" + str(owner.cgroup.relative_to(Path("/sys/fs/cgroup")))
    memberships = Path(f"/proc/{pid}/cgroup").read_text(encoding="ascii").splitlines()
    assert f"0::{relative}" in memberships


def _assert_child_starts_new_session(pid: int) -> None:
    assert os.getsid(pid) == pid


def _ensure_directory_chain(
    path: Path,
    *,
    label: str,
    private: bool,
    created: list[tuple[Path, tuple[int, int]]],
) -> None:
    home = Path.home().resolve()
    try:
        relative = path.relative_to(home)
    except ValueError:
        pytest.fail(f"{label} parent is outside the user home")

    current = home
    for index, part in enumerate(relative.parts):
        current = current / part
        final = index == len(relative.parts) - 1
        created_now = False
        try:
            info = current.lstat()
        except FileNotFoundError:
            try:
                current.mkdir(mode=0o700)
                created_now = True
                info = current.lstat()
            except OSError:
                pytest.fail(f"{label} parent component {part} cannot be prepared")
        if not stat.S_ISDIR(info.st_mode):
            pytest.fail(f"{label} parent component {part} is not a real directory")
        if created_now:
            created.append((current, (info.st_dev, info.st_ino)))
        if info.st_uid != os.getuid():
            pytest.fail(f"{label} parent component {part} has a different owner")
        if info.st_mode & 0o022:
            pytest.fail(f"{label} parent component {part} is group/world writable")
        if final and private and stat.S_IMODE(info.st_mode) != 0o700:
            pytest.fail(f"{label} instances parent is not mode 0700")


def test_installed_canonical_template_starts_and_stops_exact_owner():
    if os.environ.get("SERVERFS_MANAGED_CANONICAL_UNIT_ACCEPTANCE") != "1":
        pytest.skip("explicit canonical user-unit acceptance opt-in required")
    if sys.platform != "linux" or os.getuid() == 0:
        pytest.fail("non-root Linux user service required")
    if (
        os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
    ):
        pytest.fail("canonical unit acceptance is restricted to a disposable GitHub-hosted runner")

    systemctl = shutil.which("systemctl")
    if not systemctl:
        pytest.fail("systemctl is required on the hosted runner")

    home = Path.home().resolve()
    if home != Path(pwd.getpwuid(os.getuid()).pw_dir).resolve():
        pytest.fail("HOME differs from the systemd user home")

    manager = _ctl("show", "--property=Version")
    if manager.returncode:
        pytest.fail("native user systemd manager unavailable")

    linux = Path(__file__).resolve().parents[2]
    source_template = linux / "deployment/linux/serverfs-agent-bridge@.service"
    template = home / ".config/systemd/user/serverfs-agent-bridge@.service"
    if source_template.is_symlink() or not source_template.is_file():
        pytest.fail("reviewed canonical Bridge unit template is unavailable")
    template_bytes = source_template.read_bytes()

    config_parent = home / ".config/serverfs-agent-bridge/instances"
    app_parent = home / ".local/share/serverfs-agent-bridge/instances"
    bridge_id = "v28u-" + uuid.uuid4().hex[:10]
    unit = f"serverfs-agent-bridge@{bridge_id}.service"
    config_root = config_parent / bridge_id
    app_root = app_parent / bridge_id
    created_parents: list[tuple[Path, tuple[int, int]]] = []
    created_config = False
    created_app = False
    config_identity = None
    app_identity = None
    template_created = False
    template_identity = None
    try:
        _ensure_directory_chain(
            config_parent, label="config", private=True, created=created_parents
        )
        _ensure_directory_chain(
            app_parent, label="application", private=False, created=created_parents
        )
        _ensure_directory_chain(
            template.parent, label="systemd template", private=False, created=created_parents
        )
        if template.exists() or template.is_symlink():
            pytest.fail("clean hosted runner required; refusing to replace an existing template")
        if any(path.exists() or path.is_symlink() for path in (config_root, app_root)):
            pytest.fail("random canonical fixture identity already exists")
        if _value(unit, "LoadState") != "not-found":
            pytest.fail("random canonical fixture unit already exists")

        from serverfs_agent_bridge.linux_v0250_install import install_template

        if install_template(source_template) != template:
            raise RuntimeError("canonical Bridge template installed at an unexpected path")
        template_created = True
        template_info = template.lstat()
        if (
            not stat.S_ISREG(template_info.st_mode)
            or template_info.st_uid != os.getuid()
            or template_info.st_nlink != 1
            or template_info.st_mode & 0o022
            or template.read_bytes() != template_bytes
        ):
            raise RuntimeError("installed canonical Bridge unit differs from the reviewed template")
        template_identity = (template_info.st_dev, template_info.st_ino)
        reloaded = _ctl("daemon-reload")
        if reloaded.returncode:
            raise RuntimeError("native user manager reload failed")

        config_root.mkdir(mode=0o700)
        created_config = True
        config_info = config_root.lstat()
        if (
            not stat.S_ISDIR(config_info.st_mode)
            or config_info.st_uid != os.getuid()
            or stat.S_IMODE(config_info.st_mode) != 0o700
        ):
            raise RuntimeError("canonical fixture config root is not private")
        config_identity = (config_info.st_dev, config_info.st_ino)
        app_root.mkdir(mode=0o700)
        created_app = True
        app_info = app_root.lstat()
        if (
            not stat.S_ISDIR(app_info.st_mode)
            or app_info.st_uid != os.getuid()
            or stat.S_IMODE(app_info.st_mode) != 0o700
        ):
            raise RuntimeError("canonical fixture application root is not private")
        app_identity = (app_info.st_dev, app_info.st_ino)
        release = app_root / "releases" / "canonical-fixture"
        bindir = release / ".venv" / "bin"
        bindir.mkdir(parents=True, mode=0o700)
        entrypoint = bindir / "serverfs-agent-bridge"
        detached_child = shlex.join(
            [
                sys.executable,
                "-c",
                (
                    "import os,time; os.setsid(); "
                    "open('child.pid','w').write(str(os.getpid())); time.sleep(600)"
                ),
            ]
        )
        entrypoint.write_text(
            f"#!/bin/sh\n{detached_child} &\nwait\n",
            encoding="utf-8",
        )
        entrypoint.chmod(0o700)
        (app_root / "current").symlink_to(release.relative_to(app_root), target_is_directory=True)
        config = config_root / "config.json"
        config.write_text("{}\n", encoding="utf-8")
        config.chmod(0o600)

        from serverfs_agent_bridge.linux_managed_owner_update import _service_action

        # This is the production registration check: exact installed template,
        # executable/config paths, no drop-ins and no pending daemon reload.
        _service_action(bridge_id, None)
        child_pid_file = app_root / "current" / "child.pid"
        _service_action(bridge_id, "start")
        _wait_active(unit, "active")
        first_child = _wait_child_pid(child_pid_file)
        _assert_child_starts_new_session(first_child)

        with capture_running_owner(bridge_id) as first:
            first_invocation = first.invocation
            _assert_child_in_owner_cgroup(first, first_child)
            _service_action(bridge_id, "stop")
            require_owner_stopped(first)
        _wait_active(unit, "inactive")
        assert _value(unit, "MainPID") == "0"
        _assert_process_exited(first_child)

        child_pid_file.unlink()
        _service_action(bridge_id, "start")
        _wait_active(unit, "active")
        second_child = _wait_child_pid(child_pid_file)
        _assert_child_starts_new_session(second_child)
        with capture_running_owner(bridge_id) as second:
            assert second.invocation != first_invocation
            _assert_child_in_owner_cgroup(second, second_child)
            _service_action(bridge_id, "stop")
            require_owner_stopped(second)
        _wait_active(unit, "inactive")
        assert _value(unit, "MainPID") == "0"
        _assert_process_exited(second_child)
    finally:
        load_state = _value(unit, "LoadState")
        if load_state != "not-found":
            stopped = _ctl("stop", unit)
            if stopped.returncode:
                raise RuntimeError("canonical fixture service cleanup failed")
        require_inactive_owner(bridge_id)
        if _value(unit, "MainPID") != "0":
            raise RuntimeError("canonical fixture MainPID remains after cleanup")
        if (
            created_config
            and config_identity is not None
            and (config_root.exists() or config_root.is_symlink())
        ):
            info = config_root.lstat()
            if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != config_identity:
                raise RuntimeError("canonical fixture config root changed before cleanup")
            shutil.rmtree(config_root)
        if (
            created_app
            and app_identity is not None
            and (app_root.exists() or app_root.is_symlink())
        ):
            info = app_root.lstat()
            if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != app_identity:
                raise RuntimeError("canonical fixture application root changed before cleanup")
            shutil.rmtree(app_root)
        if template_created:
            template_info = template.lstat()
            if (
                not stat.S_ISREG(template_info.st_mode)
                or (template_info.st_dev, template_info.st_ino) != template_identity
                or template_info.st_uid != os.getuid()
                or template_info.st_nlink != 1
                or template_info.st_mode & 0o022
                or template.read_bytes() != template_bytes
            ):
                raise RuntimeError("canonical Bridge template changed during fixture execution")
            template.unlink()
            reloaded = _ctl("daemon-reload")
            if reloaded.returncode or _value(unit, "LoadState") != "not-found":
                raise RuntimeError("canonical Bridge template cleanup could not be verified")
        for directory, identity in reversed(created_parents):
            try:
                info = directory.lstat()
                if stat.S_ISDIR(info.st_mode) and (info.st_dev, info.st_ino) == identity:
                    directory.rmdir()
            except OSError:
                pass
