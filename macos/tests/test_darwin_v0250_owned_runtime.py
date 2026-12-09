"""macOS v0.25 owned Core+Bridge source staging and immutable wiring gates.

All tests operate on synthetic private roots. No native registration, Service-
Management execution, provider execution, or access to production credentials.
"""

from __future__ import annotations

import json
import stat
import sys
from pathlib import Path

import pytest

from serverfs_mcp import darwin_instance_cli, darwin_instance_owned_runtime
from serverfs_mcp.darwin_instance_owned_binding import (
    DarwinOwnedBindingError,
    resolve_owned_core_binding,
)
from serverfs_mcp.darwin_instance_runtime import darwin_service
from serverfs_mcp.darwin_instances import APP_NAME, instance_service_home
from serverfs_mcp.darwin_owned_bridge_supervisor import (
    OwnedBridgeSupervisorError,
    verified_bridge_command,
)
from serverfs_mcp.instance_identity import InstanceIdentity

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS source-only")
BRIDGE_PYTHON = Path(__file__).resolve().parents[1] / "agent_bridge/.venv/bin/python"
PORT = 19283


def _inputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    user_home = tmp_path / "user"
    root = user_home / "Library/Application Support/ServerFS"
    root.mkdir(parents=True, mode=0o700)
    root.chmod(0o700)
    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o700)
    config = tmp_path / "serverfs.toml"
    config.write_text(
        "[agent]\nenabled = true\n"
        "[agent.codex]\nenabled = true\n"
        "[[workdirs]]\nalias = 'workspace'\n"
        f"path = '{workspace}'\n"
        "read_only = false\n"
        "agent_mode = 'workspace-write'\n"
        "agent_runtimes = ['codex']\n"
    )
    default_root = tmp_path / "default"
    default_root.mkdir(mode=0o700)
    default_config = tmp_path / "default-bridge.json"
    default_config.write_text(
        json.dumps(
            {
                "lease_key": "alias",
                "workdirs": [
                    {"alias": "default", "host_path": str(default_root), "read_only": False}
                ],
            }
        )
    )
    default_config.chmod(0o600)
    env_dir = tmp_path / "private"
    env_dir.mkdir(mode=0o700)
    env = env_dir / "env"
    env.write_text(
        "SERVERFS_HTTP_API_KEY=synthetic-unit-key\n"
        f"SERVERFS_HTTP_ALLOWED_HOSTS=synthetic.test,127.0.0.1:{PORT}\n"
    )
    env.chmod(0o600)
    monkeypatch.setattr(
        darwin_service, "_loopback_port_available", lambda _, *, reuse_address=False: True
    )
    monkeypatch.setattr(darwin_instance_owned_runtime, "_verify_source_app", lambda _: None)

    def fake_signed_bundle(identity, _template, destination):
        assert identity.bridge_mode == "owned"
        destination.mkdir(mode=0o700)
        return destination

    monkeypatch.setattr(darwin_instance_owned_runtime, "stage_instance_app", fake_signed_bundle)
    identity = InstanceIdentity(instance_id="owned-one", bridge_mode="owned", bridge_id="owned-one")
    return identity, user_home, config, env, default_config, workspace


def _stage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    if not BRIDGE_PYTHON.is_file():
        pytest.skip("Bridge Python environment is unavailable")
    identity, home, config, env, default, workspace = _inputs(tmp_path, monkeypatch)
    result = darwin_instance_owned_runtime.stage_owned_core_bridge(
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
    return identity, home, config, env, default, workspace, root, result


@pytest.mark.parametrize("raw,expected", [("true", "true"), ("mistyped", "false")])
def test_owned_core_stages_metrics_opt_in_without_bridge_env(tmp_path, monkeypatch, raw, expected):
    if not BRIDGE_PYTHON.is_file():
        pytest.skip("Bridge Python environment is unavailable")
    identity, home, config, env, default, _workspace = _inputs(tmp_path, monkeypatch)
    env.write_text(env.read_text() + f"SERVERFS_OTEL_METRICS_ENABLED={raw}\n")
    darwin_instance_owned_runtime.stage_owned_core_bridge(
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
    snapshot = json.loads((root / "http-origin-environment.json").read_text())
    assert snapshot["SERVERFS_OTEL_METRICS_ENABLED"] == expected
    doc = json.loads((root / "services.json").read_text())
    assert doc["services"]["agent-bridge"]["environment_file"] is None


_MANAGED_OWNED_SCENARIOS = [
    "initial",
    "probe-fails",
    "binding-drift",
    "restart",
    "restart-probe-fails",
    "restart-owner-change",
    "restart-scope-change",
    "status",
    "supervisor",
    "pair-restart",
    "pair-probe-fails",
    "pair-operator",
]


@pytest.mark.parametrize(
    "protocol,scenario",
    [
        ("v2", "policy"),
        ("v1", "admission"),
        *(
            (protocol, scenario)
            for protocol in ("v1", "v2")
            for scenario in _MANAGED_OWNED_SCENARIOS
        ),
    ],
)
def test_managed_owned_staging_pins_private_policy_and_activation(
    tmp_path, monkeypatch, capsys, protocol, scenario
):
    from serverfs_mcp.darwin_instance_runtime import _managed_owned_candidate
    from serverfs_mcp.darwin_owned_v2_bootstrap import (
        DarwinOwnedV2BootstrapError,
        load_owned_v2_clients,
    )
    from serverfs_mcp.managed_activation import ActivationRecord, hold_activation, read_record
    from serverfs_mcp.managed_policy_input import owned_core_revision

    if not BRIDGE_PYTHON.is_file():
        pytest.skip("Bridge Python environment is unavailable")
    identity, home, config, env, default, _workspace = _inputs(tmp_path, monkeypatch)
    if scenario.startswith("pair-"):
        config.write_text(
            config.read_text()
            .replace("[agent.codex]\nenabled = true", "[agent.claude]\nenabled = true")
            .replace("['codex']", "['claude']")
            .replace(
                "[agent.claude]\nenabled = true",
                "[agent.claude]\nenabled = true\n[agent.qoder]\nenabled = true",
            )
            .replace("['claude']", "['claude', 'qoder']")
        )
    source = tmp_path / "source"
    source.mkdir(mode=0o700)
    private = source / "serverfs.toml"
    config.rename(private)
    private.chmod(0o600)
    result = darwin_instance_owned_runtime.stage_owned_core_bridge(
        identity,
        private,
        env,
        PORT,
        "synthetic.test",
        tmp_path / "fake-template",
        BRIDGE_PYTHON,
        home=home,
        default_bridge_config=default,
        agent_protocol=protocol,
        managed_owned=True,
    )
    root = instance_service_home(identity, home=home)
    manifest_path = root / "services.json"
    manifest_bytes = manifest_path.read_bytes()
    document = json.loads(manifest_bytes)
    config = root / "serverfs.toml"
    assert config.read_bytes() == private.read_bytes()
    assert stat.S_IMODE(config.stat().st_mode) == 0o600
    assert document["core"]["policy_mode"] == "managed-owned"
    assert "sha256" not in document["core"]
    generation = result["generation"]
    candidate = _managed_owned_candidate(identity, document, root)
    revision = owned_core_revision(candidate, generation)
    assert read_record(root) == ActivationRecord("blocked", revision, generation)
    from serverfs_mcp.darwin_instance_bridge_identity import named_owned_bridge_resources
    from serverfs_mcp.darwin_instance_owned_binding import resolve_owned_v1_startup
    from serverfs_mcp.managed_activation import owner_generation_revision

    resources = named_owned_bridge_resources(identity, home=home)
    binding_path = (
        root / "owned-bridge-v2-binding.json"
        if protocol == "v2"
        else resources.config_path.parent / "owner-scope.json"
    )

    def v1_startup(**kwargs):
        return resolve_owned_v1_startup(
            identity,
            config,
            PORT,
            home=home,
            default_bridge_config=default,
            **kwargs,
        )

    def corrupt_binding(document):
        if protocol == "v2":
            document["workdirs"][0]["secret_hex"] = "ef" * 32
        else:
            document["prepared_generation"] = "f" * 32

    if protocol == "v2":
        assert set(load_owned_v2_clients(identity, config, home=home, staged=True)) == {"workspace"}
        with pytest.raises(DarwinOwnedV2BootstrapError):
            load_owned_v2_clients(identity, config, home=home)
    else:
        assert v1_startup(staged=True)[2] is None
        with pytest.raises(DarwinOwnedBindingError):
            v1_startup()
        assert not (root / "owned-bridge-v2-binding.json").exists()
        assert not (resources.state_dir / "core-grants.json").exists()

    if scenario == "admission":
        invalid_protocol = json.loads(manifest_bytes)
        invalid_protocol["core"]["agent_protocol"] = "invalid"
        manifest_path.write_text(json.dumps(invalid_protocol))
        try:
            with pytest.raises(
                DarwinOwnedBindingError, match="owned v1 protocol selection differs"
            ):
                v1_startup(staged=True)
        finally:
            manifest_path.write_bytes(manifest_bytes)

        owner_revision = owner_generation_revision(generation)
        with (
            hold_activation(root) as write_core,
            hold_activation(resources.state_dir) as write_owner,
        ):
            write_owner(ActivationRecord("authorized", owner_revision, generation))
            write_core(ActivationRecord("authorized", revision, generation))
            admission = v1_startup()[2]
            assert admission is not None
            admission.check()
            write_owner(ActivationRecord("applied", owner_revision, generation))
            write_core(ActivationRecord("applied", revision, generation))
        admission.check()
        config.write_bytes(candidate.snapshot.raw + b"description = 'changed'\n")
        admission.check()  # old process continues only its loaded revision until restart
        with pytest.raises(DarwinOwnedBindingError):
            v1_startup()
        next_revision = owned_core_revision(
            _managed_owned_candidate(identity, document, root),
            generation,
        )
        transaction = "f" * 32
        with hold_activation(root) as write:
            write(ActivationRecord("blocked", next_revision, transaction))
            with pytest.raises(ValueError):
                admission.check()
            write(ActivationRecord("authorized", next_revision, transaction))
            next_admission = v1_startup()[2]
            assert next_admission is not None
            next_admission.check()
            with pytest.raises(ValueError):
                admission.check()
            write(ActivationRecord("applied", next_revision, transaction))
        next_admission.check()
        assert manifest_path.read_bytes() == manifest_bytes
        return

    if scenario == "supervisor":
        import hashlib

        def command():
            return verified_bridge_command(identity, home=home, default_bridge_config=default)

        with pytest.raises(OwnedBridgeSupervisorError):
            command()
        owner_revision = hashlib.sha256(
            b"serverfs-owner-generation-v1\0" + bytes.fromhex(generation)
        ).hexdigest()
        with hold_activation(resources.state_dir) as write:
            write(ActivationRecord("authorized", owner_revision, generation))
            assert command()[-2:] == (str(resources.config_path), "--supervised")
            write(ActivationRecord("applied", owner_revision, generation))

        # An independent launchd Bridge restart must not parse edited Core
        # policy, nor depend on Core's separate activation transaction.
        config.write_text("invalid TOML")
        assert read_record(root).phase == "blocked"
        assert command()[0] == str(BRIDGE_PYTHON)
        with pytest.raises(DarwinOwnedV2BootstrapError):
            load_owned_v2_clients(identity, config, home=home)
        owner = json.loads(resources.config_path.read_bytes())
        resources.config_path.write_text(json.dumps({**owner, "bridge_id": "foreign-owner"}))
        with pytest.raises(OwnedBridgeSupervisorError):
            command()
        resources.config_path.write_text(json.dumps(owner))
        with hold_activation(resources.state_dir) as write:
            write(ActivationRecord("failed", owner_revision, generation))
        with pytest.raises(OwnedBridgeSupervisorError):
            command()
        assert manifest_path.read_bytes() == manifest_bytes
        return

    if scenario != "policy":
        from serverfs_mcp import (
            darwin_instance_owned_lifecycle as lifecycle,
        )
        from serverfs_mcp import (
            darwin_managed_readiness,
            managed_http_probe,
        )

        statuses = {"agent-bridge": "not-registered", "http-origin": "not-registered"}
        events = []

        def manager(owner, operation, component, *, home=None):
            assert owner == identity
            if operation == "status":
                return statuses[component]
            events.append((operation, component))
            if operation == "register":
                assert read_record(root).phase == "authorized"
                owner_phase = read_record(resources.state_dir).phase
                assert owner_phase == (
                    "authorized" if scenario.startswith("pair-") or len(events) <= 2 else "applied"
                )
                statuses[component] = "enabled"
            else:
                assert operation == "unregister"
                statuses[component] = "not-registered"
            return statuses[component]

        monkeypatch.setattr(lifecycle, "_manager", manager)
        monkeypatch.setattr(lifecycle, "_wait_component_stopped", lambda *args, **kwargs: None)
        monkeypatch.setattr(lifecycle, "_bridge_ready", lambda *args, **kwargs: 4111)
        monkeypatch.setattr(lifecycle, "_core_ready", lambda *args, **kwargs: 4222)
        monkeypatch.setattr(
            lifecycle.darwin_service,
            "_launchd_job_present",
            lambda label: (
                statuses[
                    "agent-bridge" if label == identity.macos_label("bridge") else "http-origin"
                ]
                == "enabled"
            ),
        )
        monkeypatch.setattr(darwin_managed_readiness, "effective_revision", lambda *args: revision)
        monkeypatch.setattr(
            managed_http_probe,
            "verify_owned_core",
            lambda *args: scenario != "probe-fails",
        )

        def start():
            return lifecycle.start_owned_pair(
                identity, config, PORT, home=home, default_bridge_config=default
            )

        if scenario == "binding-drift":
            binding = json.loads(binding_path.read_text())
            corrupt_binding(binding)
            binding_path.write_text(json.dumps(binding))
            with pytest.raises(ValueError):
                start()
            assert events == []
            assert read_record(root).phase == "blocked"
            assert read_record(resources.state_dir).phase == "blocked"
        elif scenario in {"initial", "status"} or scenario.startswith(("restart", "pair-")):
            if scenario == "status":
                monkeypatch.setattr(lifecycle.darwin_service, "_launchd_job_pid", lambda _: None)
                staged = lifecycle.owned_instance_status(
                    identity, home=home, default_bridge_config=default
                )
                assert staged["configuration_state"] == "pending"
                assert staged["configured_revision"] == revision
                assert staged["effective_revision"] is None
                assert events == []
            started = start()
            assert started["activation_phase"] == "applied"
            assert started["effective_revision"] == revision
            assert events == [("register", "agent-bridge"), ("register", "http-origin")]
            assert read_record(root).phase == "applied"
            assert read_record(resources.state_dir).phase == "applied"
            with pytest.raises(ValueError):
                start()
            assert len(events) == 2
            if scenario == "status":
                from serverfs_mcp import darwin_instance_runtime as runtime

                monkeypatch.setattr(
                    lifecycle.darwin_service,
                    "_launchd_job_pid",
                    lambda label: 4111 if label == identity.macos_label("bridge") else 4222,
                )
                monkeypatch.setattr(runtime, "_core_listener_owned_by", lambda *_: True)
                monkeypatch.setattr(runtime, "_anonymous_core_401", lambda *_: True)

                def status():
                    return lifecycle.owned_instance_status(
                        identity, home=home, default_bridge_config=default
                    )

                assert status()["configuration_state"] == "applied"
                config.write_bytes(candidate.snapshot.raw + b"description = 'changed'\n")
                expected = owned_core_revision(
                    _managed_owned_candidate(identity, document, root), generation
                )
                pending = status()
                assert pending["configuration_state"] == "pending"
                assert pending["configured_revision"] == expected
                assert pending["effective_revision"] == revision
                # A syntactically valid but foreign binding must not be
                # reported as a verified candidate or replace live evidence.
                original = binding_path.read_bytes()
                binding = json.loads(original)
                corrupt_binding(binding)
                binding_path.write_text(json.dumps(binding))
                invalid = status()
                assert invalid["configuration_state"] == "invalid"
                assert invalid["configured_revision"] is None
                assert invalid["effective_revision"] == revision
                binding_path.write_bytes(original)
                config.write_text("invalid TOML")
                invalid = status()
                assert invalid["configuration_state"] == "invalid"
                assert invalid["effective_revision"] == revision
                assert len(events) == 2
            if scenario.startswith("pair-"):
                import subprocess

                from serverfs_mcp import darwin_managed_lifecycle as managed
                from serverfs_mcp.managed_activation import ActivationError

                # Initialize the existing lease inventory as the real Bridge
                # would do at startup, without invoking any provider.
                subprocess.run(
                    [
                        str(BRIDGE_PYTHON),
                        "-B",
                        "-c",
                        "import sys; from pathlib import Path; "
                        "from serverfs_agent_bridge.config import BridgeConfig; "
                        "from serverfs_agent_bridge.leases import LeaseManager; "
                        "from serverfs_agent_bridge.recovery import ActiveGuardManager; "
                        "c=BridgeConfig.load(Path(sys.argv[1])); "
                        "LeaseManager(c.lock_dir,lease_ids=c.policies.lease_ids()); "
                        "ActiveGuardManager(c.lock_dir)",
                        str(resources.config_path),
                    ],
                    check=True,
                    capture_output=True,
                    timeout=15,
                )
                old_binding = json.loads(binding_path.read_bytes())
                installed = (resources.config_path.parent / "owner-installation.json").read_bytes()
                config.write_bytes(
                    candidate.snapshot.raw.replace(
                        b"['claude', 'qoder']",
                        b"['claude']",
                    )
                )
                assert config.read_bytes() != candidate.snapshot.raw

                def launchd_pid(label):
                    key = (
                        "agent-bridge" if label == identity.macos_label("bridge") else "http-origin"
                    )
                    return (
                        (4111 if key == "agent-bridge" else 4222)
                        if (statuses[key] == "enabled")
                        else None
                    )

                monkeypatch.setattr(lifecycle.darwin_service, "_launchd_job_pid", launchd_pid)
                monkeypatch.setattr(
                    lifecycle.darwin_service, "_wait_process_exit", lambda *a, **kw: None
                )
                monkeypatch.setattr(managed.runtime, "_manager", manager)
                monkeypatch.setattr(
                    managed.runtime, "_wait_component_stopped", lambda *a, **kw: None
                )
                monkeypatch.setattr(
                    managed.runtime, "_assert_available_port", lambda *a, **kw: None
                )
                monkeypatch.setattr(
                    darwin_managed_readiness,
                    "effective_revision",
                    lambda *args: read_record(root).revision,
                )
                monkeypatch.setattr(
                    managed_http_probe,
                    "verify_owned_core",
                    lambda *args: scenario != "pair-probe-fails",
                )

                def restart():
                    return managed.restart_managed_owned_core(
                        identity, home=home, default_bridge_config=default
                    )

                if scenario in {"pair-restart", "pair-operator"}:
                    if scenario == "pair-operator":
                        from serverfs_mcp import darwin_bridge_policy, instance_operator

                        monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
                        monkeypatch.setattr(
                            darwin_bridge_policy, "bridge_config_path", lambda *, env=None: default
                        )
                        monkeypatch.setattr(
                            managed.runtime, "_core_listener_owned_by", lambda *_: True
                        )
                        monkeypatch.setattr(managed.runtime, "_anonymous_core_401", lambda *_: True)
                        args = ["--instance", identity.instance_id, "--json"]
                        assert instance_operator.main(["validate", *args]) == 0
                        pending = json.loads(capsys.readouterr().out)
                        assert pending["configuration_state"] == "pending"
                        assert pending["effective_revision"] == revision
                        assert pending["configured_revision"] != revision
                        assert len(events) == 2
                        assert instance_operator.main(["restart", *args]) == 0
                        output = json.loads(capsys.readouterr().out)
                        assert output["configured_revision"] == output["effective_revision"]
                    else:
                        output = restart()
                        assert output["owner_restarted"] is True
                    assert output["configuration_state"] == "applied"
                    assert read_record(root).phase == "applied"
                    assert read_record(resources.state_dir).phase == "applied"
                    assert events[2:] == [
                        ("unregister", "http-origin"),
                        ("unregister", "agent-bridge"),
                        ("register", "agent-bridge"),
                        ("register", "http-origin"),
                    ]
                else:
                    with pytest.raises(ActivationError, match="explicit recovery"):
                        restart()
                    assert read_record(root).phase == "failed"
                    assert read_record(resources.state_dir).phase == "failed"
                    assert set(statuses.values()) == {"not-registered"}
                binding = json.loads(binding_path.read_bytes())
                if protocol == "v2":
                    assert binding["generation"] != old_binding["generation"]
                    assert binding["workdirs"][0]["key_id"] == old_binding["workdirs"][0]["key_id"]
                    assert (
                        binding["workdirs"][0]["secret_hex"]
                        == (old_binding["workdirs"][0]["secret_hex"])
                    )
                else:
                    assert binding["prepared_generation"] != old_binding["prepared_generation"]
                    assert not (resources.state_dir / "core-grants.json").exists()
                    assert not (root / "owned-bridge-v2-binding.json").exists()
                assert (resources.config_path.parent / "owner-installation.json").read_bytes() == (
                    installed
                )
            if scenario.startswith("restart"):
                from serverfs_mcp import darwin_managed_lifecycle as managed
                from serverfs_mcp.managed_activation import ActivationError

                owner_gate = (resources.state_dir / "activation.json").read_bytes()
                bridge_bytes = resources.config_path.read_bytes()
                binding_bytes = binding_path.read_bytes()
                config.write_bytes(candidate.snapshot.raw + b"description = 'changed'\n")
                if scenario == "restart-scope-change":
                    config.write_bytes(
                        config.read_bytes().replace(
                            b"[agent.codex]\nenabled = true",
                            b"[agent.codex]\nenabled = true\ncodex_bin = 'other-codex'",
                        )
                    )
                expected = (
                    revision
                    if scenario == "restart-scope-change"
                    else owned_core_revision(
                        _managed_owned_candidate(identity, document, root), generation
                    )
                )

                def launchd_pid(label):
                    if label == identity.macos_label("bridge"):
                        return 4111 if statuses["agent-bridge"] == "enabled" else None
                    return 4222 if statuses["http-origin"] == "enabled" else None

                monkeypatch.setattr(lifecycle.darwin_service, "_launchd_job_pid", launchd_pid)
                monkeypatch.setattr(
                    lifecycle.darwin_service, "_wait_process_exit", lambda *a, **kw: None
                )
                monkeypatch.setattr(managed.runtime, "_manager", manager)
                monkeypatch.setattr(
                    managed.runtime, "_wait_component_stopped", lambda *a, **kw: None
                )
                monkeypatch.setattr(
                    managed.runtime, "_assert_available_port", lambda *a, **kw: None
                )

                def birth(pid):
                    assert pid == 4111
                    changed = scenario == "restart-owner-change" and len(events) > 2
                    return (2, 1) if changed else (1, 1)

                monkeypatch.setattr(darwin_managed_readiness, "process_birth", birth)
                monkeypatch.setattr(
                    darwin_managed_readiness, "effective_revision", lambda *args: expected
                )
                monkeypatch.setattr(
                    managed_http_probe,
                    "verify_owned_core",
                    lambda *args: scenario != "restart-probe-fails",
                )
                with pytest.raises(DarwinOwnedV2BootstrapError):
                    load_owned_v2_clients(identity, config, home=home, _core_update=True)

                def restart():
                    return managed.restart_managed_owned_core(
                        identity, home=home, default_bridge_config=default
                    )

                if scenario == "restart":
                    output = restart()
                    assert output["effective_revision"] == expected
                    assert output["owner_restarted"] is False
                    assert output["configuration_state"] == "applied"
                    assert events[2:] == [
                        ("unregister", "http-origin"),
                        ("register", "http-origin"),
                    ]
                    assert read_record(root).phase == "applied"
                elif scenario == "restart-scope-change":
                    with pytest.raises(ValueError):
                        restart()
                    assert events[2:] == []
                    assert read_record(root).revision == revision
                else:
                    with pytest.raises(ActivationError):
                        restart()
                    assert read_record(root).phase == "failed"
                    assert statuses["http-origin"] == "not-registered"
                    assert all(component == "http-origin" for _, component in events[2:])
                assert statuses["agent-bridge"] == "enabled"
                assert (resources.state_dir / "activation.json").read_bytes() == owner_gate
                assert resources.config_path.read_bytes() == bridge_bytes
                assert binding_path.read_bytes() == binding_bytes
        else:
            with pytest.raises(lifecycle.DarwinOwnedLifecycleError, match="explicit recovery"):
                start()
            assert events == [
                ("register", "agent-bridge"),
                ("register", "http-origin"),
                ("unregister", "http-origin"),
                ("unregister", "agent-bridge"),
            ]
            assert read_record(root).phase == "failed"
            assert read_record(resources.state_dir).phase == "failed"
            with pytest.raises(ValueError):
                start()
            assert len(events) == 4
        assert manifest_path.read_bytes() == manifest_bytes
        return

    # Fixture-only admission; no native registration or provider invocation.
    with hold_activation(root) as write:
        write(ActivationRecord("authorized", revision, generation))
        assert set(load_owned_v2_clients(identity, config, home=home)) == {"workspace"}
        write(ActivationRecord("applied", revision, generation))
    config.write_bytes(candidate.snapshot.raw + b"description = 'updated'\n")
    next_candidate = _managed_owned_candidate(identity, document, root)
    next_revision = owned_core_revision(next_candidate, generation)
    assert next_revision != revision
    with pytest.raises(DarwinOwnedV2BootstrapError):
        load_owned_v2_clients(identity, config, home=home)
    with pytest.raises(DarwinOwnedV2BootstrapError):
        load_owned_v2_clients(identity, config, home=home, staged=True)
    assert manifest_path.read_bytes() == manifest_bytes
    # Only metadata changed; fixture admits the same verified Bridge generation.
    transaction = "f" * 32
    with hold_activation(root) as write:
        write(ActivationRecord("blocked", next_revision, transaction))
        write(ActivationRecord("authorized", next_revision, transaction))
        assert set(load_owned_v2_clients(identity, config, home=home)) == {"workspace"}
        write(ActivationRecord("applied", next_revision, transaction))
    assert manifest_path.read_bytes() == manifest_bytes

    document["core"].pop("policy_mode")
    document["core"].pop("source_env_parent")
    import hashlib

    document["core"]["sha256"] = hashlib.sha256(config.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(document))
    with pytest.raises(DarwinOwnedV2BootstrapError):
        load_owned_v2_clients(identity, config, home=home)


def test_owned_staging_is_private_and_unregistered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    identity, home, config, env, default, _workspace, root, result = _stage(tmp_path, monkeypatch)
    assert result == {
        "instance_id": "owned-one",
        "bridge_mode": "owned",
        "core_port": PORT,
        "state": "staged-not-registered",
    }
    manifest = root / "services.json"
    snapshot = root / "http-origin-environment.json"
    assert stat.S_IMODE(manifest.stat().st_mode) == 0o600
    assert stat.S_IMODE(snapshot.stat().st_mode) == 0o600
    doc = json.loads(manifest.read_text())
    assert doc["owner"] == "v0.25-named-owned-core"
    assert doc["bridge_id"] == identity.instance_id
    assert set(doc["services"]) == {"http-origin", "agent-bridge"}
    assert doc["services"]["http-origin"]["arguments"][-2:] == [
        "--macos-instance",
        identity.instance_id,
    ]
    assert doc["services"]["agent-bridge"]["arguments"] == [
        "-B",
        "-m",
        "serverfs_mcp.darwin_owned_bridge_supervisor",
        "--instance",
        identity.instance_id,
    ]
    assert doc["services"]["agent-bridge"]["bridge_config"] == str(
        root / "data/agent-bridge/bridge.json"
    )
    assert doc["services"]["agent-bridge"]["bridge_python"] == str(BRIDGE_PYTHON)
    assert (root / "data/agent-bridge/bridge.json").is_file()
    assert (root / APP_NAME).is_dir()
    snapshot_data = json.loads(snapshot.read_text())
    assert snapshot_data["SERVERFS_MACOS_INSTANCE_ID"] == identity.instance_id
    assert "synthetic-unit-key" not in manifest.read_text()
    assert snapshot_data["SERVERFS_DATA_HOME"] == str(root / "data")
    assert (
        resolve_owned_core_binding(
            identity,
            config,
            PORT,
            home=home,
            default_bridge_config=default,
            environ={
                "SERVERFS_MACOS_INSTANCE_ID": identity.instance_id,
                "SERVERFS_DATA_HOME": str(root / "data"),
                "SERVERFS_FILE_INGRESS_ENABLED": "false",
            },
        )[1]
        == root / "data/agent-bridge/locks"
    )


@pytest.mark.parametrize(
    "mutate, reason",
    [
        ("wrong_port", "identity"),
        ("wrong_owner", "identity"),
        ("wrong_bridge_id", "identity"),
        ("bridge_args", "launch arguments"),
        ("core_args", "launch arguments"),
        ("toml_drift", "digest"),
        ("snapshot_data_home", "environment"),
    ],
)
def test_owned_wiring_rejects_manifest_and_config_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutate: str, reason: str
) -> None:
    identity, home, config, _env, default, _, root, _ = _stage(tmp_path, monkeypatch)
    manifest = root / "services.json"
    doc = json.loads(manifest.read_text())
    if mutate == "wrong_port":
        doc["core"]["port"] += 1
    elif mutate == "wrong_owner":
        doc["owner"] = "v0.25-named-file-core"
    elif mutate == "wrong_bridge_id":
        doc["bridge_id"] = "other"
    elif mutate == "bridge_args":
        doc["services"]["agent-bridge"]["arguments"][-1] = "/tmp/other.json"
    elif mutate == "core_args":
        doc["services"]["http-origin"]["arguments"][-1] = "wrong"
    elif mutate == "toml_drift":
        config.write_text(config.read_text() + "\n# changed\n")
    elif mutate == "snapshot_data_home":
        snapshot_path = root / "http-origin-environment.json"
        data = json.loads(snapshot_path.read_text())
        data["SERVERFS_DATA_HOME"] = str(tmp_path / "wrong")
        snapshot_path.write_text(json.dumps(data))
        snapshot_path.chmod(0o600)
    if mutate not in {"toml_drift", "snapshot_data_home"}:
        manifest.write_text(json.dumps(doc))
        manifest.chmod(0o600)
    with pytest.raises(DarwinOwnedBindingError, match=reason):
        resolve_owned_core_binding(
            identity,
            config,
            PORT,
            home=home,
            default_bridge_config=default,
            environ={"SERVERFS_MACOS_INSTANCE_ID": identity.instance_id},
        )


@pytest.mark.parametrize(
    "env",
    [
        {"SERVERFS_MACOS_INSTANCE_ID": "other"},
        {"SERVERFS_AGENT_BRIDGE_SOCKET": "/tmp/foreign-bridge.sock"},
        {"SERVERFS_AGENT_LOCK_DIR": "/tmp/foreign-locks"},
        {"SERVERFS_DATA_HOME": "/tmp/foreign-state"},
        {"SERVERFS_FILE_INGRESS_ENABLED": "true"},
    ],
)
def test_named_core_denies_ambient_wiring_injections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    identity, home, config, _, default, _, _, _ = _stage(tmp_path, monkeypatch)
    with pytest.raises(DarwinOwnedBindingError):
        resolve_owned_core_binding(
            identity,
            config,
            PORT,
            home=home,
            default_bridge_config=default,
            environ=env,
        )


def test_owned_stage_refuses_default_writer_conflict_before_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    identity, home, config, env, default, workspace = _inputs(tmp_path, monkeypatch)
    default.write_text(
        json.dumps(
            {"workdirs": [{"alias": "collision", "host_path": str(workspace), "read_only": False}]}
        )
    )
    default.chmod(0o600)
    with pytest.raises(ValueError, match="overlapping writable"):
        darwin_instance_owned_runtime.stage_owned_core_bridge(
            identity,
            config,
            env,
            PORT,
            "synthetic.test",
            tmp_path / "template",
            BRIDGE_PYTHON,
            home=home,
            default_bridge_config=default,
        )
    assert not (home / "Library/Application Support/ServerFS/instances").exists()


def test_owned_supervisor_derives_private_bridge_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    identity, home, config, _, default, _, root, _ = _stage(tmp_path, monkeypatch)
    argv = verified_bridge_command(
        identity,
        home=home,
        default_bridge_config=default,
        environ={"SERVERFS_MACOS_INSTANCE_ID": identity.instance_id},
    )
    assert argv == (
        str(BRIDGE_PYTHON),
        "-B",
        "-m",
        "serverfs_agent_bridge.main",
        "--config",
        str(root / "data/agent-bridge/bridge.json"),
        "--supervised",
    )


def test_owned_supervisor_refuses_tampered_bridge_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    identity, home, _, _, default, _, root, _ = _stage(tmp_path, monkeypatch)
    manifest = root / "services.json"
    document = json.loads(manifest.read_text())
    document["services"]["agent-bridge"]["bridge_python"] = "/tmp/wrong"
    manifest.write_text(json.dumps(document))
    manifest.chmod(0o600)
    with pytest.raises(OwnedBridgeSupervisorError, match="policy"):
        verified_bridge_command(
            identity,
            home=home,
            default_bridge_config=default,
            environ={"SERVERFS_MACOS_INSTANCE_ID": identity.instance_id},
        )


def test_named_owns_only_source_instance_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, home, config, env, default, _ = _inputs(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="independent named owned"):
        darwin_instance_owned_runtime.stage_owned_core_bridge(
            InstanceIdentity(instance_id="owned-one", bridge_mode="disabled"),
            config,
            env,
            PORT,
            "synthetic.test",
            tmp_path / "template",
            BRIDGE_PYTHON,
            home=home,
            default_bridge_config=default,
        )


@pytest.mark.parametrize(
    "flags,expected",
    [
        ([], {}),
        (["--agent-protocol", "v2"], {"agent_protocol": "v2"}),
        (
            ["--agent-protocol", "v2", "--managed-owned"],
            {"agent_protocol": "v2", "managed_owned": True},
        ),
        (
            ["--agent-protocol", "v1", "--managed-owned"],
            {"agent_protocol": "v1", "managed_owned": True},
        ),
        (["--managed-owned"], None),
    ],
)
def test_named_owned_stage_cli_routes_to_owned_mode_without_register(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags,
    expected,
) -> None:
    monkeypatch.setattr(darwin_instance_cli.sys, "platform", "darwin")
    captured = []

    def fake_stage(identity, *_args, **kwargs):
        captured.append((identity.instance_id, identity.bridge_mode, identity.bridge_id, kwargs))
        return {"state": "staged-not-registered"}

    monkeypatch.setattr(darwin_instance_owned_runtime, "stage_owned_core_bridge", fake_stage)
    code = darwin_instance_cli.main(
        [
            "--instance",
            "sandbox",
            "owned-stage",
            "--config",
            str(tmp_path / "toml"),
            "--env-file",
            str(tmp_path / "env"),
            "--http-port",
            str(PORT),
            "--hostname",
            "synthetic.test",
            "--template-app",
            str(tmp_path / "app"),
            "--bridge-python",
            str(BRIDGE_PYTHON),
            *flags,
        ]
    )
    if expected is None:
        assert code != 0 and not captured
        assert "--managed-owned requires explicit --agent-protocol v1 or v2" in (
            capsys.readouterr().err
        )
    else:
        assert code == 0
        assert captured == [("sandbox", "owned", "sandbox", expected)]
        assert json.loads(capsys.readouterr().out)["state"] == "staged-not-registered"


def _owned_connector_files(tmp_path: Path) -> tuple[Path, Path, Path, Path, Path]:
    private = tmp_path / "private"
    binary = private / "synthetic-connector"
    binary.write_text("#!/bin/sh\nexec /bin/sleep 60\n")
    binary.chmod(0o700)
    token = private / "synthetic-cloudflare-token"
    token.write_text("synthetic-cloudflare-only")
    token.chmod(0o600)
    control = private / "synthetic-control"
    control.write_text("synthetic-openai-control")
    control.chmod(0o600)
    bearer = private / "synthetic-bearer"
    bearer.write_text("Bearer synthetic-unit-key")
    bearer.chmod(0o600)
    return binary, token, control, bearer, private


def test_managed_supervisor_gate_rechecks_native_journal(tmp_path, monkeypatch):
    import hashlib
    from types import SimpleNamespace

    from serverfs_mcp import darwin_instance_bridge_identity
    from serverfs_mcp.darwin_owned_bridge_supervisor import managed_owner_gate
    from serverfs_mcp.managed_activation import ActivationError, ActivationRecord, hold_activation

    root = tmp_path.resolve() / "private"
    root.mkdir(mode=0o700)
    state = root / "state"
    state.mkdir(mode=0o700)
    config = root / "bridge.json"
    generation = "a" * 32
    config.write_text(json.dumps({"managed_generation": generation}))
    config.chmod(0o600)
    identity = InstanceIdentity("owner", "owned", "owner")
    monkeypatch.setattr(
        darwin_instance_bridge_identity,
        "named_owned_bridge_resources",
        lambda *_a, **_kw: SimpleNamespace(config_path=config, state_dir=state),
    )
    revision = hashlib.sha256(
        b"serverfs-owner-generation-v1\0" + bytes.fromhex(generation)
    ).hexdigest()
    with hold_activation(state) as write:
        write(ActivationRecord("blocked", revision, "b" * 32))
        with pytest.raises(ActivationError):
            managed_owner_gate(identity)
        write(ActivationRecord("authorized", revision, "b" * 32))
        check = managed_owner_gate(identity)
        check()
        write(ActivationRecord("applied", revision, "b" * 32))
    check()
    with hold_activation(state) as write:
        write(ActivationRecord("blocked", revision, "c" * 32))
        with pytest.raises(ActivationError):
            check()
    config.write_text("{}")
    with pytest.raises(OwnedBridgeSupervisorError, match="legacy startup"):
        managed_owner_gate(identity)


def test_owned_core_can_stage_both_connectors_without_rebinding_bridge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from serverfs_mcp import darwin_instance_runtime as runtime

    identity, home, config, _, default, _, root, _ = _stage(tmp_path, monkeypatch)
    binary, token, control, bearer, _ = _owned_connector_files(tmp_path)
    monkeypatch.setattr(runtime, "_manager", lambda *_args, **_kwargs: "not-registered")
    before = json.loads((root / "services.json").read_text())
    assert (
        runtime.stage_cloudflare_connector(
            identity, binary, token, home=home, default_bridge_config=default
        )["state"]
        == "staged-not-registered"
    )
    tunnel_id = "tunnel_0123456789abcdef0123456789abcdef"
    assert (
        runtime.stage_openai_http_connector(
            identity,
            binary,
            tunnel_id,
            control,
            bearer,
            home=home,
            default_bridge_config=default,
        )["component"]
        == "openai"
    )
    after = json.loads((root / "services.json").read_text())
    assert set(after["services"]) == {"agent-bridge", "http-origin", "cloudflare", "tunnel"}
    assert after["services"]["agent-bridge"] == before["services"]["agent-bridge"]
    assert after["services"]["http-origin"] == before["services"]["http-origin"]
    assert after["services"]["cloudflare"]["core_port"] == PORT
    assert after["services"]["tunnel"]["core_port"] == PORT
    assert "synthetic-unit-key" not in (root / "services.json").read_text()
    assert (
        resolve_owned_core_binding(
            identity,
            config,
            PORT,
            home=home,
            default_bridge_config=default,
            environ={"SERVERFS_MACOS_INSTANCE_ID": identity.instance_id},
        )[1]
        == root / "data/agent-bridge/locks"
    )
    runtime.unstage_openai_http_connector(identity, home=home, default_bridge_config=default)
    runtime.unstage_cloudflare_connector(identity, home=home, default_bridge_config=default)
    assert json.loads((root / "services.json").read_text()) == before
    assert control.exists() and bearer.exists() and token.exists()


@pytest.mark.parametrize(
    "tamper",
    ["wrong_cloudflare_port", "wrong_tunnel_bearer", "unknown_component", "missing_bridge"],
)
def test_owned_connector_manifest_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tamper: str
) -> None:
    from serverfs_mcp import darwin_instance_runtime as runtime

    identity, home, config, _, default, _, root, _ = _stage(tmp_path, monkeypatch)
    binary, token, control, bearer, _ = _owned_connector_files(tmp_path)
    monkeypatch.setattr(runtime, "_manager", lambda *_args, **_kwargs: "not-registered")
    runtime.stage_cloudflare_connector(
        identity, binary, token, home=home, default_bridge_config=default
    )
    runtime.stage_openai_http_connector(
        identity,
        binary,
        "tunnel_0123456789abcdef0123456789abcdef",
        control,
        bearer,
        home=home,
        default_bridge_config=default,
    )
    manifest = root / "services.json"
    doc = json.loads(manifest.read_text())
    if tamper == "wrong_cloudflare_port":
        doc["services"]["cloudflare"]["core_port"] += 1
    elif tamper == "wrong_tunnel_bearer":
        doc["services"]["tunnel"]["core_bearer_file"] = "/tmp/wrong-bearer"
    elif tamper == "unknown_component":
        doc["services"]["alien-service"] = {"executable": "/bin/sh"}
    else:
        del doc["services"]["agent-bridge"]
    manifest.write_text(json.dumps(doc))
    manifest.chmod(0o600)
    with pytest.raises(DarwinOwnedBindingError):
        resolve_owned_core_binding(
            identity,
            config,
            PORT,
            home=home,
            default_bridge_config=default,
        )


def test_owned_connector_lifecycle_is_separate_from_owned_core(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from serverfs_mcp import (
        darwin_instance_owned_lifecycle as lifecycle,
    )
    from serverfs_mcp import (
        darwin_instance_runtime as runtime,
    )

    identity, home, config, _, default, _, root, _ = _stage(tmp_path, monkeypatch)
    binary, token, _, _, _ = _owned_connector_files(tmp_path)
    statuses = {
        "agent-bridge": "enabled",
        "http-origin": "enabled",
        "cloudflare": "not-registered",
        "tunnel": "not-found",
    }
    events = []

    def fake_manager(_id, operation, service, *, home=None):
        assert _id == identity and home == home_path
        events.append((operation, service))
        if operation == "status":
            return statuses[service]
        if operation == "register":
            assert statuses[service] in {"not-registered", "not-found"}
            statuses[service] = "enabled"
            return "enabled"
        if operation == "unregister":
            statuses[service] = "not-registered"
            return "not-registered"
        raise AssertionError(operation)

    home_path = home
    monkeypatch.setattr(runtime, "_manager", fake_manager)
    monkeypatch.setattr(lifecycle, "_manager", fake_manager)
    runtime.stage_cloudflare_connector(
        identity, binary, token, home=home, default_bridge_config=default
    )
    monkeypatch.setattr(runtime, "_wait_component_ready", lambda *_args, **_kw: 4501)
    monkeypatch.setattr(runtime, "_wait_component_stopped", lambda *_args, **_kw: None)
    with pytest.raises(runtime.DarwinInstanceRuntimeError, match="owned Core"):
        runtime.start_component(identity, "core", home=home)
    assert (
        runtime.start_component(identity, "cloudflare", home=home, default_bridge_config=default)[
            "pid"
        ]
        == 4501
    )
    with pytest.raises(lifecycle.DarwinOwnedLifecycleError, match="Connector"):
        lifecycle.stop_owned_core(identity, home=home)
    assert statuses["http-origin"] == "enabled"
    runtime.stop_component(identity, "cloudflare", home=home)
    assert statuses["cloudflare"] == "not-registered"
    assert statuses["agent-bridge"] == "enabled"
    assert ("register", "agent-bridge") not in events
    assert ("unregister", "agent-bridge") not in events


def test_owned_connector_cli_requires_explicit_opt_in(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from serverfs_mcp import darwin_instance_runtime as runtime

    monkeypatch.setattr(darwin_instance_cli.sys, "platform", "darwin")
    requests = []

    def fake_start(identity, component):
        requests.append((identity.instance_id, identity.bridge_mode, component))
        return {"instance_id": identity.instance_id, "component": component}

    monkeypatch.setattr(runtime, "start_component", fake_start)
    assert (
        darwin_instance_cli.main(
            [
                "--instance",
                "sandbox",
                "--owned-connectors",
                "start",
                "--component",
                "cloudflare",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["component"] == "cloudflare"
    assert requests == [("sandbox", "owned", "cloudflare")]
    assert (
        darwin_instance_cli.main(
            [
                "--instance",
                "sandbox",
                "--owned-connectors",
                "owned-stop",
            ]
        )
        == 2
    )
    assert requests == [("sandbox", "owned", "cloudflare")]
