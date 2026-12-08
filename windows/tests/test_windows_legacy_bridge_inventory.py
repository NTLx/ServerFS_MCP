"""Native private Windows inventory with isolated, simulated Scheduler state."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from serverfs_mcp.managed_activation import ActivationError
from serverfs_mcp.native_endpoint import current_user_sid
from serverfs_mcp.windows_private_artifacts import protect_new_file
from serverfs_mcp.windows_v25 import legacy_bridge_inventory as inventory
from serverfs_mcp.windows_v25 import readiness, storage
from serverfs_mcp.windows_v25.bridge_resources import WindowsBridgeResources
from serverfs_mcp.windows_v25.spec import Manifest
from serverfs_mcp.windows_v25.tasks import Scheduler, TaskError

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="native NTFS required")


@pytest.fixture(params=["owned", "shared"])
def topology(tmp_path, monkeypatch, request):
    base = tmp_path.resolve() / "private"
    base.mkdir()
    sid = current_user_sid()
    mode = request.param
    protect_new_file(base, sid)

    def home(component, instance, connector_id=None):
        path = base / instance / component
        return path if connector_id is None else path / connector_id

    def directory(path):
        path.mkdir(parents=True, exist_ok=True)
        protect_new_file(path, sid)
        return path

    def file(path, content):
        path.write_text(content, encoding="utf-8")
        protect_new_file(path, sid)
        return path

    def manifest(component, instance, settings):
        result = Manifest.parse(
            {
                "schema": 2,
                "component": component,
                "instance_id": instance,
                "sid": sid,
                "pythonw": str(base / instance / "envs" / component / "pythonw.exe"),
                "settings": settings,
            }
        )
        file(home(component, instance) / "service.json", json.dumps(result.to_dict()))
        return result

    owner_id = "owner"
    owner_home = directory(home("bridge", owner_id))
    state = directory(owner_home / "state")
    locks = directory(owner_home / "locks")
    worker = base / owner_id / "envs/agent-bridge/Scripts/python.exe"
    directory(worker.parent)
    file(worker, "fixture only")
    bridge = manifest(
        "bridge",
        owner_id,
        {"config": str(owner_home / "bridge.json"), "bridge_python": str(worker)},
    )
    cores = []
    rows = []
    grants = []
    roots = {}
    for index, instance in enumerate(("owner",) if mode == "owned" else ("a-core", "b-core")):
        core_home = directory(home("core", instance))
        root = tmp_path.resolve() / instance
        root.mkdir()
        alias = f"repo{index}"
        roots[instance] = ((alias, root),)
        port = 18881 + index
        policy = file(
            core_home / "serverfs.toml",
            f"[agent]\nenabled = true\n[[workdirs]]\nalias = '{alias}'\n"
            f"path = '{root.as_posix()}'\nagent_mode = 'review'\n",
        )
        auth = file(
            core_home / "core.env",
            f"SERVERFS_HTTP_API_KEY=fixture-secret-{index}\n"
            f"SERVERFS_HTTP_ALLOWED_HOSTS=example.test,127.0.0.1:{port}\n",
        )
        core = manifest(
            "core",
            instance,
            {
                "config": str(policy),
                "auth_file": str(auth),
                "port": port,
                "hostname": "example.test",
            },
        )
        cores.append(core)
        from serverfs_mcp.native_config import load_native_config

        workdirs, _ = load_native_config(policy)
        wd = workdirs[0]
        rows.append(
            {
                "alias": alias,
                "host_path": str(root),
                "read_only": wd.read_only,
                "agent_mode": wd.agent_mode,
                "agent_runtimes": sorted(wd.agent_runtimes),
                "repo_ops_enabled": wd.policy.repo_ops_enabled,
            }
        )
        binding = {
            "schema_version": 1,
            "instance_id": instance,
            "bridge_id": owner_id,
            "bridge_mode": mode,
            "key_id": f"key-{index}",
            "secret_hex": f"{index + 1:02x}" * 32,
            "workdirs": [{"alias": alias, "policy_sha256": "a" * 64}],
        }
        file(core_home / "bridge-binding.json", json.dumps(binding))
        grants.append(
            {
                "core_id": instance,
                "key_id": binding["key_id"],
                "secret_hex": binding["secret_hex"],
                "methods": ["bridge.ping"],
                "workdirs": binding["workdirs"],
            }
        )
    resources = WindowsBridgeResources(sid, owner_id)
    file(
        owner_home / "bridge.json",
        json.dumps(
            {
                "bridge_id": owner_id,
                "core_grants_enabled": True,
                "socket_path": resources.pipe_name,
                "state_dir": str(state),
                "lock_dir": str(locks),
                "allowed_peer_sid": sid,
                "workdirs": rows,
            }
        ),
    )
    file(
        state / "core-grants.json",
        json.dumps({"schema_version": 1, "bridge_id": owner_id, "grants": grants}),
    )
    selected = cores[0]
    connector_home = directory(home("cloudflare", selected.instance_id))
    connector = manifest(
        "cloudflare",
        selected.instance_id,
        {
            "cloudflared": str(file(connector_home / "cloudflared.exe", "fixture")),
            "token_file": str(file(connector_home / "token.txt", "fixture-token")),
            "port": selected.settings["port"],
            "hostname": selected.settings["hostname"],
        },
    )
    peers = [bridge, *cores, connector]
    monkeypatch.setattr(
        storage, "root", lambda instance=None: base if instance is None else base / instance
    )
    monkeypatch.setattr(storage, "home", home)
    monkeypatch.setattr(
        storage,
        "load",
        lambda component, instance: next(
            item for item in peers if item.component == component and item.instance_id == instance
        ),
    )
    monkeypatch.setattr(
        storage,
        "component_inventory",
        lambda component: tuple(item for item in peers if item.component == component),
    )
    monkeypatch.setattr(storage, "core_inventory", lambda: tuple(cores))
    monkeypatch.setattr(readiness, "_current_identity", lambda _: None)
    from serverfs_mcp import windows_core_listener

    listeners = []
    monkeypatch.setattr(windows_core_listener, "_windows_ipv4_tcp_listeners", lambda: listeners)

    class FakeScheduler:
        def __init__(self):
            self.names = sorted(item.task_name() for item in peers)
            self.running = {bridge.task_name()}
            self.invalid = set()
            self.calls = 0

        def registered_v25_states(self):
            self.calls += 1
            return {name: "Running" if name in self.running else "Disabled" for name in self.names}

        def _task_xml(self, item):
            if item.task_name() in self.invalid:
                raise TaskError("fixture XML mismatch")
            enabled = str(item.task_name() in self.running).lower()
            return (
                '<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
                f"<Settings><Enabled>{enabled}</Enabled></Settings></Task>"
            )

        def status(self, item):
            running = item.task_name() in self.running
            return dict(
                registered=item.task_name() in self.names,
                enabled=running,
                running=running,
                state="Running" if running else "Disabled",
            )

    return bridge, mode, FakeScheduler(), cores, connector, roots, listeners, base


@pytest.mark.parametrize("case", ["ok", "policy", "auth", "manifest", "mode", "generation"])
def test_legacy_bridge_core_manifest_plan(topology, case):
    from serverfs_mcp.managed_activation import hold_activation, read_record, require_activation
    from serverfs_mcp.windows_v25.migration import _create, plan_legacy_bridge_core

    bridge, mode, scheduler, cores, _, _, _, base = topology
    expected = inventory.capture_stopped_legacy_windows_attachments(
        bridge, mode=mode, scheduler=scheduler
    )
    entry = expected[0]
    core = entry.binding.manifest
    root = storage.home("core", core.instance_id)
    original = (root / "service.json").read_bytes()
    if case == "policy":
        path = root / "serverfs.toml"
        # Use a valid field in both legacy and managed policy grammars.
        path.write_text(path.read_text() + "description = 'changed'\n")
        assert b"description = 'changed'" in path.read_bytes()
    elif case == "auth":
        path = Path(core.settings["auth_file"])
        path.write_text(path.read_text().replace("fixture-secret-", "changed-secret-"))
    elif case == "manifest":
        (root / "service.json").write_bytes(original + b"\n")
    if case != "ok":
        with pytest.raises((ActivationError, ValueError, RuntimeError)):
            plan_legacy_bridge_core(
                entry,
                bridge,
                mode=("shared" if mode == "owned" else "owned") if case == "mode" else mode,
                generation="bad" if case == "generation" else "a" * 32,
            )
        assert not (root / "activation.json").exists()
        return

    before = {str(p): p.read_bytes() for p in base.rglob("*") if p.is_file()}
    for row in expected:
        new, gate = plan_legacy_bridge_core(row, bridge, mode=mode, generation="a" * 32)
        old = row.binding.manifest
        assert new.task_name() == old.task_name()
        assert new.task_argv() == old.task_argv()
        assert new.pythonw == old.pythonw
        assert new.settings == {
            **old.settings,
            "policy_mode": "managed-" + mode,
            **({"bridge_id": bridge.instance_id} if mode == "shared" else {}),
        }
        assert gate.phase == "blocked" and gate.transaction == "a" * 32
        assert plan_legacy_bridge_core(row, bridge, mode=mode, generation="a" * 32) == (new, gate)
    assert {str(p): p.read_bytes() for p in base.rglob("*") if p.is_file()} == before

    # Exercise existing NTFS artifact and activation publication only in an
    # unselected scratch directory, never replace an installed manifest.
    stage = base / "candidate"
    stage.mkdir()
    protect_new_file(stage, bridge.sid)
    new, gate = plan_legacy_bridge_core(entry, bridge, mode=mode, generation="a" * 32)
    with hold_activation(stage, sid=bridge.sid) as write:
        write(gate)
        _create(stage / "service.json", json.dumps(new.to_dict()).encode(), bridge.sid)
        assert Manifest.parse(json.loads((stage / "service.json").read_bytes())) == new
        assert read_record(stage, sid=bridge.sid) == gate
        with pytest.raises(ActivationError, match="not authorized"):
            require_activation(stage, gate.revision, sid=bridge.sid)
    assert (root / "service.json").read_bytes() == original
    assert not (root / "activation.json").exists()
    assert (
        inventory.capture_stopped_legacy_windows_attachments(bridge, mode=mode, scheduler=scheduler)
        == expected
    )


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "unlocked",
        "wrong-generation",
        "tamper",
        "drift",
        "publish",
        "publish-tamper",
        "publish-loss",
    ],
)
def test_blocked_owner_core_stage(topology, case, monkeypatch):
    import hashlib
    from contextlib import ExitStack

    from serverfs_mcp.managed_activation import (
        ActivationRecord,
        hold_activation,
        read_record,
        require_activation,
    )
    from serverfs_mcp.windows_v25.migration import (
        _create,
        publish_blocked_legacy_bridge_cores,
        stage_blocked_legacy_bridge_cores,
    )

    bridge, mode, scheduler, _, _, _, _, _ = topology
    expected = inventory.capture_stopped_legacy_windows_attachments(
        bridge, mode=mode, scheduler=scheduler
    )
    sid = bridge.sid
    root = storage.home("bridge", bridge.instance_id)
    state = root / "state"
    stage = root / "legacy-v027-migration"
    generation = "b" * 32

    def directory(path):
        path.mkdir(parents=True, exist_ok=True)
        for parent in (path, *path.parents):
            if parent == root:
                break
            protect_new_file(parent, sid)

    def file(path, raw):
        directory(path.parent)
        _create(path, raw, sid)

    scheduler.running.clear()
    for entry in expected:
        core = storage.home("core", entry.core_id)
        name = "bridge-binding.json"
        old = entry.binding.snapshot.raw
        new = json.dumps(
            {
                **json.loads(old),
                "schema_version": 2,
                "generation": generation,
            }
        ).encode()
        file(stage / "backup/bindings" / entry.core_id / name, old)
        file(stage / "prepared/bindings" / entry.core_id / name, new)
        (core / name).write_bytes(new)
    config = json.loads((root / "bridge.json").read_bytes())
    config["managed_generation"] = generation
    raw = json.dumps(config).encode()
    (root / "bridge.json").write_bytes(raw)
    file(stage / "prepared/bridge/bridge.json", raw)
    file(
        stage / "prepared/bridge/state/core-grants.json", (state / "core-grants.json").read_bytes()
    )
    fence = ActivationRecord(
        "blocked",
        hashlib.sha256(b"serverfs-owner-generation-v1\0" + bytes.fromhex(generation)).hexdigest(),
        generation,
    )
    with hold_activation(stage / "prepared/bridge/state", sid=sid) as write:
        write(fence)
    checks = 0

    def inhibited():
        nonlocal checks
        checks += 1
        if case == "drift" and checks == 3:
            scheduler.running.add(expected[0].binding.manifest.task_name())

    kwargs = dict(
        mode=mode,
        expected=expected,
        generation=generation,
        scheduler=scheduler,
        verify_inhibited=inhibited,
    )
    with ExitStack() as stack:
        writers = {}
        if case != "unlocked":
            for entry in expected:
                writers[entry.core_id] = stack.enter_context(
                    hold_activation(storage.home("core", entry.core_id), sid=sid)
                )
        write = stack.enter_context(hold_activation(state, sid=sid))
        write(fence)
        if case == "wrong-generation":
            kwargs["generation"] = "c" * 32
        if case == "tamper":
            path = stage / "backup/bindings" / expected[0].core_id / "bridge-binding.json"
            path.write_bytes(path.read_bytes() + b"\n")
        if case not in {"ok", "publish", "publish-tamper", "publish-loss"}:
            with pytest.raises(ActivationError):
                stage_blocked_legacy_bridge_cores(bridge, **kwargs)
        else:
            stage_blocked_legacy_bridge_cores(bridge, **kwargs)
            for entry in expected:
                prepared = stage / "prepared/bindings" / entry.core_id
                backup = stage / "backup/bindings" / entry.core_id
                assert (backup / "service.json").read_bytes() == entry.manifest.raw
                assert (prepared / "serverfs.toml").read_bytes() == entry.policy.snapshot.raw
                assert read_record(prepared, sid=sid).transaction == generation
                with pytest.raises(ActivationError, match="not authorized"):
                    require_activation(prepared, read_record(prepared, sid=sid).revision, sid=sid)
            with pytest.raises(ActivationError, match="already exists"):
                stage_blocked_legacy_bridge_cores(bridge, **kwargs)
            if case.startswith("publish"):
                # The general inventory fixture pins in-memory manifests.
                # Publication must observe the actual newly selected bytes.
                load = storage.load
                components = storage.component_inventory
                original_cores = storage.core_inventory()

                def current(core):
                    path = storage.home("core", core.instance_id) / "service.json"
                    return Manifest.parse(json.loads(path.read_bytes()))

                monkeypatch.setattr(
                    storage,
                    "load",
                    lambda component, instance: (
                        current(load(component, instance))
                        if component == "core"
                        else load(component, instance)
                    ),
                )
                monkeypatch.setattr(
                    storage,
                    "core_inventory",
                    lambda: tuple(current(core) for core in original_cores),
                )
                monkeypatch.setattr(
                    storage,
                    "component_inventory",
                    lambda component: (
                        storage.core_inventory() if component == "core" else components(component)
                    ),
                )
                if case == "publish-tamper":
                    path = stage / "prepared/bindings" / expected[0].core_id / "service.json"
                    path.write_bytes(path.read_bytes() + b"\n")
                count = 0

                def stopped():
                    nonlocal count
                    count += 1
                    if case == "publish-loss" and count == 2:
                        raise ActivationError("native stop proof lost")

                publication = dict(
                    mode=mode,
                    expected=expected,
                    generation=generation,
                    scheduler=scheduler,
                    writers=writers,
                    verify_owner_stopped=stopped,
                )
                if case == "publish":
                    publish_blocked_legacy_bridge_cores(bridge, **publication)
                else:
                    with pytest.raises(ActivationError):
                        publish_blocked_legacy_bridge_cores(bridge, **publication)
    for entry in expected:
        core = storage.home("core", entry.core_id)
        if case == "publish":
            prepared = stage / "prepared/bindings" / entry.core_id
            assert (core / "service.json").read_bytes() == (prepared / "service.json").read_bytes()
            assert (core / "service.v0270.json").read_bytes() == entry.manifest.raw
            assert storage.load("core", entry.core_id).settings["policy_mode"] == "managed-" + mode
            assert read_record(core, sid=sid) == read_record(prepared, sid=sid)
            with pytest.raises(ActivationError, match="not authorized"):
                require_activation(core, read_record(core, sid=sid).revision, sid=sid)
        else:
            assert (core / "service.json").read_bytes() == entry.manifest.raw
            assert not (core / "activation.json").exists()


def test_complete_stopped_inventory(topology):
    bridge, mode, scheduler, cores, connector, roots, _, base = topology
    before = {str(p): p.read_bytes() for p in base.rglob("*") if p.is_file()}
    result = inventory.capture_stopped_legacy_windows_attachments(
        bridge, mode=mode, scheduler=scheduler
    )
    assert tuple(item.core_id for item in result) == tuple(sorted(roots))
    assert all(item.roots == roots[item.core_id] for item in result)
    assert result[0].connectors[0][0] == connector
    assert scheduler.calls == 2
    assert "fixture-secret" not in repr(result)
    assert {str(p): p.read_bytes() for p in base.rglob("*") if p.is_file()} == before


def test_publication_rechecks_offline_topology_across_binding_prefixes(topology):
    bridge, mode, scheduler, cores, _, _, _, _ = topology
    expected = inventory.capture_stopped_legacy_windows_attachments(
        bridge, mode=mode, scheduler=scheduler
    )
    kwargs = dict(mode=mode, expected=expected, generation="b" * 32, scheduler=scheduler)
    # The attached Cores are offline, but the owner is not yet stopped.
    with pytest.raises(ActivationError, match="inhibition is unverified"):
        inventory.require_legacy_windows_attachments_inhibited(bridge, **kwargs)
    scheduler.running.clear()
    inventory.require_legacy_windows_attachments_inhibited(bridge, **kwargs)
    for core in cores:
        path = Path(core.settings["config"]).with_name("bridge-binding.json")
        doc = json.loads(path.read_bytes())
        doc.update(schema_version=2, generation=kwargs["generation"])
        path.write_text(json.dumps(doc))
        inventory.require_legacy_windows_attachments_inhibited(bridge, **kwargs)
    # The verifier never accepts an unrelated generation or new credential.
    doc["generation"] = "c" * 32
    path.write_text(json.dumps(doc))
    with pytest.raises(ActivationError, match="inhibition is unverified"):
        inventory.require_legacy_windows_attachments_inhibited(bridge, **kwargs)
    doc.update(generation=kwargs["generation"], secret_hex="ff" * 32)
    path.write_text(json.dumps(doc))
    with pytest.raises(ActivationError, match="inhibition is unverified"):
        inventory.require_legacy_windows_attachments_inhibited(bridge, **kwargs)


@pytest.mark.parametrize(
    "case",
    [
        "orphan",
        "core-running",
        "connector-running",
        "listener",
        "xml",
        "missing",
        "binding",
        "policy",
        "roster-drift",
    ],
)
def test_native_inventory_refuses_ambiguous_topology(topology, monkeypatch, case):
    bridge, mode, scheduler, cores, connector, _, listeners, _ = topology
    core = cores[0]
    if case == "orphan":
        scheduler.names.append("ServerFS v25 orphan Core")
    elif case == "core-running":
        scheduler.running.add(core.task_name())
    elif case == "connector-running":
        scheduler.running.add(connector.task_name())
    elif case == "listener":
        listeners.append(SimpleNamespace(port=core.settings["port"]))
    elif case == "xml":
        scheduler.invalid.add(connector.task_name())
    elif case == "missing":
        scheduler.names.remove(connector.task_name())
    elif case == "binding":
        path = Path(core.settings["config"]).with_name("bridge-binding.json")
        doc = json.loads(path.read_bytes())
        doc["bridge_id"] = "other"
        path.write_text(json.dumps(doc))
    elif case == "policy":
        path = Path(core.settings["config"])
        path.write_bytes(path.read_bytes() + b"read_only = false\n")
    else:
        original = scheduler.registered_v25_states

        def changed():
            result = original()
            if scheduler.calls == 2:
                result["ServerFS v25 orphan Core"] = "Disabled"
            return result

        monkeypatch.setattr(scheduler, "registered_v25_states", changed)
    with pytest.raises(ActivationError, match="inventory is unverified"):
        inventory.capture_stopped_legacy_windows_attachments(bridge, mode=mode, scheduler=scheduler)


@pytest.mark.parametrize(
    ("output", "valid"),
    [
        (b"[]", True),
        (b'[{"name":"ServerFS v25 owner Core","state":"Disabled"}]', True),
        (b'[{"name":"ServerFS v25 owner Core","state":"Running"}]', True),
        (b'[{"name":"ServerFS v25 owner Core","state":"Unknown"}]', False),
        (b'[{"name":"ServerFS v25 owner Core","state":null}]', False),
        (b'[{"name":"unexpected","state":"Disabled"}]', False),
        (b'[{"name":"ServerFS v25 owner Core"}]', False),
        (
            b'[{"name":"ServerFS v25 owner Core","state":"Disabled"},'
            b'{"name":"serverfs v25 owner Core","state":"Disabled"}]',
            False,
        ),
        (
            b'[{"name":"ServerFS v25 owner Core","state":"Disabled"},'
            b'{"name":"ServerFS v25 owner Core","state":"Running"}]',
            False,
        ),
        (b'"ServerFS v25 owner Core"', False),
    ],
)
def test_scheduler_roster_parser(output, valid):
    def runner(argv):
        assert "Get-ScheduledTask -TaskPath '\\\\'" not in argv[-1]
        assert "Get-ScheduledTask -TaskPath '\\'" in argv[-1]
        return subprocess.CompletedProcess(argv, 0, output)

    scheduler = Scheduler(runner=runner)
    if valid:
        assert scheduler.registered_v25_states() == {
            row["name"]: row["state"] for row in json.loads(output)
        }
    else:
        with pytest.raises(TaskError):
            scheduler.registered_v25_states()
