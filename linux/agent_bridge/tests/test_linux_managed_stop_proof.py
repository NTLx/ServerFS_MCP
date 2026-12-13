"""Pure Owner stop-proof state and native-continuity tests."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from serverfs_agent_bridge import linux_managed_stop_proof as proof
from serverfs_agent_bridge.linux_managed_owner_process import RunningOwner
from serverfs_agent_bridge.linux_managed_start_fence import (
    OWNER_STOP_PROOF,
    advance_start_generation,
    hold_start_fence,
    read_start_generation,
)
from serverfs_agent_bridge.managed_owner_gate import generation_revision

UNIT = "serverfs-agent-bridge@fixture.service"
BRIDGE = "fixture"
GENERATION = "a" * 32
PREVIOUS = "b" * 32
TRANSACTION = "c" * 32
INVOCATION = "d" * 32
CGROUP = "/user.slice/serverfs-agent-bridge@fixture.service"
BOOT = "01234567-89ab-cdef-0123-456789abcdef"


def _snapshot(*, stopped: bool, main_pid: int = 321, boot_id: str = BOOT):
    manager = [boot_id, os.getuid(), "a" * 32, ":1.27", 123, "456", "systemd 257", 789]
    executable = (
        Path.home()
        / ".local/share/serverfs-agent-bridge/instances"
        / BRIDGE
        / "current/.venv/bin/serverfs-agent-bridge"
    )
    config = Path.home() / ".config/serverfs-agent-bridge/instances" / BRIDGE / "config.json"
    fields = {name: "1" for name in proof._STOP_FIELDS}
    fields.update(
        Id=UNIT,
        LoadState="loaded",
        ActiveState="inactive" if stopped else "active",
        SubState="dead" if stopped else "running",
        MainPID="0" if stopped else str(main_pid),
        ControlPID="0",
        ExecMainPID=str(main_pid),
        ExecMainCode="1",
        ExecMainStatus="0",
        ControlGroup=CGROUP,
        ControlGroupId="42",
        InvocationID=INVOCATION,
        NRestarts="0",
        Transient="no",
        FragmentPath=str(proof._owner_unit_template_path(BRIDGE)),
        ExecStart=f"{{ path={executable} ; argv[]={executable} --config {config} ;",
        DropInPaths="",
        NeedDaemonReload="no",
        CollectMode="inactive",
        UnitFileState="enabled",
        StateChangeTimestampMonotonic="20" if stopped else "10",
        InactiveExitTimestampMonotonic="11",
        ActiveEnterTimestampMonotonic="12",
        ActiveExitTimestampMonotonic="19" if stopped else "13",
        InactiveEnterTimestampMonotonic="20" if stopped else "14",
        ExecMainStartTimestampMonotonic="13",
        ExecMainExitTimestampMonotonic="18" if stopped else "0",
    )
    return {
        "manager": manager,
        "object": "/org/freedesktop/systemd1/unit/serverfs_2dagent_2dbridge_40fixture_2eservice",
        "registration": "e" * 64,
        "job": ["(uo)", "0", "/"],
        "list_jobs": [],
        "fields": fields,
    }


@pytest.fixture
def state(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    root = home / ".config/serverfs-agent-bridge/instances" / BRIDGE
    directory = root / "bridge/state"
    for path in (
        home,
        home / ".config",
        home / ".config/serverfs-agent-bridge",
        home / ".config/serverfs-agent-bridge/instances",
        home / ".config/systemd",
        home / ".config/systemd/user",
        root,
        root / "bridge",
        directory,
    ):
        path.mkdir(mode=0o700, exist_ok=True)
        path.chmod(0o700)
    template = home / ".config/systemd/user/serverfs-agent-bridge@.service"
    template.write_text("[Service]\nType=simple\nRestart=on-failure\n", encoding="ascii")
    template.chmod(0o600)
    monkeypatch.setattr(proof, "_owner_unit_template_path", lambda _bridge_id: template)
    (directory / "activation.lock").touch(mode=0o600)
    (directory / "activation.lock").chmod(0o600)
    with hold_start_fence(directory, initialize=True) as parent:
        advance_start_generation(parent)
    return root, directory


@contextmanager
def _manager_lock(directory: Path):
    fd = os.open(directory / "activation.lock", os.O_RDWR | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _write_gate(directory: Path, phase: str):
    record = {
        "schema": 1,
        "phase": phase,
        "revision": generation_revision(GENERATION),
        "transaction": TRANSACTION,
    }
    path = directory / "activation.json"
    path.write_text(json.dumps(record, separators=(",", ":")), encoding="ascii")
    path.chmod(0o600)


def _context(root: Path, directory: Path):
    with hold_start_fence(directory) as parent:
        start = read_start_generation(parent)
    running = RunningOwner(
        UNIT,
        INVOCATION,
        Path("/sys/fs/cgroup/user.slice/serverfs-agent-bridge@fixture.service"),
        (1, 2),
        start["pid"],
        -1,
    )
    return proof.OwnerStopContext(
        bridge_id=BRIDGE,
        unit=UNIT,
        root=root,
        state_dir=directory,
        transaction=TRANSACTION,
        gate_revision=generation_revision(GENERATION),
        previous_generation=PREVIOUS,
        generation=GENERATION,
        start_generation=start,
        before=_snapshot(stopped=False, main_pid=start["pid"], boot_id=start["boot_id"]),
        unit_file=proof._unit_file_evidence(proof._owner_unit_template_path(BRIDGE)),
        main_pid_start=start["start_ticks"],
        running=running,
    )


def _patch_native(monkeypatch, *, main_pid=321, boot_id=BOOT):
    stopped = _snapshot(stopped=True, main_pid=main_pid, boot_id=boot_id)
    monkeypatch.setattr(proof, "require_owner_stopped", lambda _running: None)
    monkeypatch.setattr(proof, "_snapshot", lambda _unit: stopped)
    manager = _snapshot(stopped=False, main_pid=main_pid, boot_id=boot_id)["manager"]
    monkeypatch.setattr(
        proof,
        "_stop_evidence",
        lambda **kwargs: {
            "manager": manager,
            "jobs": [],
            "cgroup": kwargs["cgroup"],
            "cgroup_identity": kwargs["cgroup_identity"],
            "main_pid_start": kwargs["main_pid_start"],
        },
    )
    monkeypatch.setattr(proof, "_owner_inputs", lambda *args: None)
    monkeypatch.setattr(proof, "_artifact_hashes", lambda *args: {"owner": "f" * 64})
    monkeypatch.setattr(proof, "_cgroup_path", lambda *_args: Path("/fixture-cgroup"))
    monkeypatch.setattr(proof, "_identity", lambda _path: (1, 2))
    monkeypatch.setattr(proof, "_populated", lambda _path: False)
    return stopped


def test_stop_evidence_refuses_changed_manager(monkeypatch):
    before = _snapshot(stopped=False)
    manager = before["manager"]
    changed = list(manager)
    changed[4] += 1
    monkeypatch.setattr(proof, "_manager_identity", lambda: changed)
    with pytest.raises(proof.OwnerStopProofError, match="manager changed"):
        proof._stop_evidence(
            unit=UNIT,
            manager_before=manager,
            unit_object_before=before["object"],
            registration_before=before["registration"],
            main_pid=321,
            main_pid_start="456",
            cgroup=CGROUP,
            cgroup_identity=[1, 2],
        )


def test_stop_evidence_refuses_pending_job(monkeypatch):
    before = _snapshot(stopped=False)
    manager = before["manager"]
    monkeypatch.setattr(proof, "_manager_identity", lambda: manager)
    monkeypatch.setattr(proof, "_target_jobs", lambda *_args: [["17", "stop", "running"]])
    with pytest.raises(proof.OwnerStopProofError, match="job remains pending"):
        proof._stop_evidence(
            unit=UNIT,
            manager_before=manager,
            unit_object_before=before["object"],
            registration_before=before["registration"],
            main_pid=321,
            main_pid_start="456",
            cgroup=CGROUP,
            cgroup_identity=[1, 2],
        )


def test_stop_evidence_refuses_live_original_pid(monkeypatch):
    before = _snapshot(stopped=False)
    manager = before["manager"]
    monkeypatch.setattr(proof, "_manager_identity", lambda: manager)
    monkeypatch.setattr(proof, "_target_jobs", lambda *_args: [])
    monkeypatch.setattr(proof, "_unit_object", lambda *_args: None)
    monkeypatch.setattr(proof, "_cgroup_stopped", lambda *_args: None)
    monkeypatch.setattr(proof, "_pid_start_ticks_if_present", lambda _pid: "456")
    with pytest.raises(proof.OwnerStopProofError, match="still present"):
        proof._stop_evidence(
            unit=UNIT,
            manager_before=manager,
            unit_object_before=before["object"],
            registration_before=before["registration"],
            main_pid=321,
            main_pid_start="456",
            cgroup=CGROUP,
            cgroup_identity=[1, 2],
        )


def test_cgroup_stop_evidence_refuses_replaced_or_populated_cgroup(monkeypatch):
    path = Path("/fixture-cgroup")
    monkeypatch.setattr(proof, "_cgroup_path", lambda *_args: path)
    monkeypatch.setattr(proof, "_identity", lambda _path: (9, 9))
    monkeypatch.setattr(proof, "_populated", lambda _path: False)
    with pytest.raises(proof.OwnerStopProofError, match="changed or populated"):
        proof._cgroup_stopped(CGROUP, [1, 2], UNIT)

    monkeypatch.setattr(proof, "_identity", lambda _path: (1, 2))
    monkeypatch.setattr(proof, "_populated", lambda _path: True)
    with pytest.raises(proof.OwnerStopProofError, match="changed or populated"):
        proof._cgroup_stopped(CGROUP, [1, 2], UNIT)


def test_unit_state_if_loaded_refuses_running_unit(monkeypatch):
    unit_object = "/org/freedesktop/systemd1/unit/x"
    monkeypatch.setattr(proof, "_unit_object", lambda *_args: unit_object)
    monkeypatch.setattr(proof, "_registration", lambda _fields: "e" * 64)
    monkeypatch.setattr(
        proof,
        "_unit_fields",
        lambda _unit: {
            "ActiveState": "active",
            "SubState": "running",
            "MainPID": "321",
            "ControlPID": "0",
            "ControlGroup": CGROUP,
        },
    )
    with pytest.raises(proof.OwnerStopProofError, match="not stopped"):
        proof._unit_state_if_loaded(
            ":1.27",
            UNIT,
            cgroup=CGROUP,
            object_before=unit_object,
            registration_before="e" * 64,
        )


def test_unit_state_if_loaded_refuses_changed_object(monkeypatch):
    monkeypatch.setattr(proof, "_unit_object", lambda *_args: "/org/freedesktop/systemd1/unit/new")
    with pytest.raises(proof.OwnerStopProofError, match="object changed"):
        proof._unit_state_if_loaded(
            ":1.27",
            UNIT,
            cgroup=CGROUP,
            object_before="/org/freedesktop/systemd1/unit/old",
            registration_before="e" * 64,
        )


def test_unit_state_if_loaded_refuses_changed_registration(monkeypatch):
    unit_object = "/org/freedesktop/systemd1/unit/x"
    monkeypatch.setattr(proof, "_unit_object", lambda *_args: unit_object)
    monkeypatch.setattr(proof, "_unit_fields", lambda _unit: {})
    monkeypatch.setattr(proof, "_registration", lambda _fields: "f" * 64)
    with pytest.raises(proof.OwnerStopProofError, match="registration changed"):
        proof._unit_state_if_loaded(
            ":1.27",
            UNIT,
            cgroup=CGROUP,
            object_before=unit_object,
            registration_before="e" * 64,
        )


def test_unit_object_treats_systemd_unit_gc_as_absent(monkeypatch):
    monkeypatch.setattr(
        proof.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=1,
            stderr=f"Call failed: Unit {UNIT} not loaded.",
            stdout="",
        ),
    )
    assert proof._unit_object(":1.27", UNIT) is None


def test_unit_object_refuses_unrelated_dbus_error(monkeypatch):
    monkeypatch.setattr(
        proof.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=1,
            stderr="Call failed: Access denied.",
            stdout="",
        ),
    )
    with pytest.raises(proof.OwnerStopProofError, match="unit query unavailable"):
        proof._unit_object(":1.27", UNIT)


def test_stop_evidence_accepts_systemd_unit_gc(monkeypatch):
    manager = _snapshot(stopped=False)["manager"]
    monkeypatch.setattr(proof, "_manager_identity", lambda: manager)
    monkeypatch.setattr(proof, "_target_jobs", lambda *_args: [])
    monkeypatch.setattr(proof, "_unit_object", lambda *_args: None)
    monkeypatch.setattr(
        proof,
        "_unit_fields",
        lambda *_args: pytest.fail("unloaded systemd Unit must not be reloaded"),
    )
    monkeypatch.setattr(proof, "_cgroup_stopped", lambda *_args: None)
    monkeypatch.setattr(proof, "_pid_start_ticks_if_present", lambda _pid: None)

    before = _snapshot(stopped=False)
    evidence = proof._stop_evidence(
        unit=UNIT,
        manager_before=manager,
        unit_object_before=before["object"],
        registration_before=before["registration"],
        main_pid=321,
        main_pid_start="456",
        cgroup=CGROUP,
        cgroup_identity=[1, 2],
    )
    assert evidence["manager"] == manager
    assert evidence["jobs"] == []


def test_live_start_fence_must_be_held_by_running_owner(state):
    _, directory = state
    with hold_start_fence(directory):
        proof._require_live_start_fence(directory)
    with pytest.raises(proof.OwnerStopProofError, match="execution fence is absent"):
        proof._require_live_start_fence(directory)


def test_owner_stop_proof_refuses_without_manager_lock(state, monkeypatch):
    root, directory = state
    _write_gate(directory, "blocked")
    context = _context(root, directory)
    _patch_native(
        monkeypatch,
        main_pid=context.running.main_pid,
        boot_id=context.start_generation["boot_id"],
    )
    with pytest.raises(proof.OwnerStopProofError, match="manager lock is absent"):
        proof.issue_owner_stop_proof(context)
    assert not (directory / OWNER_STOP_PROOF).exists()


def test_owner_stop_proof_round_trip_in_fresh_verifier(state, monkeypatch):
    root, directory = state
    _write_gate(directory, "blocked")
    context = _context(root, directory)
    _patch_native(
        monkeypatch,
        main_pid=context.running.main_pid,
        boot_id=context.start_generation["boot_id"],
    )

    with _manager_lock(directory):
        proof.issue_owner_stop_proof(context)
    assert (directory / OWNER_STOP_PROOF).is_file()

    # A fresh manager process verifies only after the same transaction is failed.
    _write_gate(directory, "failed")
    with _manager_lock(directory):
        verified = proof.verify_owner_stop_proof(
            directory,
            BRIDGE,
            generation=GENERATION,
            transaction=TRANSACTION,
        )
    assert verified["invocation"] == INVOCATION
    assert verified["start_generation"] == context.start_generation


def test_owner_stop_proof_refuses_changed_unit_template(state, monkeypatch):
    root, directory = state
    _write_gate(directory, "blocked")
    context = _context(root, directory)
    _patch_native(
        monkeypatch,
        main_pid=context.running.main_pid,
        boot_id=context.start_generation["boot_id"],
    )
    with _manager_lock(directory):
        proof.issue_owner_stop_proof(context)
    template = proof._owner_unit_template_path(BRIDGE)
    template.write_text("[Service]\\nType=oneshot\\n", encoding="ascii")
    _write_gate(directory, "failed")
    with _manager_lock(directory):
        with pytest.raises(proof.OwnerStopProofError, match="unit template changed"):
            proof.verify_owner_stop_proof(
                directory,
                BRIDGE,
                generation=GENERATION,
                transaction=TRANSACTION,
            )


def test_owner_stop_proof_refuses_changed_owner_artifacts(state, monkeypatch):
    root, directory = state
    _write_gate(directory, "blocked")
    context = _context(root, directory)
    _patch_native(
        monkeypatch,
        main_pid=context.running.main_pid,
        boot_id=context.start_generation["boot_id"],
    )
    with _manager_lock(directory):
        proof.issue_owner_stop_proof(context)
    _write_gate(directory, "failed")
    monkeypatch.setattr(proof, "_artifact_hashes", lambda *args: {"owner": "0" * 64})
    with _manager_lock(directory):
        with pytest.raises(proof.OwnerStopProofError, match="artifacts changed"):
            proof.verify_owner_stop_proof(
                directory,
                BRIDGE,
                generation=GENERATION,
                transaction=TRANSACTION,
            )


def test_owner_stop_proof_refuses_wrong_transaction_without_mutation(state, monkeypatch):
    root, directory = state
    _write_gate(directory, "blocked")
    context = _context(root, directory)
    _patch_native(
        monkeypatch,
        main_pid=context.running.main_pid,
        boot_id=context.start_generation["boot_id"],
    )
    with _manager_lock(directory):
        proof.issue_owner_stop_proof(context)
    original = (directory / OWNER_STOP_PROOF).read_bytes()
    _write_gate(directory, "failed")
    with _manager_lock(directory):
        with pytest.raises(proof.OwnerStopProofError, match="binding differs"):
            proof.verify_owner_stop_proof(
                directory,
                BRIDGE,
                generation=GENERATION,
                transaction="9" * 32,
            )
    assert (directory / OWNER_STOP_PROOF).read_bytes() == original


def test_owner_stop_proof_reader_rejects_duplicate_json_and_symlink(state):
    _, directory = state
    path = directory / OWNER_STOP_PROOF
    path.write_text('{"schema":1,"schema":1}', encoding="ascii")
    path.chmod(0o600)
    with hold_start_fence(directory) as parent:
        with pytest.raises(ValueError):
            proof._read_proof(parent)

    path.unlink()
    target = directory / "target"
    target.write_text("unchanged", encoding="ascii")
    target.chmod(0o600)
    path.symlink_to(target)
    with hold_start_fence(directory) as parent:
        with pytest.raises(OSError):
            proof._read_proof(parent)
    assert target.read_text(encoding="ascii") == "unchanged"


@pytest.mark.parametrize(
    "case",
    ["idle", "held-lease", "guard", "task", "socket", "provider", "scope-change"],
)
def test_stopped_shared_scope_requires_idle_inventory(state, monkeypatch, case):
    from serverfs_agent_bridge import linux_managed_shared_update as shared
    from serverfs_agent_bridge.lease_identity import alias_lease_id, lock_artifact_name

    root, directory = state
    locks = root / "bridge/locks"
    active = locks / "active"
    active.mkdir(parents=True, mode=0o700)
    locks.chmod(0o700)
    lease = locks / lock_artifact_name(alias_lease_id("Repo"))
    lease.touch(mode=0o600)
    scope = SimpleNamespace(
        prepared_generation=GENERATION,
        prepared_scope=(SimpleNamespace(alias="Repo"),),
    )
    config = SimpleNamespace(lock_dir=locks, state_dir=directory, socket_path=root / "bridge.sock")
    installed = (scope, {}, config, {}, {"core-a": {}, "core-b": {}})
    observed = [installed]
    checked = []

    def capture(*args, **kwargs):
        if case == "provider":
            raise ValueError("Shared owner provider containment is unverified")
        current, document, parsed, grants, bindings = observed[0]
        # Real captures reparse the document into a new PolicyRegistry, whose
        # equality is by identity. Stable configuration must still pass.
        parsed = SimpleNamespace(**vars(parsed), policies=object())
        return current, document, parsed, grants, bindings

    def blockers(_state, *, core_id, rebound_aliases):
        checked.append(core_id)
        return case == "task" and core_id == "core-b"

    monkeypatch.setattr(shared, "_capture_installed_shared", capture)
    monkeypatch.setattr(shared.TaskStore, "inspect_managed_transition_blockers", blockers)
    fd = None
    if case == "held-lease":
        fd = os.open(lease, os.O_RDONLY)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    elif case == "guard":
        (active / "unresolved.json").touch(mode=0o600)
    elif case == "socket":
        config.socket_path.symlink_to(root / "missing.sock")
    before = set(locks.iterdir()), set(active.iterdir())
    entered = []
    try:
        if case == "idle":
            with shared._hold_stopped_shared_scope(root, bridge_id=BRIDGE, generation=GENERATION):
                entered.append(True)
                with lease.open("rb") as second:
                    with pytest.raises(BlockingIOError):
                        fcntl.flock(second, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert checked == ["core-a", "core-b"] * 2
        else:
            with pytest.raises(ValueError):
                with shared._hold_stopped_shared_scope(
                    root, bridge_id=BRIDGE, generation=GENERATION
                ):
                    entered.append(True)
                    if case == "scope-change":
                        observed[0] = (*installed[:-1], {"core-a": {}})
            assert bool(entered) is (case == "scope-change")
        assert (set(locks.iterdir()), set(active.iterdir())) == before
    finally:
        if fd is not None:
            os.close(fd)


@pytest.mark.parametrize(
    ("crash_point", "exit_code", "proof_visible"),
    [
        ("before-proof-rename", 95, False),
        ("after-proof-rename-before-fsync", 96, True),
    ],
)
def test_process_crash_during_stop_proof_publication_is_independently_revalidated(
    state, monkeypatch, crash_point, exit_code, proof_visible
):
    root, directory = state
    _write_gate(directory, "blocked")
    context = _context(root, directory)
    _patch_native(
        monkeypatch,
        main_pid=context.running.main_pid,
        boot_id=context.start_generation["boot_id"],
    )

    script = r"""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, sys.argv[1])
import test_linux_managed_stop_proof as helper

proof = helper.proof
root = Path(sys.argv[2])
directory = Path(sys.argv[3])
point = sys.argv[4]
exit_code = int(sys.argv[5])
template = Path.home() / ".config/systemd/user/serverfs-agent-bridge@.service"
proof._owner_unit_template_path = lambda _bridge_id: template
context = helper._context(root, directory)
patch = pytest.MonkeyPatch()
helper._patch_native(
    patch,
    main_pid=context.running.main_pid,
    boot_id=context.start_generation["boot_id"],
)

with helper._manager_lock(directory):
    original_replace = os.replace

    def replace(source, destination, *args, **kwargs):
        if point == "before-proof-rename" and destination == proof.OWNER_STOP_PROOF:
            os._exit(exit_code)
        result = original_replace(source, destination, *args, **kwargs)
        if point == "after-proof-rename-before-fsync" and destination == proof.OWNER_STOP_PROOF:
            os._exit(exit_code)
        return result

    os.replace = replace
    proof.issue_owner_stop_proof(context)

patch.undo()
raise SystemExit(99)
"""
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            script,
            str(Path(__file__).parent),
            str(root),
            str(directory),
            crash_point,
            str(exit_code),
        ],
        capture_output=True,
        timeout=10,
        check=False,
        close_fds=True,
    )
    assert result.returncode == exit_code, result.stderr.decode(errors="replace")
    proof_path = directory / OWNER_STOP_PROOF
    assert proof_path.exists() is proof_visible

    # A different process must reject a missing pre-rename record, but may
    # accept a complete visible post-rename record after rechecking every
    # bound native and private-state observation.
    _write_gate(directory, "failed")
    with _manager_lock(directory):
        if proof_visible:
            verified = proof.verify_owner_stop_proof(
                directory,
                BRIDGE,
                generation=GENERATION,
                transaction=TRANSACTION,
            )
            assert verified["invocation"] == INVOCATION
        else:
            with pytest.raises(proof.OwnerStopProofError):
                proof.verify_owner_stop_proof(
                    directory,
                    BRIDGE,
                    generation=GENERATION,
                    transaction=TRANSACTION,
                )
    assert proof_path.exists() is proof_visible
