"""Verify native diagnostic decisions without changing Scheduler state."""

from types import SimpleNamespace

import pytest

from serverfs_mcp import managed_activation
from serverfs_mcp import instance_operator as module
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
def test_support_requires_signed_applied_attachment(
    monkeypatch, tmp_path, mode, scenario, expected, expected_calls
):
    owner = "owner" if mode == "managed-shared" else "fixture"
    manifest = SimpleNamespace(
        instance_id="fixture", settings={"policy_mode": mode, "bridge_id": owner}, sid="fixture"
    )
    bridge = object()
    gate = SimpleNamespace(phase="authorized" if scenario == "blocked" else "applied")
    candidate = SimpleNamespace(settings=SimpleNamespace(log_level="INFO"))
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
