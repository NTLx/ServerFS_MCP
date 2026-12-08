"""Managed Windows Core startup preflight; real private fixtures, fake scheduler."""

import os
import sys
from pathlib import Path

import pytest

from serverfs_mcp import cli as native_cli
from serverfs_mcp.managed_activation import ActivationError, ActivationRecord, hold_activation
from serverfs_mcp.managed_policy_input import file_core_revision
from serverfs_mcp.native_endpoint import current_user_sid
from serverfs_mcp.windows_private_artifacts import protect_new_file
from serverfs_mcp.windows_v25 import cli, readiness, runtime, storage
from serverfs_mcp.windows_v25.spec import Manifest, ManifestError

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="native Windows required")


@pytest.fixture
def managed(tmp_path: Path, monkeypatch):
    base = tmp_path.resolve() / "base"
    directory = base / "instances" / "managed" / "services" / "core"
    directory.mkdir(parents=True)
    root = tmp_path.resolve() / "data"
    root.mkdir()
    policy = directory / "serverfs.toml"
    policy.write_text(f"[[workdirs]]\nalias = 'data'\npath = '{root.as_posix()}'\n")
    sid = current_user_sid()
    protect_new_file(directory, sid)
    protect_new_file(policy, sid)
    secret_dir = base / "secrets"
    secret_dir.mkdir()
    auth = secret_dir / "core.env"
    auth.write_text(
        "SERVERFS_HTTP_API_KEY=fixture-token\n"
        "SERVERFS_HTTP_ALLOWED_HOSTS=example.test,127.0.0.1:18781\n"
    )
    protect_new_file(auth, sid)
    manifest = Manifest.parse(
        {
            "schema": 2,
            "component": "core",
            "instance_id": "managed",
            "sid": sid,
            "pythonw": str(base / "pythonw.exe"),
            "settings": {
                "config": str(policy),
                "auth_file": str(auth),
                "port": 18781,
                "hostname": "example.test",
                "policy_mode": "managed-file-only",
            },
        }
    )
    monkeypatch.setattr(storage, "root", lambda *args: base)
    monkeypatch.setattr(storage, "home", lambda *args: directory)
    monkeypatch.setattr(storage, "component_inventory", lambda *args: ())
    monkeypatch.setattr(storage, "core_inventory", lambda: ())
    return manifest, policy


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "receipt-drift",
        "binding-drift",
        "binding-receipt",
        "generation",
        "aliases",
        "extra",
        "worker-error",
        "policy-drift",
        "gate-drift",
        "stopped",
        "peer-root-conflict",
    ],
)
def test_capture_owned_update_uses_installed_worker_receipt(managed, monkeypatch, case):
    import hashlib
    import hmac
    import json
    from dataclasses import replace
    from types import SimpleNamespace

    from serverfs_mcp.managed_activation import read_record
    from serverfs_mcp.windows_v25 import legacy_bridge_ownership
    from serverfs_mcp.windows_v25.bridge_resources import WindowsBridgeResources

    monkeypatch.setattr(
        legacy_bridge_ownership,
        "assert_legacy_writable_roots_disjoint",
        lambda *a, **kw: None,
    )
    core, policy = managed
    core = replace(core, settings={**core.settings, "policy_mode": "managed-owned"})
    policy.write_bytes(
        b"[agent]\nenabled = true\n" + policy.read_bytes() + b"agent_mode = 'review'\n"
    )
    directory = policy.parent.parent / "bridge"
    state = directory / "state"
    state.mkdir(parents=True)
    protect_new_file(state, core.sid)
    worker = storage.root(core.instance_id) / "envs/agent-bridge/Scripts/python.exe"
    worker.parent.mkdir(parents=True)
    worker.touch()
    protect_new_file(worker, core.sid)
    bridge = replace(core, component="bridge", settings={"bridge_python": str(worker)})
    monkeypatch.setattr(
        storage, "home", lambda kind, *_: policy.parent if kind == "core" else directory
    )
    monkeypatch.setattr(storage, "load", lambda kind, *_: core if kind == "core" else bridge)
    generation = "a" * 32
    revision = hashlib.sha256(
        b"serverfs-owner-generation-v1\0" + bytes.fromhex(generation)
    ).hexdigest()
    gate = ActivationRecord("stopped" if case == "stopped" else "applied", revision, "c" * 32)
    with hold_activation(state, sid=core.sid) as write:
        write(gate)
    initial = (state / "activation.json").read_bytes()
    candidate = runtime._managed_core_candidate(core, owned_binding=True)
    locks = directory / "locks"
    locks.mkdir()
    protect_new_file(locks, core.sid)
    binding_path = policy.parent / "bridge-binding.json"
    binding = {
        "schema_version": 2,
        "instance_id": core.instance_id,
        "bridge_id": core.instance_id,
        "bridge_mode": "owned",
        "key_id": "fixture-key",
        "secret_hex": "ab" * 32,
        "generation": generation,
        "workdirs": [{"alias": "old-data", "policy_sha256": "e" * 64}],
    }
    binding_path.write_text(json.dumps(binding))
    protect_new_file(binding_path, core.sid)
    bridge_config = directory / "bridge.json"
    bridge_config.write_text(
        json.dumps(
            {
                "bridge_id": core.instance_id,
                "core_grants_enabled": True,
                "socket_path": WindowsBridgeResources(core.sid, core.instance_id).pipe_name,
                "state_dir": str(state),
                "lock_dir": str(locks),
                "allowed_peer_sid": core.sid,
                "managed_generation": generation,
            }
        )
    )
    protect_new_file(bridge_config, core.sid)
    binding_revision = hmac.new(
        bytes.fromhex(binding["secret_hex"]),
        b"serverfs-windows-owner-binding-v1\0"
        + json.dumps(binding, sort_keys=True, separators=(",", ":")).encode(),
        hashlib.sha256,
    ).hexdigest()
    receipt = {
        "previous_generation": generation,
        "generation": "b" * 32,
        "revision": "d" * 64,
        "binding_revision": binding_revision,
        "aliases": ["data"],
    }
    calls = []

    def invoke(argv, **kwargs):
        assert argv == [
            str(worker),
            "-I",
            "-B",
            "-m",
            "serverfs_agent_bridge.windows_managed_attachment",
            str(directory),
            core.instance_id,
            "--prepare-update",
            *(["--stopped"] if case == "stopped" else []),
        ]
        assert kwargs["cwd"] == directory
        request = json.loads(kwargs["input"])
        assert request["workdirs"][0]["alias"] == "data"
        calls.append(True)
        result = dict(receipt)
        if case == "receipt-drift" and len(calls) == 2:
            result["revision"] = "e" * 64
        if case == "binding-drift" and len(calls) == 2:
            binding_path.write_text(json.dumps({**binding, "key_id": "other-key"}))
        if case == "binding-receipt":
            result["binding_revision"] = "f" * 64
        if case == "generation":
            result["previous_generation"] = "e" * 32
        if case == "aliases":
            result["aliases"] = ["other"]
        if case == "extra":
            result["private"] = "fixture"
        if case == "policy-drift":
            policy.write_bytes(candidate.snapshot.raw + b"description = 'changed'\n")
        if case == "gate-drift":
            with hold_activation(state, sid=core.sid) as write:
                write(replace(gate, transaction="f" * 32))
        return SimpleNamespace(returncode=int(case == "worker-error"), stdout=json.dumps(result))

    monkeypatch.setattr(runtime.subprocess, "run", invoke)
    if case == "peer-root-conflict":
        from serverfs_mcp.windows_v25 import bridge_v2_owner
        from serverfs_mcp.windows_v25.workdir_ownership import (
            WorkdirClaim,
            WorkdirOwnershipError,
        )

        peer = replace(bridge, instance_id="peer")
        monkeypatch.setattr(
            storage, "component_inventory", lambda kind: (peer,) if kind == "bridge" else ()
        )
        monkeypatch.setattr(
            bridge_v2_owner,
            "load_owned_bridge_workdir_claims",
            lambda _: (WorkdirClaim("peer", str(candidate.workdirs[0].root), True),),
        )
        with pytest.raises(WorkdirOwnershipError, match="overlap"):
            runtime.capture_managed_owned_update(core)
        assert not calls
    elif case in {"ok", "stopped"}:
        observed = runtime.capture_managed_owned_update(core)
        assert observed[0] == candidate
        assert observed[2:] == (receipt, bridge, gate)
        assert len(calls) == 2
        from serverfs_mcp.windows_v25.core_bridge_binding import (
            load_verified_previous_owned_binding,
        )

        old = load_verified_previous_owned_binding(core, bridge, receipt)
        assert old.policy_revisions == (("old-data", "e" * 64),)
        assert old.managed_generation == generation
    else:
        with pytest.raises(runtime.RuntimeErrorV25, match="update preflight refused"):
            runtime.capture_managed_owned_update(core)
    if case != "gate-drift":
        assert read_record(state, sid=core.sid) == gate
        assert (state / "activation.json").read_bytes() == initial


def test_status_reports_verified_owner_update_pending(managed, monkeypatch):
    from dataclasses import replace

    from serverfs_mcp.managed_policy_input import owned_core_revision
    from serverfs_mcp.windows_v25 import managed_status

    core, policy = managed
    core = replace(core, settings={**core.settings, "policy_mode": "managed-owned"})
    policy.write_bytes(
        b"[agent]\nenabled = true\n" + policy.read_bytes() + b"agent_mode = 'review'\n"
    )
    candidate = runtime._managed_core_candidate(core, owned_binding=True)
    previous = owned_core_revision(candidate, "a" * 32)
    with hold_activation(policy.parent, sid=core.sid) as write:
        write(ActivationRecord("applied", previous, "c" * 32))
    policy.write_bytes(candidate.snapshot.raw + b"description = 'updated'\n")
    next_candidate = runtime._managed_core_candidate(core, owned_binding=True)

    def refused(*args):
        raise runtime.RuntimeErrorV25("old binding differs")

    monkeypatch.setattr(managed_status, "capture_managed_owned", refused)
    monkeypatch.setattr(managed_status, "effective_policy_revision", lambda _: previous)
    monkeypatch.setattr(
        managed_status,
        "capture_managed_owned_update",
        lambda _: (next_candidate, {}, {"generation": "b" * 32}, None, None),
    )
    service = {"running": True, "readiness": "verified"}
    result = managed_status.configuration_status(core, service)
    assert result["configuration_state"] == "pending"
    assert result["configured_revision"] == owned_core_revision(next_candidate, "b" * 32)
    assert result["effective_revision"] == previous
    monkeypatch.setattr(managed_status, "capture_managed_owned_update", refused)
    assert managed_status.configuration_status(core, service)["configuration_state"] == "invalid"


def test_preflight_reads_mutable_policy_without_manifest_change(managed):
    manifest, policy = managed
    first = runtime._managed_core_candidate(manifest)
    cli._preflight(manifest)
    policy.write_bytes(first.snapshot.raw + b"read_only = false\n")
    second = runtime._managed_core_candidate(manifest)
    cli._preflight(manifest)
    assert first.workdirs[0].read_only
    assert not second.workdirs[0].read_only
    assert manifest.settings["policy_mode"] == "managed-file-only"


def test_runtime_consumes_captured_bytes_not_later_config(managed, monkeypatch):
    manifest, policy = managed
    original = runtime._core_configuration
    initial = file_core_revision(runtime._managed_core_candidate(manifest))
    with hold_activation(policy.parent, sid=manifest.sid) as write:
        write(ActivationRecord("applied", initial, "a" * 32))

    def edited_after_auth(m, *, candidate=None):
        assert candidate is not None
        result = original(m, candidate=candidate)
        policy.write_bytes(candidate.snapshot.raw + b"read_only = false\n")
        return result

    monkeypatch.setattr(runtime, "_core_configuration", edited_after_auth)
    revisions = []
    monkeypatch.setattr(
        readiness, "publish", lambda m, *, policy_revision: revisions.append(policy_revision)
    )
    monkeypatch.setattr(os, "environ", dict(os.environ))
    seen = []

    def fake_main(args, *, native_config_override):
        seen.append(native_config_override)
        return 0

    monkeypatch.setattr(native_cli, "main", fake_main)
    assert runtime.run_core(manifest) == 0
    assert seen[0][0][0].read_only
    later = runtime._managed_core_candidate(manifest)
    assert not later.workdirs[0].read_only
    assert revisions[0] != file_core_revision(later)


@pytest.mark.parametrize("binding_changed", [False, True])
def test_generation_bound_owned_core_uses_one_verified_native_snapshot(
    managed, monkeypatch, binding_changed
):
    from dataclasses import replace
    from types import SimpleNamespace

    from serverfs_mcp.windows_v25 import core_bridge_binding

    manifest, policy = managed
    # Managed owned staging currently uses a named v2 Core manifest without
    # the experimental file-only policy marker.
    manifest = replace(
        manifest,
        settings={k: v for k, v in manifest.settings.items() if k != "policy_mode"},
    )
    policy.write_bytes(
        b"[agent]\nenabled = true\n" + policy.read_bytes() + b"agent_mode = 'review'\n"
    )
    before = runtime._managed_core_candidate(manifest, owned_binding=True)
    original = runtime._core_configuration
    events = []
    wiring = object()
    first = SimpleNamespace(
        managed_generation="a" * 32,
        build_wiring=lambda **_: wiring,
    )
    calls = []

    def load_binding(owner, workdirs):
        assert owner == manifest
        assert workdirs[0].read_only
        assert workdirs[0].agent_mode == "review"
        calls.append(True)
        if binding_changed and len(calls) > 1:
            return SimpleNamespace(managed_generation="b" * 32)
        return first

    def edited_after_auth(owner, *, candidate=None):
        result = original(owner, candidate=candidate)
        if candidate is not None:
            assert candidate == before
            policy.write_bytes(candidate.snapshot.raw + b"read_only = false\n")
        return result

    def peer_ready(owner, binding, supplied):
        assert owner == manifest and binding is first and supplied is wiring
        events.append("verified")

    def serve(args, *, native_config_override, agent_wiring_override):
        assert agent_wiring_override is wiring
        assert native_config_override == (list(before.workdirs), before.settings)
        assert native_config_override[0][0].read_only
        events.append("serve")
        return 0

    monkeypatch.setattr(runtime, "_core_configuration", edited_after_auth)
    monkeypatch.setattr(core_bridge_binding, "load_native_core_bridge_binding", load_binding)
    monkeypatch.setattr(runtime, "_require_managed_core_peer_ready", peer_ready)
    monkeypatch.setattr(readiness, "publish", lambda _: events.append("publish"))
    monkeypatch.setattr(native_cli, "main", serve)
    monkeypatch.setattr(os, "environ", dict(os.environ))
    if binding_changed:
        with pytest.raises(runtime.RuntimeErrorV25, match="binding changed"):
            runtime.run_core(manifest)
        assert events == []
    else:
        assert runtime.run_core(manifest) == 0
        assert events == ["verified", "publish", "serve"]
        assert (
            not runtime._managed_core_candidate(manifest, owned_binding=True).workdirs[0].read_only
        )
    assert len(calls) == 2


@pytest.mark.parametrize("artifact", ["binding", "owner", "both", "legacy", "absent"])
def test_named_managed_owner_cannot_be_detached_by_editing_toml(managed, monkeypatch, artifact):
    import json
    from dataclasses import replace

    from serverfs_mcp.windows_v25.core_bridge_binding import (
        CoreBridgeBindingError,
        refuse_uncoordinated_managed_detach,
    )

    manifest, policy = managed
    manifest = replace(
        manifest,
        settings={k: v for k, v in manifest.settings.items() if k != "policy_mode"},
    )
    # TOML is valid file-only policy. A persisted managed binding or independent
    # owner marker must still prevent a legacy restart from bypassing the gate.
    core = policy.parent
    owner = core.parent / "bridge"
    owner.mkdir()
    protect_new_file(owner, manifest.sid)
    monkeypatch.setattr(storage, "home", lambda kind, *_: core if kind == "core" else owner)
    if artifact in {"binding", "both", "legacy"}:
        path = core / "bridge-binding.json"
        document = {"schema_version": 1 if artifact == "legacy" else 2}
        if artifact != "legacy":
            document["generation"] = "a" * 32
        path.write_text(json.dumps(document))
        protect_new_file(path, manifest.sid)
    if artifact in {"owner", "both"}:
        path = owner / "bridge.json"
        path.write_text(json.dumps({"managed_generation": "a" * 32}))
        protect_new_file(path, manifest.sid)
    if artifact in {"legacy", "absent"}:
        refuse_uncoordinated_managed_detach(manifest)
        return
    monkeypatch.setattr(readiness, "publish", lambda *_: pytest.fail("unsafe Core ready"))
    with pytest.raises(CoreBridgeBindingError, match="coordinated restart"):
        cli._preflight(manifest)
    with pytest.raises(CoreBridgeBindingError, match="coordinated restart"):
        runtime.run_core(manifest)


def test_runtime_refuses_unapproved_disk_generation(managed):
    manifest, policy = managed
    initial = file_core_revision(runtime._managed_core_candidate(manifest))
    with hold_activation(policy.parent, sid=manifest.sid) as write:
        write(ActivationRecord("applied", initial, "a" * 32))
    policy.write_bytes(policy.read_bytes() + b"read_only = false\n")
    with pytest.raises(ActivationError, match="not authorized"):
        runtime.run_core(manifest)


def test_invalid_candidate_refuses_before_scheduler_stop(managed, monkeypatch):
    manifest, policy = managed
    policy.write_text("invalid TOML")
    monkeypatch.setattr(storage, "load", lambda *args: manifest)
    monkeypatch.setattr(cli, "Scheduler", lambda: None)
    with pytest.raises(runtime.RuntimeErrorV25, match="policy is invalid"):
        cli.dispatch(cli.parser().parse_args(["core", "--instance", "managed", "restart"]))


def test_mode_rejected_for_legacy_manifest(managed):
    manifest, _ = managed
    data = manifest.to_dict()
    del data["instance_id"]
    data["schema"] = 1
    with pytest.raises(ManifestError):
        Manifest.parse(data)


def test_managed_config_path_must_be_pinned(managed):
    manifest, policy = managed
    data = manifest.to_dict()
    data["settings"]["config"] = str(policy.with_name("other.toml"))
    with pytest.raises(runtime.RuntimeErrorV25, match="pinned private"):
        runtime._managed_core_candidate(Manifest.parse(data))


def test_revision_is_normalized_but_detects_root_rebind(managed):
    manifest, policy = managed
    before = runtime._managed_core_candidate(manifest)
    original = file_core_revision(before)
    policy.write_bytes(before.snapshot.raw + b"\n# comment only\n")
    assert file_core_revision(runtime._managed_core_candidate(manifest)) == original
    root = before.workdirs[0].root
    root.rename(root.with_name("old-data"))
    root.mkdir()
    assert file_core_revision(runtime._managed_core_candidate(manifest)) != original


def test_native_receipt_and_configured_pending_invalid(managed, monkeypatch):
    from serverfs_mcp.windows_v25 import managed_status

    manifest, policy = managed
    candidate = runtime._managed_core_candidate(manifest)
    original = file_core_revision(candidate)
    with hold_activation(policy.parent, sid=manifest.sid) as write:
        write(ActivationRecord("applied", original, "a" * 32))
    monkeypatch.setattr(storage, "load", lambda *a: manifest)
    readiness.publish(manifest, policy_revision=original)
    monkeypatch.setattr(readiness, "core_ready", lambda m: True)
    assert readiness.effective_policy_revision(manifest) == original
    service = {"running": True, "readiness": "verified"}
    assert (
        managed_status.configuration_status(manifest, service)["configuration_state"] == "applied"
    )
    policy.write_bytes(candidate.snapshot.raw + b"read_only = false\n")
    pending = managed_status.configuration_status(manifest, service)
    assert pending["configuration_state"] == "pending"
    assert pending["effective_revision"] == original
    assert pending["configured_revision"] != original
    policy.write_text("invalid TOML")
    invalid = managed_status.configuration_status(manifest, service)
    assert invalid == {
        "activation_phase": "applied",
        "configuration_state": "invalid",
        "configured_revision": None,
        "effective_revision": original,
    }
    stopped = managed_status.configuration_status(manifest, {"running": False})
    assert stopped["effective_revision"] is None
    monkeypatch.setattr(readiness, "core_ready", lambda m: False)
    assert readiness.effective_policy_revision(manifest) is None


@pytest.mark.parametrize("probe_ok", [True, False])
def test_scheduler_managed_restart_transaction(managed, monkeypatch, probe_ok):
    from types import SimpleNamespace

    from serverfs_mcp import windows_core_listener
    from serverfs_mcp.managed_activation import read_record, require_activation
    from serverfs_mcp.windows_v25 import managed_lifecycle

    manifest, policy = managed
    old_revision = file_core_revision(runtime._managed_core_candidate(manifest))
    with hold_activation(policy.parent, sid=manifest.sid) as write:
        write(ActivationRecord("applied", old_revision, "a" * 32))
    policy.write_bytes(policy.read_bytes() + b"read_only = false\n")
    expected = file_core_revision(runtime._managed_core_candidate(manifest))
    running = True
    loaded = old_revision
    identity = SimpleNamespace(pid=12345)
    events = []

    class FakeScheduler:
        def status(self, m):
            return {
                "registered": True,
                "enabled": running,
                "running": running,
                "readiness": "verified" if running else "offline",
            }

        def stop(self, m):
            nonlocal running
            events.append("stop")
            assert read_record(policy.parent, sid=m.sid).phase in {"blocked", "failed"}
            running = False
            return self.status(m)

        def start(self, m):
            nonlocal running, loaded
            events.append("start")
            loaded = file_core_revision(runtime._managed_core_candidate(m))
            require_activation(policy.parent, loaded, sid=m.sid)
            running = True
            return self.status(m)

    monkeypatch.setattr(storage, "load", lambda *args: manifest)
    monkeypatch.setattr(cli, "Scheduler", FakeScheduler)
    monkeypatch.setattr(readiness, "_current_identity", lambda m: identity if running else None)
    monkeypatch.setattr(
        readiness, "effective_policy_revision", lambda m: loaded if running else None
    )
    monkeypatch.setattr(managed_lifecycle, "process_identity", lambda pid: None)
    monkeypatch.setattr(windows_core_listener, "_windows_ipv4_tcp_listeners", lambda: [])
    monkeypatch.setattr(
        managed_lifecycle,
        "verify_file_core",
        lambda port, token, items: probe_ok and items == (("data", "read-write"),),
    )
    args = cli.parser().parse_args(["core", "--instance", "managed", "restart"])
    if probe_ok:
        result = cli.dispatch(args)
        assert result["configuration_state"] == "applied"
        assert result["effective_revision"] == expected
        assert read_record(policy.parent, sid=manifest.sid).phase == "applied"
        assert running and events == ["stop", "start"]
    else:
        with pytest.raises(ActivationError, match="readiness"):
            cli.dispatch(args)
        assert read_record(policy.parent, sid=manifest.sid).phase == "failed"
        assert not running and events == ["stop", "start", "stop"]
        with pytest.raises(ActivationError):
            require_activation(policy.parent, old_revision, sid=manifest.sid)


@pytest.mark.parametrize("failure", [None, "owner-drift", "probe"])
def test_managed_owned_scheduler_restarts_only_core(managed, monkeypatch, failure):
    from dataclasses import replace
    from types import SimpleNamespace

    from serverfs_mcp import windows_core_listener
    from serverfs_mcp.managed_activation import lock_active, read_record, require_activation
    from serverfs_mcp.managed_policy_input import owned_core_revision
    from serverfs_mcp.windows_v25 import managed_lifecycle

    manifest, policy = managed
    manifest = Manifest.parse(
        {
            **manifest.to_dict(),
            "settings": {**manifest.settings, "policy_mode": "managed-owned"},
        }
    )
    policy.write_bytes(
        b"[agent]\nenabled = true\n" + policy.read_bytes() + b"agent_mode = 'review'\n"
    )
    owner_dir = policy.parent.parent / "bridge" / "state"
    owner_dir.mkdir(parents=True)
    protect_new_file(owner_dir, manifest.sid)
    monkeypatch.setattr(
        storage, "home", lambda kind, *_: policy.parent if kind == "core" else owner_dir.parent
    )
    bridge = replace(manifest, component="bridge", settings={})
    binding = SimpleNamespace(managed_generation="b" * 32, build_wiring=lambda **_: object())
    owner = SimpleNamespace(pid=34567)
    new_owner = SimpleNamespace(pid=45678)
    core = SimpleNamespace(pid=12345)
    original = runtime._managed_core_candidate(manifest, owned_binding=True)
    before = owned_core_revision(original, binding.managed_generation)
    gate = ActivationRecord("applied", "c" * 64, "d" * 32)
    with hold_activation(owner_dir, sid=manifest.sid) as write:
        write(gate)
    owner_bytes = (owner_dir / "activation.json").read_bytes()
    with hold_activation(policy.parent, sid=manifest.sid) as write:
        write(ActivationRecord("applied", before, "a" * 32))
    policy.write_bytes(original.snapshot.raw + b"description = 'updated'\n")
    expected = owned_core_revision(
        runtime._managed_core_candidate(manifest, owned_binding=True), binding.managed_generation
    )
    assert expected != before
    running = True
    loaded = before
    events = []

    def capture(m):
        assert m == manifest
        assert lock_active(owner_dir, sid=m.sid)
        candidate = runtime._managed_core_candidate(m, owned_binding=True)
        _, auth = runtime._core_configuration(m, candidate=candidate)
        return candidate, auth, binding, bridge, gate

    class Scheduler:
        def status(self, m):
            if m == bridge:
                return {"registered": True, "running": True, "readiness": "owner_alive"}
            assert m == manifest
            return {
                "registered": True,
                "enabled": running,
                "running": running,
                "readiness": "verified" if running else "offline",
            }

        def stop(self, m):
            nonlocal running
            assert m == manifest
            assert lock_active(owner_dir, sid=m.sid)
            assert read_record(policy.parent, sid=m.sid).phase in {"blocked", "failed"}
            events.append("stop")
            running = False
            return self.status(m)

        def start(self, m):
            nonlocal running, loaded
            assert m == manifest
            assert lock_active(owner_dir, sid=m.sid)
            events.append("start")
            loaded = expected
            require_activation(policy.parent, loaded, sid=m.sid)
            running = True
            return self.status(m)

    def identity(m):
        if m == bridge:
            return new_owner if failure == "owner-drift" and "start" in events else owner
        return core if running else None

    monkeypatch.setattr(storage, "load", lambda kind, *_: manifest if kind == "core" else bridge)
    monkeypatch.setattr(cli, "Scheduler", Scheduler)
    monkeypatch.setattr(readiness, "_current_identity", identity)
    monkeypatch.setattr(
        readiness, "effective_policy_revision", lambda _: loaded if running else None
    )
    monkeypatch.setattr(managed_lifecycle, "capture_managed_owned", capture)
    monkeypatch.setattr(managed_lifecycle, "_require_managed_core_peer_ready", lambda *_: None)
    monkeypatch.setattr(managed_lifecycle, "process_identity", lambda _: None)
    monkeypatch.setattr(windows_core_listener, "_windows_ipv4_tcp_listeners", lambda: [])
    monkeypatch.setattr(
        managed_lifecycle,
        "verify_owned_core",
        lambda port, token, dirs: failure != "probe" and dirs[0].description == "updated",
    )
    args = cli.parser().parse_args(["core", "--instance", "managed", "restart"])
    if failure:
        with pytest.raises(ActivationError):
            cli.dispatch(args)
        assert events == ["stop", "start", "stop"]
        assert read_record(policy.parent, sid=manifest.sid).phase == "failed"
        assert not running
    else:
        assert cli.dispatch(args)["effective_revision"] == expected
        assert events == ["stop", "start"]
        assert read_record(policy.parent, sid=manifest.sid).phase == "applied"
        assert running
    assert (owner_dir / "activation.json").read_bytes() == owner_bytes
    assert not lock_active(owner_dir, sid=manifest.sid)


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "core-running",
        "probe-failed",
        "drift",
        "failed-journal",
        "stop-resume",
        "stop-drain-failed",
        "stop-execution-refused",
        "stop-edited",
        "stop-receipt-drift",
    ],
)
def test_initial_owned_activation_is_separate_and_fenced(managed, monkeypatch, case):
    import hashlib
    from contextlib import contextmanager
    from dataclasses import replace
    from types import SimpleNamespace

    from serverfs_mcp import windows_core_listener
    from serverfs_mcp.managed_activation import lock_active, read_record, require_activation
    from serverfs_mcp.windows_v25 import (
        bridge_peer_job,
        bridge_v2_owner,
        legacy_bridge_ownership,
        managed_lifecycle,
    )
    from serverfs_mcp.windows_v25.bridge_resources import WindowsBridgeResources

    core, policy = managed
    core = Manifest.parse(
        {
            **core.to_dict(),
            "settings": {**core.settings, "policy_mode": "managed-owned"},
        }
    )
    bridge = replace(core, component="bridge", settings={})
    policy.write_bytes(
        b"[agent]\nenabled = true\n" + policy.read_bytes() + b"agent_mode = 'review'\n"
    )
    owner_dir = policy.parent.parent / "bridge" / "state"
    owner_dir.mkdir(parents=True)
    protect_new_file(owner_dir, core.sid)
    monkeypatch.setattr(
        storage, "home", lambda kind, *_: policy.parent if kind == "core" else owner_dir.parent
    )
    monkeypatch.setattr(storage, "load", lambda kind, *_: core if kind == "core" else bridge)
    generation = "b" * 32
    revision = hashlib.sha256(
        b"serverfs-owner-generation-v1\0" + bytes.fromhex(generation)
    ).hexdigest()
    gate = ActivationRecord(
        "failed" if case == "failed-journal" else "blocked", revision, generation
    )
    with hold_activation(owner_dir, sid=core.sid) as write:
        write(gate)
    core_running = case == "core-running"
    running = False
    events = []
    owner = SimpleNamespace(pid=34567)
    job_name = WindowsBridgeResources(bridge.sid, bridge.instance_id).job_name
    binding = SimpleNamespace(
        managed_generation=generation, job_name=job_name, build_wiring=lambda **kwargs: kwargs
    )
    marker = owner_dir.parent / "owner-installation.json"
    marker.write_text("{}")
    protect_new_file(marker, core.sid)

    def capture(manifest, *, phase="applied", nonexecuting=False):
        if nonexecuting and case in {"stop-edited", "stop-receipt-drift"}:
            raise runtime.RuntimeErrorV25("edited policy differs")
        if nonexecuting and case == "stop-execution-refused":
            raise ActivationError("execution proof unavailable")
        assert manifest == core
        assert lock_active(owner_dir, sid=core.sid)
        assert lock_active(policy.parent, sid=core.sid)
        record = read_record(owner_dir, sid=core.sid)
        if record.phase != phase:
            raise ActivationError("unexpected activation phase")
        candidate = runtime._managed_core_candidate(core, owned_binding=True)
        _, auth = runtime._core_configuration(core, candidate=candidate)
        return candidate, auth, binding, bridge, record

    class Scheduler:
        def status(self, manifest):
            active = running if manifest == bridge else core_running
            return {
                "registered": True,
                "enabled": active,
                "running": active,
                "readiness": "owner_alive" if active else "offline",
            }

        def start(self, manifest):
            nonlocal running
            assert manifest == bridge
            assert lock_active(policy.parent, sid=core.sid)
            assert require_activation(owner_dir, revision, sid=core.sid).phase == "authorized"
            running = True
            events.append("bridge-start")
            if case == "drift":
                policy.write_bytes(policy.read_bytes() + b"description = 'changed'\n")
            return self.status(manifest)

        def stop(self, manifest):
            nonlocal running
            assert manifest == bridge
            assert read_record(owner_dir, sid=core.sid).phase in {"failed", "blocked"}
            running = False
            events.append("bridge-stop")
            return self.status(manifest)

    def peer_ready(*args):
        assert running
        if case == "probe-failed":
            raise ActivationError("signed readiness failed")
        validator = args[-1].get("peer_validator")
        if validator:
            assert validator(34567)

    class Job:
        def __init__(self):
            self.verified = False

        def contains_pid(self, pid):
            self.verified = pid == 34567
            return self.verified

        def drain(self):
            assert self.verified and not running
            assert read_record(owner_dir, sid=core.sid).phase == "blocked"
            events.append("job-drain")
            if case == "stop-drain-failed":
                raise ActivationError("job not drained")

    @contextmanager
    def capture_job(name):
        assert name == job_name and running
        yield Job()

    def absent(name):
        assert name == job_name and not running

    monkeypatch.setattr(bridge_peer_job, "capture_owner_job", capture_job)
    monkeypatch.setattr(bridge_peer_job, "require_job_absent", absent)
    monkeypatch.setattr(managed_lifecycle, "process_identity", lambda _: None)

    monkeypatch.setattr(cli, "Scheduler", Scheduler)
    monkeypatch.setattr(cli, "_assert_instance_isolation", lambda *_: None)
    monkeypatch.setattr(
        legacy_bridge_ownership, "assert_legacy_writable_roots_disjoint", lambda *_: None
    )
    monkeypatch.setattr(
        bridge_v2_owner,
        "load_native_bridge_plan",
        lambda _: SimpleNamespace(managed_generation=generation),
    )
    monkeypatch.setattr(managed_lifecycle, "capture_managed_owned", capture)
    if case in {"stop-edited", "stop-receipt-drift"}:
        from serverfs_mcp.windows_v25 import core_bridge_binding

        receipts = []

        def capture_update(manifest):
            assert manifest == core
            assert lock_active(owner_dir, sid=core.sid)
            assert lock_active(policy.parent, sid=core.sid)
            candidate = runtime._managed_core_candidate(core, owned_binding=True)
            _, auth = runtime._core_configuration(core, candidate=candidate)
            receipts.append(True)
            receipt = {
                "previous_generation": generation,
                "generation": "e" * 32,
                "revision": "f" * 64,
                "binding_revision": "c" * 64,
                "aliases": ["data"],
            }
            if case == "stop-receipt-drift" and len(receipts) > 1:
                receipt["revision"] = "1" * 64
            return candidate, auth, receipt, bridge, read_record(owner_dir, sid=core.sid)

        monkeypatch.setattr(managed_lifecycle, "capture_managed_owned_update", capture_update)
        monkeypatch.setattr(
            core_bridge_binding,
            "load_verified_previous_owned_binding",
            lambda *_: binding,
        )
    monkeypatch.setattr(managed_lifecycle, "_require_managed_core_peer_ready", peer_ready)
    monkeypatch.setattr(
        readiness, "_current_identity", lambda m: owner if m == bridge and running else None
    )
    monkeypatch.setattr(windows_core_listener, "_windows_ipv4_tcp_listeners", lambda: [])
    args = cli.parser().parse_args(["bridge", "--instance", "managed", "start"])
    if case in {
        "ok",
        "stop-resume",
        "stop-drain-failed",
        "stop-execution-refused",
        "stop-edited",
        "stop-receipt-drift",
    }:
        assert cli.dispatch(args)["core_started"] is False
        assert read_record(owner_dir, sid=core.sid).phase == "applied"
        assert events == ["bridge-start"]
        assert running
        assert cli.dispatch(args)["running"] is True
        assert events == ["bridge-start"]
        if case != "ok":
            stop = cli.parser().parse_args(["bridge", "--instance", "managed", "stop"])
            if case in {"stop-edited", "stop-receipt-drift"}:
                policy.write_bytes(policy.read_bytes() + b"description = 'edited'\n")
                if case == "stop-receipt-drift":
                    with pytest.raises(ActivationError, match="preflight changed"):
                        cli.dispatch(stop)
                    assert running and events == ["bridge-start"]
                    assert read_record(owner_dir, sid=core.sid).phase == "applied"
                else:
                    assert cli.dispatch(stop)["activation_phase"] == "stopped"
                    assert cli.dispatch(stop)["activation_phase"] == "stopped"
                    assert not running
                    assert events == ["bridge-start", "bridge-stop", "job-drain"]
            elif case == "stop-execution-refused":
                with pytest.raises(ActivationError, match="execution proof"):
                    cli.dispatch(stop)
                assert running and events == ["bridge-start"]
                assert read_record(owner_dir, sid=core.sid).phase == "applied"
            elif case == "stop-drain-failed":
                with pytest.raises(ActivationError, match="recovery required"):
                    cli.dispatch(stop)
                assert not running
                assert read_record(owner_dir, sid=core.sid).phase == "failed"
                with pytest.raises(ActivationError):
                    cli.dispatch(args)
                assert events == ["bridge-start", "bridge-stop", "job-drain"]
            else:
                assert cli.dispatch(stop)["activation_phase"] == "stopped"
                stopped = read_record(owner_dir, sid=core.sid)
                assert stopped.phase == "stopped" and stopped.transaction != generation
                with pytest.raises(ActivationError):
                    require_activation(owner_dir, revision, sid=core.sid)
                assert cli.dispatch(stop)["activation_phase"] == "stopped"
                assert not running
                assert cli.dispatch(args)["activation_phase"] == "applied"
                assert running
                assert read_record(owner_dir, sid=core.sid).transaction == stopped.transaction
                assert events == ["bridge-start", "bridge-stop", "job-drain", "bridge-start"]
    else:
        with pytest.raises(ActivationError):
            cli.dispatch(args)
        if case in {"core-running", "failed-journal"}:
            assert events == []
            assert read_record(owner_dir, sid=core.sid) == gate
        else:
            assert events == ["bridge-start", "bridge-stop"]
            assert read_record(owner_dir, sid=core.sid).phase == "failed"
        assert not running
    assert not (policy.parent / "activation.json").exists()
    assert not lock_active(owner_dir, sid=core.sid)


@pytest.mark.parametrize("case", ["ok", "operator", "drift", "drain", "publish", "probe"])
def test_coordinated_managed_pair_restart(managed, monkeypatch, capsys, case):
    import hashlib
    import json
    from contextlib import contextmanager
    from dataclasses import replace
    from types import SimpleNamespace

    from serverfs_mcp import windows_core_listener
    from serverfs_mcp.managed_activation import lock_active, read_record, require_activation
    from serverfs_mcp.managed_policy_input import owned_core_revision
    from serverfs_mcp.windows_v25 import (
        bridge_peer_job,
        core_bridge_binding,
        legacy_bridge_ownership,
        managed_lifecycle,
    )

    core, policy = managed
    core = Manifest.parse(
        {
            **core.to_dict(),
            "settings": {**core.settings, "policy_mode": "managed-owned"},
        }
    )
    bridge = replace(core, component="bridge", settings={})
    policy.write_bytes(
        b"[agent]\nenabled = true\n" + policy.read_bytes() + b"agent_mode = 'review'\n"
    )
    owner_dir = policy.parent.parent / "bridge" / "state"
    owner_dir.mkdir(parents=True)
    protect_new_file(owner_dir, core.sid)
    monkeypatch.setattr(
        storage, "home", lambda kind, *_: policy.parent if kind == "core" else owner_dir.parent
    )
    monkeypatch.setattr(storage, "load", lambda kind, *_: core if kind == "core" else bridge)
    old_generation, generation = "a" * 32, "b" * 32
    old = runtime._managed_core_candidate(core, owned_binding=True)
    old_revision = owned_core_revision(old, old_generation)
    old_owner_revision = hashlib.sha256(
        b"serverfs-owner-generation-v1\0" + bytes.fromhex(old_generation)
    ).hexdigest()
    owner_revision = hashlib.sha256(
        b"serverfs-owner-generation-v1\0" + bytes.fromhex(generation)
    ).hexdigest()
    with hold_activation(policy.parent, sid=core.sid) as write:
        write(ActivationRecord("applied", old_revision, old_generation))
    with hold_activation(owner_dir, sid=core.sid) as write:
        write(ActivationRecord("applied", old_owner_revision, old_generation))
    policy.write_bytes(old.snapshot.raw + b"description = 'updated'\n")
    candidate = runtime._managed_core_candidate(core, owned_binding=True)
    new_revision = owned_core_revision(candidate, generation)
    auth = runtime._core_configuration(core, candidate=candidate)[1]
    receipt = {
        "previous_generation": old_generation,
        "generation": generation,
        "revision": "c" * 64,
        "binding_revision": "d" * 64,
        "aliases": ["data"],
    }
    previous_binding = SimpleNamespace(
        managed_generation=old_generation,
        job_name="fixture-job",
        key_id="key-a",
        secret=b"x" * 32,
        policy_revisions=(("data", "e" * 64),),
        build_wiring=lambda **kw: kw,
    )
    next_binding = SimpleNamespace(
        **{
            **vars(previous_binding),
            "managed_generation": generation,
            "policy_revisions": (("data", "f" * 64),),
        }
    )
    old_pids = {"core": SimpleNamespace(pid=1001), "bridge": SimpleNamespace(pid=1002)}
    new_pids = {"core": SimpleNamespace(pid=2001), "bridge": SimpleNamespace(pid=2002)}
    running = dict(old_pids)
    events = []
    captures = []
    published = False

    def capture_update(manifest):
        assert manifest == core
        assert lock_active(policy.parent, sid=core.sid)
        assert lock_active(owner_dir, sid=core.sid)
        captures.append(True)
        value = {**receipt}
        if case == "drift" and len(captures) > 1:
            value["revision"] = "1" * 64
        return candidate, auth, value, bridge, read_record(owner_dir, sid=core.sid)

    original_capture = runtime.capture_managed_owned

    def load_previous_binding(*args, **kwargs):
        raise core_bridge_binding.CoreBridgeBindingError("edited alias set differs")

    monkeypatch.setattr(
        core_bridge_binding, "load_native_core_bridge_binding", load_previous_binding
    )

    def capture_current(manifest, *, phase="applied", nonexecuting=False):
        assert manifest == core
        if not published:
            # Exercise the real capture boundary: an edited alias set fails
            # native binding validation before the Bridge worker is invoked.
            return original_capture(manifest, phase=phase, nonexecuting=nonexecuting)
        gate = read_record(owner_dir, sid=core.sid)
        assert gate.phase == phase
        return candidate, auth, next_binding, bridge, gate

    class Scheduler:
        def status(self, manifest):
            active = running[manifest.component] is not None
            return {
                "registered": True,
                "enabled": active,
                "running": active,
                "readiness": (
                    ("verified" if manifest == core else "owner_alive") if active else "offline"
                ),
            }

        def stop(self, manifest):
            directory = policy.parent if manifest == core else owner_dir
            assert read_record(directory, sid=core.sid).phase in {"blocked", "failed"}
            events.append("stop-" + manifest.component)
            running[manifest.component] = None
            return self.status(manifest)

        def start(self, manifest):
            directory = policy.parent if manifest == core else owner_dir
            revision = new_revision if manifest == core else owner_revision
            assert require_activation(directory, revision, sid=core.sid).phase == "authorized"
            if manifest == core:
                assert read_record(owner_dir, sid=core.sid).phase == "applied"
            assert published
            events.append("start-" + manifest.component)
            running[manifest.component] = new_pids[manifest.component]
            return self.status(manifest)

    class Job:
        verified = False

        def contains_pid(self, pid):
            self.verified = pid == old_pids["bridge"].pid
            return self.verified

        def drain(self):
            assert self.verified and running["bridge"] is None and running["core"] is None
            events.append("drain")
            if case == "drain":
                raise ActivationError("fixture drain failed")

    @contextmanager
    def capture_job(name):
        assert name == previous_binding.job_name and running["bridge"] == old_pids["bridge"]
        yield Job()

    def peer_ready(manifest, binding, wiring):
        assert manifest == core
        if binding == previous_binding:
            assert wiring["peer_validator"](old_pids["bridge"].pid)
        else:
            assert binding == next_binding and running["bridge"] == new_pids["bridge"]

    def publish(manifest, owner, expected, *, payload, transaction, core_revision, require_stopped):
        nonlocal published
        assert (manifest, owner, expected, core_revision) == (core, bridge, receipt, new_revision)
        assert json.loads(payload)["receipt"] == receipt
        assert read_record(owner_dir, sid=core.sid) == ActivationRecord(
            "blocked", owner_revision, transaction
        )
        assert read_record(policy.parent, sid=core.sid) == ActivationRecord(
            "blocked", new_revision, transaction
        )
        require_stopped()
        events.append("publish")
        if case == "publish":
            raise runtime.RuntimeErrorV25("fixture publication failed")
        published = True
        require_stopped()

    monkeypatch.setattr(cli, "Scheduler", Scheduler)
    monkeypatch.setattr(cli, "_assert_instance_isolation", lambda *_: None)
    monkeypatch.setattr(
        legacy_bridge_ownership, "assert_legacy_writable_roots_disjoint", lambda *_: None
    )
    monkeypatch.setattr(managed_lifecycle, "capture_managed_owned", capture_current)
    monkeypatch.setattr(managed_lifecycle, "capture_managed_owned_update", capture_update)
    monkeypatch.setattr(
        core_bridge_binding, "load_verified_previous_owned_binding", lambda *_: previous_binding
    )
    monkeypatch.setattr(runtime, "publish_managed_owner_update", publish)
    monkeypatch.setattr(bridge_peer_job, "capture_owner_job", capture_job)
    monkeypatch.setattr(
        bridge_peer_job,
        "require_job_absent",
        lambda name: None if running["bridge"] is None else pytest.fail("live Job"),
    )
    monkeypatch.setattr(managed_lifecycle, "_require_managed_core_peer_ready", peer_ready)
    monkeypatch.setattr(managed_lifecycle, "process_identity", lambda _: None)
    monkeypatch.setattr(windows_core_listener, "_windows_ipv4_tcp_listeners", lambda: [])
    monkeypatch.setattr(readiness, "_current_identity", lambda m: running[m.component])
    monkeypatch.setattr(
        readiness,
        "effective_policy_revision",
        lambda _: new_revision if running["core"] == new_pids["core"] else old_revision,
    )
    monkeypatch.setattr(managed_lifecycle, "verify_owned_core", lambda *_: case != "probe")
    args = cli.parser().parse_args(["core", "--instance", "managed", "restart"])
    if case in {"ok", "operator"}:
        if case == "operator":
            from serverfs_mcp import instance_operator
            from serverfs_mcp.windows_v25 import managed_status

            def read_update(manifest):
                assert manifest == core
                return candidate, auth, receipt, bridge, read_record(owner_dir, sid=core.sid)

            monkeypatch.setattr(instance_operator, "Scheduler", Scheduler)
            monkeypatch.setattr(instance_operator, "_assert_instance_isolation", lambda *_: None)
            for module in (instance_operator, managed_status):
                monkeypatch.setattr(module, "capture_managed_owned", capture_current)
                monkeypatch.setattr(module, "capture_managed_owned_update", read_update)
            monkeypatch.setattr(
                managed_status, "effective_policy_revision", readiness.effective_policy_revision
            )
            assert instance_operator.main(["validate", "--instance", "managed", "--json"]) == 0
            validated = json.loads(capsys.readouterr().out)
            assert validated["configuration_state"] == "pending"
            assert validated["configured_revision"] == new_revision
            assert validated["effective_revision"] == old_revision
            assert not events
            assert instance_operator.main(["restart", "--instance", "managed", "--json"]) == 0
            result = json.loads(capsys.readouterr().out)
            assert result["configured_revision"] == result["effective_revision"] == new_revision
        else:
            result = cli.dispatch(args)
            assert result["owner_restarted"] and result["effective_revision"] == new_revision
        assert result["configuration_state"] == "applied"
        assert events == [
            "stop-core",
            "stop-bridge",
            "drain",
            "publish",
            "start-bridge",
            "start-core",
        ]
        assert running == new_pids
        assert read_record(policy.parent, sid=core.sid).phase == "applied"
        assert read_record(owner_dir, sid=core.sid).phase == "applied"
    elif case == "drift":
        with pytest.raises(ActivationError, match="changed before stop"):
            cli.dispatch(args)
        assert not events and running == old_pids
        assert read_record(policy.parent, sid=core.sid).revision == old_revision
        assert read_record(owner_dir, sid=core.sid).revision == old_owner_revision
    else:
        with pytest.raises(ActivationError, match="explicit recovery"):
            cli.dispatch(args)
        assert read_record(policy.parent, sid=core.sid).phase == "failed"
        assert read_record(owner_dir, sid=core.sid).phase == "failed"
        assert running == {"core": None, "bridge": None}
        assert events[-2:] == ["stop-core", "stop-bridge"]
        if case == "drain":
            assert "publish" not in events
        elif case == "publish":
            assert "start-bridge" not in events
    assert not lock_active(owner_dir, sid=core.sid)
    assert not lock_active(policy.parent, sid=core.sid)


def test_capture_managed_shared_requires_pinned_owner_and_live_grant(managed, monkeypatch):
    import hashlib
    import json

    from serverfs_mcp.managed_activation import ActivationRecord, hold_activation
    from serverfs_mcp.windows_v25.bridge_resources import WindowsBridgeResources
    from serverfs_mcp.windows_v25.core_bridge_binding import NativeCoreBridgeBinding
    from serverfs_mcp.windows_v25.spec import Manifest

    core, policy = managed
    policy.write_bytes(
        b"[agent]\nenabled = true\n" + policy.read_bytes() + b"agent_mode = 'review'\n"
    )
    core = Manifest.parse(
        {
            **core.to_dict(),
            "settings": {**core.settings, "policy_mode": "managed-shared", "bridge_id": "owner"},
        }
    )
    core_home = policy.parent
    base = core_home.parents[3]
    owner_home = base / "instances" / "owner" / "services" / "bridge"
    owner_home.mkdir(parents=True)
    state = owner_home / "state"
    locks = owner_home / "locks"
    state.mkdir()
    locks.mkdir()
    for directory in (owner_home, state, locks):
        protect_new_file(directory, core.sid)

    generation = "a" * 32
    candidate = runtime._managed_core_candidate(core, owned_binding=True)
    workdir = candidate.workdirs[0]
    binding = {
        "schema_version": 2,
        "instance_id": core.instance_id,
        "bridge_mode": "shared",
        "bridge_id": "owner",
        "key_id": "shared-key",
        "secret_hex": "ab" * 32,
        "generation": generation,
        "workdirs": [{"alias": workdir.alias, "policy_sha256": "c" * 64}],
    }
    service_file = core_home / "service.json"
    service_file.write_text("{}")
    protect_new_file(service_file, core.sid)
    binding_path = core_home / "bridge-binding.json"
    binding_path.write_text(json.dumps(binding))
    protect_new_file(binding_path, core.sid)

    bridge_config = {
        "bridge_id": "owner",
        "core_grants_enabled": True,
        "socket_path": WindowsBridgeResources(core.sid, "owner").pipe_name,
        "state_dir": str(state),
        "lock_dir": str(locks),
        "allowed_peer_sid": core.sid,
        "managed_generation": generation,
        "workdirs": [
            {
                "alias": workdir.alias,
                "host_path": str(workdir.root),
                "read_only": workdir.read_only,
                "agent_mode": workdir.agent_mode,
                "agent_runtimes": sorted(workdir.agent_runtimes),
                "repo_ops_enabled": workdir.policy.repo_ops_enabled,
            }
        ],
    }
    bridge_config_path = owner_home / "bridge.json"
    bridge_config_path.write_text(json.dumps(bridge_config))
    protect_new_file(bridge_config_path, core.sid)
    bridge = Manifest.parse(
        {
            "schema": 2,
            "component": "bridge",
            "instance_id": "owner",
            "sid": core.sid,
            "pythonw": str(owner_home / "env" / "Scripts" / "pythonw.exe"),
            "settings": {
                "config": str(bridge_config_path),
                "bridge_python": str(owner_home / "env" / "Scripts" / "python.exe"),
            },
        }
    )

    monkeypatch.setattr(storage, "root", lambda *args: base)
    monkeypatch.setattr(
        storage, "home", lambda kind, *_: core_home if kind == "core" else owner_home
    )
    monkeypatch.setattr(storage, "load", lambda kind, *_: core if kind == "core" else bridge)
    monkeypatch.setattr(storage, "component_inventory", lambda *_: ())
    owner_revision = hashlib.sha256(
        b"serverfs-owner-generation-v1\0" + bytes.fromhex(generation)
    ).hexdigest()
    with hold_activation(state, sid=core.sid) as write:
        write(ActivationRecord("applied", owner_revision, generation))

    calls = []

    class Client:
        async def call(self, method, params):
            calls.append((method, params))
            return {"status": "ok"}

    monkeypatch.setattr(
        NativeCoreBridgeBinding,
        "build_wiring",
        lambda self, **kwargs: (None, Client()),
    )
    attachment = runtime.capture_managed_shared(core)
    assert attachment[0] == candidate
    assert attachment[2].bridge_mode == "shared"
    assert attachment[2].bridge_id == "owner"
    assert attachment[4].phase == "applied"
    assert calls == [("bridge.ping", {"workdir": workdir.alias})]

    # Owner transaction identity is independent of the policy generation.
    with hold_activation(state, sid=core.sid) as write:
        write(ActivationRecord("applied", owner_revision, "e" * 32))
    assert runtime.capture_managed_shared(core)[4].transaction == "e" * 32

    from serverfs_mcp.managed_policy_input import owned_core_revision

    core_revision = owned_core_revision(candidate, generation)
    transaction = "f" * 32
    with hold_activation(core_home, sid=core.sid) as write_core:
        with hold_activation(state, sid=core.sid) as write_owner:
            write_owner(ActivationRecord("blocked", owner_revision, transaction))
            write_core(ActivationRecord("blocked", core_revision, transaction))
            write_owner(ActivationRecord("authorized", owner_revision, transaction))
            with pytest.raises(runtime.RuntimeErrorV25, match="managed Shared attachment"):
                runtime.capture_managed_shared(core, allow_coordinated=True)
            write_core(ActivationRecord("authorized", core_revision, transaction))
            with pytest.raises(runtime.RuntimeErrorV25, match="managed Shared attachment"):
                runtime.capture_managed_shared(core)
            assert runtime.capture_managed_shared(core, allow_coordinated=True)[4].phase == (
                "authorized"
            )
        with pytest.raises(runtime.RuntimeErrorV25, match="managed Shared attachment"):
            runtime.capture_managed_shared(core, allow_coordinated=True)
    with pytest.raises(runtime.RuntimeErrorV25, match="managed Shared attachment"):
        runtime.capture_managed_shared(core, allow_coordinated=True)
    with hold_activation(state, sid=core.sid) as write:
        write(ActivationRecord("applied", owner_revision, generation))

    altered = {**binding, "bridge_id": "other-owner"}
    binding_path.write_text(json.dumps(altered))
    with pytest.raises(runtime.RuntimeErrorV25, match="managed Shared attachment"):
        runtime.capture_managed_shared(core)
    binding_path.write_text(json.dumps(binding))

    with hold_activation(state, sid=core.sid) as write:
        write(ActivationRecord("blocked", owner_revision, generation))
    with pytest.raises(runtime.RuntimeErrorV25, match="managed Shared attachment"):
        runtime.capture_managed_shared(core)
    staged = runtime.capture_managed_shared(core, allow_blocked=True, verify_live=False)
    assert staged[4].phase == "blocked"

    from serverfs_mcp.windows_v25 import managed_status

    with hold_activation(core_home, sid=core.sid) as write:
        write(ActivationRecord("applied", core_revision, "d" * 32))
    monkeypatch.setattr(managed_status, "effective_policy_revision", lambda *_: core_revision)
    status = managed_status.configuration_status(core, {"running": True, "readiness": "verified"})
    assert status["configuration_state"] == "invalid"


@pytest.mark.parametrize("mode", ["managed-owned", "managed-shared"])
@pytest.mark.parametrize("ingress", [False, "registered", "staged"])
def test_managed_bridge_core_restart_controls_only_the_core(managed, monkeypatch, mode, ingress):
    from types import SimpleNamespace

    from serverfs_mcp.windows_v25 import managed_lifecycle, readiness, storage
    from serverfs_mcp.windows_v25.spec import Manifest

    core, policy = managed
    owner_id = "owner" if mode == "managed-shared" else core.instance_id
    settings = {**core.settings, "policy_mode": mode}
    if mode == "managed-shared":
        settings["bridge_id"] = owner_id
    core = Manifest.parse({**core.to_dict(), "settings": settings})
    core_home = policy.parent
    base = core_home.parents[3]
    owner_home = base / "instances" / owner_id / "services" / "bridge"
    owner_state = owner_home / "state"
    owner_state.mkdir(parents=True)
    protect_new_file(owner_home, core.sid)
    protect_new_file(owner_state, core.sid)
    bridge = Manifest.parse(
        {
            "schema": 2,
            "component": "bridge",
            "instance_id": owner_id,
            "sid": core.sid,
            "pythonw": str(owner_home / "env" / "Scripts" / "pythonw.exe"),
            "settings": {
                "config": str(owner_home / "bridge.json"),
                "bridge_python": str(owner_home / "env" / "Scripts" / "python.exe"),
            },
        }
    )
    candidate = SimpleNamespace(
        workdirs=(
            SimpleNamespace(
                alias="data",
                root=policy.parent.parent,
                access="read_write",
                agent_mode="review",
                agent_runtimes=frozenset(),
                policy=SimpleNamespace(repo_ops_enabled=False),
            ),
        ),
        settings=SimpleNamespace(log_level="INFO", bridge_required=True),
    )
    auth = {"SERVERFS_HTTP_API_KEY": "fixture-token"}
    generation = "a" * 32
    binding = SimpleNamespace(
        bridge_mode="shared" if mode == "managed-shared" else "owned",
        bridge_id=owner_id,
        managed_generation=generation,
        build_wiring=lambda **kwargs: (None, object()),
    )
    gate = SimpleNamespace(phase="applied")
    attachment = (candidate, auth, binding, bridge, gate)
    owner_identity = object()
    core_identity = object()
    events = []
    running = {"core": True, "bridge": True}
    enabled = {}
    registered = {}
    identities = {}
    connectors = []
    if ingress:
        for component, instance_id, active in (
            ("cloudflare", core.instance_id, True),
            ("openai", core.instance_id, False),
            ("cloudflare", "peer", True),
        ):
            name = component + "-" + instance_id
            connector = SimpleNamespace(
                component=component,
                instance_id=instance_id,
                sid=core.sid,
                settings={k: core.settings[k] for k in ("port", "hostname")},
                task_name=lambda name=name: name,
            )
            connectors.append(connector)
            running[name] = enabled[name] = active
            registered[name] = active or ingress != "staged"
            identities[name] = SimpleNamespace(pid=len(identities) + 200) if active else None
    initial_identities = dict(identities)
    revision = "b" * 64

    class Scheduler:
        def status(self, manifest):
            if manifest.component == "bridge":
                return {"running": running["bridge"], "readiness": "owner_alive"}
            if manifest.component == "core":
                return {"registered": True, "running": running["core"], "readiness": "verified"}
            name = manifest.task_name()
            return {
                "registered": registered[name],
                "running": running[name],
                "enabled": enabled[name],
                "readiness": "owner_alive" if running[name] else "offline",
            }

        def _task_xml(self, manifest, *, missing_ok=False):
            name = manifest.task_name()
            if not registered[name]:
                assert missing_ok
                return None
            value = str(enabled[name]).lower()
            return (
                '<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
                f"<Settings><Enabled>{value}</Enabled></Settings></Task>"
            )

        def stop(self, manifest):
            if manifest.component == "core":
                events.append("stop-core")
                running["core"] = False
            else:
                events.append("stop-cloudflare")
                running[manifest.task_name()] = False
                enabled[manifest.task_name()] = False
                identities[manifest.task_name()] = None
            return self.status(manifest)

        def start(self, manifest):
            if manifest.component == "core":
                events.append("start-core")
                running["core"] = True
            else:
                events.append("start-cloudflare")
                running[manifest.task_name()] = True
                enabled[manifest.task_name()] = True
                next_pid = (
                    max(
                        (value.pid for value in identities.values() if value is not None),
                        default=200,
                    )
                    + 1
                )
                identities[manifest.task_name()] = SimpleNamespace(pid=next_pid)
            return self.status(manifest)

    monkeypatch.setattr(
        storage, "home", lambda kind, *_: core_home if kind == "core" else owner_home
    )
    monkeypatch.setattr(storage, "load", lambda kind, *_: core if kind == "core" else bridge)
    monkeypatch.setattr(storage, "core_inventory", lambda: ())
    monkeypatch.setattr(
        storage,
        "component_inventory",
        lambda kind: tuple(m for m in connectors if m.component == kind),
    )
    monkeypatch.setattr(managed_lifecycle, "assert_connector_isolation", lambda *_: None)
    monkeypatch.setattr(managed_lifecycle, "_connector_command", lambda *_: None)
    monkeypatch.setattr(
        managed_lifecycle,
        "process_identity",
        lambda pid: next(
            (value for value in identities.values() if value is not None and value.pid == pid),
            None,
        ),
    )
    monkeypatch.setattr(managed_lifecycle, "capture_managed_shared", lambda *_: attachment)
    monkeypatch.setattr(managed_lifecycle, "capture_managed_owned", lambda *_: attachment)
    monkeypatch.setattr(managed_lifecycle, "assert_core_isolation", lambda *_: None)
    monkeypatch.setattr(managed_lifecycle, "_require_managed_core_peer_ready", lambda *_: None)
    monkeypatch.setattr(
        managed_lifecycle,
        "_stop_verified",
        lambda *_: (events.append("stop-core"), running.__setitem__("core", False)),
    )
    monkeypatch.setattr(
        readiness,
        "_current_identity",
        lambda manifest: (
            owner_identity
            if manifest.component == "bridge"
            else core_identity
            if manifest.component == "core"
            else identities[manifest.task_name()]
        ),
    )
    monkeypatch.setattr(readiness, "effective_policy_revision", lambda *_: revision)
    probe = "f" * 64
    monkeypatch.setattr(
        managed_lifecycle, "read_shared_probe_token", lambda *_a, **_k: ("e" * 32, probe)
    )

    def verify(*_args, probe_token=None):
        assert probe_token == (probe if mode == "managed-shared" else None)
        return True

    monkeypatch.setattr(managed_lifecycle, "verify_owned_core", verify)
    monkeypatch.setattr(managed_lifecycle, "owned_core_revision", lambda *_: revision)

    def exercise_activation(directory, **kwargs):
        assert directory == core_home
        assert kwargs["unchanged_owner_directory"] == owner_state
        captured = kwargs["capture"]()
        assert kwargs["revision_of"](captured) == revision
        kwargs["stop"]()
        kwargs["publish"](captured)
        kwargs["start"]()
        assert kwargs["verify"](revision)
        events.append("commit")
        kwargs["after_commit"]()
        return SimpleNamespace(revision=revision, configuration_changed=True)

    monkeypatch.setattr(managed_lifecycle, "apply_activation", exercise_activation)
    result = managed_lifecycle.activate_managed_core(core, Scheduler(), start_only=False)
    assert result["effective_revision"] == revision
    expected_events = (
        ["stop-cloudflare", "stop-core", "start-core", "commit", "start-cloudflare"]
        if ingress
        else ["stop-core", "start-core", "commit"]
    )
    assert events == expected_events
    if ingress:
        active_name = "cloudflare-" + core.instance_id
        inactive_name = "openai-" + core.instance_id
        peer_name = "cloudflare-peer"
        assert identities[active_name] != initial_identities[active_name]
        assert running[active_name] and enabled[active_name]
        assert identities[inactive_name] is initial_identities[inactive_name] is None
        assert not running[inactive_name] and not enabled[inactive_name]
        assert registered[inactive_name] == (ingress != "staged")
        assert identities[peer_name] == initial_identities[peer_name]
        assert running[peer_name] and enabled[peer_name]
    assert running["core"] and running["bridge"]
    assert owner_state.exists()
