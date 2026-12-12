"""Exercise host-local diagnostic classification without running a service."""

from types import SimpleNamespace

import pytest

from serverfs_mcp import instance_operator as module
from serverfs_mcp.managed_activation import ActivationRecord, owner_generation_revision


@pytest.mark.parametrize(
    ("scenario", "expected", "expected_calls"),
    [
        ("ready", "ready", ["verify", "ping", "verify"]),
        ("ping_failed", "not_verified", ["verify", "ping"]),
        ("changed_receipt", "not_verified", ["verify", "ping", "verify"]),
        ("changed_gate", "not_verified", ["verify", "ping"]),
        ("dormant", "not_applicable", ["verify"]),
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

    candidate = SimpleNamespace(workdirs=())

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
    monkeypatch.setattr(
        module.LinuxOperator,
        "_signed_owner_clients",
        lambda self, generation, slots, verify_rpc=True: {},
    )
    backend = SimpleNamespace(
        bridge_root=tmp_path,
        bridge_mode="shared",
        _capture=lambda: candidate,
        _attachment=attachment,
        _network_check=lambda: None,
        _connector_identity=dict,
    )
    result = module.LinuxOperator.support_observations(backend)

    assert result["bridge_rpc"] == "ready"
    assert result["agent_tasks"]["availability"] == "not_applicable"
    assert calls == ["inspect", "inspect"]
