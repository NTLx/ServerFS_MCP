"""Legacy Darwin private inventory, including opt-in native signed App evidence."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from serverfs_mcp import darwin_instance_runtime as runtime
from serverfs_mcp import darwin_legacy_bridge_inventory as inventory
from serverfs_mcp.darwin_instance_bridge_identity import named_owned_bridge_resources
from serverfs_mcp.darwin_instances import instance_service_home
from serverfs_mcp.darwin_legacy_bridge_inventory import (
    capture_stopped_legacy_darwin_attachments,
    require_legacy_darwin_attachments_inhibited,
)
from serverfs_mcp.instance_identity import InstanceIdentity
from serverfs_mcp.managed_activation import ActivationError
from test_darwin_v0250_shared_manifest import _setup

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="native Darwin ACLs required")


@pytest.fixture
def topology(tmp_path, monkeypatch):
    identity, home, config, root, manifest, binding, _, _, _ = _setup(tmp_path.resolve())
    owner = InstanceIdentity("bridge-one", "owned", "bridge-one")
    resources = named_owned_bridge_resources(owner, home=home)
    owner_home = instance_service_home(owner, home=home)
    resources.config_path.parent.mkdir(parents=True, mode=0o700)
    for path in (root.parents[1], root.parent, root, owner_home.parent, owner_home):
        path.chmod(0o700)
    binding["bridge_config_path"] = str(resources.config_path)
    binding["socket_path"] = str(resources.socket_path)
    (root / "shared-bridge-binding.json").write_text(json.dumps(binding))
    calls = []
    status = {"value": "not-registered", "present": False, "port_available": True}

    def manager(selected, operation, component, *, home=None):
        assert operation == "status"
        assert selected == identity and home is not None
        calls.append(component)
        return status["value"]

    monkeypatch.setattr(
        inventory, "_signed_shared_core_python", lambda *_: Path(sys.executable).absolute()
    )
    monkeypatch.setattr(runtime, "_manager", manager)
    monkeypatch.setattr(
        runtime.darwin_service, "_launchd_job_present", lambda label: status["present"]
    )
    monkeypatch.setattr(
        runtime.darwin_service,
        "_loopback_port_available",
        lambda port, *, reuse_address=False: status["port_available"] and reuse_address,
    )
    return home, root, config, manifest, binding, calls, status


def test_legacy_shared_manifest_and_native_registration_agree(topology):
    home, root, _, _, _, calls, _ = topology
    before = {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()}
    result = capture_stopped_legacy_darwin_attachments("bridge-one", mode="shared", home=home)
    assert len(result) == 1 and result[0].core_id == "core-one"
    assert result[0].roots[0][0] == "workspace"
    assert result[0].registrations == (("http-origin", "not-registered"),)
    assert calls == ["http-origin", "http-origin"]
    assert "a" * 64 not in repr(result)
    assert {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()} == before


def test_publication_inhibition_accepts_projected_binding(topology):
    home, root, _, _, binding, _, _ = topology
    expected = capture_stopped_legacy_darwin_attachments("bridge-one", mode="shared", home=home)
    kwargs = dict(mode="shared", expected=expected, home=home)
    require_legacy_darwin_attachments_inhibited("bridge-one", **kwargs)
    # The publisher, not the native verifier, owns generation/credential bytes.
    binding.update(schema_version=3, generation="b" * 32)
    (root / "shared-bridge-binding.json").write_text(json.dumps(binding))
    require_legacy_darwin_attachments_inhibited("bridge-one", **kwargs)
    with pytest.raises(ActivationError):
        capture_stopped_legacy_darwin_attachments("bridge-one", mode="shared", home=home)


@pytest.mark.parametrize("case", ["registered", "port", "environment", "policy", "root", "binding"])
def test_publication_inhibition_refuses_native_drift(topology, case):
    home, root, config, _, binding, _, status = topology
    expected = capture_stopped_legacy_darwin_attachments("bridge-one", mode="shared", home=home)
    if case == "registered":
        status["present"] = True
    elif case == "port":
        status["port_available"] = False
    elif case == "environment":
        path = root / "http-origin-environment.json"
        path.write_bytes(path.read_bytes() + b" ")
    elif case == "policy":
        config.write_bytes(config.read_bytes() + b"\n# changed\n")
    elif case == "root":
        path = Path(binding["workdir_path"])
        path.rename(path.with_name("old-root"))
        path.mkdir()
    else:
        binding["bridge_id"] = "other-owner"
        (root / "shared-bridge-binding.json").write_text(json.dumps(binding))
    with pytest.raises(ActivationError, match="inhibition is unverified"):
        require_legacy_darwin_attachments_inhibited(
            "bridge-one", mode="shared", expected=expected, home=home
        )


@pytest.mark.parametrize(
    "case",
    [
        "registered",
        "loaded",
        "indeterminate-launchd",
        "occupied-port",
        "foreign-binding",
        "managed",
        "manifest",
        "policy",
        "second-binding",
        "mixed-owner",
        "binding-link",
        "wrong-interpreter",
        "duplicate-key",
    ],
)
def test_legacy_discovery_refuses_unknown_or_active_topology(topology, case):
    home, root, config, manifest, binding, _, status = topology
    path = root / "shared-bridge-binding.json"
    if case == "registered":
        status["value"] = "enabled"
    elif case == "loaded":
        status["present"] = True
    elif case == "indeterminate-launchd":
        status["present"] = None
    elif case == "occupied-port":
        status["port_available"] = False
    elif case == "foreign-binding":
        binding["bridge_id"] = "other-owner"
        path.write_text(json.dumps(binding))
    elif case == "managed":
        binding["schema_version"] = 3
        path.write_text(json.dumps(binding))
    elif case == "manifest":
        manifest["bridge_id"] = "other-owner"
        (root / "services.json").write_text(json.dumps(manifest))
    elif case == "policy":
        config.write_text(config.read_text() + "\n# edited\n")
    elif case == "second-binding":
        other = root / "owned-bridge-v2-binding.json"
        other.write_bytes(path.read_bytes())
        other.chmod(0o600)
    elif case == "mixed-owner":
        owner = instance_service_home(
            InstanceIdentity("bridge-one", "owned", "bridge-one"), home=home
        )
        (owner / "services.json").write_text("{}")
    elif case == "binding-link":
        other = root / "other.json"
        path.rename(other)
        path.symlink_to(other)
    elif case == "duplicate-key":
        raw = path.read_text()
        path.write_text(raw.replace('"bridge_id":', '"bridge_id": "foreign", "bridge_id":', 1))
    elif case == "wrong-interpreter":
        manifest["services"]["http-origin"]["executable"] = "/usr/bin/python3"
        (root / "services.json").write_text(json.dumps(manifest))
    with pytest.raises(ActivationError, match="inventory is unverified"):
        capture_stopped_legacy_darwin_attachments("bridge-one", mode="shared", home=home)


def test_unregistered_job_with_live_loopback_listener_refuses(monkeypatch):
    identity = InstanceIdentity("core-one", "shared", "bridge-one")
    monkeypatch.setattr(runtime, "_manager", lambda *args, **kwargs: "not-registered")
    monkeypatch.setattr(runtime.darwin_service, "_launchd_job_present", lambda label: False)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        manifest = {"services": {"http-origin": {}}, "core": {"port": listener.getsockname()[1]}}
        with pytest.raises(ValueError):
            inventory._offline(identity, manifest, None)


def test_owner_directory_replacement_between_snapshots_refuses(topology, monkeypatch):
    home, _, _, _, _, _, _ = topology
    resources = named_owned_bridge_resources(
        InstanceIdentity("bridge-one", "owned", "bridge-one"), home=home
    )
    directory = resources.config_path.parent
    manager = runtime._manager

    def changed(*args, **kwargs):
        result = manager(*args, **kwargs)
        if not directory.with_name("old-owner").exists():
            directory.rename(directory.with_name("old-owner"))
            directory.mkdir(mode=0o700)
        return result

    monkeypatch.setattr(runtime, "_manager", changed)
    with pytest.raises(ActivationError, match="inventory is unverified"):
        capture_stopped_legacy_darwin_attachments("bridge-one", mode="shared", home=home)


def test_native_root_replacement_between_snapshots_refuses(topology, monkeypatch):
    home, _, _, _, binding, _, _ = topology
    manager = runtime._manager

    def changed(*args, **kwargs):
        result = manager(*args, **kwargs)
        workdir = Path(binding["workdir_path"])
        if not workdir.with_name("original").exists():
            workdir.rename(workdir.with_name("original"))
            workdir.mkdir(mode=0o700)
        return result

    monkeypatch.setattr(runtime, "_manager", changed)
    with pytest.raises(ActivationError, match="inventory is unverified"):
        capture_stopped_legacy_darwin_attachments("bridge-one", mode="shared", home=home)


def _build_released_shared_fixture(scratch, source):
    """Build the archived release runtime and signed template in isolated paths."""
    from serverfs_mcp.darwin_instances import APP_NAME
    from serverfs_mcp.darwin_shared_release_source import _extract_archive
    from serverfs_mcp.darwin_shared_runtime import create_shared_core_runtime

    release = "666cc04e015ae2cca908cfbf1a6008fbda046d17"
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
    uv = shutil.which("uv")
    assert uv
    runtime_parent = scratch / "run-times"
    runtime_parent.mkdir(mode=0o700)
    installed = create_shared_core_runtime(
        runtime_parent / "old-runtime",
        old_source,
        Path(sys.executable),
        Path(uv).resolve(strict=True),
    )
    python = Path(installed["python"])
    assert python != Path(sys.executable).absolute()
    version = subprocess.check_output(
        [
            str(python),
            "-I",
            "-B",
            "-c",
            "import importlib.metadata as m; print(m.version('serverfs-mcp'))",
        ],
        text=True,
        timeout=30,
    ).strip()
    assert version == "0.27.0"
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
    return python, template


@pytest.mark.skipif(
    os.environ.get("SERVERFS_ENABLE_LEGACY_INVENTORY_LIVE_TEST") != "1",
    reason="explicit opt-in for offline release-source build and native App status",
)
def test_released_source_shared_inventory_signed_native(tmp_path):
    """Actual v0.27 source staging, independent Python, signed App and SMAppService.

    Never register jobs or start a Bridge. Use a private fixture HOME, random
    labels, and canonical owner resource paths. This proves native inactive
    attachment discovery, not a prior owner stop or migration authorization.
    """
    from test_darwin_v0250_shared_smappservice_live_macos import _protected_launchd_snapshot
    from test_darwin_v0250_shared_two_core_http_macos import _port, _private_json

    source = Path(__file__).resolve().parents[1]
    suffix = secrets.token_hex(5)
    bridge_id = f"lgi-o-{suffix}"
    ids = tuple(InstanceIdentity(f"lgi-{x}-{suffix}", "shared", bridge_id) for x in "ab")
    owner = InstanceIdentity(bridge_id, "owned", bridge_id)
    baseline = _protected_launchd_snapshot()
    labels = {i.macos_label("core") for i in ids}
    assert not labels.intersection(baseline)
    assert all(runtime.darwin_service._launchd_job_present(label) is False for label in labels)

    with tempfile.TemporaryDirectory(prefix="legacy-inventory-", dir=tmp_path.resolve()) as d:
        scratch = Path(d)
        home = scratch / "home"
        base = home / "Library/Application Support/ServerFS"
        base.mkdir(parents=True, mode=0o700)
        for path in (home, home / "Library", base.parent, base):
            path.chmod(0o700)
        python, template = _build_released_shared_fixture(scratch, source)
        resources = named_owned_bridge_resources(owner, home=home)
        assert not resources.socket_path.parent.exists()
        assert not resources.socket_path.parent.is_symlink()
        protected = {}
        ports = set()
        expected_roots = {}
        stage = """
import sys
from pathlib import Path
from serverfs_mcp.darwin_instance_shared_staging import stage_shared_core
from serverfs_mcp.instance_identity import InstanceIdentity
core, owner, config, env, binding, port, app, python, home = sys.argv[1:]
result = stage_shared_core(InstanceIdentity(core, 'shared', owner), Path(config),
                           Path(env), Path(binding), int(port), 'fixture.invalid',
                           Path(app), Path(python), home=Path(home))
assert result['state'] == 'staged-not-registered'
"""
        for i in ids:
            work = scratch / i.instance_id
            work.mkdir(mode=0o700)
            (work / "hello.txt").write_text("fixture", encoding="utf-8")
            expected_roots[i.instance_id] = (("Workspace", work),)
            config = scratch / f"{i.instance_id}.toml"
            config.write_text(
                "[agent]\nenabled = true\n[agent.codex]\nenabled = true\n"
                "[[workdirs]]\nalias = 'Workspace'\n"
                f"path = '{work}'\nread_only = false\n"
                "agent_mode = 'workspace-write'\nagent_runtimes = ['codex']\n",
                encoding="utf-8",
            )
            port = _port()
            while port in ports:
                port = _port()
            ports.add(port)
            env = scratch / f"{i.instance_id}.env"
            env.write_text(
                f"SERVERFS_HTTP_API_KEY={secrets.token_hex(20)}\n"
                f"SERVERFS_HTTP_ALLOWED_HOSTS=fixture.invalid,127.0.0.1:{port}\n",
                encoding="utf-8",
            )
            env.chmod(0o600)
            binding = scratch / f"{i.instance_id}.json"
            _private_json(
                binding,
                {
                    "schema_version": 1,
                    "bridge_id": bridge_id,
                    "core_id": i.instance_id,
                    "key_id": f"key-{i.instance_id}",
                    "secret_hex": secrets.token_hex(32),
                    "workdir_alias": "Workspace",
                    "workdir_path": str(work),
                    "policy_revision": secrets.token_hex(32),
                    "bridge_config_path": str(resources.config_path),
                    "socket_path": str(resources.socket_path),
                },
            )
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
            root = instance_service_home(i, home=home)
            for name in (
                "services.json",
                "shared-bridge-binding.json",
                "http-origin-environment.json",
            ):
                path = root / name
                protected[path] = path.read_bytes()
            assert runtime._manager(i, "status", "http-origin", home=home) in {
                "not-registered",
                "not-found",
            }
        # A manual legacy owner has no named ServiceManager manifest. Its
        # private directory is created only after the two create-only stages.
        resources.config_path.parent.mkdir(parents=True, mode=0o700)
        owner_home = instance_service_home(owner, home=home)
        assert owner_home.parent == base / "instances" / bridge_id
        assert resources.config_path.parent == owner_home / "data/agent-bridge"
        for path in (
            owner_home.parent,
            owner_home,
            owner_home / "data",
            resources.config_path.parent,
        ):
            path.chmod(0o700)
        print("LEGACY_RELEASE_SOURCE_TWO_SIGNED_CORES=PASS", flush=True)
        observed = capture_stopped_legacy_darwin_attachments(
            bridge_id,
            mode="shared",
            home=home,
        )
        assert {row.core_id: row.roots for row in observed} == expected_roots
        assert all(row.registrations[0][1] in {"not-registered", "not-found"} for row in observed)
        assert all(p.read_bytes() == raw for p, raw in protected.items())
        print("LEGACY_NATIVE_SIGNED_ATTACHMENT_INVENTORY=PASS", flush=True)

        # A different executable in the unsigned manifest cannot supersede
        # the independently signed App pin, even if it is the operator Python.
        manifest = instance_service_home(ids[0], home=home) / "services.json"
        doc = json.loads(protected[manifest])
        doc["services"]["http-origin"]["executable"] = str(Path(sys.executable).absolute())
        try:
            manifest.write_text(json.dumps(doc), encoding="utf-8")
            with pytest.raises(ActivationError, match="inventory is unverified"):
                capture_stopped_legacy_darwin_attachments(bridge_id, mode="shared", home=home)
        finally:
            manifest.write_bytes(protected[manifest])
        assert all(p.read_bytes() == raw for p, raw in protected.items())
        assert (
            capture_stopped_legacy_darwin_attachments(
                bridge_id,
                mode="shared",
                home=home,
            )
            == observed
        )
        print("LEGACY_SIGNED_PIN_MISMATCH_REFUSED=PASS", flush=True)
        assert not resources.socket_path.parent.exists()
        assert all(runtime.darwin_service._launchd_job_present(label) is False for label in labels)
    assert not scratch.exists()
    assert _protected_launchd_snapshot() == baseline
    print("LEGACY_NATIVE_INVENTORY_FIXTURE_CLEANUP=PASS", flush=True)
