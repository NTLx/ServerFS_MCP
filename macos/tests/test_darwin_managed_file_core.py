"""Managed named file-only Core staging/startup; no live service registration."""

import json
import os
import socket
from pathlib import Path

import pytest

from serverfs_mcp import darwin_instance_runtime as runtime
from serverfs_mcp import darwin_managed_readiness as readiness
from serverfs_mcp.darwin_instances import instance_service_home
from serverfs_mcp.instance_identity import InstanceIdentity
from serverfs_mcp.managed_activation import ActivationError, ActivationRecord, hold_activation
from serverfs_mcp.managed_policy_input import file_core_revision
from test_darwin_v0250_instance_runtime import _fixture


def _stage_managed(tmp_path: Path, monkeypatch):
    _base, _workdir, config, env, template = _fixture(tmp_path.resolve(), monkeypatch)
    policy = env.parent / "serverfs.toml"
    policy.write_bytes(config.read_bytes())
    policy.chmod(0o600)
    identity = InstanceIdentity(instance_id="managed")
    runtime.stage_file_only_instance(
        identity,
        policy,
        env,
        18781,
        "example.test",
        template,
        home=tmp_path.resolve(),
        managed_policy=True,
    )
    root = instance_service_home(identity, home=tmp_path.resolve())
    return identity, root


@pytest.mark.parametrize("case", ["success", "live-connector", "occupied-policy"])
def test_file_only_migration_retains_connector_authority(tmp_path, monkeypatch, case):
    from serverfs_mcp.darwin_file_core_migration import migrate_file_only
    from serverfs_mcp.darwin_instances import APP_NAME
    from serverfs_mcp.managed_activation import read_record
    from test_darwin_v0250_instance_runtime import _openai_inputs

    home = tmp_path.resolve()
    _, _, config, env, template = _fixture(home, monkeypatch)
    # The old configuration parent must not contain a served root.
    private = env.parent
    old_config = private / "legacy.toml"
    config.rename(old_config)
    old_config.chmod(0o600)
    identity = InstanceIdentity("legacy-dual")
    runtime.stage_file_only_instance(
        identity,
        old_config,
        env,
        18781,
        "example.test",
        template,
        home=home,
        connector_ids={"cloudflare": ["blue"], "openai": ["green"]},
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    # This is a source-only fixture; preserve dynamic LaunchAgent validation,
    # substituting only the native signature/manager executable check.
    monkeypatch.setattr(runtime, "_manager_path", lambda *a, **kw: template)
    live = set()

    def manager(_identity, action, component, **kwargs):
        assert _identity == identity and action == "status"
        return "enabled" if component in live else "not-registered"

    monkeypatch.setattr(runtime, "_manager", manager)
    monkeypatch.setattr(runtime.darwin_service, "_launchd_job_present", lambda _: False)
    monkeypatch.setattr(runtime.darwin_service, "_launchd_job_pid", lambda _: None)
    monkeypatch.setattr(runtime.darwin_service, "_loopback_port_available", lambda *a, **kw: True)
    binary, control, bearer, tunnel_id = _openai_inputs(home)
    token = private / "cloudflare.token"
    token.write_text("synthetic-private-token")
    token.chmod(0o600)
    runtime.stage_cloudflare_connector(identity, binary, token, home=home, connector_id="blue")
    runtime.stage_openai_http_connector(
        identity, binary, tunnel_id, control, bearer, home=home, connector_id="green"
    )
    root = instance_service_home(identity, home=home)
    app = root / APP_NAME
    snapshots = {
        path: path.read_bytes()
        for path in (
            old_config,
            env,
            token,
            binary,
            control,
            bearer,
            root / "http-origin-environment.json",
            *(p for p in app.rglob("*") if p.is_file()),
        )
    }
    manifest = root / "services.json"
    original = manifest.read_bytes()
    old = json.loads(original)
    target = root / "serverfs.toml"
    if case == "live-connector":
        live.add("cloudflare.blue")
    elif case == "occupied-policy":
        target.write_bytes(old_config.read_bytes() + b"\n# foreign candidate\n")
        target.chmod(0o600)
        snapshots[target] = target.read_bytes()
    if case != "success":
        with pytest.raises(ActivationError):
            migrate_file_only(identity.instance_id)
        assert manifest.read_bytes() == original
        assert not (root / "services.v0270.json").exists()
        assert not (root / "activation.json").exists()
    else:
        result = migrate_file_only(identity.instance_id)
        assert result["migrated"] and result["registration"] == "not-registered"
        assert (root / "services.v0270.json").read_bytes() == original
        assert target.read_bytes() == snapshots[old_config]
        assert read_record(root).phase == "blocked"
        new = json.loads(manifest.read_bytes())
        assert new["core"]["policy_mode"] == "managed-file-only"
        for key in ("cloudflare.blue", "tunnel.green"):
            assert new["services"][key] == {**old["services"][key], "working_directory": str(root)}
        runtime.load_managed_file_policy(identity, target, 18781, home=home)
        with pytest.raises(ValueError, match="migration requires completion"):
            runtime.require_legacy_file_unfenced(root)
    assert all(path.read_bytes() == raw for path, raw in snapshots.items())


def test_legacy_named_launcher_fenced_by_migration_backup(tmp_path, monkeypatch):
    home = tmp_path.resolve()
    _, _, config, env, template = _fixture(home, monkeypatch)
    identity = InstanceIdentity(instance_id="legacy-file")
    runtime.stage_file_only_instance(
        identity,
        config,
        env,
        18781,
        "example.test",
        template,
        home=home,
    )
    root = instance_service_home(identity, home=home)
    expected = json.loads((root / "http-origin-environment.json").read_text())
    assert runtime.legacy_file_launch_root(config, 18781, expected, home=home) == root
    with pytest.raises(ValueError, match="launch differs"):
        runtime.legacy_file_launch_root(config, 18782, expected, home=home)
    with pytest.raises(ValueError, match="launch differs"):
        runtime.legacy_file_launch_root(
            config, 18781, {**expected, "SERVERFS_FILE_INGRESS_ENABLED": "true"}, home=home
        )
    backup = root / "services.v0270.json"
    backup.write_bytes((root / "services.json").read_bytes())
    backup.chmod(0o600)
    with pytest.raises(ValueError, match="migration requires completion"):
        runtime.legacy_file_launch_root(config, 18781, expected, home=home)
    with pytest.raises(ValueError, match="migration requires completion"):
        runtime.require_legacy_file_unfenced(root)


def test_legacy_launch_guard_does_not_adopt_standalone_or_managed_core(tmp_path, monkeypatch):
    home = tmp_path.resolve()
    assert (
        runtime.legacy_file_launch_root(
            home / "config.toml", 18781, {"SERVERFS_DATA_HOME": str(home / "standalone")}, home=home
        )
        is None
    )
    identity, root = _stage_managed(tmp_path, monkeypatch)
    expected = json.loads((root / "http-origin-environment.json").read_text())
    with pytest.raises(ValueError, match="launch differs"):
        runtime.legacy_file_launch_root(root / "serverfs.toml", 18781, expected, home=home)


def test_managed_startup_accepts_edit_without_manifest_rewrite(tmp_path, monkeypatch):
    identity, root = _stage_managed(tmp_path, monkeypatch)
    manifest = root / "services.json"
    policy = root / "serverfs.toml"
    before = manifest.read_bytes()
    first = runtime.load_managed_file_policy(identity, policy, 18781, home=tmp_path.resolve())
    policy.write_bytes(first.snapshot.raw.replace(b"read_only = false", b"read_only = true"))
    second = runtime.load_managed_file_policy(identity, policy, 18781, home=tmp_path.resolve())
    assert not first.workdirs[0].read_only
    assert second.workdirs[0].read_only
    assert manifest.read_bytes() == before


def test_managed_refuses_invalid_before_service_action(tmp_path, monkeypatch):
    identity, root = _stage_managed(tmp_path, monkeypatch)
    (root / "serverfs.toml").write_text("not valid TOML")
    monkeypatch.setattr(runtime, "_manager", lambda *a, **kw: pytest.fail("service operation"))
    with pytest.raises(runtime.DarwinInstanceRuntimeError, match="policy is invalid"):
        runtime.start_component(identity, "core", home=tmp_path.resolve())


def test_managed_refuses_launch_path_or_port_change(tmp_path, monkeypatch):
    identity, root = _stage_managed(tmp_path, monkeypatch)
    with pytest.raises(runtime.DarwinInstanceRuntimeError, match="launch arguments"):
        runtime.load_managed_file_policy(
            identity, root / "serverfs.toml", 18782, home=tmp_path.resolve()
        )


def test_managed_refuses_control_plane_exposure(tmp_path, monkeypatch):
    identity, root = _stage_managed(tmp_path, monkeypatch)
    policy = root / "serverfs.toml"
    policy.write_text(f"[[workdirs]]\nalias = 'private'\npath = '{root}'\n")
    with pytest.raises(ValueError, match="overlaps"):
        runtime.load_managed_file_policy(identity, policy, 18781, home=tmp_path.resolve())


def test_managed_revision_ignores_comments_but_detects_root_rebind(tmp_path, monkeypatch):
    identity, root = _stage_managed(tmp_path, monkeypatch)
    policy = root / "serverfs.toml"
    first = runtime.load_managed_file_policy(identity, policy, 18781, home=tmp_path.resolve())
    original = file_core_revision(first)
    policy.write_bytes(first.snapshot.raw + b"\n# comment only\n")
    second = runtime.load_managed_file_policy(identity, policy, 18781, home=tmp_path.resolve())
    assert file_core_revision(second) == original
    data = first.workdirs[0].root
    data.rename(data.with_name("old-data"))
    data.mkdir()
    third = runtime.load_managed_file_policy(identity, policy, 18781, home=tmp_path.resolve())
    assert file_core_revision(third) != original


def test_managed_receipt_tracks_actual_native_process_and_pending_config(tmp_path, monkeypatch):
    identity, root = _stage_managed(tmp_path, monkeypatch)
    policy = root / "serverfs.toml"
    first = runtime.load_managed_file_policy(identity, policy, 18781, home=tmp_path.resolve())
    revision = file_core_revision(first)
    with hold_activation(root) as write:
        write(ActivationRecord("applied", revision, "a" * 32))
    assert readiness.process_birth(os.getpid()) is not None
    readiness.publish(root, revision)
    assert readiness.effective_revision(root, os.getpid()) == revision
    assert readiness.effective_revision(root, 0) is None
    monkeypatch.setattr(runtime, "_manager", lambda *a, **kw: "enabled")
    monkeypatch.setattr(runtime.darwin_service, "_launchd_job_pid", lambda label: os.getpid())
    monkeypatch.setattr(runtime, "_core_listener_owned_by", lambda pid, port: True)
    monkeypatch.setattr(runtime, "_anonymous_core_401", lambda port: True)
    assert (
        runtime.instance_status(identity, home=tmp_path.resolve())["configuration_state"]
        == "applied"
    )
    policy.write_bytes(first.snapshot.raw.replace(b"read_only = false", b"read_only = true"))
    status = runtime.instance_status(identity, home=tmp_path.resolve())
    assert status["configuration_state"] == "pending"
    assert status["effective_revision"] == revision
    assert status["configured_revision"] != revision
    policy.write_text("invalid TOML")
    status = runtime.instance_status(identity, home=tmp_path.resolve())
    assert status["configuration_state"] == "invalid"
    assert status["effective_revision"] == revision
    assert status["configured_revision"] is None
    monkeypatch.setattr(runtime, "_core_listener_owned_by", lambda pid, port: False)
    assert runtime.instance_status(identity, home=tmp_path.resolve())["effective_revision"] is None


def test_managed_startup_refuses_unpinned_environment(tmp_path, monkeypatch):
    identity, root = _stage_managed(tmp_path, monkeypatch)
    policy = root / "serverfs.toml"
    expected = json.loads((root / "http-origin-environment.json").read_text())
    runtime.load_managed_file_policy(
        identity, policy, 18781, home=tmp_path.resolve(), runtime_env=expected
    )
    changed = {**expected, "SERVERFS_FILE_INGRESS_ENABLED": "true"}
    with pytest.raises(runtime.DarwinInstanceRuntimeError, match="environment differs"):
        runtime.load_managed_file_policy(
            identity, policy, 18781, home=tmp_path.resolve(), runtime_env=changed
        )


@pytest.mark.parametrize("probe_ok", [True, False])
def test_native_managed_restart_transaction(tmp_path, monkeypatch, probe_ok):
    from serverfs_mcp import darwin_managed_lifecycle as lifecycle
    from serverfs_mcp.managed_activation import read_record, require_activation

    identity, root = _stage_managed(tmp_path, monkeypatch)
    home = tmp_path.resolve()
    policy = root / "serverfs.toml"
    first = runtime.load_managed_file_policy(identity, policy, 18781, home=home)
    original = file_core_revision(first)
    with hold_activation(root) as write:
        write(ActivationRecord("applied", original, "a" * 32))
    policy.write_bytes(first.snapshot.raw.replace(b"read_only = false", b"read_only = true"))
    expected = file_core_revision(
        runtime.load_managed_file_policy(identity, policy, 18781, home=home)
    )
    running = True
    loaded = original
    events = []

    def manager(i, operation, component, **kwargs):
        nonlocal running, loaded
        assert i == identity and component == "http-origin"
        if operation == "unregister":
            assert read_record(root).phase in {"blocked", "failed"}
            events.append("stop")
            running = False
        elif operation == "register":
            events.append("start")
            loaded = file_core_revision(
                runtime.load_managed_file_policy(identity, policy, 18781, home=home)
            )
            require_activation(root, loaded)
            running = True
        return "enabled" if running else "not-registered"

    monkeypatch.setattr(runtime, "_manager", manager)

    def check_port(base, instance, port, *, allow_candidate, reuse_address):
        assert not running and allow_candidate and reuse_address
        assert instance == identity.instance_id and port == 18781

    monkeypatch.setattr(runtime, "_assert_available_port", check_port)
    monkeypatch.setattr(
        runtime.darwin_service, "_launchd_job_pid", lambda label: 12345 if running else None
    )
    monkeypatch.setattr(runtime.darwin_service, "_launchd_job_present", lambda label: running)
    monkeypatch.setattr(runtime.darwin_service, "_wait_process_exit", lambda *a, **kw: None)
    monkeypatch.setattr(runtime, "_core_listener_owned_by", lambda pid, port: running)
    monkeypatch.setattr(runtime, "_anonymous_core_401", lambda port: running)
    monkeypatch.setattr(
        readiness, "effective_revision", lambda path, pid: loaded if running else None
    )
    monkeypatch.setattr(lifecycle, "verify_file_core", lambda port, token, items: probe_ok)
    if probe_ok:
        result = lifecycle.activate_managed_core(identity, home=home)
        assert result["configuration_state"] == "applied"
        assert result["effective_revision"] == expected
        assert read_record(root).phase == "applied"
        assert running and events == ["stop", "start"]
    else:
        with pytest.raises(ActivationError, match="readiness"):
            lifecycle.activate_managed_core(identity, home=home)
        assert read_record(root).phase == "failed"
        assert not running and events == ["stop", "start", "stop"]
        with pytest.raises(ActivationError):
            require_activation(root, original)


def test_managed_restart_probe_reuses_closed_tcp_port_but_not_live_listener():
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        listener.listen(1)
        assert not runtime.darwin_service._loopback_port_available(port, reuse_address=True)
        with socket.create_connection(("127.0.0.1", port), timeout=3) as client:
            accepted, _ = listener.accept()
            with accepted:
                accepted.settimeout(3)
                accepted.shutdown(socket.SHUT_WR)
                assert client.recv(1) == b""
                client.shutdown(socket.SHUT_WR)
                assert accepted.recv(1) == b""
    # The original listening process has closed. A real listen must work
    # even if the closed connection still holds TCP TIME_WAIT state.
    assert runtime.darwin_service._loopback_port_available(port, reuse_address=True)
