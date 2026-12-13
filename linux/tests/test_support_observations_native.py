"""Exercise host-local diagnostic classification without running a service."""

from types import SimpleNamespace

import pytest

from serverfs_mcp import instance_operator as module
from serverfs_mcp.managed_activation import ActivationRecord, owner_generation_revision


@pytest.mark.parametrize(
    ("scenario", "expected", "expected_calls"),
    [
        ("ready", "ready", ["verify", "ping", "verify"]),
        ("ping_failed", "not_verified", ["verify", "ping", "verify"]),
        ("changed_receipt", "not_verified", ["verify", "ping", "verify"]),
        ("changed_gate", "not_verified", ["verify", "ping"]),
        ("dormant", "not_applicable", ["verify", "verify"]),
        ("blocked", "not_verified", []),
    ],
)
def test_owned_support_uses_installed_host_attachment(
    monkeypatch, tmp_path, scenario, expected, expected_calls
):
    generation = "a" * 32
    gate = ActivationRecord(
        "blocked" if scenario == "blocked" else "applied",
        owner_generation_revision(generation),
        "b" * 32,
    )
    changed_gate = ActivationRecord("applied", gate.revision, "c" * 32)
    calls = []
    slots = {} if scenario == "dormant" else {"docs": "/workdirs/01"}
    receipt = {"generation": generation, "slots": slots}

    def read_record(directory):
        assert directory == tmp_path / "bridge/state"
        return changed_gate if scenario == "changed_gate" and calls else gate

    def worker(action, payload):
        assert action == "verify"
        assert payload == {"request": None, "transaction": None}
        calls.append(action)
        if scenario == "changed_receipt" and calls.count("verify") == 2:
            return {**receipt, "generation": "d" * 32}
        return receipt

    candidate = SimpleNamespace(workdirs=(), settings=SimpleNamespace(bridge_required=False))

    def clients(actual_generation, actual_slots, *, verify_rpc=True):
        calls.append("ping")
        assert actual_generation == generation
        assert actual_slots == slots
        return None if scenario == "ping_failed" else {}

    monkeypatch.setattr(module, "read_record", read_record)
    backend = SimpleNamespace(
        bridge_root=tmp_path,
        bridge_mode="owned",
        _capture=lambda: candidate,
        _owner_worker=worker,
        _signed_owner_clients=clients,
        _network_check=lambda: None,
        _connector_identity=dict,
    )
    result = module.LinuxOperator.support_observations(backend)

    assert result["bridge_rpc"] == expected
    assert result["bridge_admission"] == gate.phase
    assert result["connector_inventory"] == "known"
    assert result["agent_tasks"]["availability"] in {"not_applicable", "not_verified"}
    assert calls == expected_calls
    assert result["guard_presence"]["availability"] == (
        "not_applicable" if scenario == "dormant" else "not_verified"
    )


@pytest.mark.parametrize("policy_matches", [True, False])
def test_owned_support_reports_redacted_active_task_counts(monkeypatch, tmp_path, policy_matches):
    from serverfs_mcp.lease_identity import alias_lease_id, guard_artifact_name

    active = tmp_path / "bridge/locks/active"
    active.mkdir(mode=0o700, parents=True)
    for alias in ("docs", "idle"):
        guard = active / guard_artifact_name(alias_lease_id(alias))
        guard.write_text("private guard payload")
        guard.chmod(0o600)
    generation = "a" * 32
    gate = ActivationRecord("applied", owner_generation_revision(generation), "b" * 32)
    candidate = SimpleNamespace(
        workdirs=(
            (
                SimpleNamespace(alias="docs", agent_mode="workspace-write"),
                SimpleNamespace(alias="idle", agent_mode="disabled"),
            )
            if policy_matches
            else ()
        ),
        settings=object(),
    )
    receipt = {"generation": generation, "slots": {"docs": "/workdirs/01"}}
    request = {"workdirs": [{"alias": "docs"}, {"alias": "idle"}] if policy_matches else []}
    monkeypatch.setattr(module, "render_request_from_config", lambda *args: request)

    class Client:
        async def call(self, method, params):
            assert policy_matches, "unverified edited policy must not select task scope"
            if method == "runtime.list":
                assert params == {}
                return {"runtimes": [{"name": "codex", "available": True}]}
            assert method == "task.list"
            assert params == {"workdir": "docs", "status": "active", "limit": 100}
            return {
                "tasks": [
                    {
                        "task_id": "private-task-id",
                        "status": "waiting_for_approval",
                        "pending_interaction": "approval",
                    }
                ],
                "next_cursor": None,
            }

    def worker(action, payload):
        assert action == "verify"
        if payload["request"] is not None:
            assert payload["request"] == request
            if not policy_matches:
                raise ValueError("edited policy does not match installed attachment")
        return receipt

    monkeypatch.setattr(module, "read_record", lambda _: gate)
    backend = SimpleNamespace(
        bridge_root=tmp_path,
        bridge_mode="owned",
        _capture=lambda: candidate,
        _owner_worker=worker,
        _signed_owner_clients=lambda *args, **kwargs: {"docs": Client()},
        _network_check=lambda: None,
        _connector_identity=dict,
    )

    result = module.LinuxOperator.support_observations(backend)

    assert result["bridge_rpc"] == "ready"
    assert result["guard_presence"] == {"availability": "known", "checked": 1, "present": 1}
    assert "private guard payload" not in str(result)
    if not policy_matches:
        assert result["owner_guard_inventory"] == {"availability": "not_verified"}
        assert result["agent_tasks"] == {"availability": "not_verified"}
        assert result["runtime_readiness"] == {
            "availability": "not_verified",
            "runtimes": [],
        }
        return
    assert result["owner_guard_inventory"] == {
        "availability": "known",
        "configured_alias_count": 2,
        "recognized_guard_artifact_count": 2,
        "matched_guard_artifact_count": 2,
        "unmatched_guard_artifact_count": 0,
    }
    assert result["runtime_readiness"] == {
        "availability": "known",
        "runtimes": [{"name": "codex", "available": True}],
    }
    assert result["agent_tasks"] == {
        "availability": "known",
        "active": 1,
        "queued": 0,
        "starting": 0,
        "running": 0,
        "waiting_for_approval": 1,
        "waiting_for_question": 0,
        "pending_interactions": 1,
    }
    assert "private-task-id" not in str(result)


def test_shared_support_reuses_observation_only_attachment(monkeypatch, tmp_path):
    generation = "a" * 32
    gate = ActivationRecord("applied", owner_generation_revision(generation), "b" * 32)
    candidate = SimpleNamespace(workdirs=())
    calls = []

    def attachment(value, *, observation_only):
        assert value is candidate
        assert observation_only is True
        calls.append("inspect")
        return {"generation": generation, "slots": {"docs": "/workdirs/01"}}

    monkeypatch.setattr(module, "read_record", lambda _: gate)
    backend = SimpleNamespace(
        bridge_root=tmp_path,
        bridge_mode="shared",
        _capture=lambda: candidate,
        _attachment=attachment,
        _signed_owner_clients=lambda generation, slots, verify_rpc=True: {},
        _network_check=lambda: None,
        _connector_identity=dict,
    )
    result = module.LinuxOperator.support_observations(backend)

    assert result["bridge_rpc"] == "ready"
    assert result["agent_tasks"]["availability"] == "not_applicable"
    assert calls == ["inspect", "inspect"]


@pytest.mark.parametrize("owner_changed", [False, True])
def test_shared_support_revalidates_owner_wide_guard_scope(monkeypatch, tmp_path, owner_changed):
    from serverfs_mcp import agent_leases, linux_shared_owner_operator

    generation = "c" * 32
    invocation = "d" * 32
    owner_snapshot = {
        "generation": generation,
        "invocation": invocation,
        "aliases": ("docs", "idle"),
    }
    changed_snapshot = {
        **owner_snapshot,
        "aliases": ("docs", "renamed"),
    }
    snapshots = iter([owner_snapshot, changed_snapshot if owner_changed else owner_snapshot])

    class Owner:
        def __init__(self, bridge_id):
            assert bridge_id == tmp_path.name

        def guard_inventory(self):
            return next(snapshots)

    monkeypatch.setattr(linux_shared_owner_operator, "LinuxSharedOwnerOperator", Owner)
    gate = ActivationRecord("applied", owner_generation_revision(generation), "b" * 32)
    candidate = SimpleNamespace(workdirs=(), settings=object())
    receipt = {"generation": generation, "slots": {"docs": "/workdirs/01"}}
    attachments = []
    inventory_scopes = []

    def attachment(value, *, observation_only):
        assert value is candidate
        assert observation_only is True
        attachments.append(True)
        return receipt

    def inventory(lock_dir, aliases):
        inventory_scopes.append((lock_dir, tuple(aliases)))
        return {
            "availability": "known",
            "configured_alias_count": 2,
            "recognized_guard_artifact_count": 2,
            "matched_guard_artifact_count": 2,
            "unmatched_guard_artifact_count": 0,
        }

    monkeypatch.setattr(module, "read_record", lambda _: gate)
    monkeypatch.setattr(
        agent_leases,
        "observe_guard_presence",
        lambda *args: {
            "availability": "known",
            "checked": 1,
            "present": 0,
        },
    )
    monkeypatch.setattr(agent_leases, "observe_owner_guard_inventory", inventory)
    backend = SimpleNamespace(
        bridge_root=tmp_path,
        bridge_mode="shared",
        _capture=lambda: candidate,
        _attachment=attachment,
        _signed_owner_clients=lambda *args, **kwargs: {},
        _network_check=lambda: None,
        _connector_identity=dict,
    )

    result = module.LinuxOperator.support_observations(backend)

    assert attachments == [True, True]
    assert inventory_scopes == [(tmp_path / "bridge/locks", ("docs", "idle"))]
    assert result["bridge_rpc"] == "ready"
    assert result["owner_guard_inventory"] == (
        {"availability": "not_verified"}
        if owner_changed
        else {
            "availability": "known",
            "configured_alias_count": 2,
            "recognized_guard_artifact_count": 2,
            "matched_guard_artifact_count": 2,
            "unmatched_guard_artifact_count": 0,
        }
    )


def test_guard_presence_scoped_and_read_only(tmp_path, monkeypatch):
    from serverfs_mcp import agent_leases
    from serverfs_mcp.lease_identity import alias_lease_id, guard_artifact_name

    locks = tmp_path / "locks"
    active = locks / "active"
    locks.mkdir(mode=0o700)
    active.mkdir(mode=0o700)

    def guard(alias):
        return active / guard_artifact_name(alias_lease_id(alias))

    guard("docs").write_text("private payload")
    guard("docs").chmod(0o600)
    guard("unrelated").write_text("private unrelated")
    guard("unrelated").chmod(0o600)

    def forbidden(*args, **kwargs):
        pytest.fail("diagnostics must not acquire a writer lease")

    monkeypatch.setattr(agent_leases.fcntl, "flock", forbidden)
    assert agent_leases.observe_guard_presence(locks, ["docs", "other"]) == {
        "availability": "known",
        "checked": 2,
        "present": 1,
    }
    assert guard("docs").read_text() == "private payload"
    assert len(list(active.iterdir())) == 2
    assert agent_leases.observe_guard_presence(locks, ["docs", "docs"]) == {
        "availability": "not_verified"
    }


def test_guard_presence_rejects_redirected_artifacts(tmp_path):
    from serverfs_mcp.agent_leases import observe_guard_presence
    from serverfs_mcp.lease_identity import alias_lease_id, guard_artifact_name

    locks = tmp_path / "locks"
    active = locks / "active"
    locks.mkdir(mode=0o700)
    active.mkdir(mode=0o700)
    guard = active / guard_artifact_name(alias_lease_id("docs"))
    guard.symlink_to(tmp_path / "missing")
    assert observe_guard_presence(locks, ["docs"]) == {"availability": "not_verified"}
    guard.unlink()
    guard.write_bytes(b"x" * (1024 * 1024 + 1))
    guard.chmod(0o600)
    assert observe_guard_presence(locks, ["docs"]) == {"availability": "not_verified"}
    guard.unlink()
    active.rmdir()
    assert observe_guard_presence(locks, ["docs"]) == {"availability": "not_verified"}


def test_owner_guard_inventory_counts_recognized_artifacts_without_reading_payload(
    tmp_path, monkeypatch
):
    from serverfs_mcp import agent_leases
    from serverfs_mcp.lease_identity import alias_lease_id, guard_artifact_name

    locks = tmp_path.resolve() / "locks"
    active = locks / "active"
    locks.mkdir(mode=0o700)
    active.mkdir(mode=0o700)
    configured = active / guard_artifact_name(alias_lease_id("docs"))
    stale = active / guard_artifact_name(alias_lease_id("retired"))
    legacy = active / "01"
    for path in (configured, stale, legacy):
        path.write_text("PRIVATE-GUARD-PAYLOAD")
        path.chmod(0o600)
    (active / "ordinary-note.txt").write_text("not a guard")

    def forbidden(*args, **kwargs):
        pytest.fail("diagnostics must not acquire a writer lease")

    monkeypatch.setattr(agent_leases.fcntl, "flock", forbidden)
    result = agent_leases.observe_owner_guard_inventory(locks, ["docs", "repo"])

    assert result == {
        "availability": "known",
        "configured_alias_count": 2,
        "recognized_guard_artifact_count": 3,
        "matched_guard_artifact_count": 1,
        "unmatched_guard_artifact_count": 2,
    }
    assert "PRIVATE-GUARD-PAYLOAD" not in str(result)


def test_owner_guard_inventory_fails_closed_on_unsafe_recognized_artifact(tmp_path):
    from serverfs_mcp.agent_leases import observe_owner_guard_inventory
    from serverfs_mcp.lease_identity import alias_lease_id, guard_artifact_name

    locks = tmp_path.resolve() / "locks"
    active = locks / "active"
    locks.mkdir(mode=0o700)
    active.mkdir(mode=0o700)
    guard = active / guard_artifact_name(alias_lease_id("docs"))
    guard.symlink_to(tmp_path / "missing")
    assert observe_owner_guard_inventory(locks, ["docs"]) == {"availability": "not_verified"}


def test_owner_guard_inventory_bounds_directory_entry_enumeration(tmp_path, monkeypatch):
    from serverfs_mcp import agent_leases

    locks = tmp_path.resolve() / "locks"
    active = locks / "active"
    locks.mkdir(mode=0o700)
    active.mkdir(mode=0o700)

    class Entry:
        def __init__(self, name):
            self.name = name

    class Scan:
        def __enter__(self):
            return iter(Entry(str(index)) for index in range(2049))

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(agent_leases.os, "scandir", lambda _directory: Scan())

    assert agent_leases.observe_owner_guard_inventory(locks, []) == {"availability": "not_verified"}


def test_owner_guard_inventory_rejects_changing_directory_snapshot(tmp_path, monkeypatch):
    from serverfs_mcp import agent_leases

    locks = tmp_path.resolve() / "locks"
    active = locks / "active"
    locks.mkdir(mode=0o700)
    active.mkdir(mode=0o700)
    calls = 0

    def changing_entries(_directory):
        nonlocal calls
        calls += 1
        return ("first-entry",) if calls == 1 else ("second-entry",)

    monkeypatch.setattr(agent_leases, "_owner_guard_directory_entries", changing_entries)

    assert agent_leases.observe_owner_guard_inventory(locks, ["docs"]) == {
        "availability": "not_verified"
    }
    assert calls == 2


def test_owned_guard_inventory_revalidates_full_owner_policy_after_scan(monkeypatch, tmp_path):
    from serverfs_mcp import agent_leases

    generation = "a" * 32
    gate = ActivationRecord("applied", owner_generation_revision(generation), "b" * 32)
    candidate = SimpleNamespace(
        workdirs=(SimpleNamespace(alias="docs", agent_mode="disabled"),),
        settings=object(),
    )
    receipt = {"generation": generation, "slots": {"docs": "/workdirs/01"}}
    request = {"workdirs": [{"alias": "docs"}]}
    worker_payloads = []

    def worker(action, payload):
        assert action == "verify"
        worker_payloads.append(payload)
        if len(worker_payloads) == 3:
            return {"generation": "d" * 32, "slots": receipt["slots"]}
        return receipt

    monkeypatch.setattr(module, "read_record", lambda _: gate)
    monkeypatch.setattr(module, "render_request_from_config", lambda *args: request)
    monkeypatch.setattr(
        agent_leases,
        "observe_guard_presence",
        lambda *args: {"availability": "known", "checked": 1, "present": 0},
    )
    monkeypatch.setattr(
        agent_leases,
        "observe_owner_guard_inventory",
        lambda *args: {
            "availability": "known",
            "configured_alias_count": 1,
            "recognized_guard_artifact_count": 1,
            "matched_guard_artifact_count": 1,
            "unmatched_guard_artifact_count": 0,
        },
    )
    backend = SimpleNamespace(
        bridge_root=tmp_path,
        bridge_mode="owned",
        _capture=lambda: candidate,
        _owner_worker=worker,
        _signed_owner_clients=lambda *args, **kwargs: {},
        _network_check=lambda: None,
        _connector_identity=dict,
    )

    result = module.LinuxOperator.support_observations(backend)

    assert worker_payloads == [
        {"request": None, "transaction": None},
        {"request": request, "transaction": None},
        {"request": request, "transaction": None},
    ]
    assert result["bridge_rpc"] == "not_verified"
    assert result["owner_guard_inventory"] == {"availability": "not_verified"}
