"""Read released Darwin binding documents in disposable private fixture trees."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
import uuid
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest

from serverfs_agent_bridge.config import BridgeConfig
from serverfs_agent_bridge.macos_legacy_binding_capture import (
    LegacyDarwinCore,
    capture_legacy_darwin_candidate,
)
from serverfs_agent_bridge.managed_reconciliation import ReconciliationError, capture_scope
from serverfs_agent_bridge.store import TaskStore
from test_core_retry_store import create
from test_macos_owned_config import _home

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="native Darwin ACLs required")

_HASHES = {
    "serverfs_mcp-0.27.0-py3-none-macosx_27_0_arm64.whl": (
        "e4d6f60f41affb1100fab0eeb6269992e4e96502968d4f334c0d5fe345f23515"
    ),
    "serverfs_agent_bridge-0.27.0-py3-none-macosx_27_0_arm64.whl": (
        "1f2a04677968de8a1ee39b7086ceeabb815d408eddec99cd226df2ff3b6b9c91"
    ),
}

# For Owned, use the actual old Bridge provisioner and old Core binding writer.
# Legacy Shared had an explicit operator-configured grant file and Core binding
# loader: exercise those actual parsers, not a claimed automatic old installer.
_SCRIPT = """
import json, sys
from pathlib import Path
if sys.argv[1]:
    sys.path.insert(0, sys.argv[1])
import serverfs_agent_bridge.macos_owned_config as old_bridge
import serverfs_mcp.darwin_owned_v2_binding as old_core
if sys.argv[1]:
    assert Path(old_bridge.__file__).is_relative_to(Path(sys.argv[1]))
    assert Path(old_core.__file__).is_relative_to(Path(sys.argv[1]))
from serverfs_agent_bridge.config import BridgeConfig
from serverfs_agent_bridge.core_grants import core_workdir_policy_digest
from serverfs_agent_bridge.core_grants_private import provision_private_core_grants
from serverfs_agent_bridge.render_config import build_policy_document
from serverfs_agent_bridge.store import TaskStore
from serverfs_mcp.instance_identity import InstanceIdentity
from serverfs_mcp.darwin_shared_binding_private import load_shared_core_binding

args = json.load(sys.stdin)
root = Path(args["root"])
bridge_id = args["bridge_id"]
socket = old_bridge.named_socket_path(bridge_id)
if args["mode"] == "owned":
    ident = InstanceIdentity(bridge_id, "owned", bridge_id)
    paths = {a: Path(p) for a, p in args["cores"][0]["roots"]}
    materials = old_core.generate_owned_v2_grant_materials(ident, tuple(paths))
    result = old_bridge.stage_named_owned_v2_config(
        bridge_id, root, args["policy"], [m.bridge_input() for m in materials],
        allow_test_fake=True,
    )
    old_core.write_owned_v2_binding(
        ident, home=Path(args["home"]), bridge_config_path=root / "bridge.json",
        socket_path=socket, agent_workdirs=paths, materials=materials,
        grant_scopes=result["grant_scopes"],
    )
else:
    import os
    for directory in (root, root / "state", root / "locks"):
        directory.mkdir(mode=0o700)
    config = build_policy_document(args["policy"])
    config.update(protocol_mode="v2", bridge_id=bridge_id, socket_path=str(socket),
                  state_dir=str(root / "state"), lock_dir=str(root / "locks"),
                  allowed_peer_uid=os.getuid())
    path = root / "bridge.json"
    path.write_text(json.dumps(config))
    path.chmod(0o600)
    config = BridgeConfig.load(path)
    grants = []
    for index, core in enumerate(args["cores"]):
        key = "fixture-key-" + str(index)
        secret = bytes([index + 1]).hex() * 32
        entries = [
            {"alias": a, "path": p,
             "policy_revision": core_workdir_policy_digest(config.policies.get(a))}
            for a,p in core["roots"]
        ]
        grants.append({
            "core_id": core["core_id"], "key_id": key, "secret_hex": secret,
            "methods": core["methods"],
            "workdirs": [{"alias": e["alias"], "policy_sha256": e["policy_revision"]}
                         for e in entries],
        })
        doc = {
            "schema_version": 1 if len(entries) == 1 else 2,
            "bridge_id": bridge_id, "core_id": core["core_id"],
            "key_id": key, "secret_hex": secret,
            "bridge_config_path": str(path), "socket_path": str(socket),
        }
        if len(entries) == 1:
            doc.update(workdir_alias=entries[0]["alias"],
                       workdir_path=entries[0]["path"],
                       policy_revision=entries[0]["policy_revision"])
        else:
            doc["workdirs"] = entries
        home = root.parents[3] / core["core_id"] / "service-manager"
        binding = home / "shared-bridge-binding.json"
        binding.write_text(json.dumps(doc))
        binding.chmod(0o600)
        ident = InstanceIdentity(core["core_id"], "shared", bridge_id)
        parsed = load_shared_core_binding(
            identity=ident, trusted_core_home=home, binding_path=binding,
            expected_socket_path=socket,
        )
        assert len(parsed.grants or (parsed.grant,)) == len(entries)
    provision_private_core_grants(
        store=TaskStore(root / "state"), bridge_id=bridge_id, policies=config.policies,
        document={"schema_version":1, "bridge_id":bridge_id, "grants":grants},
    )
"""


@pytest.fixture(scope="session")
def released(tmp_path_factory):
    source = os.environ.get("SERVERFS_LEGACY_DARWIN_WHEELS")
    if not source:
        pytest.skip("explicit released Core/Bridge wheel acceptance required")
    extracted = tmp_path_factory.mktemp("released-darwin").resolve()
    for name, digest in _HASHES.items():
        path = Path(source).resolve(strict=True) / name
        assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
        with zipfile.ZipFile(path) as archive:
            archive.extractall(extracted)
    return str(extracted)


@pytest.fixture(params=["owned", "owned-multi", "shared"])
def legacy(tmp_path, request, released):
    base = tmp_path.resolve()
    bridge_id = "old-" + uuid.uuid4().hex[:12]
    root = _home(base, bridge_id)
    aliases = (
        ("alpha",)
        if request.param == "owned"
        else (
            ("alpha", "beta")
            if request.param in {"owned-multi", "owned-coordinated"}
            else ("alpha", "beta", "gamma")
        )
    )
    paths = []
    for alias in aliases:
        folder = base / alias
        folder.mkdir(mode=0o700)
        paths.append((alias, str(folder)))
    mode = "shared" if request.param == "shared" else "owned"
    if mode == "shared":
        specs = []
        for rows in (paths[:1], paths[1:]):
            core_id = "core-" + uuid.uuid4().hex[:12]
            _home(base, core_id)
            specs.append(
                {
                    "core_id": core_id,
                    "roots": rows,
                    "methods": ["bridge.ping", "task.get", "task.list"],
                }
            )
    else:
        specs = [{"core_id": bridge_id, "roots": paths, "methods": None}]
    policy = {
        "enable_fake_runtime": True,
        "workdirs": [
            {
                "alias": alias,
                "host_path": path,
                "read_only": False,
                "agent_mode": "review",
                "agent_runtimes": ["fake"],
            }
            for alias, path in paths
        ],
    }
    if request.param == "owned-coordinated":
        policy.pop("enable_fake_runtime")
        policy["runtimes"] = {
            "claude": {"enabled": True, "claude_bin": "/usr/bin/false", "use_proxy": False}
        }
        for row in policy["workdirs"]:
            row["agent_mode"] = "workspace-write"
            row["agent_runtimes"] = ["claude"]
    payload = dict(
        root=str(root), home=str(base), bridge_id=bridge_id, mode=mode, cores=specs, policy=policy
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", _SCRIPT, released],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert proc.returncode == 0, "legacy fixture provisioning failed"
    config = BridgeConfig.load(root / "bridge.json")
    cores = tuple(
        LegacyDarwinCore(
            c["core_id"],
            tuple((a, Path(p)) for a, p in c["roots"]),
            None if c["methods"] is None else frozenset(c["methods"]),
        )
        for c in specs
    )
    return root, dict(
        bridge_id=bridge_id,
        mode=mode,
        cores=cores,
        verified_old_scope=capture_scope(tuple(config.policies._by_alias.values())),
        generation="a" * 32,
    )


@pytest.mark.parametrize(
    ("legacy", "case"),
    [
        ("owned-coordinated", "ok"),
        ("owned", "external-execution"),
        ("owned-coordinated", "lost-stop"),
    ],
    indirect=["legacy"],
)
def test_local_legacy_owned_coordinator(legacy, released, monkeypatch, case):
    """Actual released files and publisher; simulated launchd/process witness."""
    from types import SimpleNamespace

    from serverfs_mcp import darwin_file_core_migration as core_migration
    from serverfs_mcp import darwin_instance_owned_lifecycle as owned
    from serverfs_mcp import darwin_legacy_bridge_inventory as inventory
    from serverfs_mcp import darwin_managed_lifecycle as lifecycle
    from serverfs_mcp.instance_identity import InstanceIdentity
    from serverfs_mcp.managed_activation import ActivationError

    from serverfs_agent_bridge.managed_owner_gate import owner_admission

    root, args = legacy
    bridge_id = args["bridge_id"]
    home = root.parents[7]
    identity = InstanceIdentity(bridge_id, "owned", bridge_id)
    aliases = tuple(entry.alias for entry in args["verified_old_scope"])
    result = subprocess.run(
        [sys.executable, "-B", "-c", _LEASE_SCRIPT, released],
        input=json.dumps({"path": str(root / "locks"), "aliases": aliases, "shared": False}),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0
    binding = _binding(root, args)
    snapshot = inventory._capture_private_file(binding.parent, binding.name)
    entry = inventory.LegacyDarwinAttachment(
        bridge_id,
        args["cores"][0].roots,
        None,
        snapshot,
        None,
        (),
        (("http-origin", "not-registered"),),
        (),
    )
    after = replace(entry, registrations=(("agent-bridge", "not-registered"), *entry.registrations))
    running = True
    stops = []

    def stop(*args, **kwargs):
        nonlocal running
        stops.append("stop")
        running = False

    def verify(*args, **kwargs):
        if running or case == "lost-stop":
            raise ActivationError("native stop proof lost")

    monkeypatch.setattr(inventory, "_capture_legacy_darwin_attachments", lambda *a, **k: (entry,))
    monkeypatch.setattr(
        inventory, "capture_stopped_legacy_darwin_attachments", lambda *a, **k: (after,)
    )
    monkeypatch.setattr(inventory, "require_legacy_darwin_attachments_inhibited", verify)
    # This fixture models only the owner lifecycle and historical authority.
    # The signed native installation fixture below exercises actual Core bytes.
    stages = []
    published = []

    def plan(selected, attachment, *, generation, home):
        assert selected == identity and attachment == after and not running
        return generation

    def stage_core(selected, attachment, plan, *, generation, home, verify_inhibited):
        assert selected == identity and attachment == after and plan == generation
        verify_inhibited()
        assert json.loads((root / "bridge.json").read_bytes())["managed_generation"] == generation
        stages.append(generation)

    monkeypatch.setattr(core_migration, "_stage_legacy_owned_core_candidate_locked", plan)
    monkeypatch.setattr(core_migration, "stage_blocked_legacy_owned_core", stage_core)

    def publish_core(selected, attachment, plan, *, generation, home, write, verify_owner_stopped):
        assert selected == identity and attachment == after and plan == generation
        verify_owner_stopped()
        published.append(generation)

    monkeypatch.setattr(core_migration, "publish_blocked_legacy_owned_core", publish_core)
    monkeypatch.setattr(
        owned, "_load_owned_manifest", lambda *a: {"core": {"config": str(root / "fixture")}}
    )
    monkeypatch.setattr(owned, "_v2_clients", lambda *a: {"fixture": SimpleNamespace()})
    monkeypatch.setattr(owned, "_status", lambda *a: "enabled")
    monkeypatch.setattr(owned, "_bridge_ready", lambda *a, **k: 12345)
    monkeypatch.setattr(lifecycle, "_legacy_socket_namespace", lambda _: (1, 2))

    def retire(path, expected):
        assert expected == (1, 2) and not running

    monkeypatch.setattr(lifecycle, "_retire_legacy_socket_namespace", retire)
    monkeypatch.setattr(owned, "stop_owned_bridge", stop)
    monkeypatch.setattr(lifecycle.readiness, "process_birth", lambda _: (1, 2) if running else None)
    monkeypatch.setattr(lifecycle.runtime.darwin_service, "_launchd_job_pid", lambda _: 12345)
    monkeypatch.setattr(
        lifecycle.runtime.darwin_service, "_wait_process_exit", lambda *a, **k: None
    )
    kwargs = dict(
        home=home,
        verified_old_scope=args["verified_old_scope"],
        generation=args["generation"],
        publish_selector=True,
    )
    before = (root / "bridge.json").read_bytes()
    if case != "ok":
        with pytest.raises(ActivationError):
            lifecycle.coordinate_legacy_owned_publication(identity, **kwargs)
        assert (root / "bridge.json").read_bytes() == before
        assert not (root / "legacy-v027-migration").exists()
        assert stops == ([] if case == "external-execution" else ["stop"])
        assert not published
        return
    if os.environ.get("SERVERFS_LEGACY_MIGRATION_WORKER") == "1":
        import io
        from contextlib import redirect_stdout

        from serverfs_mcp.cli import main

        lifecycle.require_migration_worker()
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
        argv = [
            "migrate-v0270",
            "--instance",
            bridge_id,
            "--owned-bridge",
            "--publish-core-selectors",
        ]
        with redirect_stdout(io.StringIO()):
            assert main(argv) != 0
        assert not stops and not (root / "legacy-v027-migration").exists()
        rows = [
            [core.core_id, alias, str(path), "terminal"]
            for core in args["cores"]
            for alias, path in core.roots
        ]
        history = subprocess.run(
            [sys.executable, "-B", "-c", _HISTORY_SCRIPT, released],
            input=json.dumps({"state": str(root / "state"), "rows": rows}),
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert history.returncode == 0, "released history fixture failed"
        with redirect_stdout(io.StringIO()) as output:
            assert main(argv) == 0
        result = json.loads(output.getvalue())
        args["generation"] = result["generation"]
        assert len(bytes.fromhex(args["generation"])) == 16
        print("LEGACY_INSTALLED_WORKER_ENTRY=PASS", flush=True)
    else:
        result = lifecycle.coordinate_legacy_owned_publication(identity, **kwargs)
    assert result == {"bridge_id": bridge_id, "generation": args["generation"], "phase": "blocked"}
    assert stops == ["stop"]
    assert stages == [args["generation"]]
    assert published == [args["generation"]]
    with pytest.raises(ValueError, match="not authorized"):
        owner_admission(root / "state", args["generation"])
    stage = root / "legacy-v027-migration"
    assert (stage / "backup/owner/bridge.json").read_bytes() == before
    assert (stage / "prepared/owner/bridge.json").read_bytes() == (
        root / "bridge.json"
    ).read_bytes()


def _snapshot(root):
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file() and not p.is_symlink() and not p.name.endswith(("-wal", "-shm"))
    }


def _binding(root, args):
    filename = (
        "owned-bridge-v2-binding.json"
        if args["mode"] == "owned"
        else ("shared-bridge-binding.json")
    )
    return root.parents[3] / args["cores"][0].core_id / "service-manager" / filename


def _assert_private_migration_stage(root, args):
    from serverfs_agent_bridge.macos_legacy_migration_stage import stage_legacy_darwin_migration
    from serverfs_agent_bridge.managed_owner_gate import owner_admission

    instances = root.parents[3]
    before = _snapshot(instances)
    candidate = capture_legacy_darwin_candidate(root, **args)
    stage = stage_legacy_darwin_migration(root, **args)
    backup, prepared = stage / "backup", stage / "prepared"
    filename = _binding(root, args).name
    expected = {
        "owner/bridge.json": (root / "bridge.json").read_bytes(),
        "owner/state/core-grants.json": (root / "state/core-grants.json").read_bytes(),
    }
    for core_id, binding in candidate.bindings:
        relative = f"bindings/{core_id}/{filename}"
        expected[relative] = before[f"{core_id}/service-manager/{filename}"]
        assert json.loads((prepared / relative).read_text()) == binding
        assert (prepared / relative).stat().st_mode & 0o777 == 0o600
    assert _snapshot(backup) == expected
    assert json.loads((prepared / "owner/bridge.json").read_text()) == {
        **json.loads(expected["owner/bridge.json"]),
        "managed_generation": args["generation"],
    }
    assert json.loads((prepared / "owner/state/core-grants.json").read_text()) == (
        candidate.grants.document
    )
    with pytest.raises(ValueError, match="not authorized"):
        owner_admission(prepared / "owner/state", args["generation"])
    prefix = str(stage.relative_to(instances)) + "/"
    observed = _snapshot(instances)
    assert {k: v for k, v in observed.items() if not k.startswith(prefix)} == before
    with pytest.raises(FileExistsError):
        stage_legacy_darwin_migration(root, **args)
    assert _snapshot(instances) == observed
    return stage


@pytest.mark.parametrize("legacy", ["owned-multi", "shared"], indirect=True)
def test_released_private_migration_stage(legacy, released):
    from serverfs_agent_bridge.macos_legacy_migration_stage import stage_legacy_darwin_migration

    root, args = legacy
    candidate = capture_legacy_darwin_candidate(root, **args)
    aliases = tuple(entry.alias for entry in candidate.grants.scope)
    proc = subprocess.run(
        [sys.executable, "-B", "-c", _LEASE_SCRIPT, released],
        input=json.dumps({"path": str(root / "locks"), "aliases": aliases, "shared": False}),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, "released lease fixture failed"
    before = _snapshot(root.parents[3])
    with pytest.raises(ReconciliationError, match="ROOT_EVIDENCE_REQUIRED"):
        stage_legacy_darwin_migration(root, **{**args, "verified_old_scope": None})
    assert _snapshot(root.parents[3]) == before
    assert not (root / "legacy-v027-migration").exists()
    _assert_private_migration_stage(root, args)
    print(f"LEGACY_DARWIN_{args['mode'].upper()}_PRIVATE_STAGE=PASS", flush=True)


@pytest.mark.parametrize(
    ("legacy", "interrupt"),
    [("owned-multi", "write"), ("owned-multi", "proof"), ("shared", None)],
    indirect=["legacy"],
)
def test_publish_blocked_darwin_migration(legacy, released, monkeypatch, interrupt):
    from serverfs_mcp.managed_activation import hold_activation

    from serverfs_agent_bridge import macos_legacy_migration_stage as migration
    from serverfs_agent_bridge.managed_owner_gate import owner_admission

    root, args = legacy
    candidate = capture_legacy_darwin_candidate(root, **args)
    aliases = tuple(entry.alias for entry in candidate.grants.scope)
    proc = subprocess.run(
        [sys.executable, "-B", "-c", _LEASE_SCRIPT, released],
        input=json.dumps({"path": str(root / "locks"), "aliases": aliases, "shared": False}),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0
    stage = _assert_private_migration_stage(root, args)
    backup = _snapshot(stage / "backup")
    prepared = _snapshot(stage / "prepared")
    instances = root.parents[3]
    prefix = str(root.relative_to(instances)) + "/"
    stage_prefix = str(stage.relative_to(instances)) + "/"

    def live():
        return {
            key: value
            for key, value in _snapshot(instances).items()
            if not key.startswith(stage_prefix)
        }

    calls = []
    # Native process/registration exclusion is deliberately not asserted in
    # this private-file fixture. All ACL/lease/record operations are real.
    kwargs = {**args, "verify_inhibited": lambda: calls.append(True)}
    before = live()
    with pytest.raises(ValueError, match="manager lock"):
        migration.publish_blocked_legacy_darwin_migration(root, **kwargs)
    assert live() == before
    with hold_activation(root / "state"):
        locked = live()
        grant_file = stage / "prepared/owner/state/core-grants.json"
        original = grant_file.read_bytes()
        doc = json.loads(original)
        doc["grants"][0]["methods"] = ["bridge.ping"]
        grant_file.write_text(json.dumps(doc))
        with pytest.raises(ValueError, match="prepared artifacts differ"):
            migration.publish_blocked_legacy_darwin_migration(root, **kwargs)
        assert live() == locked
        grant_file.write_bytes(original)
        if interrupt:
            if interrupt == "proof":
                # Lose stop proof at the first durable prefix.
                def verify_inhibited():
                    if json.loads((root / "bridge.json").read_bytes()).get("managed_generation"):
                        raise ValueError("native stop proof lost")

                with pytest.raises(ValueError, match="native stop proof lost"):
                    migration.publish_blocked_legacy_darwin_migration(
                        root, **{**kwargs, "verify_inhibited": verify_inhibited}
                    )
            else:
                publish = migration._publish

                def fail_after_first(*args):
                    publish(*args)
                    raise OSError("injected durable config interruption")

                with monkeypatch.context() as patch:
                    patch.setattr(migration, "_publish", fail_after_first)
                    with pytest.raises(OSError, match="injected durable config interruption"):
                        migration.publish_blocked_legacy_darwin_migration(root, **kwargs)
            assert live() == {**locked, prefix + "bridge.json": prepared["owner/bridge.json"]}
            assert not (root / "state/activation.json").exists()
            print("LEGACY_DARWIN_INTERRUPTED_CONFIG_FENCE=PASS", flush=True)
        else:
            migration.publish_blocked_legacy_darwin_migration(root, **kwargs)
            projected = {}
            for key, raw in prepared.items():
                if key.startswith("owner/"):
                    projected[prefix + key.removeprefix("owner/")] = raw
                else:
                    _, core_id, filename = key.split("/")
                    projected[f"{core_id}/service-manager/{filename}"] = raw
            assert live() == {**locked, **projected}
            with pytest.raises(ValueError, match="not authorized"):
                owner_admission(root / "state", args["generation"])
            print("LEGACY_DARWIN_SHARED_BLOCKED_PUBLICATION=PASS", flush=True)
        after = _snapshot(instances)
        with pytest.raises(ReconciliationError):
            migration.publish_blocked_legacy_darwin_migration(root, **kwargs)
        assert _snapshot(instances) == after
    assert calls
    assert _snapshot(stage / "backup") == backup
    assert _snapshot(stage / "prepared") == prepared


@pytest.mark.parametrize("legacy", ["owned-multi"], indirect=True)
def test_blocked_darwin_publication_never_overwrites_racing_new_record(
    legacy, released, monkeypatch
):
    """Create-only owner publication must not replace a concurrent record."""
    from serverfs_mcp.managed_activation import hold_activation

    from serverfs_agent_bridge import macos_legacy_migration_stage as migration

    root, args = legacy
    candidate = capture_legacy_darwin_candidate(root, **args)
    aliases = tuple(entry.alias for entry in candidate.grants.scope)
    proc = subprocess.run(
        [sys.executable, "-B", "-c", _LEASE_SCRIPT, released],
        input=json.dumps({"path": str(root / "locks"), "aliases": aliases, "shared": False}),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0
    stage = _assert_private_migration_stage(root, args)
    prepared = _snapshot(stage / "prepared")
    instances = root.parents[3]
    stage_prefix = str(stage.relative_to(instances)) + "/"
    root_prefix = str(root.relative_to(instances)) + "/"

    def live():
        return {
            key: value
            for key, value in _snapshot(instances).items()
            if not key.startswith(stage_prefix)
        }

    before = live()
    original_link = migration.os.link
    raced = b"unexpected concurrent owner record"

    def race_link(src, dst, *, src_dir_fd=None, dst_dir_fd=None, follow_symlinks=True):
        if dst == "owner-installation.json":
            fd = os.open(
                dst,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o400,
                dir_fd=dst_dir_fd,
            )
            try:
                os.write(fd, raced)
            finally:
                os.close(fd)
        return original_link(
            src,
            dst,
            src_dir_fd=src_dir_fd,
            dst_dir_fd=dst_dir_fd,
            follow_symlinks=follow_symlinks,
        )

    monkeypatch.setattr(migration.os, "link", race_link)
    kwargs = {**args, "verify_inhibited": lambda: None}
    with hold_activation(root / "state"):
        with pytest.raises(FileExistsError):
            migration.publish_blocked_legacy_darwin_migration(root, **kwargs)

    assert (root / "owner-installation.json").read_bytes() == raced
    assert (root / "bridge.json").read_bytes() == prepared["owner/bridge.json"]
    assert json.loads((root / "state/activation.json").read_text())["phase"] == "blocked"
    assert (root / "state/core-grants.json").read_bytes() == before[
        root_prefix + "state/core-grants.json"
    ]
    assert not (root / "owner-scope.json").exists()
    for core_id, _ in candidate.bindings:
        relative = f"{core_id}/service-manager/owned-bridge-v2-binding.json"
        assert (instances / relative).read_bytes() == before[relative]
    print("LEGACY_DARWIN_CREATE_ONLY_RACE_REFUSED=PASS", flush=True)


@pytest.mark.parametrize("legacy", ["owned-multi"], indirect=True)
def test_released_darwin_config_first_fence(legacy, released, tmp_path):
    """Run the actual released and current startup entry points on each prefix."""
    from serverfs_agent_bridge.macos_owned_config import named_socket_path
    from serverfs_agent_bridge.managed_owner_state import replace_private_record

    root, args = legacy
    candidate = capture_legacy_darwin_candidate(root, **args)
    aliases = tuple(entry.alias for entry in candidate.grants.scope)
    proc = subprocess.run(
        [sys.executable, "-B", "-c", _LEASE_SCRIPT, released],
        input=json.dumps({"path": str(root / "locks"), "aliases": aliases, "shared": False}),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0
    stage = _assert_private_migration_stage(root, args)
    prepared = stage / "prepared"
    backup = _snapshot(stage / "backup")
    current = Path(__file__).resolve().parents[1] / "src"
    socket = named_socket_path(args["bridge_id"])
    script = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv.pop(1))
from serverfs_agent_bridge import main
assert Path(main.__file__).is_relative_to(Path(sys.path[0]))
main.main()
"""
    environment = {**os.environ, "HOME": str(tmp_path), "PYTHONDONTWRITEBYTECODE": "1"}

    def refuse(source, expected):
        before = _snapshot(root.parents[3])
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                script,
                str(source),
                "--config",
                str(root / "bridge.json"),
            ],
            cwd=tmp_path,
            env=environment,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode != 0, "partial generation unexpectedly started"
        assert expected in proc.stderr, "unexpected startup refusal"
        assert not os.path.lexists(socket)
        assert _snapshot(root.parents[3]) == before

    def publish(source, target):
        # Only disposable fixture paths; use the existing native replacement
        # helper for existing records and create-only for new owner records.
        from serverfs_agent_bridge.managed_owner_state import _create

        document = json.loads(source.read_text())
        if target.exists():
            replace_private_record(
                target.parent,
                target.name,
                previous=json.loads(target.read_text()),
                document=document,
            )
        else:
            _create(target.parent, target.name, document, source.stat().st_mode & 0o777)

    assert not (root / "state/activation.json").exists()
    publish(prepared / "owner/bridge.json", root / "bridge.json")
    refuse(released, "managed_generation")
    refuse(current, "owner activation is not authorized")
    print("LEGACY_DARWIN_CONFIG_FIRST_BOTH_REFUSE=PASS", flush=True)
    for relative in (
        "state/activation.json",
        "owner-installation.json",
        "owner-scope.json",
        "state/core-grants.json",
    ):
        publish(prepared / "owner" / relative, root / relative)
        refuse(released, "managed_generation")
        refuse(current, "owner activation is not authorized")
    core_id = args["cores"][0].core_id
    binding = _binding(root, args)
    publish(prepared / "bindings" / core_id / binding.name, binding)
    refuse(released, "managed_generation")
    refuse(current, "owner activation is not authorized")
    assert _snapshot(stage / "backup") == backup
    print("LEGACY_DARWIN_BLOCKED_PREFIXES_REFUSE=PASS", flush=True)
    publish(stage / "backup/owner/bridge.json", root / "bridge.json")
    refuse(current, "managed owner requires a generation")
    print("LEGACY_DARWIN_DOWNGRADE_REFUSED=PASS", flush=True)


def test_released_binding_capture(legacy):
    root, args = legacy
    before = _snapshot(root.parents[3])
    candidate = capture_legacy_darwin_candidate(root, **args)
    assert _snapshot(root.parents[3]) == before
    assert len(candidate.bindings) == len(args["cores"])
    for core_id, binding in candidate.bindings:
        name = _binding(root, args).name
        old = json.loads(before[f"{core_id}/service-manager/{name}"])
        assert binding["schema_version"] == 3
        assert binding["generation"] == args["generation"]
        assert binding["bridge_id"] == old["bridge_id"]
        assert binding["core_id"] == old["core_id"]
        assert binding["socket_path"] == old["socket_path"]
        if args["mode"] == "owned":
            assert binding["workdirs"] == old["workdirs"]
        else:
            assert binding["secret_hex"] == old["secret_hex"]
            assert binding["key_id"] == old["key_id"]
    assert {a for g in candidate.grants.grants for a, _ in g.workdirs} == {
        s.alias for s in args["verified_old_scope"]
    }


@pytest.mark.parametrize(
    "change",
    [
        "wrong-core",
        "wrong-path",
        "secret",
        "mode",
        "link",
        "managed-marker",
        "active-task",
        "changed-root",
        "methods",
        "foreign-binding",
    ],
)
def test_capture_refuses_without_repair(legacy, change):
    root, args = legacy
    args = copy.copy(args)
    first = args["cores"][0]
    binding = _binding(root, args)
    if change == "wrong-core":
        args["cores"] = (replace(first, core_id="foreign"), *args["cores"][1:])
    elif change == "wrong-path":
        alias, path = first.roots[0]
        args["cores"] = (
            replace(first, roots=((alias, path.parent), *first.roots[1:])),
            *args["cores"][1:],
        )
    elif change == "secret":
        doc = json.loads(binding.read_text())
        row = doc["workdirs"][0] if args["mode"] == "owned" else doc
        row["secret_hex"] = "ff" * 32
        binding.write_text(json.dumps(doc))
    elif change == "mode":
        binding.chmod(0o644)
    elif change == "link":
        target = binding.with_name("private-target.json")
        binding.rename(target)
        binding.symlink_to(target)
    elif change == "managed-marker":
        (root / "state/activation.json").touch(mode=0o600)
    elif change == "active-task":
        create(TaskStore(root / "state"), "agt_legacy_active", core=first.core_id)
    elif change == "changed-root":
        path = first.roots[0][1]
        path.rename(path.with_name("old-root"))
        path.mkdir(mode=0o700)
    elif change == "methods":
        grant_path = root / "state/core-grants.json"
        doc = json.loads(grant_path.read_text())
        doc["grants"][0]["methods"] = ["bridge.ping"]
        grant_path.write_text(json.dumps(doc))
    else:
        other = (
            "shared-bridge-binding.json"
            if args["mode"] == "owned"
            else "owned-bridge-v2-binding.json"
        )
        binding.with_name(other).touch(mode=0o600)
    before = _snapshot(root.parents[3])
    with pytest.raises(ReconciliationError):
        capture_legacy_darwin_candidate(root, **args)
    assert _snapshot(root.parents[3]) == before


# Produce history with the exact old store implementation when a release wheel
# is selected. This is synthetic terminal task history, not a provider run.
_HISTORY_SCRIPT = """
import json, sys
from pathlib import Path
if sys.argv[1]:
    sys.path.insert(0, sys.argv[1])
from serverfs_agent_bridge import store as old_store
from serverfs_agent_bridge.submission_identity import (
    CoreExecutionIdentity, measure_root_identity,
)
if sys.argv[1]:
    assert Path(old_store.__file__).is_relative_to(Path(sys.argv[1]))
payload = json.load(sys.stdin)
store = old_store.TaskStore(Path(payload["state"]))
for index, row in enumerate(payload["rows"]):
    core, alias, path, kind = row
    identity = CoreExecutionIdentity(measure_root_identity(Path(path)), "c" * 64)
    if kind == "owner-only":
        core, identity = None, None
    task = "agt_history_" + str(index)
    store.create_task(
        task_id=task, runtime="fake", workdir_alias=alias, workdir_slot=1,
        relative_cwd="", profile="review", continue_from_task_id=None,
        owner_core_id=core, core_execution=identity,
        request_fingerprint="d" * 64,
    )
    if kind != "active":
        store.transition_task(task, "interrupted")
"""


@pytest.mark.parametrize(
    "case",
    [
        "empty",
        "owner-only",
        "partial",
        "complete",
        "replaced-root",
        "active",
        "foreign",
    ],
)
def test_history_only_binding_capture(legacy, released, case):
    root, args = legacy
    args = {**args, "verified_old_scope": None}
    rows = [
        [core.core_id, alias, str(source), "terminal"]
        for core in args["cores"]
        for alias, source in core.roots
    ]
    all_rows = list(rows)
    if case == "empty":
        rows = []
    elif case == "owner-only":
        rows = [[*row[:3], "owner-only"] for row in rows]
    elif case == "partial":
        rows = rows[:-1]
    elif case == "active":
        rows = [[*rows[0][:3], "active"], *rows[1:]]
    elif case == "foreign":
        rows.append(["foreign-core", *rows[0][1:]])
    if rows:
        proc = subprocess.run(
            [sys.executable, "-B", "-c", _HISTORY_SCRIPT, released],
            input=json.dumps({"state": str(root / "state"), "rows": rows}),
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, "legacy history fixture failed"
    if case == "replaced-root":
        path = Path(all_rows[0][2])
        path.rename(path.with_name("prior-root"))
        path.mkdir(mode=0o700)
    before = _snapshot(root.parents[3])
    if case == "complete":
        result = capture_legacy_darwin_candidate(root, **args)
        assert len(result.grants.scope) == len({row[1] for row in all_rows})
        assert len(result.bindings) == len(args["cores"])
    else:
        expected = (
            "ROOT_EVIDENCE_REQUIRED"
            if case in {"empty", "owner-only", "partial"}
            else "NOT_VERIFIED"
        )
        with pytest.raises(ReconciliationError, match=expected):
            capture_legacy_darwin_candidate(root, **args)
    assert _snapshot(root.parents[3]) == before


_LEASE_SCRIPT = """
import json, os, sys
from pathlib import Path
if sys.argv[1]:
    sys.path.insert(0, sys.argv[1])
from serverfs_agent_bridge import leases
from serverfs_agent_bridge.recovery import ActiveGuardManager
from serverfs_agent_bridge.lease_identity import alias_lease_id
if sys.argv[1]:
    assert Path(leases.__file__).is_relative_to(Path(sys.argv[1]))
doc = json.load(sys.stdin)
path = Path(doc["path"])
gid = os.getgid() if doc["shared"] else None
leases.LeaseManager(path, shared_gid=gid,
                    lease_ids=tuple(alias_lease_id(a) for a in doc["aliases"]))
ActiveGuardManager(path, shared_gid=gid)
"""


@pytest.mark.parametrize(
    "case",
    [
        "idle",
        "held",
        "guard",
        "missing",
        "replace-lease",
        "replace-active",
        "mode",
    ],
)
def test_legacy_native_lease_inventory(legacy, released, case):
    from serverfs_agent_bridge.lease_identity import alias_lease_id, lock_artifact_name
    from serverfs_agent_bridge.leases import hold_existing_owner_leases

    root, args = legacy
    candidate = capture_legacy_darwin_candidate(root, **args)
    aliases = tuple(entry.alias for entry in candidate.grants.scope)
    locks = root / "locks"
    proc = subprocess.run(
        [sys.executable, "-B", "-c", _LEASE_SCRIPT, released],
        input=json.dumps({"path": str(locks), "aliases": aliases, "shared": False}),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, "legacy native lease initialization failed"
    lease = locks / lock_artifact_name(alias_lease_id(aliases[0]))
    active = locks / "active"
    if case == "guard":
        (active / "unresolved.json").touch(mode=0o600)
    elif case == "missing":
        lease.unlink()
    elif case == "mode":
        lease.chmod(0o666)
    before = _snapshot(root.parents[3])
    if case == "held":
        holder = subprocess.Popen(
            [
                sys.executable,
                "-B",
                "-c",
                "import fcntl,sys; f=open(sys.argv[1],'rb'); "
                "fcntl.flock(f,fcntl.LOCK_EX); print('READY',flush=True); sys.stdin.read()",
                str(lease),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert holder.stdout.readline().strip() == "READY"
            with pytest.raises(ValueError, match="writer lease remains held"):
                with hold_existing_owner_leases(locks, aliases):
                    pytest.fail("busy lease accepted")
        finally:
            holder.communicate(timeout=10)
        assert holder.returncode == 0
    elif case in {"guard", "missing", "mode"}:
        with pytest.raises(ValueError):
            with hold_existing_owner_leases(locks, aliases):
                pytest.fail("unsafe lease inventory accepted")
    elif case == "idle":
        with hold_existing_owner_leases(locks, aliases):
            assert capture_legacy_darwin_candidate(root, **args) == candidate
    else:
        target = lease if case == "replace-lease" else active
        moved = target.with_name("saved-" + target.name)
        mode = target.stat().st_mode & 0o777
        try:
            with pytest.raises(ValueError, match="(lease identity|recovery inventory) changed"):
                with hold_existing_owner_leases(locks, aliases):
                    target.rename(moved)
                    if case == "replace-lease":
                        target.touch(mode=mode)
                        target.chmod(mode)
                    else:
                        target.mkdir(mode=mode)
                        target.chmod(mode)
                    # Same names at the validation boundary; keep the old inode
                    # outside the inventory, then restore the fixture in finally.
                    moved.rename(locks.parent / moved.name)
        finally:
            saved = locks.parent / moved.name
            if saved.exists():
                if target.is_dir():
                    target.rmdir()
                else:
                    target.unlink()
                saved.rename(target)
        assert target.exists()
    assert _snapshot(root.parents[3]) == before


@pytest.mark.skipif(
    os.environ.get("SERVERFS_ENABLE_LEGACY_INVENTORY_LIVE_TEST") != "1",
    reason="explicit native signed Owned installation inventory opt-in",
)
def test_released_owned_native_inventory_and_candidate(released, monkeypatch, request):
    """Released signed staging and native offline status, joined to blocked publication."""
    import secrets
    import shutil
    import tempfile

    from serverfs_mcp import darwin_instance_owned_lifecycle as owned
    from serverfs_mcp import darwin_instance_runtime as runtime
    from serverfs_mcp import darwin_managed_readiness as readiness
    from serverfs_mcp.darwin_instance_bridge_identity import named_owned_bridge_resources
    from serverfs_mcp.darwin_instances import APP_NAME, instance_service_home
    from serverfs_mcp.darwin_legacy_bridge_inventory import (
        capture_stopped_legacy_darwin_attachments,
        require_legacy_darwin_attachments_inhibited,
    )
    from serverfs_mcp.darwin_shared_release_source import _extract_archive
    from serverfs_mcp.instance_identity import InstanceIdentity
    from serverfs_mcp.managed_activation import hold_activation
    from serverfs_mcp.managed_http_probe import verify_owned_core
    from test_darwin_v0250_shared_smappservice_live_macos import _protected_launchd_snapshot
    from test_darwin_v0250_shared_two_core_http_macos import _port

    from serverfs_agent_bridge.leases import hold_existing_owner_leases
    from serverfs_agent_bridge.macos_legacy_migration_stage import (
        publish_blocked_legacy_darwin_migration,
    )
    from serverfs_agent_bridge.managed_owner_gate import owner_admission

    activate = os.environ.get("SERVERFS_MIGRATION_OWNED_ACTIVATION") == "1"
    switch_core = activate and bool(os.environ.get("SERVERFS_MIGRATION_CORE_WHEEL"))
    combined = os.environ.get("SERVERFS_MIGRATION_OWNED_CONNECTORS") == "1"
    pair_update = os.environ.get("SERVERFS_MIGRATION_OWNED_CONNECTORS_PAIR") == "1"
    v1 = os.environ.get("SERVERFS_MIGRATION_OWNED_V1") == "1"
    assert not v1 or (switch_core and not combined)
    assert not pair_update or combined
    assert not combined or switch_core
    connectors = ("cloudflare", "openai") if combined else ()
    source = Path(__file__).resolve().parents[2]
    bridge_python = (
        Path(os.environ["SERVERFS_MIGRATION_BRIDGE_PYTHON"])
        if activate
        else (source / "agent_bridge/.venv/bin/python")
    )
    assert bridge_python.is_file()
    release = "666cc04e015ae2cca908cfbf1a6008fbda046d17"
    bridge_id = "lgi-owned-" + secrets.token_hex(5)
    identity = InstanceIdentity(bridge_id, "owned", bridge_id)
    labels = {identity.macos_label(component) for component in ("core", "bridge", *connectors)}
    baseline = _protected_launchd_snapshot()
    assert not labels.intersection(baseline)
    assert all(runtime.darwin_service._launchd_job_present(label) is False for label in labels)

    # The released wheel extraction's parent is treated as its checkout.
    # Keep the private installation and inputs outside the pytest source tree.
    with tempfile.TemporaryDirectory(
        prefix="owned-inventory-", dir="/tmp", delete=not activate
    ) as value:
        scratch = Path(value).resolve(strict=True)
        home = Path.home() if activate else scratch / "home"
        base = home / "Library/Application Support/ServerFS"
        if not activate:
            base.mkdir(parents=True, mode=0o700)
            for path in (home, home / "Library", base.parent, base):
                path.chmod(0o700)
            (home / ".codex").mkdir(mode=0o700)
            monkeypatch.setenv("HOME", str(home))
        resources = named_owned_bridge_resources(identity, home=home)
        assert not os.path.lexists(resources.socket_path.parent)
        fixture_root = instance_service_home(identity, home=home)

        def retire_empty_socket_namespace():
            # This exact random namespace was absent before this fixture started.
            # Never remove a socket, a symlink, or a nonempty directory.
            import stat

            assert all(not runtime.darwin_service._launchd_job_present(label) for label in labels)
            parent = resources.socket_path.parent
            if os.path.lexists(parent):
                info = parent.lstat()
                assert stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
                assert not list(parent.iterdir())
                parent.rmdir()
            assert not os.path.lexists(parent)

        if activate:
            # ServiceManagement uses the real user's home. Only this newly
            # allocated instance may be registered or removed.
            assert not os.path.lexists(fixture_root.parent)

            def cleanup():
                if fixture_root.exists():
                    if (fixture_root / APP_NAME).is_dir():
                        for component in connectors:
                            if runtime.darwin_service._launchd_job_present(
                                identity.macos_label(component)
                            ):
                                runtime.stop_component(identity, component, home=home)
                        owned.stop_owned_pair(identity, home=home)
                    assert all(
                        not runtime.darwin_service._launchd_job_present(label) for label in labels
                    )
                    retire_empty_socket_namespace()
                    shutil.rmtree(fixture_root.parent)
                assert _protected_launchd_snapshot() == baseline
                if scratch.exists():
                    shutil.rmtree(scratch)

            request.addfinalizer(cleanup)
        archive = scratch / "old.tar"
        subprocess.run(
            [
                "git",
                "-C",
                str(source.parent),
                "archive",
                "--format=tar",
                "--output",
                str(archive),
                f"{release}:macos",
            ],
            check=True,
            capture_output=True,
            timeout=90,
        )
        old_source = scratch / "old-source"
        _extract_archive(archive, old_source)
        archive.unlink()
        subprocess.run(
            [
                "bash",
                str(old_source / "native/macos/service_manager/build.sh"),
                str(scratch / "native-build"),
            ],
            check=True,
            capture_output=True,
            timeout=180,
        )
        template = scratch / "native-build" / APP_NAME
        aliases = ("alpha", "beta")
        roots = tuple((alias, scratch / alias) for alias in aliases)
        for _, path in roots:
            path.mkdir(mode=0o700)
        config = scratch / "serverfs.toml"
        if pair_update or v1:
            # Supported native quiescence path: local SDK policy only,
            # no Repo Ops, Codex, ACP, fake runtime or submitted tasks.
            header = (
                "[agent]\nenabled = true\n[agent.claude]\nenabled = true\n"
                "[agent.qoder]\nenabled = true\n"
            )
            workdir_policy = (
                "read_only = false\nagent_mode = 'workspace-write'\n"
                "agent_runtimes = ['claude', 'qoder']\n"
            )
        elif activate:
            header = ""
            workdir_policy = "read_only = true\nrepo_ops_enabled = true\n"
        else:
            header = "[agent]\nenabled = true\n[agent.codex]\nenabled = true\n"
            workdir_policy = (
                "read_only = false\nagent_mode = 'workspace-write'\nagent_runtimes = ['codex']\n"
            )
        config.write_text(
            header
            + "".join(
                f"[[workdirs]]\nalias = '{alias}'\npath = '{path}'\n" + workdir_policy
                for alias, path in roots
            ),
            encoding="utf-8",
        )
        port = _port()
        env = scratch / "http.env"
        env.write_text(
            f"SERVERFS_HTTP_API_KEY={secrets.token_hex(20)}\n"
            f"SERVERFS_HTTP_ALLOWED_HOSTS=fixture.invalid,127.0.0.1:{port}\n",
            encoding="utf-8",
        )
        env.chmod(0o600)
        connector_inputs = {}
        if combined:
            # Local executable only: validates no external provider or route.
            for name in ("cloudflared", "tunnel-client"):
                binary = scratch / name
                binary.write_text("#!/bin/sh\nexec /bin/sleep 1800\n")
                binary.chmod(0o700)
                connector_inputs[name] = binary
            token = env.read_text().splitlines()[0].split("=", 1)[1]
            for name, raw in (
                ("cloudflare.token", secrets.token_hex(24).encode()),
                ("control.key", secrets.token_hex(24).encode()),
                ("bearer.key", f"Bearer {token}".encode()),
            ):
                private = scratch / name
                private.write_bytes(raw)
                private.chmod(0o600)
                connector_inputs[name] = private
        default_root = scratch / "default"
        default_root.mkdir(mode=0o700)
        default = scratch / "default-bridge.json"
        default.write_text(
            json.dumps(
                {
                    "lease_key": "alias",
                    "workdirs": [
                        {"alias": "default", "host_path": str(default_root), "read_only": False}
                    ],
                }
            )
        )
        default.chmod(0o600)
        if activate:
            from serverfs_mcp.darwin_bridge_policy import bridge_config_path

            default = bridge_config_path()
        stage = """
import sys
from pathlib import Path
from serverfs_mcp import darwin_instance_owned_runtime as old
from serverfs_mcp.instance_identity import InstanceIdentity
released, bridge, config, env, port, app, python, home, default, protocol = sys.argv[1:]
assert Path(old.__file__).is_relative_to(Path(released))
result = old.stage_owned_core_bridge(
    InstanceIdentity(bridge, "owned", bridge), Path(config), Path(env), int(port),
    "fixture.invalid", Path(app), Path(python), agent_protocol=protocol,
    home=Path(home), default_bridge_config=Path(default),
)
assert result["state"] == "staged-not-registered"
"""
        stage_env = {
            "HOME": str(home),
            "PATH": os.defpath,
            "PYTHONPATH": released,
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                stage,
                released,
                bridge_id,
                str(config),
                str(env),
                str(port),
                str(template),
                str(bridge_python),
                str(home),
                str(default),
                "v1" if v1 else "v2",
            ],
            cwd=scratch,
            env=stage_env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert result.returncode == 0, "released Owned native staging failed"
        if combined:
            stage_connectors = """
import sys
from pathlib import Path
from serverfs_mcp import darwin_instance_runtime as runtime
from serverfs_mcp.instance_identity import InstanceIdentity
released, bridge, inputs, home, default, tunnel = sys.argv[1:]
assert Path(runtime.__file__).is_relative_to(Path(released))
identity = InstanceIdentity(bridge, "owned", bridge)
inputs = Path(inputs)
kwargs = dict(home=Path(home), default_bridge_config=Path(default))
runtime.stage_cloudflare_connector(identity, inputs / "cloudflared",
                                   inputs / "cloudflare.token", **kwargs)
runtime.stage_openai_http_connector(identity, inputs / "tunnel-client", tunnel,
                                    inputs / "control.key", inputs / "bearer.key", **kwargs)
"""
            result = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-c",
                    stage_connectors,
                    released,
                    bridge_id,
                    str(scratch),
                    str(home),
                    str(default),
                    "tunnel_" + secrets.token_hex(16),
                ],
                cwd=scratch,
                env=stage_env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            assert result.returncode == 0, "released Owned connector staging failed"
            connector_bytes = {name: p.read_bytes() for name, p in connector_inputs.items()}
            print("LEGACY_OWNED_DUAL_CONNECTOR_STAGED=PASS", flush=True)
        root = instance_service_home(identity, home=home)
        bridge_home = resources.config_path.parent
        if activate:
            from serverfs_mcp.darwin_managed_lifecycle import (
                _legacy_socket_namespace,
                _retire_legacy_socket_namespace,
            )

            if switch_core:
                # The signed App pins this interpreter. Change only its
                # disposable installed package, never the App or launchd
                # registration identity. Run the old lifecycle in a separate
                # process while the old package is installed.
                import sysconfig

                prefix = Path(sys.prefix).resolve(strict=True)
                site = Path(sysconfig.get_path("purelib")).resolve(strict=True)
                assert prefix.parent.parent == source / "dist"
                assert prefix.parent.name.startswith("v028-worker-")
                assert prefix.name == "venv" and site.is_relative_to(prefix)
                candidate_wheel = Path(os.environ["SERVERFS_MIGRATION_CORE_WHEEL"]).resolve(
                    strict=True
                )
                assert candidate_wheel.is_relative_to(prefix.parent)
                released_wheel = next(
                    Path(os.environ["SERVERFS_LEGACY_DARWIN_WHEELS"]).glob("serverfs_mcp-*.whl")
                )
                assert (
                    hashlib.sha256(released_wheel.read_bytes()).hexdigest()
                    == (_HASHES[released_wheel.name])
                )
                uv = os.environ["SERVERFS_MIGRATION_UV"]

                def install_core(wheel):
                    subprocess.run(
                        [
                            uv,
                            "pip",
                            "install",
                            "--offline",
                            "--no-deps",
                            "--reinstall",
                            "--link-mode",
                            "copy",
                            "--python",
                            sys.executable,
                            str(wheel),
                        ],
                        capture_output=True,
                        check=True,
                        timeout=120,
                    )
                    with zipfile.ZipFile(wheel) as archive:
                        expected = {
                            n.removeprefix("serverfs_mcp/"): archive.read(n)
                            for n in archive.namelist()
                            if n.startswith("serverfs_mcp/") and not n.endswith("/")
                        }
                    actual = {
                        p.relative_to(site / "serverfs_mcp").as_posix(): p.read_bytes()
                        for p in (site / "serverfs_mcp").rglob("*")
                        if p.is_file() and p.suffix != ".pyc"
                    }
                    assert expected and actual == expected
                    subprocess.run(
                        [uv, "pip", "check", "--python", sys.executable],
                        capture_output=True,
                        check=True,
                        timeout=30,
                    )

                install_core(released_wheel)
                print("LEGACY_RELEASED_CORE_WHEEL_INSTALLED=PASS", flush=True)
                old_lifecycle = """
import json, sys
from pathlib import Path
from serverfs_mcp import darwin_instance_owned_lifecycle as old
from serverfs_mcp.instance_identity import InstanceIdentity
verb, bridge, config, port, home, default, site, combined, protocol = sys.argv[1:]
assert Path(old.__file__).resolve().is_relative_to(Path(site))
from serverfs_mcp import darwin_instance_runtime as runtime
connectors = ("cloudflare", "openai") if combined == "1" else ()
identity = InstanceIdentity(bridge, "owned", bridge)
if verb == "start":
    if protocol == "v1":
        # Released v1 Core native startup failed in the full-pair acceptance.
        # This separate scenario proves a genuinely released live Owner with
        # a staged, stopped released Core. Do not claim the old pair ran.
        started = old.start_owned_bridge(identity, Path(config), int(port), home=Path(home),
                                         default_bridge_config=Path(default))
        result = {"bridge_pid": started["pid"]}
        assert not runtime.darwin_service._launchd_job_present(identity.macos_label("core"))
    else:
        result = old.start_owned_pair(identity, Path(config), int(port), home=Path(home),
                                      default_bridge_config=Path(default))
    for component in connectors:
        observed = runtime.start_component(
            identity, component, home=Path(home), default_bridge_config=Path(default)
        )
        result[component + "_pid"] = observed["pid"]
    print(json.dumps(result))
else:
    for component in connectors:
        if runtime.darwin_service._launchd_job_present(identity.macos_label(component)):
            runtime.stop_component(identity, component, home=Path(home))
    old.stop_owned_pair(identity, home=Path(home))
"""

                def old_command(verb):
                    result = subprocess.run(
                        [
                            sys.executable,
                            "-I",
                            "-B",
                            "-c",
                            old_lifecycle,
                            verb,
                            bridge_id,
                            str(config),
                            str(port),
                            str(home),
                            str(default),
                            str(site),
                            "1" if combined else "0",
                            "v1" if v1 else "v2",
                        ],
                        cwd=scratch,
                        capture_output=True,
                        text=True,
                        timeout=120,
                    )
                    if result.returncode and verb == "start" and combined:
                        log = root / "logs/http-origin.stderr.log"
                        observed = log.read_text(errors="replace") if log.is_file() else ""
                        # Fixed diagnostic vocabulary only; no private paths or log contents.
                        checks = (
                            "owned Connector origin does not match Core",
                            "owned Connector executable is untrusted",
                            "owned Cloudflare argv mismatch",
                            "owned OpenAI identity mismatch",
                            "OpenAI credential metadata mismatch",
                            "owned OpenAI argv mismatch",
                            "named owned Core port is untrusted",
                            "named Core port is untrusted",
                            "symlink",
                        )
                        matches = [message for message in checks if message in observed]
                        print(
                            "LEGACY_OWNED_CONNECTOR_LAUNCHER_DIAGNOSTIC=" + repr(matches),
                            flush=True,
                        )
                    assert result.returncode == 0, "released Core native lifecycle failed"
                    return json.loads(result.stdout) if verb == "start" else None

                running_components = ("bridge",) if v1 else ("bridge", "core", *connectors)
                try:
                    old = old_command("start")
                    births = {
                        component: readiness.process_birth(old[f"{component}_pid"])
                        for component in running_components
                    }
                    assert all(births.values())
                    namespace = _legacy_socket_namespace(resources.socket_path.parent)
                    if v1:
                        print("LEGACY_RELEASED_V1_OWNER_WITH_STOPPED_CORE=PASS", flush=True)
                    else:
                        print("LEGACY_RELEASED_CORE_NATIVE_RUNNING=PASS", flush=True)
                finally:
                    old_command("stop")
                assert all(
                    not runtime.darwin_service._launchd_job_present(label) for label in labels
                )
                assert all(
                    readiness.process_birth(old[f"{component}_pid"]) != births[component]
                    for component in running_components
                )
                if combined:
                    print("LEGACY_OWNED_DUAL_CONNECTOR_STOPPED=PASS", flush=True)
                install_core(candidate_wheel)
                print("LEGACY_CORE_PINNED_RUNTIME_REPLACED=PASS", flush=True)
            else:
                old = owned.start_owned_pair(
                    identity, config, port, home=home, default_bridge_config=default
                )
                births = {
                    component: readiness.process_birth(old[f"{component}_pid"])
                    for component in ("bridge", "core")
                }
                assert all(births.values())
                namespace = _legacy_socket_namespace(resources.socket_path.parent)
                owned.stop_owned_pair(identity, home=home)
            assert all(
                readiness.process_birth(old[f"{component}_pid"]) != births[component]
                for component in (("bridge",) if v1 else ("bridge", "core"))
            )
            assert all(not runtime.darwin_service._launchd_job_present(label) for label in labels)
            _retire_legacy_socket_namespace(resources.socket_path.parent, namespace)
            assert not os.path.lexists(resources.socket_path.parent)
            print("LEGACY_NATIVE_SOCKET_NAMESPACE_RETIRED=PASS", flush=True)
            print("LEGACY_NATIVE_PAIR_STOPPED=PASS", flush=True)
        before = _snapshot(root)
        # A foreign target must be refused by the read-only inventory used
        # before Owner stop; it must not be overwritten by migration.
        target_policy = root / "serverfs.toml"
        assert not os.path.lexists(target_policy)
        target_policy.write_bytes(b"# foreign fixture policy\n")
        target_policy.chmod(0o600)
        conflict = _snapshot(root)
        with pytest.raises(ValueError, match="attachment inventory is unverified"):
            capture_stopped_legacy_darwin_attachments(bridge_id, mode="owned", home=home)
        assert _snapshot(root) == conflict
        target_policy.unlink()
        assert _snapshot(root) == before
        print("LEGACY_OWNED_TARGET_CONFLICT_REFUSED=PASS", flush=True)
        observed = capture_stopped_legacy_darwin_attachments(bridge_id, mode="owned", home=home)
        assert len(observed) == 1
        assert observed[0].core_id == bridge_id and observed[0].roots == roots
        assert {
            key
            for key, status in observed[0].registrations
            if status in {"not-registered", "not-found"}
        } == (
            {"agent-bridge", "http-origin", "cloudflare", "tunnel"}
            if combined
            else {"agent-bridge", "http-origin"}
        )
        assert _snapshot(root) == before
        print("LEGACY_OWNED_RELEASED_SIGNED_NATIVE_INVENTORY=PASS", flush=True)
        if v1:
            assert observed[0].binding is None
            assert not (root / "owned-bridge-v2-binding.json").exists()
            assert not (resources.state_dir / "core-grants.json").exists()
            old_manifest = (root / "services.json").read_bytes()
            old_environment = (root / "http-origin-environment.json").read_bytes()
            old_policy = resources.config_path.read_bytes()
            # The old released pair has exited. Upgrade the pinned Bridge
            # interpreter before staged v1 policy checks; never run legacy
            # binaries against the new managed configuration.
            wheel = Path(os.environ["SERVERFS_MIGRATION_BRIDGE_WHEEL"]).resolve(strict=True)
            uv = os.environ["SERVERFS_MIGRATION_UV"]
            site = Path(
                subprocess.check_output(
                    [
                        str(bridge_python),
                        "-I",
                        "-B",
                        "-c",
                        "import sysconfig; print(sysconfig.get_path('purelib'))",
                    ],
                    text=True,
                    timeout=30,
                ).strip()
            ).resolve(strict=True)
            assert site.is_relative_to(bridge_python.parent.parent)
            subprocess.run(
                [
                    uv,
                    "pip",
                    "install",
                    "--offline",
                    "--no-deps",
                    "--reinstall",
                    "--link-mode",
                    "copy",
                    "--python",
                    str(bridge_python),
                    str(wheel),
                ],
                check=True,
                capture_output=True,
                timeout=120,
            )
            with zipfile.ZipFile(wheel) as archive:
                expected = {
                    n.removeprefix("serverfs_agent_bridge/"): archive.read(n)
                    for n in archive.namelist()
                    if n.startswith("serverfs_agent_bridge/") and not n.endswith("/")
                }
                actual = {
                    p.relative_to(site / "serverfs_agent_bridge").as_posix(): p.read_bytes()
                    for p in (site / "serverfs_agent_bridge").rglob("*")
                    if p.is_file() and p.suffix != ".pyc"
                }
                assert expected and actual == expected
            subprocess.run(
                [uv, "pip", "check", "--python", str(bridge_python)],
                capture_output=True,
                check=True,
                timeout=30,
            )
            assert resources.config_path.read_bytes() == old_policy
            print("LEGACY_V1_PINNED_BRIDGE_RUNTIME_REPLACED=PASS", flush=True)
            from serverfs_mcp.darwin_managed_lifecycle import _require_managed_owned_v1_app

            # Retain the released native App and its registration identity.
            # The candidate runtime uses explicit managed v1 Core metadata
            # while preserving the old launcher's Bridge manifest ABI.
            old_app = root / APP_NAME
            old_app_bytes = _snapshot(old_app)
            _require_managed_owned_v1_app(identity, home=home)
            assert all(
                runtime.darwin_service._launchd_job_present(label) is False for label in labels
            )
            started = owned.start_owned_bridge(
                identity, config, port, home=home, default_bridge_config=default
            )
            assert _snapshot(old_app) == old_app_bytes
            print("LEGACY_V1_CANDIDATE_RUNTIME_OLD_APP=PASS", flush=True)
            birth = readiness.process_birth(started["pid"])
            assert birth is not None
            result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-m",
                    "serverfs_mcp.cli",
                    "migrate-v0270",
                    "--instance",
                    bridge_id,
                    "--owned-bridge",
                    "--publish-core-selectors",
                ],
                capture_output=True,
                text=True,
                timeout=180,
            )
            assert result.returncode == 0, "legacy v1 migration worker refused"
            migrated = json.loads(result.stdout)
            generation = migrated["generation"]
            assert migrated["phase"] == "blocked"
            assert readiness.process_birth(started["pid"]) != birth
            assert all(not runtime.darwin_service._launchd_job_present(label) for label in labels)
            from serverfs_mcp.managed_activation import read_record

            assert read_record(root).phase == read_record(resources.state_dir).phase == "blocked"
            assert read_record(root).transaction == generation
            assert (root / "services.v0270.json").read_bytes() == old_manifest
            assert (root / "http-origin-environment.json").read_bytes() == old_environment
            assert target_policy.read_bytes() == config.read_bytes()
            manifest = json.loads((root / "services.json").read_bytes())
            assert manifest["core"]["agent_protocol"] == "v1"
            assert "protocol_mode" not in manifest["services"]["agent-bridge"]
            assert _snapshot(old_app) == old_app_bytes
            assert not (root / "owned-bridge-v2-binding.json").exists()
            assert not (resources.state_dir / "core-grants.json").exists()
            print("LEGACY_V1_NATIVE_COORDINATOR_BLOCKED=PASS", flush=True)
            admitted = owned.start_owned_pair(
                identity, target_policy, port, home=home, default_bridge_config=default
            )
            assert admitted["activation_phase"] == "applied"
            assert read_record(root).phase == read_record(resources.state_dir).phase == "applied"
            from serverfs_mcp.native_config import load_native_config

            workdirs, _ = load_native_config(target_policy)
            auth = json.loads(old_environment)["SERVERFS_HTTP_API_KEY"]
            assert verify_owned_core(port, auth, workdirs)
            assert _protected_launchd_snapshot(frozenset(labels)) == baseline
            print("LEGACY_V1_MIGRATED_NATIVE_PAIR_APPLIED=PASS", flush=True)
            cleanup()
            print("LEGACY_OWNED_NATIVE_FIXTURE_CLEANUP=PASS", flush=True)
            return
        args = dict(
            bridge_id=bridge_id,
            mode="owned",
            cores=tuple(LegacyDarwinCore(row.core_id, row.roots) for row in observed),
            verified_old_scope=None,
            generation=secrets.token_hex(16),
        )
        with pytest.raises(ReconciliationError, match="ROOT_EVIDENCE_REQUIRED"):
            capture_legacy_darwin_candidate(bridge_home, **args)
        assert _snapshot(root) == before
        print("LEGACY_OWNED_MISSING_HISTORY_REFUSED=PASS", flush=True)
        for script, payload in (
            (
                _HISTORY_SCRIPT,
                {
                    "state": str(resources.state_dir),
                    "rows": [[bridge_id, alias, str(path), "terminal"] for alias, path in roots],
                },
            ),
            (_LEASE_SCRIPT, {"path": str(resources.lock_dir), "aliases": aliases, "shared": False}),
        ):
            result = subprocess.run(
                [str(bridge_python), "-B", "-c", script, released],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                timeout=30,
                cwd=scratch,
                env=stage_env,
            )
            assert result.returncode == 0, "released history/lease fixture failed"
        protected = _snapshot(root)
        original = json.loads(protected["owned-bridge-v2-binding.json"])
        with hold_existing_owner_leases(resources.lock_dir, aliases):
            assert (
                capture_stopped_legacy_darwin_attachments(
                    bridge_id,
                    mode="owned",
                    home=home,
                )
                == observed
            )
            candidate = capture_legacy_darwin_candidate(bridge_home, **args)
            assert capture_legacy_darwin_candidate(bridge_home, **args) == candidate
            assert (
                capture_stopped_legacy_darwin_attachments(
                    bridge_id,
                    mode="owned",
                    home=home,
                )
                == observed
            )
            assert len(candidate.grants.grants) == len(aliases)
            assert len(candidate.bindings) == 1
            core_id, binding = candidate.bindings[0]
            assert core_id == bridge_id
            assert binding == {**original, "schema_version": 3, "generation": args["generation"]}
            assert _snapshot(root) == protected
        assert _snapshot(root) == protected
        print("LEGACY_OWNED_HISTORY_LEASE_BOUND_CANDIDATE=PASS", flush=True)
        stage = _assert_private_migration_stage(bridge_home, args)
        assert (
            capture_stopped_legacy_darwin_attachments(
                bridge_id,
                mode="owned",
                home=home,
            )
            == observed
        )
        print("LEGACY_OWNED_SIGNED_NATIVE_PRIVATE_STAGE=PASS", flush=True)

        from serverfs_mcp.darwin_file_core_migration import (
            publish_blocked_legacy_owned_core,
            stage_blocked_legacy_owned_core,
            stage_legacy_owned_core_candidate,
        )
        from serverfs_mcp.managed_activation import (
            ActivationError,
            read_record,
            require_activation,
        )

        old_manifest = (root / "services.json").read_bytes()
        old_environment = (root / "http-origin-environment.json").read_bytes()
        new, core_policy, core_gate = stage_legacy_owned_core_candidate(
            identity, observed[0], generation=args["generation"], home=home
        )
        assert core_policy.snapshot.raw == config.read_bytes()
        assert new["core"]["policy_mode"] == "managed-owned"
        assert new["core"]["config"] == str(root / "serverfs.toml")
        assert (
            new["services"]["agent-bridge"]
            == (json.loads(old_manifest)["services"]["agent-bridge"])
        )
        assert (
            new["services"]["http-origin"]["executable"]
            == (json.loads(old_manifest)["services"]["http-origin"]["executable"])
        )
        if combined:
            for key in ("cloudflare", "tunnel"):
                assert new["services"][key] == {
                    **json.loads(old_manifest)["services"][key],
                    "working_directory": str(root),
                }
        assert core_gate.phase == "blocked" and core_gate.transaction == args["generation"]
        assert (root / "services.json").read_bytes() == old_manifest
        assert (root / "http-origin-environment.json").read_bytes() == old_environment
        assert not (root / "activation.json").exists()
        prepared_core = stage / "prepared/bindings" / bridge_id
        backup_core = stage / "backup/bindings" / bridge_id
        print("LEGACY_OWNED_CORE_CANDIDATE_STAGED=PASS", flush=True)

        def verify_inhibited():
            # This fixture was staged and never registered, not an old
            # running provider stop witness. All status queries are native.
            require_legacy_darwin_attachments_inhibited(
                bridge_id, mode="owned", expected=observed, home=home
            )

        backup = _snapshot(stage / "backup")
        prepared = _snapshot(stage / "prepared")
        with hold_activation(resources.state_dir):
            publish_blocked_legacy_darwin_migration(
                bridge_home, **args, verify_inhibited=verify_inhibited
            )
            verify_inhibited()
            with pytest.raises(ValueError, match="not authorized"):
                owner_admission(resources.state_dir, args["generation"])
            plan = (new, core_policy, core_gate)
            kwargs = dict(
                generation=args["generation"], home=home, verify_inhibited=verify_inhibited
            )
            with pytest.raises(ActivationError, match="fence differs"):
                stage_blocked_legacy_owned_core(identity, observed[0], plan, **kwargs)
            with hold_activation(root) as write:
                stage_blocked_legacy_owned_core(identity, observed[0], plan, **kwargs)
                with pytest.raises(ActivationError, match="already exists"):
                    stage_blocked_legacy_owned_core(identity, observed[0], plan, **kwargs)
                selector = prepared_core / "services.json"
                sealed = selector.read_bytes()
                selector.write_bytes(sealed + b"\n")
                publication = dict(
                    generation=args["generation"],
                    home=home,
                    write=write,
                    verify_owner_stopped=lambda: None,
                )
                with pytest.raises(ActivationError, match="sealed legacy Core"):
                    publish_blocked_legacy_owned_core(identity, observed[0], plan, **publication)
                assert (root / "services.json").read_bytes() == old_manifest
                assert not (root / "activation.json").exists()
                selector.write_bytes(sealed)
                publish_blocked_legacy_owned_core(identity, observed[0], plan, **publication)
                assert read_record(root) == core_gate
                with pytest.raises(ActivationError, match="not authorized"):
                    require_activation(root, core_gate.revision)
                print("LEGACY_OWNED_CORE_SELECTOR_BLOCKED=PASS", flush=True)
            assert read_record(prepared_core) == core_gate
            with pytest.raises(ActivationError, match="not authorized"):
                require_activation(prepared_core, core_gate.revision)
        assert all((stage / "backup" / name).read_bytes() == raw for name, raw in backup.items())
        assert all(
            (stage / "prepared" / name).read_bytes() == raw for name, raw in prepared.items()
        )
        assert (backup_core / "services.json").read_bytes() == old_manifest
        assert (backup_core / "http-origin-environment.json").read_bytes() == old_environment
        assert (prepared_core / "serverfs.toml").read_bytes() == core_policy.snapshot.raw
        assert json.loads((prepared_core / "services.json").read_bytes()) == new
        assert (root / "services.json").read_bytes() == (
            prepared_core / "services.json"
        ).read_bytes()
        assert (root / "services.v0270.json").read_bytes() == old_manifest
        assert read_record(root) == core_gate
        print("LEGACY_OWNED_CORE_BOUND_TO_BLOCKED_OWNER_STAGE=PASS", flush=True)
        assert (root / "owned-bridge-v2-binding.json").read_bytes() == (
            stage / "prepared/bindings" / bridge_id / "owned-bridge-v2-binding.json"
        ).read_bytes()
        print("LEGACY_OWNED_SIGNED_OFFLINE_BLOCKED_PUBLICATION=PASS", flush=True)
        assert not os.path.lexists(resources.socket_path.parent)
        assert all(runtime.darwin_service._launchd_job_present(label) is False for label in labels)
        if activate:
            wheel = Path(os.environ["SERVERFS_MIGRATION_BRIDGE_WHEEL"]).resolve(strict=True)
            uv = os.environ["SERVERFS_MIGRATION_UV"]
            selected = subprocess.run(
                [
                    str(bridge_python),
                    "-I",
                    "-B",
                    "-c",
                    "import sysconfig; print(sysconfig.get_path('purelib'))",
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            ).stdout.strip()
            site = Path(selected).resolve(strict=True)
            assert site.is_relative_to(bridge_python.parent.parent)
            subprocess.run(
                [
                    uv,
                    "pip",
                    "install",
                    "--offline",
                    "--no-deps",
                    "--reinstall",
                    "--link-mode",
                    "copy",
                    "--python",
                    str(bridge_python),
                    str(wheel),
                ],
                check=True,
                capture_output=True,
                timeout=120,
            )
            with zipfile.ZipFile(wheel) as archive:
                names = [
                    n
                    for n in archive.namelist()
                    if n.startswith("serverfs_agent_bridge/") and not n.endswith("/")
                ]
                assert names and all((site / n).read_bytes() == archive.read(n) for n in names)
            assert read_record(root) == core_gate
            print("LEGACY_BRIDGE_PINNED_RUNTIME_REPLACED=PASS", flush=True)
            admitted = owned.start_owned_pair(
                identity, target_policy, port, home=home, default_bridge_config=default
            )
            assert admitted["activation_phase"] == "applied"
            assert admitted["effective_revision"] == core_gate.revision
            assert read_record(root).phase == read_record(resources.state_dir).phase == "applied"
            assert read_record(root).transaction == args["generation"]
            assert json.loads((root / "owned-bridge-v2-binding.json").read_bytes()) == binding
            auth = json.loads(old_environment)["SERVERFS_HTTP_API_KEY"]
            assert verify_owned_core(port, auth, core_policy.workdirs)
            assert _protected_launchd_snapshot(frozenset(labels)) == baseline
            print("LEGACY_MIGRATED_NATIVE_PAIR_APPLIED=PASS", flush=True)
            if combined:
                from serverfs_mcp.darwin_managed_lifecycle import restart_managed_owned_core

                def connector_identities():
                    result = {}
                    for component in connectors:
                        label = identity.macos_label(component)
                        pid = runtime.darwin_service._launchd_job_pid(label)
                        birth = readiness.process_birth(pid) if pid is not None else None
                        assert pid is not None and birth is not None
                        result[component] = (pid, birth)
                    return result

                assert all(
                    not runtime.darwin_service._launchd_job_present(identity.macos_label(component))
                    for component in connectors
                )
                for component in connectors:
                    runtime.start_component(
                        identity, component, home=home, default_bridge_config=default
                    )
                before_connectors = connector_identities()
                before_owner = runtime.darwin_service._launchd_job_pid(
                    identity.macos_label("bridge")
                )
                before_core = runtime.darwin_service._launchd_job_pid(identity.macos_label("core"))
                manifest_bytes = (root / "services.json").read_bytes()
                app_bytes = _snapshot(root / APP_NAME)
                target_policy.write_bytes(
                    target_policy.read_bytes() + b"\ndescription = 'migrated connector metadata'\n"
                )
                report = restart_managed_owned_core(
                    identity, home=home, default_bridge_config=default
                )
                assert report["configuration_state"] == "applied"
                assert not report["owner_restarted"]
                assert runtime.darwin_service._launchd_job_pid(identity.macos_label("bridge")) == (
                    before_owner
                )
                assert runtime.darwin_service._launchd_job_pid(identity.macos_label("core")) != (
                    before_core
                )
                assert connector_identities() == before_connectors
                assert (root / "services.json").read_bytes() == manifest_bytes
                assert _snapshot(root / APP_NAME) == app_bytes
                assert {name: p.read_bytes() for name, p in connector_inputs.items()} == (
                    connector_bytes
                )
                assert verify_owned_core(port, auth, core_policy.workdirs)
                assert _protected_launchd_snapshot(frozenset(labels)) == baseline
                print("LEGACY_OWNED_DUAL_CONNECTOR_RESTART_ISOLATION=PASS", flush=True)
                if pair_update:
                    from serverfs_mcp.native_config import parse_managed_config

                    old_gate = read_record(resources.state_dir)
                    old_binding = json.loads((root / "owned-bridge-v2-binding.json").read_bytes())
                    owner_installation = resources.config_path.parent / "owner-installation.json"
                    install_bytes = owner_installation.read_bytes()
                    before_pair = {
                        key: runtime.darwin_service._launchd_job_pid(identity.macos_label(key))
                        for key in ("core", "bridge")
                    }
                    raw = target_policy.read_bytes()
                    assert raw.count(b"['claude', 'qoder']") == len(aliases)
                    target_policy.write_bytes(raw.replace(b"['claude', 'qoder']", b"['claude']"))
                    narrowed, _ = parse_managed_config(target_policy.read_bytes())
                    report = restart_managed_owned_core(
                        identity, home=home, default_bridge_config=default
                    )
                    assert report["owner_restarted"] and report["configuration_state"] == "applied"
                    assert (
                        read_record(resources.state_dir).phase
                        == read_record(root).phase
                        == "applied"
                    )
                    assert read_record(resources.state_dir).revision != old_gate.revision
                    current = json.loads((root / "owned-bridge-v2-binding.json").read_bytes())
                    assert current["generation"] != old_binding["generation"]
                    assert [
                        (v["alias"], v["key_id"], v["secret_hex"]) for v in current["workdirs"]
                    ] == [
                        (v["alias"], v["key_id"], v["secret_hex"]) for v in old_binding["workdirs"]
                    ]
                    assert owner_installation.read_bytes() == install_bytes
                    assert all(
                        runtime.darwin_service._launchd_job_pid(identity.macos_label(key))
                        not in {None, before_pair[key]}
                        for key in before_pair
                    )
                    assert connector_identities() == before_connectors
                    assert (root / "services.json").read_bytes() == manifest_bytes
                    assert _snapshot(root / APP_NAME) == app_bytes
                    assert {name: p.read_bytes() for name, p in connector_inputs.items()} == (
                        connector_bytes
                    )
                    assert verify_owned_core(port, auth, narrowed)
                    assert _protected_launchd_snapshot(frozenset(labels)) == baseline
                    print("LEGACY_OWNED_DUAL_CONNECTOR_PAIR_RESTART_ISOLATION=PASS", flush=True)
            cleanup()
    assert not scratch.exists()
    assert _protected_launchd_snapshot() == baseline
    print("LEGACY_OWNED_NATIVE_FIXTURE_CLEANUP=PASS", flush=True)


# The old Shared installation is manually provisioned, not a named Owned
# service. Prepare its exact binding inputs before staging the Cores, and
# provision the canonical owner only after their create-only collision checks.
_SHARED_NATIVE_PREPARE = """
import json, os, secrets, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from serverfs_agent_bridge import render_config
from serverfs_agent_bridge.config import BridgeConfig
from serverfs_agent_bridge.core_grants import core_workdir_policy_digest
assert Path(render_config.__file__).is_relative_to(Path(sys.argv[1]))
args = json.load(sys.stdin)
root = Path(args["root"])
config = render_config.build_policy_document(args["policy"])
config.update(protocol_mode="v2", bridge_id=args["bridge_id"],
              socket_path=args["socket"], state_dir=str(root / "state"),
              lock_dir=str(root / "locks"), allowed_peer_uid=os.getuid())
path = Path(args["inputs"]) / "owner.json"
path.write_text(json.dumps(config))
path.chmod(0o600)
policy = BridgeConfig.load(path)
grants = []
for core in args["cores"]:
    key, secret = "key-" + secrets.token_hex(10), secrets.token_hex(32)
    entries = [{"alias": a, "path": p,
                "policy_revision": core_workdir_policy_digest(policy.policies.get(a))}
               for a, p in core["roots"]]
    binding = dict(schema_version=1 if len(entries) == 1 else 2,
                   core_id=core["core_id"], bridge_id=args["bridge_id"],
                   key_id=key, secret_hex=secret,
                   bridge_config_path=str(root / "bridge.json"),
                   socket_path=args["socket"])
    if len(entries) == 1:
        e = entries[0]
        binding.update(workdir_alias=e["alias"], workdir_path=e["path"],
                       policy_revision=e["policy_revision"])
    else:
        binding["workdirs"] = entries
    grants.append(dict(core_id=core["core_id"], key_id=key, secret_hex=secret,
                       methods=core["methods"], workdirs=[
                           dict(alias=e["alias"], policy_sha256=e["policy_revision"])
                           for e in entries]))
    path = Path(args["inputs"]) / (core["core_id"] + ".json")
    path.write_text(json.dumps(binding))
    path.chmod(0o600)
path = Path(args["inputs"]) / "grants.json"
path.write_text(json.dumps(dict(schema_version=1, bridge_id=args["bridge_id"], grants=grants)))
path.chmod(0o600)
"""

_SHARED_NATIVE_PROVISION = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from serverfs_agent_bridge import core_grants_private
from serverfs_agent_bridge.config import BridgeConfig
from serverfs_agent_bridge.store import TaskStore
assert Path(core_grants_private.__file__).is_relative_to(Path(sys.argv[1]))
args = json.load(sys.stdin)
root, inputs = Path(args["root"]), Path(args["inputs"])
path = root / "bridge.json"
path.write_bytes((inputs / "owner.json").read_bytes())
path.chmod(0o600)
config = BridgeConfig.load(path)
core_grants_private.provision_private_core_grants(
    store=TaskStore(root / "state"), bridge_id=args["bridge_id"], policies=config.policies,
    document=json.loads((inputs / "grants.json").read_text()),
)
"""


@pytest.mark.skipif(
    os.environ.get("SERVERFS_ENABLE_LEGACY_INVENTORY_LIVE_TEST") != "1",
    reason="explicit native signed Shared installation inventory opt-in",
)
def test_released_shared_native_inventory_and_candidate(released, monkeypatch, request):
    """Two independently staged signed Cores and actual legacy manual owner grants."""
    import secrets
    import tempfile

    from serverfs_mcp import darwin_instance_runtime as runtime
    from serverfs_mcp.darwin_instance_bridge_identity import named_owned_bridge_resources
    from serverfs_mcp.darwin_instances import APP_NAME, instance_service_home
    from serverfs_mcp.darwin_legacy_bridge_inventory import (
        capture_stopped_legacy_darwin_attachments,
    )
    from serverfs_mcp.instance_identity import InstanceIdentity
    from test_darwin_legacy_bridge_inventory import _build_released_shared_fixture
    from test_darwin_v0250_shared_smappservice_live_macos import _protected_launchd_snapshot
    from test_darwin_v0250_shared_two_core_http_macos import _port

    from serverfs_agent_bridge.leases import hold_existing_owner_leases

    activate_shared = os.environ.get("SERVERFS_MIGRATION_SHARED_ACTIVATION") == "1"
    source = Path(__file__).resolve().parents[2]
    bridge_python = source / "agent_bridge/.venv/bin/python"
    suffix = secrets.token_hex(5)
    bridge_id = f"lgi-js-{suffix}"
    ids = tuple(InstanceIdentity(f"lgi-{x}-{suffix}", "shared", bridge_id) for x in "ab")
    owner = InstanceIdentity(bridge_id, "owned", bridge_id)
    labels = {i.macos_label("core") for i in ids} | {owner.macos_label("bridge")}
    baseline = _protected_launchd_snapshot()
    assert not labels.intersection(baseline)
    assert all(runtime.darwin_service._launchd_job_present(label) is False for label in labels)

    with tempfile.TemporaryDirectory(
        prefix="shared-inventory-", dir="/tmp", delete=not activate_shared
    ) as value:
        scratch = Path(value).resolve(strict=True)
        home = Path.home() if activate_shared else scratch / "home"
        base = home / "Library/Application Support/ServerFS"
        if not activate_shared:
            base.mkdir(parents=True, mode=0o700)
            for path in (home, home / "Library", base.parent, base):
                path.chmod(0o700)
            (home / ".codex").mkdir(mode=0o700)
        fixture_roots = {i.instance_id: instance_service_home(i, home=home) for i in (*ids, owner)}
        assert all(not os.path.lexists(p.parent) for p in fixture_roots.values())

        def fixture_snapshot():
            result = {}
            for fixture in fixture_roots.values():
                if fixture.parent.exists():
                    result.update(
                        {
                            str(Path(fixture.parent.name) / name): raw
                            for name, raw in _snapshot(fixture.parent).items()
                        }
                    )
            return result

        resources = named_owned_bridge_resources(owner, home=home)
        assert not os.path.lexists(resources.socket_path.parent)
        if activate_shared:
            import shutil
            import stat

            from serverfs_mcp.darwin_managed_lifecycle import _stop_verified

            def cleanup():
                for i in ids:
                    if (fixture_roots[i.instance_id] / APP_NAME).is_dir():
                        _stop_verified(i, home=home)
                if (fixture_roots[bridge_id] / APP_NAME).is_dir():
                    pid = runtime.darwin_service._launchd_job_pid(owner.macos_label("bridge"))
                    if runtime._manager(owner, "status", "agent-bridge") not in {
                        "not-registered",
                        "not-found",
                    }:
                        runtime._manager(owner, "unregister", "agent-bridge")
                    runtime._wait_component_stopped(owner, "bridge", timeout=20)
                    if pid is not None:
                        runtime.darwin_service._wait_process_exit(pid, description="fixture Owner")
                assert all(
                    runtime.darwin_service._launchd_job_present(label) is False for label in labels
                )
                parent = resources.socket_path.parent
                if os.path.lexists(parent):
                    info = parent.lstat()
                    assert stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
                    assert not list(parent.iterdir())
                    parent.rmdir()
                assert _protected_launchd_snapshot() == baseline
                for fixture in fixture_roots.values():
                    if os.path.lexists(fixture.parent):
                        assert fixture.parent.parent == base / "instances"
                        assert fixture.parent.is_dir() and not fixture.parent.is_symlink()
                        shutil.rmtree(fixture.parent)
                if scratch.exists():
                    shutil.rmtree(scratch)

            request.addfinalizer(cleanup)
        # Keep the build cache in the real user's environment, then isolate all
        # old policy, history and candidate reads in a private fixture HOME.
        python, template = _build_released_shared_fixture(scratch, source)
        if not activate_shared:
            monkeypatch.setenv("HOME", str(home))
        inputs = scratch / "inputs"
        inputs.mkdir(mode=0o700)
        roots = tuple((alias, scratch / alias) for alias in ("alpha", "beta", "gamma"))
        for _, path in roots:
            path.mkdir(mode=0o700)
        expected = dict(zip((i.instance_id for i in ids), (roots[:1], roots[1:]), strict=True))
        staged_inspection = os.environ.get("SERVERFS_MIGRATION_SHARED_STAGED_INSPECTION") == "1"
        provider = "claude" if staged_inspection else "codex"
        header = f"[agent]\nenabled = true\n[agent.{provider}]\nenabled = true\n"
        if staged_inspection:
            header += f"claude_bin = '{scratch / 'not-a-provider'}'\nuse_proxy = false\n"
        methods = {
            ids[0].instance_id: frozenset({"bridge.ping", "runtime.list"}),
            ids[1].instance_id: frozenset({"bridge.ping", "task.get", "task.list"}),
        }
        root = resources.config_path.parent
        payload = dict(
            root=str(root),
            inputs=str(inputs),
            bridge_id=bridge_id,
            socket=str(resources.socket_path),
            policy={
                "runtimes": {
                    "codex": {"enabled": True, "codex_bin": "codex", "use_proxy": False},
                },
                "workdirs": [
                    dict(
                        alias=alias,
                        host_path=str(path),
                        read_only=False,
                        agent_mode="workspace-write",
                        agent_runtimes=["codex"],
                    )
                    for alias, path in roots
                ],
            },
            cores=[
                dict(
                    core_id=i.instance_id,
                    roots=[(a, str(p)) for a, p in expected[i.instance_id]],
                    methods=sorted(methods[i.instance_id]),
                )
                for i in ids
            ],
        )

        def released_bridge(script, document):
            result = subprocess.run(
                [str(bridge_python), "-B", "-c", script, released],
                input=json.dumps(document),
                capture_output=True,
                text=True,
                timeout=40,
                cwd=scratch,
                env={
                    "HOME": str(home),
                    "PATH": os.defpath,
                    "PYTHONPATH": released,
                    "PYTHONDONTWRITEBYTECODE": "1",
                },
            )
            assert result.returncode == 0, "released Shared fixture operation refused"

        selectors = os.environ.get("SERVERFS_MIGRATION_SHARED_SELECTORS") == "1"
        if selectors:
            from serverfs_mcp.agent_lifecycle import render_request_from_config
            from serverfs_mcp.native_config import load_native_config

            # The original administrator input, not derived from grants.
            owner_toml = inputs / "owner.toml"
            owner_toml.write_text(
                header
                + "".join(
                    f"[[workdirs]]\nalias = '{alias}'\npath = '{path}'\n"
                    "read_only = false\nagent_mode = 'workspace-write'\n"
                    f"agent_runtimes = ['{provider}']\n"
                    for alias, path in roots
                )
            )
            payload["policy"] = render_request_from_config(*load_native_config(owner_toml))
        released_bridge(_SHARED_NATIVE_PREPARE, payload)
        assert not root.exists()
        stage = """
import sys
from pathlib import Path
from serverfs_mcp.darwin_instance_shared_staging import stage_shared_core
from serverfs_mcp.instance_identity import InstanceIdentity
core, owner, config, env, binding, port, app, python, home = sys.argv[1:]
result = stage_shared_core(InstanceIdentity(core, "shared", owner), Path(config),
                           Path(env), Path(binding), int(port), "fixture.invalid",
                           Path(app), Path(python), home=Path(home))
assert result["state"] == "staged-not-registered"
"""
        ports = set()
        for i in ids:
            config = inputs / f"{i.instance_id}.toml"
            config.write_text(
                header
                + "".join(
                    f"[[workdirs]]\nalias = '{alias}'\npath = '{path}'\n"
                    "read_only = false\nagent_mode = 'workspace-write'\n"
                    f"agent_runtimes = ['{provider}']\n"
                    for alias, path in expected[i.instance_id]
                ),
                encoding="utf-8",
            )
            port = _port()
            while port in ports:
                port = _port()
            ports.add(port)
            env = inputs / f"{i.instance_id}.env"
            env.write_text(
                f"SERVERFS_HTTP_API_KEY={secrets.token_hex(20)}\n"
                f"SERVERFS_HTTP_ALLOWED_HOSTS=fixture.invalid,127.0.0.1:{port}\n",
                encoding="utf-8",
            )
            env.chmod(0o600)
            binding = inputs / f"{i.instance_id}.json"
            subprocess.run(
                [
                    str(python),
                    "-I",
                    "-B",
                    "-c",
                    stage,
                    i.instance_id,
                    bridge_id,
                    str(config),
                    str(env),
                    str(binding),
                    str(port),
                    str(template),
                    str(python),
                    str(home),
                ],
                check=True,
                capture_output=True,
                timeout=120,
            )
            installed = instance_service_home(i, home=home) / "shared-bridge-binding.json"
            assert installed.read_bytes() == binding.read_bytes()
        assert not root.exists()
        owner_home = instance_service_home(owner, home=home)
        root.mkdir(parents=True, mode=0o700)
        for path in (owner_home.parent, owner_home, owner_home / "data", root):
            path.chmod(0o700)
        for name in ("state", "locks"):
            (root / name).mkdir(mode=0o700)
        released_bridge(_SHARED_NATIVE_PROVISION, payload)
        instances = base / "instances"
        before = fixture_snapshot()
        observed = capture_stopped_legacy_darwin_attachments(bridge_id, mode="shared", home=home)
        assert {row.core_id: row.roots for row in observed} == expected
        assert all(
            row.registrations == (("http-origin", "not-registered"),)
            or row.registrations == (("http-origin", "not-found"),)
            for row in observed
        )
        print("LEGACY_SHARED_RELEASED_SIGNED_NATIVE_INVENTORY=PASS", flush=True)

        cores = tuple(
            LegacyDarwinCore(row.core_id, row.roots, methods[row.core_id]) for row in observed
        )
        args = dict(
            bridge_id=bridge_id,
            mode="shared",
            cores=cores,
            verified_old_scope=None,
            generation=secrets.token_hex(16),
        )
        with pytest.raises(ReconciliationError, match="OWNER_AUTH_REQUIRED"):
            capture_legacy_darwin_candidate(root, **{**args, "cores": cores[:1]})
        wrong = replace(cores[0], shared_methods=frozenset({"bridge.ping"}))
        with pytest.raises(ReconciliationError, match="OWNER_AUTH_REQUIRED"):
            capture_legacy_darwin_candidate(root, **{**args, "cores": (wrong, *cores[1:])})
        with pytest.raises(ReconciliationError, match="ROOT_EVIDENCE_REQUIRED"):
            capture_legacy_darwin_candidate(root, **args)
        assert fixture_snapshot() == before
        print("LEGACY_SHARED_INCOMPLETE_OR_UNAUTHORIZED_CANDIDATE_REFUSED=PASS", flush=True)

        aliases = tuple(alias for alias, _ in roots)
        released_bridge(
            _HISTORY_SCRIPT,
            {
                "state": str(resources.state_dir),
                "rows": [
                    [c.core_id, alias, str(path), "terminal"]
                    for c in cores
                    for alias, path in c.roots
                ],
            },
        )
        released_bridge(
            _LEASE_SCRIPT, {"path": str(resources.lock_dir), "aliases": aliases, "shared": False}
        )
        if os.environ.get("SERVERFS_MIGRATION_SHARED_NATIVE_STOP") == "1":
            # Exercise the actual released manual Owner, not a managed
            # registration or a production process-discovery mechanism.
            import asyncio
            import time

            from serverfs_mcp.core_bridge_client_v2 import CoreBridgeClientV2
            from serverfs_mcp.darwin_managed_lifecycle import (
                _legacy_socket_namespace,
                _retire_legacy_socket_namespace,
            )
            from serverfs_mcp.darwin_managed_readiness import process_birth
            from serverfs_mcp.darwin_shared_bridge_readiness import probe_shared_v2_bridge

            old_python = Path(os.environ["SERVERFS_MIGRATION_BRIDGE_PYTHON"])
            assert old_python.is_file() and old_python != bridge_python
            clients = []
            for identity in ids:
                binding = json.loads((inputs / f"{identity.instance_id}.json").read_bytes())
                entries = binding.get("workdirs") or [
                    {
                        "alias": binding["workdir_alias"],
                        "policy_revision": binding["policy_revision"],
                    }
                ]
                for entry in entries:
                    clients.append(
                        CoreBridgeClientV2(
                            resources.socket_path,
                            bridge_id=bridge_id,
                            core_id=identity.instance_id,
                            key_id=binding["key_id"],
                            secret=bytes.fromhex(binding["secret_hex"]),
                            workdir_alias=entry["alias"],
                            policy_revision=entry["policy_revision"],
                            timeout_seconds=1,
                        )
                    )
            assert len(clients) == len(aliases)
            assert not os.path.lexists(resources.socket_path.parent)
            process = subprocess.Popen(
                [
                    str(old_python),
                    "-I",
                    "-B",
                    "-m",
                    "serverfs_agent_bridge.main",
                    "--config",
                    str(resources.config_path),
                ],
                cwd=scratch,
                env={**os.environ, "HOME": str(home)},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            birth = process_birth(process.pid)
            namespace = None
            try:
                assert birth is not None
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    assert process.poll() is None, "released manual Shared Owner exited"
                    if os.path.lexists(resources.socket_path.parent) and namespace is None:
                        namespace = _legacy_socket_namespace(resources.socket_path.parent)
                    if all(
                        asyncio.run(
                            probe_shared_v2_bridge(
                                client,
                                resources.socket_path,
                                require_private_parent=True,
                            )
                        )
                        for client in clients
                    ):
                        break
                    time.sleep(0.2)
                else:
                    pytest.fail("released manual Shared Owner signed readiness unverified")
                assert namespace is not None and process_birth(process.pid) == birth
                assert _protected_launchd_snapshot() == baseline
                print("LEGACY_SHARED_RELEASED_MANUAL_OWNER_SIGNED_READY=PASS", flush=True)
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=20)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=10)
                        pytest.fail("released manual Shared Owner did not stop gracefully")
                assert process_birth(process.pid) != birth
                assert not os.path.lexists(resources.socket_path)
                if namespace is not None:
                    _retire_legacy_socket_namespace(resources.socket_path.parent, namespace)
                assert not os.path.lexists(resources.socket_path.parent)
            assert process.returncode == 0
            assert _protected_launchd_snapshot() == baseline
            print("LEGACY_SHARED_RELEASED_MANUAL_OWNER_STOPPED=PASS", flush=True)

        protected = fixture_snapshot()
        with hold_existing_owner_leases(resources.lock_dir, aliases):
            assert (
                capture_stopped_legacy_darwin_attachments(
                    bridge_id,
                    mode="shared",
                    home=home,
                )
                == observed
            )
            candidate = capture_legacy_darwin_candidate(root, **args)
            assert capture_legacy_darwin_candidate(root, **args) == candidate
            assert (
                capture_stopped_legacy_darwin_attachments(
                    bridge_id,
                    mode="shared",
                    home=home,
                )
                == observed
            )
            assert {g.core_id: g.methods for g in candidate.grants.grants} == methods
            assert len(candidate.bindings) == 2
            for core_id, binding in candidate.bindings:
                old = json.loads((inputs / f"{core_id}.json").read_text())
                assert binding["schema_version"] == 3
                assert binding["generation"] == args["generation"]
                for key in (
                    "bridge_id",
                    "core_id",
                    "key_id",
                    "secret_hex",
                    "bridge_config_path",
                    "socket_path",
                ):
                    assert binding[key] == old[key]
                assert old["secret_hex"] not in repr(candidate)
                assert {(e["alias"], Path(e["path"])) for e in binding["workdirs"]} == (
                    set(expected[core_id])
                )
                assert {e["alias"]: e["policy_revision"] for e in binding["workdirs"]} == (
                    dict(next(g.workdirs for g in candidate.grants.grants if g.core_id == core_id))
                )
            assert fixture_snapshot() == protected
        assert fixture_snapshot() == protected
        print("LEGACY_SHARED_HISTORY_LEASE_BOUND_CANDIDATE=PASS", flush=True)

        # These signed native Apps were never registered; the manual Owner
        # either never started or its exact fixture process has exited.
        # This is fixture provenance, not a production stop/admission API.
        from contextlib import ExitStack

        from serverfs_mcp.darwin_legacy_bridge_inventory import (
            require_legacy_darwin_attachments_inhibited,
        )
        from serverfs_mcp.managed_activation import hold_activation, read_record

        from serverfs_agent_bridge.macos_legacy_migration_stage import (
            publish_blocked_legacy_darwin_migration,
            stage_legacy_darwin_migration,
        )
        from serverfs_agent_bridge.managed_owner_gate import owner_admission
        from serverfs_agent_bridge.managed_shared_owner_state import read_shared_owner_state

        def verify_no_process():
            assert not os.path.lexists(resources.socket_path.parent)
            assert all(not runtime.darwin_service._launchd_job_present(label) for label in labels)

        def verify_inhibited():
            require_legacy_darwin_attachments_inhibited(
                bridge_id, mode="shared", expected=observed, home=home
            )
            verify_no_process()

        with ExitStack() as stack:
            writers = {
                identity.instance_id: stack.enter_context(
                    hold_activation(instance_service_home(identity, home=home))
                )
                for identity in sorted(ids, key=lambda item: item.instance_id)
            }
            stack.enter_context(hold_activation(resources.state_dir))
            verify_inhibited()
            stage = stage_legacy_darwin_migration(root, **args)
            backup = _snapshot(stage / "backup")
            prepared = _snapshot(stage / "prepared")
            publish_blocked_legacy_darwin_migration(root, **args, verify_inhibited=verify_inhibited)
            verify_inhibited()
            state = read_shared_owner_state(root, bridge_id=bridge_id)
            assert {g.core_id: g.methods for g in state.credentials} == methods
            assert state.prepared_generation == args["generation"]
            assert len(state.prepared_attachments) == 2
            assert read_record(resources.state_dir).phase == "blocked"
            with pytest.raises(ValueError, match="not authorized"):
                owner_admission(resources.state_dir, args["generation"])
            for identity in ids:
                core_home = instance_service_home(identity, home=home)
                binding = json.loads((core_home / "shared-bridge-binding.json").read_bytes())
                assert binding == dict(candidate.bindings)[identity.instance_id]
                # Never imply that the legacy Core selector has migrated.
                name = str((core_home / "services.json").relative_to(instances))
                assert (core_home / "services.json").read_bytes() == protected[name]
                assert not (core_home / "activation.json").exists()
            assert _snapshot(stage / "backup") == backup
            assert _snapshot(stage / "prepared") == prepared
            print("LEGACY_SHARED_NATIVE_PRIVATE_PUBLICATION_BLOCKED=PASS", flush=True)
            if selectors:
                from serverfs_mcp.darwin_file_core_migration import (
                    publish_blocked_legacy_shared_cores,
                )
                from serverfs_mcp.managed_activation import require_activation

                def publish():
                    publish_blocked_legacy_shared_cores(
                        bridge_id,
                        expected=observed,
                        generation=args["generation"],
                        home=home,
                        writers=writers,
                        verify_owner_stopped=verify_no_process,
                    )

                # Conflict in the second Core must refuse before any selector.
                conflict = instance_service_home(ids[1], home=home) / "serverfs.toml"
                conflict.write_bytes(b"conflicting fixture")
                conflict.chmod(0o600)
                before_conflict = fixture_snapshot()
                try:
                    with pytest.raises(ValueError, match="legacy Shared Core target differs"):
                        publish()
                    assert fixture_snapshot() == before_conflict
                finally:
                    conflict.unlink()
                print("LEGACY_SHARED_SELECTOR_CONFLICT_REFUSED=PASS", flush=True)
                publish()
                for identity in ids:
                    core_home = instance_service_home(identity, home=home)
                    manifest = json.loads((core_home / "services.json").read_bytes())
                    assert manifest["core"]["policy_mode"] == "managed-shared"
                    assert manifest["core"]["config"] == str(core_home / "serverfs.toml")
                    entry = next(e for e in observed if e.core_id == identity.instance_id)
                    assert (core_home / "services.v0270.json").read_bytes() == entry.manifest.raw
                    assert (
                        core_home / "http-origin-environment.json"
                    ).read_bytes() == entry.environment.raw
                    gate = read_record(core_home)
                    assert gate.phase == "blocked" and gate.transaction == args["generation"]
                    with pytest.raises(ValueError, match="not authorized"):
                        require_activation(core_home, gate.revision)
                assert read_shared_owner_state(root, bridge_id=bridge_id) == state
                verify_no_process()
                print("LEGACY_SHARED_TWO_CORE_SELECTORS_BLOCKED=PASS", flush=True)
                if staged_inspection:
                    from serverfs_agent_bridge.macos_managed_shared_update import inspect_staged

                    requests = {
                        i.instance_id: render_request_from_config(
                            *load_native_config(
                                instance_service_home(i, home=home) / "serverfs.toml"
                            )
                        )
                        for i in ids
                    }
                    revisions = {
                        i.instance_id: read_record(instance_service_home(i, home=home)).revision
                        for i in ids
                    }
                    kwargs = dict(
                        owner_request=render_request_from_config(*load_native_config(owner_toml)),
                        core_requests=requests,
                        generation=args["generation"],
                        transaction=args["generation"],
                        core_revisions=revisions,
                    )
                    private_before = fixture_snapshot()

                    def renamed(request):
                        rows = request["workdirs"]
                        return {
                            **request,
                            "workdirs": [
                                {**rows[0], "alias": "fixture-authority-mismatch"},
                                *rows[1:],
                            ],
                        }

                    wrong_owner = renamed(kwargs["owner_request"])
                    with pytest.raises(ValueError, match="independent policy differs"):
                        inspect_staged(root, bridge_id, **{**kwargs, "owner_request": wrong_owner})
                    with pytest.raises(ValueError, match="independent policy differs"):
                        inspect_staged(root, bridge_id, **{**kwargs, "core_revisions": {}})
                    wrong_core = {
                        **requests,
                        ids[0].instance_id: renamed(requests[ids[0].instance_id]),
                    }
                    with pytest.raises(ValueError, match="Core policy differs"):
                        inspect_staged(root, bridge_id, **{**kwargs, "core_requests": wrong_core})
                    assert inspect_staged(root, bridge_id, **kwargs) == {
                        "generation": args["generation"],
                        "cores": sorted(requests),
                    }
                    assert fixture_snapshot() == private_before
                    verify_no_process()
                    print("LEGACY_SHARED_STAGED_INDEPENDENT_POLICY=PASS", flush=True)
        if activate_shared:
            from serverfs_mcp.darwin_shared_owner import stage_migrated_shared_owner_app
            from serverfs_mcp.darwin_shared_owner_operator import activate_migrated_shared_owner
            from serverfs_mcp.darwin_shared_runtime import (
                create_shared_core_runtime,
                verify_shared_core_runtime,
            )
            from serverfs_mcp.managed_activation import ActivationError, read_shared_commit
            from serverfs_mcp.managed_http_probe import verify_owned_core

            uv = Path(os.environ["SERVERFS_MIGRATION_UV"]).resolve(strict=True)
            candidate_core = Path(os.environ["SERVERFS_MIGRATION_CORE_WHEEL"]).resolve(strict=True)
            pinned = python.parent.parent
            candidate_dir = pinned.parent / "candidate"
            installed = create_shared_core_runtime(
                candidate_dir,
                source,
                Path(sys.executable),
                uv,
            )
            assert Path(installed["python"]) == candidate_dir / "bin/serverfs-core-python"
            verify_no_process()
            old_dir = pinned.parent / "released-runtime-backup"
            assert not os.path.lexists(old_dir)
            pinned.rename(old_dir)
            candidate_dir.rename(pinned)
            verified = verify_shared_core_runtime(
                pinned, project_root=source, require_site_packages=True
            )
            assert verified["python"] == str(python)

            def verify_package(executable, wheel, name):
                site = Path(
                    subprocess.check_output(
                        [
                            str(executable),
                            "-I",
                            "-B",
                            "-c",
                            "import sysconfig; print(sysconfig.get_path('purelib'))",
                        ],
                        text=True,
                        timeout=30,
                    ).strip()
                ).resolve(strict=True)
                assert site.is_relative_to(executable.parent.parent)
                with zipfile.ZipFile(wheel) as archive:
                    expected = {
                        n.removeprefix(name + "/"): archive.read(n)
                        for n in archive.namelist()
                        if n.startswith(name + "/") and not n.endswith("/")
                    }
                actual = {
                    p.relative_to(site / name).as_posix(): p.read_bytes()
                    for p in (site / name).rglob("*")
                    if p.is_file() and p.suffix != ".pyc"
                }
                assert expected and actual == expected
                subprocess.run(
                    [str(uv), "pip", "check", "--python", str(executable)],
                    capture_output=True,
                    check=True,
                    timeout=30,
                )

            verify_package(python, candidate_core, "serverfs_mcp")
            candidate_bridge = Path(os.environ["SERVERFS_MIGRATION_BRIDGE_WHEEL"]).resolve(
                strict=True
            )
            subprocess.run(
                [
                    str(uv),
                    "pip",
                    "install",
                    "--offline",
                    "--no-deps",
                    "--reinstall",
                    "--link-mode",
                    "copy",
                    "--python",
                    str(old_python),
                    str(candidate_bridge),
                ],
                capture_output=True,
                check=True,
                timeout=120,
            )
            verify_package(old_python, candidate_bridge, "serverfs_agent_bridge")
            print("LEGACY_SHARED_PINNED_CANDIDATE_RUNTIMES=PASS", flush=True)
            (owner_home / "logs").mkdir(mode=0o700)
            independent = root / "serverfs.toml"
            independent.write_bytes(owner_toml.read_bytes())
            independent.chmod(0o600)
            subprocess.run(
                [
                    "bash",
                    str(source / "native/macos/service_manager/build.sh"),
                    str(scratch / "candidate-native-build"),
                ],
                check=True,
                capture_output=True,
                timeout=180,
            )
            new_template = scratch / "candidate-native-build" / APP_NAME
            old_apps = {
                i.instance_id: _snapshot(fixture_roots[i.instance_id] / APP_NAME) for i in ids
            }
            stage_migrated_shared_owner_app(bridge_id, new_template, python, old_python)
            launcher = Path("Contents/Resources/serverfs-service-launcher")
            for i in ids:
                saved_app = root / "legacy-v027-migration/backup/apps" / i.instance_id / APP_NAME
                installed_app = fixture_roots[i.instance_id] / APP_NAME
                assert _snapshot(saved_app) == old_apps[i.instance_id]
                assert (installed_app / launcher).read_bytes() == (
                    new_template / launcher
                ).read_bytes()
                assert (installed_app / launcher).read_bytes() != (
                    saved_app / launcher
                ).read_bytes()
            print("LEGACY_SHARED_SIGNED_CORE_APPS_REPLACED=PASS", flush=True)
            print("LEGACY_SHARED_SIGNED_OWNER_STAGED=PASS", flush=True)
            verify_no_process()
            before_activate = fixture_snapshot()
            original = independent.read_bytes()
            independent.write_bytes(
                original.replace(b"alias = 'alpha'", b"alias = 'wrong-alpha'", 1)
            )
            try:
                with pytest.raises(ActivationError, match="Shared owner worker refused"):
                    activate_migrated_shared_owner(bridge_id)
            finally:
                independent.write_bytes(original)
            assert fixture_snapshot() == before_activate
            verify_no_process()
            print("LEGACY_SHARED_INDEPENDENT_OWNER_MISMATCH_REFUSED=PASS", flush=True)
            report = activate_migrated_shared_owner(bridge_id)
            assert report["configuration_state"] == "applied"
            assert report["cores"] == sorted(i.instance_id for i in ids)
            assert read_record(resources.state_dir).phase == "applied"
            commit = read_shared_commit(resources.state_dir)
            assert commit.phase == "committed"
            for i in ids:
                core_home = fixture_roots[i.instance_id]
                gate = read_record(core_home)
                assert gate.phase == "applied" and gate.transaction == commit.transaction
                assert gate.revision == report["core_revisions"][i.instance_id]
                binding = json.loads((core_home / "shared-bridge-binding.json").read_bytes())
                assert binding == dict(candidate.bindings)[i.instance_id]
                doc = json.loads((core_home / "services.json").read_bytes())
                auth = json.loads((core_home / "http-origin-environment.json").read_bytes())
                workdirs, _ = load_native_config(core_home / "serverfs.toml")
                assert verify_owned_core(
                    doc["core"]["port"], auth["SERVERFS_HTTP_API_KEY"], workdirs
                )
            assert _protected_launchd_snapshot(frozenset(labels)) == baseline
            print("LEGACY_SHARED_NATIVE_TWO_CORES_APPLIED=PASS", flush=True)
            from serverfs_mcp.darwin_managed_readiness import process_birth
            from serverfs_mcp.darwin_shared_owner_operator import restart_shared_owner

            def identities():
                result = {}
                for label in labels:
                    pid = runtime.darwin_service._launchd_job_pid(label)
                    birth = process_birth(pid)
                    assert pid is not None and birth is not None
                    result[label] = (pid, birth)
                return result

            before_processes = identities()
            before_grants = json.loads((resources.state_dir / "core-grants.json").read_bytes())
            binding_paths = {
                i.instance_id: fixture_roots[i.instance_id] / "shared-bridge-binding.json"
                for i in ids
            }
            before_bindings = {i: json.loads(p.read_bytes()) for i, p in binding_paths.items()}
            fixed_paths = [independent, root / "owner-installation.json", root / "attachments.json"]
            for i in (*ids, owner):
                fixed_paths.append(fixture_roots[i.instance_id] / "services.json")
            fixed = {p: p.read_bytes() for p in fixed_paths}
            apps = {
                i.instance_id: _snapshot(fixture_roots[i.instance_id] / APP_NAME)
                for i in (*ids, owner)
            }
            for operation in ("status", "validate"):
                report = restart_shared_owner(bridge_id, operation=operation)
                assert report["configuration_state"] == "applied"
                assert report["owner_restarted"] is False
            assert identities() == before_processes
            policy = fixture_roots[ids[0].instance_id] / "serverfs.toml"
            policy.write_bytes(policy.read_bytes() + b"\ndescription = 'migrated peer metadata'\n")
            for operation in ("status", "validate"):
                report = restart_shared_owner(bridge_id, operation=operation)
                assert report["configuration_state"] == "pending"
                assert report["owner_restarted"] is False
            assert identities() == before_processes
            assert all(p.read_bytes() == raw for p, raw in fixed.items())
            assert json.loads((resources.state_dir / "core-grants.json").read_bytes()) == (
                before_grants
            )
            assert {i: json.loads(p.read_bytes()) for i, p in binding_paths.items()} == (
                before_bindings
            )
            report = restart_shared_owner(bridge_id)
            assert report["configuration_state"] == "applied"
            assert report["owner_restarted"] is True
            assert report["cores"] == sorted(binding_paths)
            after_processes = identities()
            assert all(after_processes[label] != before_processes[label] for label in labels)
            grants = json.loads((resources.state_dir / "core-grants.json").read_bytes())
            assert grants["generation"] != before_grants["generation"]
            assert grants == {**before_grants, "generation": grants["generation"]}
            for i, path in binding_paths.items():
                assert json.loads(path.read_bytes()) == {
                    **before_bindings[i],
                    "generation": grants["generation"],
                }
                core_home = fixture_roots[i]
                doc = json.loads((core_home / "services.json").read_bytes())
                auth = json.loads((core_home / "http-origin-environment.json").read_bytes())
                workdirs, _ = load_native_config(core_home / "serverfs.toml")
                assert verify_owned_core(
                    doc["core"]["port"], auth["SERVERFS_HTTP_API_KEY"], workdirs
                )
            assert all(p.read_bytes() == raw for p, raw in fixed.items())
            assert all(_snapshot(fixture_roots[i] / APP_NAME) == raw for i, raw in apps.items())
            final_status = restart_shared_owner(bridge_id, operation="status")
            assert final_status["configuration_state"] == "applied"
            assert _protected_launchd_snapshot(frozenset(labels)) == baseline
            print("LEGACY_SHARED_FORMAL_RESTART_RETAINED_AUTHORITY=PASS", flush=True)
            cleanup()
        assert not os.path.lexists(resources.socket_path.parent)
        assert all(runtime.darwin_service._launchd_job_present(label) is False for label in labels)
    assert not scratch.exists()
    assert _protected_launchd_snapshot() == baseline
    print("LEGACY_SHARED_NATIVE_JOINED_FIXTURE_CLEANUP=PASS", flush=True)
