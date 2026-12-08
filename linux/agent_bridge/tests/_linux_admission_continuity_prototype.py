"""Fixture-only admission continuity experiment, not a recovery controller."""

from __future__ import annotations

import os
import signal
import sys
from pathlib import Path

from serverfs_mcp.managed_activation import ActivationRecord, hold_activation

import _linux_stop_receipt_prototype as receipt
from serverfs_agent_bridge.managed_owner_gate import (
    _directory,
    _read,
    generation_revision,
    owner_admission,
)

OLD = "1" * 32
NEW = "2" * 32
TX_OLD = "a" * 32
TX_NEW = "b" * 32


def absent(parent):
    try:
        os.stat(receipt.NAME, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return True
    return False


def crash_at(selected, point):
    if selected == point:
        os.kill(os.getpid(), signal.SIGKILL)


def fenced_admission(directory, generation):
    """Additional prototype guard; no effect on actual product startup."""
    with _directory(directory) as parent:
        if not absent(parent):
            raise receipt.Refused("stop receipt still present")
        check = owner_admission(directory, generation)
        if check is None or not check() or not absent(parent):
            raise receipt.Refused("startup admission unverified")

    def current():
        with _directory(directory) as parent:
            return absent(parent) and check() and absent(parent)

    return current


def initialize(directory):
    with hold_activation(directory) as write:
        write(ActivationRecord("failed", generation_revision(OLD), TX_OLD))
        with _directory(directory) as parent:
            # Synthetic evidence for the ordering experiment, NOT a stop proof.
            receipt._write_receipt(
                parent,
                {
                    "schema": 1,
                    "directory": receipt._directory_id(parent),
                    "journal": list(_read(parent)),
                    "unit": "serverfs-v28-receipt-012345abcdef.service",
                    "invocation": "c" * 32,
                    "cgroup": "/fixture/serverfs-v28-receipt-012345abcdef.service",
                    "identity": [1, 2],
                    "stop": {"synthetic": True},
                },
            )


def verify_candidate(directory):
    """Check only receipt/journal continuity; never certify actual stop."""
    with hold_activation(directory), _directory(directory) as parent:
        item = receipt._read_receipt(parent)
        journal = list(_read(parent))
        if (
            journal != ["failed", generation_revision(OLD), TX_OLD]
            or item["journal"] != journal
            or item["directory"] != receipt._directory_id(parent)
            or item["stop"] != {"synthetic": True}
        ):
            raise receipt.Refused("candidate evidence incomplete")
        for generation in (OLD, NEW):
            try:
                owner_admission(directory, generation)
            except ValueError:
                continue
            raise receipt.Refused("unexpected live admission")
        if receipt._read_receipt(parent) != item or list(_read(parent)) != journal:
            raise receipt.Refused("candidate changed")


def advance(directory, point):
    with hold_activation(directory) as write, _directory(directory) as parent:
        record = receipt._read_receipt(parent)
        if (
            record["journal"] != list(_read(parent))
            or record["journal"] != ["failed", generation_revision(OLD), TX_OLD]
            or record["directory"] != receipt._directory_id(parent)
            or record["stop"] != {"synthetic": True}
        ):
            raise receipt.Refused("candidate differs")
        crash_at(point, "before-invalidate")
        if point == "unlink-before-fsync":
            os.unlink(receipt.NAME, dir_fd=parent)
            crash_at(point, "unlink-before-fsync")
        if point == "fsync-fails":
            # Real unlink, injected persistence failure. No authorization follows.
            os.unlink(receipt.NAME, dir_fd=parent)
            raise OSError("injected directory fsync failure")
        receipt._invalidate(parent)
        if not absent(parent):
            raise receipt.Refused("receipt invalidation unverified")
        print("INVALIDATION_FSYNC_RETURNED", flush=True)
        crash_at(point, "after-invalidate")
        revision = generation_revision(NEW)
        write(ActivationRecord("blocked", revision, TX_NEW))
        crash_at(point, "after-block")
        write(ActivationRecord("authorized", revision, TX_NEW))
        crash_at(point, "after-authorize")
        # Fresh OS process, never inherit the authorization lock descriptor.
        import subprocess

        child = subprocess.run(
            [sys.executable, "-B", __file__, "probe", str(directory), NEW],
            close_fds=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if child.returncode != 0 or child.stdout.strip() != "ADMITTED":
            raise receipt.Refused("new admission refused")
        print("NEW_GENERATION_ADMITTED", flush=True)
        crash_at(point, "after-admission")
        write(ActivationRecord("applied", revision, TX_NEW))
        crash_at(point, "after-apply")


def stop_fact(directory, unit):
    """Capture historical stop, without depending on systemd retaining the unit."""
    from serverfs_agent_bridge.linux_managed_owner_process import _capture, require_owner_stopped

    receipt.fixture_unit(unit)
    with hold_activation(directory) as write, _directory(directory) as parent:
        if list(_read(parent)) != ["applied", generation_revision(OLD), TX_OLD]:
            raise receipt.Refused("fixture did not start from applied state")
        if not absent(parent):
            raise receipt.Refused("unexpected prior receipt")
        manager = receipt.manager()
        with _capture(unit) as old:
            write(ActivationRecord("failed", generation_revision(OLD), TX_OLD))
            receipt._run("systemctl", "--user", "stop", unit)
            require_owner_stopped(old)
            if receipt.manager() != manager:
                raise receipt.Refused("manager changed during stop")
            journal = list(_read(parent))
            if journal != ["failed", generation_revision(OLD), TX_OLD]:
                raise receipt.Refused("failed fence changed")
            receipt._write_receipt(
                parent,
                {
                    "schema": 1,
                    "directory": receipt._directory_id(parent),
                    "journal": journal,
                    "unit": unit,
                    "invocation": old.invocation,
                    "cgroup": "/" + str(old.cgroup.relative_to("/sys/fs/cgroup")),
                    "identity": list(old.cgroup_identity),
                    "stop": {"native_fixture": True, "manager": manager},
                },
            )
            print("NATIVE_FIXTURE_STOP_FACT_PUBLISHED", flush=True)


def verify_native_candidate(directory, unit):
    """Only a conditional fixture result; not a product recovery proof."""
    from serverfs_agent_bridge.linux_managed_owner_process import _show

    receipt.fixture_unit(unit)
    with hold_activation(directory), _directory(directory) as parent:
        item = receipt._read_receipt(parent)
        journal = list(_read(parent))
        if (
            item["unit"] != unit
            or item["directory"] != receipt._directory_id(parent)
            or item["journal"] != journal
            or journal != ["failed", generation_revision(OLD), TX_OLD]
            or item["stop"] != {"native_fixture": True, "manager": receipt.manager()}
        ):
            raise receipt.Refused("native fixture receipt differs")

        def current():
            fields = _show(unit)
            if (
                fields["LoadState"] not in {"loaded", "not-found"}
                or fields["ActiveState"] != "inactive"
                or fields["SubState"] != "dead"
                or fields["MainPID"] != "0"
                or fields["ControlPID"] != "0"
                or fields["ControlGroup"] not in {"", item["cgroup"]}
            ):
                raise receipt.Refused("fixture not inactive")
            # Check current jobs, not historical invocation/timestamps. No
            # job output is interpreted as permission to restart anything.
            jobs = receipt._run("systemctl", "--user", "list-jobs", "--no-legend", "--no-pager")
            if any(unit in line.split() for line in jobs.splitlines()):
                raise receipt.Refused("fixture job present")
            path = receipt._cgroup_path(item["cgroup"], unit)
            try:
                identity = receipt._identity(path)
            except FileNotFoundError:
                if path.is_symlink():
                    raise receipt.Refused("fixture cgroup redirected") from None
            else:
                if list(identity) != item["identity"] or receipt._populated(path):
                    raise receipt.Refused("fixture cgroup changed or populated")
            for generation in (OLD, NEW):
                try:
                    owner_admission(directory, generation)
                except ValueError:
                    continue
                raise receipt.Refused("unexpected admission")

        current()
        if receipt._read_receipt(parent) != item or list(_read(parent)) != journal:
            raise receipt.Refused("fixture records changed")
        current()
        if item["stop"]["manager"] != receipt.manager():
            raise receipt.Refused("fixture manager changed")
        print("CONDITIONAL_NATIVE_CONTINUITY=VERIFIED", flush=True)


def fixture_service(directory, generation):
    """Synthetic service: admission before work; recheck until stop or fencing."""
    import time

    try:
        check = fenced_admission(directory, generation)
    except ValueError:
        print("FIXTURE_START_REFUSED", flush=True)
        return
    (directory / "admitted").write_text(generation)
    # Remain a synthetic process until the manager's actual native stop.
    # Once fenced, do not perform any additional work.
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline and check():
        time.sleep(0.05)
    while time.monotonic() < deadline:
        time.sleep(0.05)


def main():
    operation, raw, *args = sys.argv[1:]
    directory = Path(raw)
    if operation == "init":
        initialize(directory)
    elif operation == "candidate":
        verify_candidate(directory)
    elif operation == "advance":
        advance(directory, args[0])
    elif operation == "probe":
        if not fenced_admission(directory, args[0])():
            raise receipt.Refused("not admitted")
        print("ADMITTED", flush=True)
    elif operation == "stop-fact":
        stop_fact(directory, args[0])
    elif operation == "native-candidate":
        verify_native_candidate(directory, args[0])
    elif operation == "fixture-service":
        fixture_service(directory, args[0])
    elif operation == "baseline":
        if not owner_admission(directory, args[0])():
            raise receipt.Refused("not admitted")
        print("ADMITTED", flush=True)
    else:
        raise receipt.Refused("unknown fixture operation")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, TypeError, KeyError):
        print("REFUSED", flush=True)
        raise SystemExit(3) from None
