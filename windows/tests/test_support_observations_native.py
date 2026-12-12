"""Verify native diagnostic decisions without changing Scheduler state."""

from types import SimpleNamespace

import pytest

from serverfs_mcp import instance_operator as module
from serverfs_mcp import managed_activation
from serverfs_mcp.windows_v25 import runtime


@pytest.mark.parametrize(
    ("mode", "scenario", "expected", "expected_calls"),
    [
        ("managed-owned", "ready", "ready", ["owned", "ping"]),
        ("managed-owned", "ping_failed", "not_verified", ["owned", "ping"]),
        ("managed-owned", "changed_gate", "not_verified", ["owned", "ping"]),
        ("managed-owned", "missing_generation", "not_verified", ["owned"]),
        ("managed-shared", "ready", "ready", ["shared"]),
        ("managed-shared", "blocked", "not_verified", ["shared"]),
    ],
)



def test_owned_support_reports_only_aggregate_active_task_counts(monkeypatch, tmp_path):
    from serverfs_mcp import managed_activation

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

    monkeypatch.setattr(module, "capture_managed_owned", lambda _: captured)
    monkeypatch.setattr(module.storage, "load", lambda *args: bridge)
    monkeypatch.setattr(module.storage, "home", lambda *args: tmp_path)
    monkeypatch.setattr(module.storage, "component_inventory", lambda _: [])
    monkeypatch.setattr(
        runtime, "_require_managed_core_peer_ready", lambda *args: None
    )
    monkeypatch.setattr(managed_activation, "read_record", lambda *args, **kwargs: gate)
    backend = SimpleNamespace(
        manifest=manifest,
        scheduler=SimpleNamespace(status=lambda _: {"readiness": "owner_alive"}),
    )

    result = module.NativeOperator.support_observations(backend)

    assert result["bridge_rpc"] == "ready"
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

    def capture(kind):
        def read(value):
            assert value is manifest
            calls.append(kind)
            return candidate, {}, binding, bridge, gate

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
    assert calls == expected_calls
