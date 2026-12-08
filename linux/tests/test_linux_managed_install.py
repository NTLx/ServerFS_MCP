"""Fresh named managed installation: no daemon mutations."""

import json
import os
from pathlib import Path

import pytest

from serverfs_mcp.instance_operator import LinuxOperator
from serverfs_mcp.linux_managed_install import stage_file_only
from serverfs_mcp.managed_operator import OperatorRefusal

IMAGE = "sha256:" + "a" * 64


@pytest.fixture
def inputs(tmp_path, monkeypatch):
    if os.getuid() == 0:
        pytest.skip("non-root local operator required")
    tmp_path.chmod(0o700)
    source = tmp_path / "input"
    source.mkdir(mode=0o700)
    config = source / "serverfs.toml"
    data = tmp_path / "data"
    data.mkdir()
    config.write_text(f"[[workdirs]]\nalias = 'docs'\npath = '{data}'\n")
    config.chmod(0o600)
    base = tmp_path / "instances"
    base.mkdir(mode=0o700)
    calls = []
    responses = {}

    def docker(*args):
        calls.append(args)
        if args in responses:
            return responses[args]
        if args == ("image", "inspect", IMAGE):
            return json.dumps(
                [
                    {
                        "Id": IMAGE,
                        "Config": {
                            "Labels": {
                                "io.modelcontextprotocol.server.name": "io.github.NTLx/serverfs-mcp"
                            }
                        },
                    }
                ]
            )
        if args[:2] in {("ps", "-aq"), ("network", "ls")}:
            return ""
        raise AssertionError(args)

    monkeypatch.setattr(LinuxOperator, "_docker", staticmethod(docker))
    return config, base, calls, responses


def test_fresh_install_uses_existing_manager(inputs):
    config, base, calls, _ = inputs
    result = stage_file_only("blue", config, IMAGE, 18781, base=base)
    assert result == {
        "instance_id": "blue",
        "component": "core",
        "staged": True,
        "configuration_state": "pending",
    }
    op = LinuxOperator("blue", base=base)
    assert op.image == IMAGE and op.port == 18781 and op.bridge_id is None
    assert op.config_path().read_bytes() == config.read_bytes()
    assert op._plan(()).bindings[0].read_only
    assert not list(op.derived.iterdir())
    assert set(p.name for p in op.root.iterdir()) == {"serverfs.toml", ".env", "derived"}
    assert op.root.stat().st_mode & 0o777 == 0o700
    assert (op.root / ".env").stat().st_mode & 0o777 == 0o600
    assert op.deployment["SERVERFS_HTTP_API_KEY"] not in json.dumps(result)
    assert all(c[:2] in {("image", "inspect"), ("ps", "-aq"), ("network", "ls")} for c in calls)


def test_existing_target_is_not_adopted(inputs):
    config, base, _, _ = inputs
    stage_file_only("blue", config, IMAGE, 18781, base=base)
    original = (base / "blue/.env").read_bytes()
    with pytest.raises(OperatorRefusal):
        stage_file_only("blue", config, IMAGE, 18782, base=base)
    assert (base / "blue/.env").read_bytes() == original


@pytest.mark.parametrize("collision", ["container", "network", "name", "image"])
def test_refuse_foreign_inventory(inputs, collision):
    config, base, _, responses = inputs
    from serverfs_mcp.instance_identity import InstanceIdentity

    project = InstanceIdentity("blue").linux_compose_project()
    label = f"label=com.docker.compose.project={project}"
    command, response = {
        "container": (("ps", "-aq", "--filter", label), "foreign"),
        "network": (("network", "ls", "-q", "--filter", label), "foreign"),
        "name": (("network", "ls", "--format", "{{.Name}}"), project + "_default"),
        "image": (("image", "inspect", IMAGE), "[]"),
    }[collision]
    responses[command] = response
    with pytest.raises(OperatorRefusal):
        stage_file_only("blue", config, IMAGE, 18781, base=base)
    assert not (base / "blue").exists()


def test_source_edit_leaves_no_installation_selector(inputs, monkeypatch):
    config, base, _, _ = inputs
    original = LinuxOperator._docker
    inspections = 0

    def docker(*args):
        nonlocal inspections
        if args == ("image", "inspect", IMAGE):
            inspections += 1
            if inspections == 2:
                config.write_text(config.read_text() + "read_only = false\n")
        return original(*args)

    monkeypatch.setattr(LinuxOperator, "_docker", staticmethod(docker))
    with pytest.raises(OperatorRefusal, match="CONFIG_CHANGED"):
        stage_file_only("blue", config, IMAGE, 18781, base=base)
    assert not (base / "blue/.env").exists()


def test_cli_parser():
    from serverfs_mcp.cli import build_parser

    args = build_parser().parse_args(
        [
            "stage-file-only",
            "--instance",
            "blue",
            "--config",
            "/private/serverfs.toml",
            "--image-id",
            IMAGE,
            "--http-port",
            "18781",
        ]
    )
    assert args.command == "stage-file-only"
    assert args.config == Path("/private/serverfs.toml") and args.http_port == 18781


@pytest.fixture
def owned_inputs(inputs, monkeypatch):
    from serverfs_mcp import linux_managed_install as install
    from serverfs_mcp.managed_activation import (
        ActivationRecord,
        hold_activation,
        owner_generation_revision,
    )

    config, _, calls, responses = inputs
    home = config.parent.parent / "home"
    monkeypatch.setenv("HOME", str(home))
    for relative in (
        ".",
        ".config",
        ".config/serverfs",
        ".config/serverfs/instances",
        ".config/serverfs-agent-bridge",
        ".config/serverfs-agent-bridge/instances",
        ".config/serverfs-agent-bridge/instances/owner",
        ".config/serverfs-agent-bridge/instances/owner/bridge",
        ".config/serverfs-agent-bridge/instances/owner/bridge/state",
        ".local",
        ".local/share",
        ".local/share/serverfs-agent-bridge",
        ".local/share/serverfs-agent-bridge/instances",
        ".local/share/serverfs-agent-bridge/instances/owner",
    ):
        (home / relative).mkdir(mode=0o700)
    config.write_text(config.read_text() + "repo_ops_enabled = true\n")
    state = home / ".config/serverfs-agent-bridge/instances/owner/bridge/state"
    gen = "b" * 32
    with hold_activation(state) as write:
        write(ActivationRecord("blocked", owner_generation_revision(gen), gen))
    receipt = {
        "generation": gen,
        "slots": {"docs": "/workdirs/01"},
        "revision": "c" * 64,
        "invocation": None,
    }

    def worker(bridge, module, args, payload):
        assert bridge == "owner"
        assert module == "serverfs_agent_bridge.linux_managed_owner_update"
        assert args == ["inspect-staged", "--core-id", "blue"]
        assert payload["slots"] == {"docs": "/workdirs/01"}
        return receipt.copy()

    monkeypatch.setattr(install, "_installed_owner_worker", worker)
    monkeypatch.setattr(LinuxOperator, "_validate_compose", lambda self, plan: "{}")
    return install, config, state, receipt, calls, responses


def test_owned_stage_and_first_activation(owned_inputs, monkeypatch):
    from serverfs_mcp.managed_activation import read_record

    install, config, state, receipt, calls, _ = owned_inputs
    install.stage_owned("blue", config, IMAGE, 18781, "owner")
    op = LinuxOperator("blue")
    snapshot = install.fresh_owned_snapshot(op)
    candidate, plan = snapshot[:2]
    assert op.validate()["configuration_state"] == "pending"
    assert op.status()["effective_revision"] is None
    assert read_record(op.derived).phase == "blocked"
    assert read_record(state).phase == "blocked"
    assert not (op.root / "compose.json").exists()
    assert all(c[:2] in {("image", "inspect"), ("ps", "-aq"), ("network", "ls")} for c in calls)
    events = []
    live = None

    def worker(action, payload):
        assert read_record(state).phase == "authorized"
        if action == "start-staged":
            assert read_record(op.derived).phase == "blocked"
            events.append("owner")
            return {"state": action}
        assert action == "verify"
        return {**receipt, "invocation": "d" * 32}

    def compose(*args, document=None):
        nonlocal live
        assert events == ["owner"]
        assert read_record(op.derived).phase == "authorized"
        assert read_record(state).phase == "authorized"
        assert "--no-build" in args and "never" in args
        events.append("core")
        live = {"Id": "container", "State": {"Running": True, "StartedAt": "now"}}

    monkeypatch.setattr(op, "_owner_worker", worker)
    monkeypatch.setattr(op, "_signed_owner_ready", lambda *args: True)
    monkeypatch.setattr(op, "_compose", compose)
    monkeypatch.setattr(op, "_container", lambda: live)
    monkeypatch.setattr(op, "_previous", lambda record: plan.bindings if record else ())
    monkeypatch.setattr(op, "_receipt", lambda record: plan.revision)
    monkeypatch.setattr(op, "_anonymous_401", lambda: True)
    monkeypatch.setattr(
        install,
        "verify_owned_core",
        lambda port, bearer, workdirs: port == op.port and workdirs == candidate.workdirs,
    )
    result = op.restart()
    assert events == ["owner", "core"]
    assert result["effective_revision"] == plan.revision
    assert read_record(op.derived).phase == read_record(state).phase == "applied"


def test_owned_start_failure_fences_both(owned_inputs, monkeypatch):
    from serverfs_mcp.managed_activation import ActivationFailed, read_record

    install, config, state, _, _, _ = owned_inputs
    install.stage_owned("blue", config, IMAGE, 18781, "owner")
    op = LinuxOperator("blue")
    events = []

    def worker(action, payload):
        events.append(action)
        if action == "start-staged":
            raise OSError("start failed")
        assert action == "stop"
        assert read_record(state).phase == read_record(op.derived).phase == "failed"
        return {"state": action}

    monkeypatch.setattr(op, "_owner_worker", worker)
    with pytest.raises(ActivationFailed, match="recovery required"):
        op.restart()
    assert events == ["start-staged", "stop"]
    assert not op._fresh_owned_staged()


def test_owned_receipt_change_preflight_refuses_before_staging(owned_inputs):
    install, config, _, receipt, _, _ = owned_inputs
    receipt["slots"] = {"docs": "/workdirs/02"}
    with pytest.raises(OperatorRefusal, match="OWNER_AUTH_REQUIRED"):
        install.stage_owned("blue", config, IMAGE, 18781, "owner")
    assert not (Path.home() / ".config/serverfs/instances/blue").exists()


def test_owned_candidate_change_is_not_adopted(owned_inputs):
    install, config, state, _, _, _ = owned_inputs
    install.stage_owned("blue", config, IMAGE, 18781, "owner")
    op = LinuxOperator("blue")
    op.config_path().write_text(op.config_path().read_text() + "description = 'changed'\n")
    with pytest.raises(OperatorRefusal):
        op.validate()
    assert op.status()["configuration_state"] == "failed"
    assert not (op.root / "compose.json").exists()
