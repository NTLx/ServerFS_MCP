"""Owned v1 migration with real private records, synthetic native registration."""

from __future__ import annotations

import json
import os
import sys

import pytest

from serverfs_mcp import darwin_bridge_policy
from serverfs_mcp import darwin_instance_runtime as runtime
from serverfs_mcp.agent_lifecycle import render_request_from_config
from serverfs_mcp.darwin_file_core_migration import (
    _stage_legacy_owned_core_candidate_locked,
    publish_blocked_legacy_owned_core,
    stage_blocked_legacy_owned_core,
)
from serverfs_mcp.darwin_instance_bridge_identity import named_owned_bridge_resources
from serverfs_mcp.darwin_instance_owned_binding import (
    DarwinOwnedBindingError,
    resolve_owned_v1_startup,
)
from serverfs_mcp.darwin_instance_owned_runtime import stage_owned_core_bridge
from serverfs_mcp.darwin_instances import instance_service_home
from serverfs_mcp.darwin_legacy_bridge_inventory import (
    capture_stopped_legacy_darwin_attachments,
    require_legacy_darwin_attachments_inhibited,
)
from serverfs_mcp.managed_activation import ActivationError, hold_activation, read_record
from serverfs_mcp.native_config import load_native_config
from test_darwin_v0250_owned_runtime import BRIDGE_PYTHON, PORT, _inputs

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="native Darwin ACLs required")


@pytest.mark.parametrize("case", ["empty", "absent", "nonempty", "replaced", "symlink"])
def test_retire_pinned_legacy_socket_namespace(tmp_path, case):
    from serverfs_mcp.darwin_managed_lifecycle import (
        _legacy_socket_namespace,
        _retire_legacy_socket_namespace,
    )

    path = tmp_path.resolve() / "socket-parent"
    path.mkdir(mode=0o700)
    expected = _legacy_socket_namespace(path)
    if case == "absent":
        path.rmdir()
    elif case == "nonempty":
        (path / "bridge.sock").touch()
    elif case in {"replaced", "symlink"}:
        original = path.with_name("original")
        path.rename(original)
        if case == "replaced":
            path.mkdir(mode=0o700)
        else:
            path.symlink_to(original)
    if case in {"empty", "absent"}:
        _retire_legacy_socket_namespace(path, expected)
        assert not os.path.lexists(path)
    else:
        with pytest.raises((OSError, ValueError)):
            _retire_legacy_socket_namespace(path, expected)
        assert os.path.lexists(path)
        if case == "nonempty":
            assert (path / "bridge.sock").is_file()
        else:
            assert _legacy_socket_namespace(original) == expected


@pytest.fixture
def legacy(tmp_path, monkeypatch):
    pytest.importorskip("serverfs_agent_bridge")
    from serverfs_agent_bridge.config import BridgeConfig
    from serverfs_agent_bridge.leases import LeaseManager
    from serverfs_agent_bridge.recovery import ActiveGuardManager
    from serverfs_agent_bridge.store import TaskStore

    if not BRIDGE_PYTHON.is_file():
        pytest.skip("Bridge Python environment is unavailable")
    identity, home, config, env, default, _ = _inputs(tmp_path.resolve(), monkeypatch)
    config.write_text(
        config.read_text()
        .replace("[agent.codex]", "[agent.claude]")
        .replace("['codex']", "['claude']")
    )
    config.chmod(0o600)
    monkeypatch.setattr(darwin_bridge_policy, "bridge_config_path", lambda **_: default)
    stage_owned_core_bridge(
        identity,
        config,
        env,
        PORT,
        "synthetic.test",
        tmp_path / "fake-template",
        BRIDGE_PYTHON,
        home=home,
        default_bridge_config=default,
    )
    root = instance_service_home(identity, home=home)
    resources = named_owned_bridge_resources(identity, home=home)
    bridge = BridgeConfig.load(resources.config_path)
    TaskStore(bridge.state_dir)
    LeaseManager(bridge.lock_dir, lease_ids=bridge.policies.lease_ids())
    ActiveGuardManager(bridge.lock_dir)
    monkeypatch.setattr(runtime, "_manager", lambda *args, **kwargs: "not-registered")
    monkeypatch.setattr(runtime.darwin_service, "_launchd_job_present", lambda _: False)
    return identity, home, config, root, resources


@pytest.mark.parametrize("case", ["old", "wrong-instance", "wrong-bundle", "supported", "false"])
def test_v1_migration_requires_compatible_signed_manager(monkeypatch, case):
    from types import SimpleNamespace

    from serverfs_mcp import darwin_managed_lifecycle as lifecycle
    from serverfs_mcp.darwin_instances import instance_bundle_id
    from serverfs_mcp.instance_identity import InstanceIdentity

    identity = InstanceIdentity("owned-one", "owned", "owned-one")
    info = {
        "ok": True,
        "instance_id": identity.instance_id,
        "bundle_identifier": instance_bundle_id(identity),
        "managed_owned_v1": True,
    }
    if case == "old":
        del info["managed_owned_v1"]
    elif case == "false":
        info["managed_owned_v1"] = False
    elif case == "wrong-instance":
        info["instance_id"] = "other"
    elif case == "wrong-bundle":
        info["bundle_identifier"] = "other"

    monkeypatch.setattr(runtime, "_manager_path", lambda *_: "/fixture/manager")

    def run(argv, **kwargs):
        assert argv == ["/fixture/manager", "info"]
        assert kwargs["check"] is True
        return SimpleNamespace(stdout=json.dumps(info))

    monkeypatch.setattr("subprocess.run", run)
    if case in {"old", "supported"}:
        lifecycle._require_managed_owned_v1_app(identity, home=None)
    else:
        with pytest.raises(ActivationError, match="verify the signed native App"):
            lifecycle._require_managed_owned_v1_app(identity, home=None)


@pytest.mark.parametrize(
    ("core_marker", "bridge_marker", "expected"),
    [
        ({"agent_protocol": "v1"}, {}, "v1"),
        ({}, {"protocol_mode": "v2"}, "v2"),
        ({}, {}, None),
        ({"agent_protocol": "v1"}, {"protocol_mode": "v2"}, None),
        ({"agent_protocol": "v1"}, {"protocol_mode": None}, None),
        ({}, {"protocol_mode": "v1"}, None),
        ({"agent_protocol": "v2"}, {}, None),
    ],
)
def test_managed_owned_protocol_selection_is_explicit(core_marker, bridge_marker, expected):
    document = {
        "core": {"policy_mode": "managed-owned", **core_marker},
        "services": {"agent-bridge": bridge_marker},
    }
    if expected is None:
        with pytest.raises(runtime.DarwinInstanceRuntimeError):
            runtime._managed_owned_protocol(document)
    else:
        assert runtime._managed_owned_protocol(document) == expected


def test_legacy_v1_inventory_rejects_signed_binding(legacy):
    identity, home, _, root, _ = legacy
    expected = capture_stopped_legacy_darwin_attachments(
        identity.instance_id, mode="owned", home=home
    )
    assert len(expected) == 1 and expected[0].binding is None
    assert expected[0].roots[0][0] == "workspace"
    binding = root / "owned-bridge-v2-binding.json"
    binding.write_text(json.dumps({"bridge_id": identity.instance_id}))
    binding.chmod(0o600)
    with pytest.raises(ActivationError):
        capture_stopped_legacy_darwin_attachments(identity.instance_id, mode="owned", home=home)


def test_legacy_v1_blocked_selector_preserves_protocol(legacy):
    from serverfs_agent_bridge.macos_managed_v1 import (
        capture_legacy_v1_candidate,
        publish_blocked_legacy_v1,
    )

    identity, home, config, root, resources = legacy
    bridge_home = resources.config_path.parent
    original = (root / "services.json").read_bytes()
    request = render_request_from_config(*load_native_config(config))
    generation = "a" * 32
    expected = capture_stopped_legacy_darwin_attachments(
        identity.instance_id, mode="owned", home=home
    )
    candidate = capture_legacy_v1_candidate(
        identity.instance_id, bridge_home, request, generation=generation
    )

    def inhibited():
        require_legacy_darwin_attachments_inhibited(
            identity.instance_id, mode="owned", expected=expected, home=home
        )

    with hold_activation(root) as write, hold_activation(resources.state_dir):
        plan = _stage_legacy_owned_core_candidate_locked(
            identity, expected[0], generation=generation, home=home
        )
        assert plan[0]["core"]["agent_protocol"] == "v1"
        assert "protocol_mode" not in plan[0]["services"]["agent-bridge"]
        assert (root / "services.json").read_bytes() == original
        publish_blocked_legacy_v1(
            identity.instance_id,
            bridge_home,
            request,
            generation=generation,
            expected=candidate,
            verify_inhibited=inhibited,
        )
        stage_blocked_legacy_owned_core(
            identity,
            expected[0],
            plan,
            generation=generation,
            home=home,
            verify_inhibited=inhibited,
        )
        publish_blocked_legacy_owned_core(
            identity,
            expected[0],
            plan,
            generation=generation,
            home=home,
            write=write,
            verify_owner_stopped=lambda: None,
        )
        assert json.loads((root / "services.json").read_bytes()) == plan[0]
        assert (root / "services.v0270.json").read_bytes() == original
        assert read_record(root) == plan[2]
        assert read_record(resources.state_dir).phase == "blocked"
        assert not (root / "owned-bridge-v2-binding.json").exists()
        assert not (resources.state_dir / "core-grants.json").exists()
        assert (
            resolve_owned_v1_startup(
                identity, root / "serverfs.toml", PORT, home=home, environ={}, staged=True
            )[2]
            is None
        )
        with pytest.raises(DarwinOwnedBindingError):
            resolve_owned_v1_startup(identity, root / "serverfs.toml", PORT, home=home, environ={})
