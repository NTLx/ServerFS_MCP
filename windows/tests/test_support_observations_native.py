"""Verify native diagnostic decisions without changing Scheduler state."""

import sys
from types import SimpleNamespace

import pytest

from serverfs_mcp import instance_operator as module
from serverfs_mcp import managed_activation
from serverfs_mcp.windows_v25 import runtime


def test_owned_support_reports_only_aggregate_active_task_counts(monkeypatch, tmp_path):
    manifest = SimpleNamespace(
        instance_id="fixture",
        settings={"policy_mode": "managed-owned"},
        sid="fixture",
    )
    workdir = SimpleNamespace(alias="docs", agent_mode="workspace-write")
    candidate = SimpleNamespace(
        settings=SimpleNamespace(log_level="INFO"),
        workdirs=(workdir,),
    )
    bridge = object()
    gate = SimpleNamespace(phase="applied")

    class Client:
        async def call(self, method, params):
            if method == "runtime.list":
                assert params == {"workdir": "docs"}
                return {"runtimes": [{"name": "codex", "available": True}]}
            assert method == "task.list"
            assert params == {"workdir": "docs", "status": "active", "limit": 100}
            return {
                "tasks": [
                    {
                        "task_id": "private-task-id",
                        "status": "waiting_for_question",
                        "pending_interaction": "question",
                    }
                ],
                "next_cursor": None,
            }

    client = Client()
    binding = SimpleNamespace(
        managed_generation="a" * 32,
        bridge_id="fixture",
        build_wiring=lambda **kwargs: ("settings", client),
    )
    captured = (candidate, {}, binding, bridge, gate)

    from serverfs_mcp import agent_leases

    def guards(actual_binding, *, sid):
        assert actual_binding is binding
        assert sid == manifest.sid
        return {"availability": "known", "checked": 1, "present": 1}

    monkeypatch.setattr(agent_leases, "observe_bound_guard_presence", guards)
    monkeypatch.setattr(module, "capture_managed_owned", lambda _: captured)
    monkeypatch.setattr(module.storage, "load", lambda *args: bridge)
    monkeypatch.setattr(module.storage, "home", lambda *args: tmp_path)
    monkeypatch.setattr(module.storage, "component_inventory", lambda _: [])
    monkeypatch.setattr(runtime, "_require_managed_core_peer_ready", lambda *args: None)
    monkeypatch.setattr(managed_activation, "read_record", lambda *args, **kwargs: gate)
    backend = SimpleNamespace(
        manifest=manifest,
        scheduler=SimpleNamespace(status=lambda _: {"readiness": "owner_alive"}),
    )

    result = module.NativeOperator.support_observations(backend)

    assert result["bridge_rpc"] == "ready"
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
        "waiting_for_approval": 0,
        "waiting_for_question": 1,
        "pending_interactions": 1,
    }
    assert "private-task-id" not in str(result)
    assert result["guard_presence"] == {"availability": "known", "checked": 1, "present": 1}


@pytest.mark.parametrize(
    ("mode", "scenario", "expected", "expected_calls"),
    [
        ("managed-owned", "ready", "ready", ["owned", "ping", "owned"]),
        ("managed-owned", "ping_failed", "not_verified", ["owned", "ping"]),
        ("managed-owned", "changed_gate", "not_verified", ["owned", "ping"]),
        ("managed-owned", "changed_attachment", "not_verified", ["owned", "ping", "owned"]),
        ("managed-owned", "missing_generation", "not_verified", ["owned"]),
        ("managed-shared", "ready", "ready", ["shared", "shared"]),
        ("managed-shared", "changed_attachment", "not_verified", ["shared", "shared"]),
        ("managed-shared", "blocked", "not_verified", ["shared"]),
    ],
)
def test_support_requires_signed_applied_attachment(
    monkeypatch, tmp_path, mode, scenario, expected, expected_calls
):
    owner = "owner" if mode == "managed-shared" else "fixture"
    manifest = SimpleNamespace(
        instance_id="fixture", settings={"policy_mode": mode, "bridge_id": owner}, sid="fixture"
    )
    bridge = object()
    gate = SimpleNamespace(phase="authorized" if scenario == "blocked" else "applied")
    candidate = SimpleNamespace(
        settings=SimpleNamespace(log_level="INFO"),
        workdirs=(),
    )
    binding = SimpleNamespace(
        managed_generation=None if scenario == "missing_generation" else "a" * 32,
        bridge_id=owner,
        build_wiring=lambda **kwargs: ("settings", "client"),
    )
    calls = []

    from serverfs_mcp import agent_leases

    def guards(actual_binding, *, sid):
        assert actual_binding is binding and sid == manifest.sid
        return {"availability": "known", "checked": 1, "present": 1}

    monkeypatch.setattr(agent_leases, "observe_bound_guard_presence", guards)

    def capture(kind):
        def read(value):
            assert value is manifest
            calls.append(kind)
            observed_bridge = (
                object() if scenario == "changed_attachment" and calls.count(kind) == 2 else bridge
            )
            return candidate, {}, binding, observed_bridge, gate

        return read

    def load(component, target):
        assert (component, target) == ("bridge", owner)
        return bridge

    def ping(value, actual_binding, wiring):
        assert value is manifest
        assert actual_binding is binding
        assert wiring == ("settings", "client")
        calls.append("ping")
        if scenario == "ping_failed":
            raise ValueError("private error")

    def read_record(directory, *, sid):
        assert directory == tmp_path / "state"
        assert sid == manifest.sid
        return SimpleNamespace(phase="blocked") if scenario == "changed_gate" else gate

    monkeypatch.setattr(module.storage, "load", load)
    monkeypatch.setattr(module.storage, "home", lambda *args: tmp_path)
    monkeypatch.setattr(module.storage, "component_inventory", lambda _: [])
    monkeypatch.setattr(module, "capture_managed_owned", capture("owned"))
    monkeypatch.setattr(module, "capture_managed_shared", capture("shared"))
    monkeypatch.setattr(runtime, "_require_managed_core_peer_ready", ping)
    monkeypatch.setattr(managed_activation, "read_record", read_record)
    backend = SimpleNamespace(
        manifest=manifest,
        scheduler=SimpleNamespace(status=lambda _: {"readiness": "owner_alive"}),
    )

    result = module.NativeOperator.support_observations(backend)

    assert result["bridge_rpc"] == expected
    assert result["bridge_process"] == "owner_alive"
    assert result["connector_inventory"] == "known"
    assert result["guard_presence"] == (
        {"availability": "known", "checked": 1, "present": 1}
        if scenario == "ready"
        else {"availability": "not_verified"}
    )
    assert calls == expected_calls


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows")
def test_guard_metadata_is_scoped_and_read_only(tmp_path, monkeypatch):
    import json
    import os

    from serverfs_mcp import agent_leases, windows_lease
    from serverfs_mcp.lease_identity import alias_lease_id, guard_artifact_name
    from serverfs_mcp.managed_policy_input import _capture_private_file, _NativeHandles
    from serverfs_mcp.native_endpoint import current_user_sid
    from serverfs_mcp.windows_private_artifacts import protect_new_file
    from serverfs_mcp.windows_v25 import storage

    sid = current_user_sid()
    root = tmp_path.resolve() / "owner"
    locks = root / "locks"
    active = locks / "active"
    for directory in (root, locks, active):
        directory.mkdir()
        protect_new_file(directory, sid)
    config = root / "bridge.json"
    owner = {
        "bridge_id": "owner",
        "managed_generation": "a" * 32,
        "lease_key": "alias",
        "lock_dir": str(locks),
    }
    config.write_text(json.dumps(owner))
    protect_new_file(config, sid)
    guard = active / guard_artifact_name(alias_lease_id("docs"))
    guard.write_text("private payload")
    protect_new_file(guard, sid)
    unrelated = active / guard_artifact_name(alias_lease_id("unrelated"))
    unrelated.write_text("other private payload")
    protect_new_file(unrelated, sid)
    binding = SimpleNamespace(
        bridge_id="owner",
        managed_generation="a" * 32,
        lock_dir=locks,
        policy_revisions=(("docs", "unused"), ("missing", "unused")),
    )

    def forbidden(*args, **kwargs):
        pytest.fail("diagnostics must not acquire a writer lease")

    monkeypatch.setattr(windows_lease, "hold", forbidden)
    # Isolate the ACL and metadata layers before the public fail-closed projection.
    storage.check_private(root, directory=True, sid=sid)
    storage.check_private(config, directory=False, sid=sid)
    assert json.loads(_capture_private_file(root, "bridge.json", sid=sid).raw) == owner
    metadata = _NativeHandles().observe_file_metadata(guard)
    assert metadata is not None and metadata.links == 1
    assert agent_leases.observe_guard_presence(locks, ["docs", "missing"], sid=sid) == {
        "availability": "known",
        "checked": 2,
        "present": 1,
    }
    assert agent_leases.observe_bound_guard_presence(binding, sid=sid) == {
        "availability": "known",
        "checked": 2,
        "present": 1,
    }
    assert guard.read_text() == "private payload"

    unsafe = active / guard_artifact_name(alias_lease_id("unsafe"))
    unsafe.mkdir()
    protect_new_file(unsafe, sid)
    assert agent_leases.observe_guard_presence(locks, ["unsafe"], sid=sid) == {
        "availability": "not_verified"
    }
    unsafe.rmdir()

    target = active / "target"
    target.write_text("not a guard")
    protect_new_file(target, sid)
    unsafe.symlink_to(target)
    assert agent_leases.observe_guard_presence(locks, ["unsafe"], sid=sid) == {
        "availability": "not_verified"
    }
    unsafe.unlink()
    target.unlink()

    unsafe.write_bytes(b"x" * (1024 * 1024 + 1))
    protect_new_file(unsafe, sid)
    assert agent_leases.observe_guard_presence(locks, ["unsafe"], sid=sid) == {
        "availability": "not_verified"
    }
    unsafe.unlink()

    alias = active / guard_artifact_name(alias_lease_id("missing"))
    os.link(guard, alias)
    assert agent_leases.observe_bound_guard_presence(binding, sid=sid) == {
        "availability": "not_verified"
    }
    alias.unlink()
    owner["lease_key"] = "slot"
    config.write_text(json.dumps(owner))
    assert agent_leases.observe_bound_guard_presence(binding, sid=sid) == {
        "availability": "not_verified"
    }


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows")
def test_owner_guard_inventory_counts_full_owner_scope_without_reading_payload(
    tmp_path, monkeypatch
):
    import json

    from serverfs_mcp import agent_leases
    from serverfs_mcp.lease_identity import alias_lease_id, guard_artifact_name
    from serverfs_mcp.native_endpoint import current_user_sid
    from serverfs_mcp.windows_private_artifacts import protect_new_file

    sid = current_user_sid()
    root = tmp_path.resolve() / "owner"
    locks = root / "locks"
    active = locks / "active"
    for directory in (root, locks, active):
        directory.mkdir()
        protect_new_file(directory, sid)
    owner = {
        "bridge_id": "owner",
        "managed_generation": "a" * 32,
        "lease_key": "alias",
        "lock_dir": str(locks),
        "workdirs": [
            {"alias": "docs", "agent_mode": "workspace-write", "repo_ops_enabled": False},
            {"alias": "repo", "agent_mode": "disabled", "repo_ops_enabled": False},
        ],
    }
    config = root / "bridge.json"
    config.write_text(json.dumps(owner))
    protect_new_file(config, sid)
    configured = active / guard_artifact_name(alias_lease_id("docs"))
    stale = active / guard_artifact_name(alias_lease_id("retired"))
    legacy = active / "01"
    for path in (configured, stale, legacy):
        path.write_text("PRIVATE-GUARD-PAYLOAD")
        protect_new_file(path, sid)
    ordinary = active / "ordinary-note.txt"
    ordinary.write_text("not a guard")
    protect_new_file(ordinary, sid)
    binding = SimpleNamespace(
        bridge_id="owner",
        managed_generation="a" * 32,
        lock_dir=locks,
    )

    result = agent_leases.observe_bound_guard_inventory(binding, sid=sid)

    assert result == {
        "availability": "known",
        "configured_alias_count": 2,
        "recognized_guard_artifact_count": 3,
        "matched_guard_artifact_count": 1,
        "unmatched_guard_artifact_count": 2,
    }
    assert "PRIVATE-GUARD-PAYLOAD" not in str(result)

    class Entry:
        def __init__(self, name):
            self.name = name

    class Scan:
        def __enter__(self):
            return iter(Entry(str(index)) for index in range(2049))

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(agent_leases.os, "scandir", lambda _directory: Scan())
    assert agent_leases.observe_bound_guard_inventory(binding, sid=sid) == {
        "availability": "not_verified"
    }


def test_owner_guard_inventory_rejects_changing_directory_snapshot(tmp_path, monkeypatch):
    from serverfs_mcp import agent_leases
    from serverfs_mcp.native_endpoint import current_user_sid
    from serverfs_mcp.windows_private_artifacts import protect_new_file

    sid = current_user_sid()
    root = tmp_path.resolve() / "owner"
    locks = root / "locks"
    active = locks / "active"
    for directory in (root, locks, active):
        directory.mkdir()
        protect_new_file(directory, sid)
    calls = 0

    def changing_entries(_directory):
        nonlocal calls
        calls += 1
        return ("first-entry",) if calls == 1 else ("second-entry",)

    monkeypatch.setattr(agent_leases, "_owner_guard_directory_entries", changing_entries)

    assert agent_leases.observe_owner_guard_inventory(locks, [], sid=sid) == {
        "availability": "not_verified"
    }
    assert calls == 2


def test_owner_guard_inventory_fails_closed_when_artifact_acl_is_unverifiable(
    tmp_path, monkeypatch
):
    from serverfs_mcp import agent_leases
    from serverfs_mcp.lease_identity import alias_lease_id, guard_artifact_name
    from serverfs_mcp.native_endpoint import current_user_sid
    from serverfs_mcp.windows_private_artifacts import protect_new_file
    from serverfs_mcp.windows_v25 import storage

    sid = current_user_sid()
    root = tmp_path.resolve() / "owner"
    locks = root / "locks"
    active = locks / "active"
    for directory in (root, locks, active):
        directory.mkdir()
        protect_new_file(directory, sid)
    guard = active / guard_artifact_name(alias_lease_id("docs"))
    guard.write_text("private guard")
    protect_new_file(guard, sid)
    original = storage.check_private

    def deny_guard_acl(path, *args, **kwargs):
        if str(path) == str(guard):
            raise PermissionError("injected ACL inspection failure")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(storage, "check_private", deny_guard_acl)

    assert agent_leases.observe_owner_guard_inventory(locks, ["docs"], sid=sid) == {
        "availability": "not_verified"
    }


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows")
def test_bound_owner_guard_inventory_rejects_owner_config_drift_after_scan(
    tmp_path, monkeypatch
):
    import json

    from serverfs_mcp import agent_leases
    from serverfs_mcp.native_endpoint import current_user_sid
    from serverfs_mcp.windows_private_artifacts import protect_new_file

    sid = current_user_sid()
    root = tmp_path.resolve() / "owner"
    locks = root / "locks"
    active = locks / "active"
    for directory in (root, locks, active):
        directory.mkdir()
        protect_new_file(directory, sid)
    owner = {
        "bridge_id": "owner",
        "managed_generation": "f" * 32,
        "lease_key": "alias",
        "lock_dir": str(locks),
        "workdirs": [
            {"alias": "docs", "agent_mode": "workspace-write", "repo_ops_enabled": False},
            {"alias": "idle", "agent_mode": "disabled", "repo_ops_enabled": False},
        ],
    }
    config = root / "bridge.json"
    config.write_text(json.dumps(owner))
    protect_new_file(config, sid)
    binding = SimpleNamespace(
        bridge_id="owner",
        managed_generation="f" * 32,
        lock_dir=locks,
    )

    def scan(_lock_dir, aliases, *, sid):
        assert tuple(aliases) == ("docs", "idle")
        changed = {
            **owner,
            "workdirs": [
                {"alias": "docs", "agent_mode": "workspace-write", "repo_ops_enabled": False},
                {"alias": "renamed", "agent_mode": "disabled", "repo_ops_enabled": False},
            ],
        }
        config.write_text(json.dumps(changed))
        return {
            "availability": "known",
            "configured_alias_count": 2,
            "recognized_guard_artifact_count": 2,
            "matched_guard_artifact_count": 2,
            "unmatched_guard_artifact_count": 0,
        }

    monkeypatch.setattr(agent_leases, "observe_owner_guard_inventory", scan)

    result = agent_leases.observe_bound_guard_inventory(binding, sid=sid)

    assert result == {"availability": "not_verified"}
