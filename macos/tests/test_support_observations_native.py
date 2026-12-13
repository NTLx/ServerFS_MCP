"""Verify native diagnostic decisions without changing SMAppService state."""

from types import SimpleNamespace

import pytest

from serverfs_mcp import (
    darwin_instance_bridge_identity,
    darwin_managed_readiness,
    darwin_managed_shared_core,
    darwin_owned_v2_bootstrap,
    darwin_shared_bridge_readiness,
    managed_activation,
)
from serverfs_mcp import instance_operator as module
from serverfs_mcp.instance_identity import InstanceIdentity


@pytest.mark.parametrize(
    ("scenario", "expected", "expected_aliases"),
    [
        ("ready", "ready", ["one", "two"]),
        ("second_denied", "not_verified", ["one", "two"]),
        ("changed_gate", "not_verified", ["one", "two"]),
        ("blocked", "not_verified", []),
        ("legacy", "not_verified", []),
    ],
)
def test_owned_support_checks_all_aliases(
    monkeypatch, tmp_path, scenario, expected, expected_aliases
):
    identity = InstanceIdentity("fixture", "owned", "fixture")
    document = {"core": {"port": 18781}, "services": {}}
    generation = "a" * 32
    from serverfs_mcp.lease_identity import alias_lease_id, guard_artifact_name

    locks = tmp_path.resolve() / "locks"
    active = locks / "active"
    locks.mkdir(mode=0o700)
    active.mkdir(mode=0o700)
    artifact = active / guard_artifact_name(alias_lease_id("one"))
    disabled_artifact = active / guard_artifact_name(alias_lease_id("idle"))
    for path in (artifact, disabled_artifact):
        path.write_text("private guard")
        path.chmod(0o600)
    resources = SimpleNamespace(
        bridge_id="fixture",
        state_dir=tmp_path / "owner-state",
        socket_path=tmp_path / "bridge.sock",
        lock_dir=locks,
        config_path=tmp_path / "bridge.json",
    )
    monkeypatch.setattr(
        darwin_owned_v2_bootstrap,
        "_read_private_json",
        lambda *args, **kwargs: {
            "lease_key": "alias",
            "bridge_id": "fixture",
            "lock_dir": str(locks),
            "managed_generation": generation,
            "workdirs": [
                {"alias": "one", "agent_mode": "workspace-write", "repo_ops_enabled": False},
                {"alias": "two", "agent_mode": "workspace-write", "repo_ops_enabled": False},
                {"alias": "idle", "agent_mode": "disabled", "repo_ops_enabled": False},
            ],
        },
    )
    gate = managed_activation.ActivationRecord(
        "blocked" if scenario == "blocked" else "applied",
        managed_activation.owner_generation_revision(generation),
        "b" * 32,
    )
    core_gate = managed_activation.ActivationRecord("applied", "d" * 64, "b" * 32)
    changed_gate = managed_activation.ActivationRecord("applied", gate.revision, "c" * 32)
    calls = []

    class Client:
        def __init__(self, alias):
            self.alias = alias
            self._managed_generation = generation
            self.agent_enabled = True

        async def call(self, method, params):
            if method == "runtime.list":
                assert params == {}
                return {"runtimes": [{"name": "codex", "available": True}]}
            assert method == "task.list"
            assert params["workdir"] == self.alias
            return {"tasks": [], "next_cursor": None}

    clients = {name: Client(name) for name in ("one", "two")}

    def read_record(directory):
        if directory == tmp_path:
            return core_gate
        assert directory == resources.state_dir
        return changed_gate if scenario == "changed_gate" and calls else gate

    async def ping(client, socket, **kwargs):
        assert socket == resources.socket_path
        assert kwargs == {"timeout_seconds": 3, "require_private_parent": True}
        calls.append(client.alias)
        return scenario != "second_denied" or client.alias != "two"

    monkeypatch.setattr(
        darwin_instance_bridge_identity, "named_owned_bridge_resources", lambda _: resources
    )
    monkeypatch.setattr(managed_activation, "read_record", read_record)
    monkeypatch.setattr(
        darwin_owned_v2_bootstrap,
        "owned_protocol_marker",
        lambda _: ("v1" if scenario == "legacy" else "v2", document),
    )
    monkeypatch.setattr(
        darwin_owned_v2_bootstrap, "load_owned_v2_clients", lambda *args, **kwargs: clients
    )
    monkeypatch.setattr(darwin_shared_bridge_readiness, "probe_shared_v2_bridge", ping)
    monkeypatch.setattr(module.runtime, "_manager", lambda *args: "enabled")
    monkeypatch.setattr(module.runtime.darwin_service, "_launchd_job_pid", lambda _: 123)
    monkeypatch.setattr(darwin_managed_readiness, "process_birth", lambda _: 1)
    monkeypatch.setattr(module.runtime, "_load_connector_owner", lambda _: (tmp_path, document))
    monkeypatch.setattr(module.runtime, "_verify_cloudflare_spec", lambda *args: None)
    monkeypatch.setattr(module.runtime, "_verify_openai_spec", lambda *args: None)
    backend = SimpleNamespace(
        identity=identity,
        root=tmp_path,
        document=document,
        config_path=lambda: tmp_path / "serverfs.toml",
    )

    result = module.NativeOperator.support_observations(backend)

    assert result["bridge_rpc"] == expected
    assert result["bridge_process"] == "owner_alive"
    assert result["connector_inventory"] == "known"
    if scenario == "ready":
        assert result["agent_tasks"]["availability"] == "known"
        assert result["agent_tasks"]["active"] == 0
        assert result["runtime_readiness"] == {
            "availability": "known",
            "runtimes": [{"name": "codex", "available": True}],
        }
        assert result["guard_presence"] == {"availability": "known", "checked": 2, "present": 1}
        assert result["owner_guard_inventory"] == {
            "availability": "known",
            "configured_alias_count": 3,
            "recognized_guard_artifact_count": 2,
            "matched_guard_artifact_count": 2,
            "unmatched_guard_artifact_count": 0,
        }
    else:
        assert result["runtime_readiness"] == {
            "availability": "not_verified",
            "runtimes": [],
        }
        assert result["guard_presence"] == {"availability": "not_verified"}
    assert "private guard" not in str(result)
    assert calls == expected_aliases


@pytest.mark.parametrize("scenario", ["ready", "blocked", "changed", "missing_client"])
def test_shared_support_uses_existing_live_attachment(monkeypatch, tmp_path, scenario):
    from serverfs_mcp.lease_identity import alias_lease_id, guard_artifact_name

    identity = InstanceIdentity("fixture", "shared", "owner")
    document = {}
    locks = tmp_path.resolve() / "locks"
    active = locks / "active"
    locks.mkdir(mode=0o700)
    active.mkdir(mode=0o700)
    for alias in ("docs", "foreign"):
        guard = active / guard_artifact_name(alias_lease_id(alias))
        guard.write_text("private guard")
        guard.chmod(0o600)
    captured = SimpleNamespace(
        owner_directory=locks.parent / "state",
        owner={
            "workdirs": [
                {"alias": "docs", "agent_mode": "workspace-write", "repo_ops_enabled": False},
                {"alias": "foreign", "agent_mode": "disabled", "repo_ops_enabled": False},
            ]
        },
        manifest=document,
        owner_gate=SimpleNamespace(phase="authorized" if scenario == "blocked" else "applied"),
        candidate=SimpleNamespace(
            workdirs=(SimpleNamespace(alias="docs", agent_mode="workspace-write"),)
        ),
        binding=SimpleNamespace(grants=(), grant=SimpleNamespace(workdir_alias="docs")),
    )

    class Client:
        async def call(self, method, params):
            if method == "runtime.list":
                assert params == {}
                return {"runtimes": [{"name": "codex", "available": True}]}
            assert method == "task.list" and params["workdir"] == "docs"
            return {"tasks": [], "next_cursor": None}

    clients = {} if scenario == "missing_client" else {"docs": Client()}
    calls = []

    def capture(value):
        assert value == identity
        calls.append("capture")
        return captured, clients

    monkeypatch.setattr(
        darwin_managed_shared_core,
        "capture_installed_shared_core_with_clients",
        capture,
    )
    monkeypatch.setattr(
        darwin_managed_shared_core,
        "capture_managed_shared_core",
        lambda *args, **kwargs: object() if scenario == "changed" else captured,
    )
    backend = SimpleNamespace(identity=identity, document=document, root=tmp_path)
    result = module.NativeOperator.support_observations(backend)

    assert result["bridge_rpc"] == ("ready" if scenario == "ready" else "not_verified")
    assert result["connector_inventory"] == "not_supported"
    if scenario == "ready":
        assert result["agent_tasks"]["availability"] == "known"
        assert result["runtime_readiness"] == {
            "availability": "known",
            "runtimes": [{"name": "codex", "available": True}],
        }
        assert result["guard_presence"] == {"availability": "known", "checked": 1, "present": 1}
        assert result["owner_guard_inventory"] == {
            "availability": "known",
            "configured_alias_count": 2,
            "recognized_guard_artifact_count": 2,
            "matched_guard_artifact_count": 2,
            "unmatched_guard_artifact_count": 0,
        }
    else:
        assert result["guard_presence"] == {"availability": "not_verified"}
    assert "private guard" not in str(result)
    assert calls == ["capture"]


def test_guard_presence_rejects_unsafe_metadata_without_leases(tmp_path, monkeypatch):
    from serverfs_mcp import agent_leases
    from serverfs_mcp.lease_identity import alias_lease_id, guard_artifact_name

    locks = tmp_path.resolve() / "locks"
    active = locks / "active"
    locks.mkdir(mode=0o700)
    active.mkdir(mode=0o700)
    guard = active / guard_artifact_name(alias_lease_id("docs"))
    foreign = active / guard_artifact_name(alias_lease_id("unrelated"))
    foreign.symlink_to(tmp_path / "missing")

    def forbidden(*args, **kwargs):
        pytest.fail("diagnostics must not acquire a writer lease")

    monkeypatch.setattr(agent_leases.fcntl, "flock", forbidden)
    assert agent_leases.observe_guard_presence(locks, ["docs"]) == {
        "availability": "known",
        "checked": 1,
        "present": 0,
    }
    guard.symlink_to(tmp_path / "missing")
    assert agent_leases.observe_guard_presence(locks, ["docs"]) == {"availability": "not_verified"}
    guard.unlink()
    guard.write_bytes(b"x" * (1024 * 1024 + 1))
    guard.chmod(0o600)
    assert agent_leases.observe_guard_presence(locks, ["docs"]) == {"availability": "not_verified"}
    guard.unlink()
    active.chmod(0o755)
    assert agent_leases.observe_guard_presence(locks, ["docs"]) == {"availability": "not_verified"}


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


def test_owned_guard_inventory_rejects_owner_config_drift_after_scan(monkeypatch, tmp_path):
    from serverfs_mcp import agent_leases

    generation = "e" * 32
    locks = tmp_path.resolve() / "locks"
    resources = SimpleNamespace(
        bridge_id="owner",
        lock_dir=locks,
        config_path=tmp_path / "bridge.json",
    )
    owner = {
        "lease_key": "alias",
        "bridge_id": "owner",
        "lock_dir": str(locks),
        "managed_generation": generation,
        "workdirs": [
            {"alias": "docs", "agent_mode": "disabled", "repo_ops_enabled": False}
        ],
    }
    changed = {
        **owner,
        "workdirs": [
            {"alias": "renamed", "agent_mode": "disabled", "repo_ops_enabled": False}
        ],
    }
    reads = 0
    observed = []

    def read_owner(*args, **kwargs):
        nonlocal reads
        reads += 1
        return owner if reads == 1 else changed

    def inventory(lock_dir, aliases):
        observed.append((lock_dir, tuple(aliases)))
        return {
            "availability": "known",
            "configured_alias_count": 1,
            "recognized_guard_artifact_count": 1,
            "matched_guard_artifact_count": 1,
            "unmatched_guard_artifact_count": 0,
        }

    monkeypatch.setattr(darwin_owned_v2_bootstrap, "_read_private_json", read_owner)
    monkeypatch.setattr(agent_leases, "observe_owner_guard_inventory", inventory)

    result = agent_leases.observe_owned_guard_inventory(resources, {})

    assert reads == 2
    assert observed == [(locks, ("docs",))]
    assert result == {"availability": "not_verified"}
