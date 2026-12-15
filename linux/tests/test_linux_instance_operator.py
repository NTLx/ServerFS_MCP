"""Linux host manager: private installed inputs and exact Compose projection."""

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from serverfs_mcp.instance_operator import (
    _OWNER,
    _PROJECT,
    _SLOTS,
    LinuxOperator,
    _deployment,
    _slots,
)
from serverfs_mcp.managed_operator import OperatorRefusal

IMAGE = "sha256:" + "a" * 64
OWNER = "b" * 32
TOKEN = "c" * 64


@pytest.fixture
def operator(tmp_path: Path):
    if os.getuid() == 0:
        pytest.skip("non-root local operator required")
    base = tmp_path.resolve() / "instances"
    root = base / "fixture"
    derived = root / "derived"
    derived.mkdir(parents=True, mode=0o700)
    root.chmod(0o700)
    base.chmod(0o700)
    env = root / ".env"
    env.write_text(
        f"SERVERFS_INSTALLATION_ID={OWNER}\nSERVERFS_IMAGE_ID={IMAGE}\n"
        f"SERVERFS_HTTP_PUBLISH_PORT=18781\nSERVERFS_HTTP_API_KEY={TOKEN}\n"
    )
    env.chmod(0o600)
    data = tmp_path.resolve() / "data-$literal"
    data.mkdir()
    policy = root / "serverfs.toml"
    policy.write_text(f"[[workdirs]]\nalias = 'fixture'\npath = '{data}'\n")
    policy.chmod(0o600)
    return LinuxOperator("fixture", base=base)


@pytest.mark.parametrize("changed", ["candidate", "target"])
def test_publish_refuses_changed_artifact(operator, monkeypatch, changed):
    from serverfs_mcp import instance_operator as module

    target = operator.root / "compose.json"
    module._publish(operator.root, target.name, b"original")
    real_fsync = module.os.fsync

    def inject(fd):
        real_fsync(fd)
        if changed == "target":
            target.write_bytes(b"changed")
        else:
            (operator.root / ".derived-fixture").write_bytes(b"changed")

    with monkeypatch.context() as m:
        m.setattr(module.secrets, "token_hex", lambda _: "fixture")
        m.setattr(module.os, "fsync", inject)
        with pytest.raises(OperatorRefusal, match="CONFIG_CHANGED"):
            module._publish(operator.root, target.name, b"replacement")
    assert target.read_bytes() == (b"changed" if changed == "target" else b"original")
    assert not list(operator.root.glob(".derived-*"))
    module._publish(operator.root, target.name, b"replacement")
    assert target.read_bytes() == b"replacement"


def test_compose_document_pins_image_scope_and_deployment(operator):
    plan = operator._plan(())
    document = operator._compose_document(plan)
    assert set(document["services"]) == {"serverfs-mcp"}
    service = document["services"]["serverfs-mcp"]
    assert service["image"] == IMAGE and "build" not in service
    assert "depends_on" not in service
    assert service["labels"][_OWNER] == OWNER
    assert TOKEN not in json.dumps(document)
    assert service["ports"] == [
        {"target": 8000, "published": "18781", "host_ip": "127.0.0.1", "protocol": "tcp"}
    ]
    assert service["read_only"] and service["cap_drop"] == ["ALL"]
    assert service["security_opt"] == ["no-new-privileges:true"]
    assert len(service["volumes"]) == 2
    assert service["volumes"][0]["source"].endswith("data-$$literal")
    assert service["volumes"][0]["read_only"] is True
    assert service["volumes"][1]["target"] == "/run/serverfs-policy"
    assert service["volumes"][1]["read_only"] is True
    assert not (operator.root / "compose.json").exists()


@pytest.mark.parametrize(
    "suffix",
    [
        "SERVERFS_HTTP_API_KEY=other\n",
        "WORKDIR_01_PATH=/\n",
        "DOCKER_HOST=unix:///tmp/other.sock\n",
    ],
)
def test_deployment_rejects_arbitrary_environment(operator, suffix):
    with pytest.raises(OperatorRefusal, match="PRIVATE_INPUT_UNSAFE"):
        _deployment(operator.raw + suffix.encode())


def test_shared_deployment_mode_is_explicit_and_named(operator):
    deployment = _deployment(
        operator.raw + b"SERVERFS_BRIDGE_ID=owner\nSERVERFS_BRIDGE_MODE=shared\n"
    )
    assert deployment["SERVERFS_BRIDGE_ID"] == "owner"
    assert deployment["SERVERFS_BRIDGE_MODE"] == "shared"
    with pytest.raises(OperatorRefusal, match="PRIVATE_INPUT_UNSAFE"):
        _deployment(operator.raw + b"SERVERFS_BRIDGE_MODE=shared\n")


@pytest.mark.parametrize(
    "suffix",
    [
        f"SERVERFS_CLOUDFLARE_IMAGE_ID={IMAGE}\n",
        "SERVERFS_CLOUDFLARE_HOSTNAME=fixture.invalid\n",
        f"SERVERFS_CLOUDFLARE_IMAGE_ID={IMAGE}\nSERVERFS_CLOUDFLARE_HOSTNAME=-bad.invalid\n",
    ],
)
def test_connector_installation_requires_exact_pair(operator, suffix):
    with pytest.raises(OperatorRefusal, match="PRIVATE_INPUT_UNSAFE"):
        _deployment(operator.raw + suffix.encode())


def test_connector_declaration_and_private_input(operator, monkeypatch):
    from serverfs_mcp.linux_managed_connector import (
        COMMAND,
        ENTRYPOINT,
        TOKEN_TARGET,
    )

    (operator.root / ".env").write_bytes(
        operator.raw
        + f"SERVERFS_CLOUDFLARE_IMAGE_ID={IMAGE}\n".encode()
        + b"SERVERFS_CLOUDFLARE_HOSTNAME=fixture.invalid\n"
    )
    token_file = operator.root / "cloudflare.token"
    token_file.write_text("fixture-only-token-value")
    token_file.chmod(0o600)
    op = LinuxOperator("fixture", base=operator.base)
    document = op._compose_document(op._plan(()))
    core = document["services"]["serverfs-mcp"]
    connector = document["services"]["cloudflared"]
    assert core["networks"] == ["connector_origin", "default"]
    assert set(connector["networks"]) == {"connector_origin", "connector_egress"}
    assert document["networks"]["connector_origin"]["internal"] is True
    assert connector["volumes"][0]["target"] == TOKEN_TARGET
    assert connector["volumes"][0]["read_only"] is True
    assert connector["entrypoint"] == ENTRYPOINT and connector["command"] == COMMAND
    assert "fixture-only-token-value" not in json.dumps(document)
    assert "fixture.invalid" in core["environment"]["SERVERFS_HTTP_ALLOWED_HOSTS"]
    monkeypatch.setattr(op, "_one", lambda *a: {"Id": IMAGE, "Config": {"Env": []}})
    monkeypatch.setattr(op, "_project_records", lambda: {})
    before = op._connector_identity()
    assert before["cloudflared"][0] is None
    token_file.write_text("fixture-only-new-token-value")
    assert op._connector_identity() != before
    token_file.chmod(0o644)
    with pytest.raises(OperatorRefusal, match="PRIVATE_INPUT_UNSAFE"):
        op._connector_identity()


@pytest.mark.parametrize(
    "suffix",
    [
        f"SERVERFS_OPENAI_IMAGE_ID={IMAGE}\n",
        "SERVERFS_OPENAI_TUNNEL_ID=tunnel_fixture123\n",
        f"SERVERFS_OPENAI_IMAGE_ID={IMAGE}\nSERVERFS_OPENAI_TUNNEL_ID=--bad\n",
    ],
)
def test_openai_connector_installation_requires_exact_pair(operator, suffix):
    with pytest.raises(OperatorRefusal, match="PRIVATE_INPUT_UNSAFE"):
        _deployment(operator.raw + suffix.encode())


def test_openai_connector_private_inputs_and_networks(operator, monkeypatch):
    from serverfs_mcp.linux_managed_connector import (
        OPENAI_BEARER_NAME,
        OPENAI_CONTROL_NAME,
        OPENAI_SERVICE,
    )

    (operator.root / ".env").write_bytes(
        operator.raw
        + f"SERVERFS_OPENAI_IMAGE_ID={IMAGE}\n".encode()
        + b"SERVERFS_OPENAI_TUNNEL_ID=tunnel_fixture123\n"
        + f"SERVERFS_CLOUDFLARE_IMAGE_ID={IMAGE}\n".encode()
        + b"SERVERFS_CLOUDFLARE_HOSTNAME=fixture.invalid\n"
    )
    bearer = operator.deployment["SERVERFS_HTTP_API_KEY"]
    for name, content in (
        ("cloudflare.token", "fixture-only-token-value"),
        (OPENAI_CONTROL_NAME, "fixture-only-control-key"),
        (OPENAI_BEARER_NAME, "Bearer " + bearer),
    ):
        path = operator.root / name
        path.write_text(content)
        path.chmod(0o600)
    op = LinuxOperator("fixture", base=operator.base)
    document = op._compose_document(op._plan(()))
    services = document["services"]
    openai = services[OPENAI_SERVICE]
    assert set(services["serverfs-mcp"]["networks"]) == {
        "default",
        "connector_origin",
        "openai_origin",
    }
    assert set(openai["networks"]) == {"openai_origin", "openai_egress"}
    assert not set(openai["networks"]) & set(services["cloudflared"]["networks"])
    assert openai["entrypoint"] == ["/usr/bin/tunnel-client"]
    assert openai["command"][0] == "run"
    assert {m["target"] for m in openai["volumes"]} == {
        "/run/secrets/openai-control-plane-key",
        "/run/secrets/serverfs-core-bearer",
    }
    assert all(m["read_only"] for m in openai["volumes"])
    assert bearer not in json.dumps(document)
    monkeypatch.setattr(op, "_one", lambda *a: {"Id": IMAGE, "Config": {"Env": []}})
    monkeypatch.setattr(op, "_project_records", lambda: {})
    snapshot = op._connector_identity()
    assert set(snapshot) == {"cloudflared", OPENAI_SERVICE}
    assert all(item[0] is None for item in snapshot.values())
    for bad in ("Bearer wrong", "Bearer " + bearer + "\n"):
        (operator.root / OPENAI_BEARER_NAME).write_text(bad)
        with pytest.raises(OperatorRefusal, match="PRIVATE_INPUT_UNSAFE"):
            op._connector_identity()
    (operator.root / OPENAI_BEARER_NAME).write_text("Bearer " + bearer)
    assert op._connector_identity() == snapshot


def test_changed_deployment_refused_before_capture(operator):
    (operator.root / ".env").write_bytes(operator.raw + b"# changed\n")
    with pytest.raises(OperatorRefusal, match="CONFIG_CHANGED"):
        operator._capture()


def test_actual_mount_inventory_and_foreign_project_refused(operator, monkeypatch):
    plan = operator._plan(())
    binding = plan.bindings[0]
    record = {
        "Config": {
            "Labels": {_SLOTS: _slots(plan)},
            "Env": ["SERVERFS_CORE_POLICY_MODE=managed-file-only"],
        },
        "Mounts": [
            {
                "Destination": binding.target,
                "Source": str(binding.source),
                "Type": "bind",
                "RW": False,
            },
            {
                "Destination": "/run/serverfs-policy",
                "Source": str(operator.derived),
                "Type": "bind",
                "RW": False,
            },
        ],
    }
    actual = operator._previous(record)
    assert actual[0].source == binding.source
    assert actual[0].root_id == binding.root_id
    record["Mounts"].append({"Destination": "/var/run/docker.sock", "Type": "bind", "RW": False})
    with pytest.raises(OperatorRefusal, match="NOT_VERIFIED"):
        operator._previous(record)
    monkeypatch.setattr(operator, "_docker", lambda *a, **kw: "one\ntwo")
    with pytest.raises(OperatorRefusal, match="OWNER_AUTH_REQUIRED"):
        operator._container()


def test_invalid_config_keeps_observed_old_revision(operator, monkeypatch):
    from serverfs_mcp.managed_activation import ActivationRecord, hold_activation

    revision = operator._plan(()).revision
    with hold_activation(operator.derived) as write:
        write(ActivationRecord("applied", revision, "d" * 32))
    record = {"Id": "fixture", "State": {"Running": True, "StartedAt": "fixture"}}
    monkeypatch.setattr(operator, "_network_check", lambda: None)
    monkeypatch.setattr(operator, "_container", lambda: record)
    monkeypatch.setattr(operator, "_previous", lambda _: ())
    monkeypatch.setattr(operator, "_anonymous_401", lambda: True)
    monkeypatch.setattr(operator, "_receipt", lambda _: revision)
    operator.config_path().write_text("invalid TOML")
    assert operator.status() == {
        "configuration_state": "invalid",
        "configured_revision": None,
        "effective_revision": revision,
        "component_state": "ready",
    }


def test_foreign_container_cannot_be_adopted(operator, monkeypatch):
    monkeypatch.setattr(operator, "_docker", lambda *a, **kw: "one")
    monkeypatch.setattr(
        operator,
        "_one",
        lambda *a: {
            "Config": {"Labels": {_PROJECT: operator.project, _OWNER: "foreign"}},
            "HostConfig": {},
        },
    )
    with pytest.raises(OperatorRefusal, match="OWNER_AUTH_REQUIRED"):
        operator._container()


def test_shared_operator_only_requests_read_only_attachment(operator, monkeypatch):
    from serverfs_mcp.managed_activation import (
        ActivationRecord,
        hold_activation,
        owner_generation_revision,
    )

    operator.bridge_id = "owner"
    operator.bridge_mode = "shared"
    operator.bridge_root = operator.root.parent.parent / "bridge-private/instances/owner"
    for directory in (
        operator.bridge_root.parent.parent,
        operator.bridge_root.parent,
        operator.bridge_root,
        operator.bridge_root / "bridge",
        operator.bridge_root / "bridge/run",
        operator.bridge_root / "bridge/state",
    ):
        directory.mkdir(mode=0o700)
    with hold_activation(operator.bridge_root / "bridge/state") as write:
        write(ActivationRecord("applied", owner_generation_revision("a" * 32), "c" * 32))
    policy = operator.config_path()
    policy.write_text(
        "[defaults]\nbinary_transfer_enabled = false\n"
        + "[agent]\nenabled = true\n"
        + policy.read_text()
        + "agent_mode = 'review'\n"
    )
    monkeypatch.setattr(operator, "_container", lambda: None)
    receipt = {
        "generation": "a" * 32,
        "revision": "b" * 64,
        "invocation": "c" * 32,
        "slots": {"fixture": "/workdirs/01"},
    }
    calls = []

    def worker(action, payload):
        calls.append(action)
        assert payload["slots"] == receipt["slots"]
        return receipt

    monkeypatch.setattr(operator, "_owner_worker", worker)
    monkeypatch.setattr(operator, "_signed_owner_ready", lambda *args: True)
    assert operator._attachment(operator._capture()) == receipt
    assert calls == ["inspect-shared"]
    receipt["next_generation"] = "d" * 32
    with pytest.raises(OperatorRefusal, match="OWNER_AUTH_REQUIRED"):
        operator._attachment(operator._capture())
    updated_policy = policy.read_text().replace("agent_mode = 'review'", "agent_mode = 'disabled'")
    policy.write_text(updated_policy)
    with pytest.raises(OperatorRefusal, match="OWNER_AUTH_REQUIRED"):
        operator._attachment(operator._capture())


@pytest.mark.parametrize(
    "mode",
    [
        "metadata",
        "narrowing",
        "failure",
        "file-add",
        "file-replace",
        "file-delete",
        "shared-metadata",
    ],
)
def test_owned_operator_restarts_only_selected_components(operator, monkeypatch, mode):
    import hashlib

    from serverfs_mcp import managed_http_probe
    from serverfs_mcp.managed_activation import (
        ActivationFailed,
        ActivationRecord,
        hold_activation,
        lock_active,
        read_record,
    )

    if mode == "shared-metadata":
        operator.bridge_mode = "shared"
        mode = "metadata"
    coordinated = mode in {"narrowing", "failure"}
    operator.bridge_id = "fixture-owner"
    operator.bridge_root = operator.root.parent.parent / "bridge-private/instances/owner"
    # Explicitly protect every intermediate directory; mkdir(parents=True)
    # uses the ambient umask for missing parents.
    for source in (
        operator.bridge_root.parent.parent,
        operator.bridge_root.parent,
        operator.bridge_root,
        operator.bridge_root / "bridge",
        operator.bridge_root / "core-bindings",
        *operator._bridge_mounts().values(),
    ):
        source.mkdir(mode=0o700)
    owner_state = operator.bridge_root / "bridge/state"
    owner_state.mkdir(mode=0o700)
    with hold_activation(owner_state) as write:
        write(ActivationRecord("applied", "e" * 64, "f" * 32))
    owner_gate = (owner_state / "activation.json").read_bytes()
    original_capture = operator._capture
    source = operator.config_path()
    source.write_text("[agent]\nenabled = true\n" + source.read_text() + "agent_mode = 'review'\n")
    if coordinated:
        source.write_text(source.read_text() + "read_only = false\n")
    original_policy = source.read_text()
    extra = operator.root.parent.parent / "extra"
    extra.mkdir()
    replacement = extra.with_name("replacement")
    replacement.mkdir()
    if mode in {"file-replace", "file-delete"}:
        source.write_text(original_policy + f"[[workdirs]]\nalias = 'extra'\npath = '{extra}'\n")
    receipt = {
        "generation": "a" * 32,
        "revision": "b" * 64,
        "invocation": "c" * 32,
        "slots": {"fixture": "/workdirs/01"},
    }
    new_receipt = {**receipt, "generation": "e" * 32, "invocation": "f" * 32}
    published = False

    def attachment(_, *, observation_only=False):
        assert not observation_only
        if not coordinated:
            return receipt
        return (
            new_receipt if published else {**receipt, "next_generation": new_receipt["generation"]}
        )

    monkeypatch.setattr(operator, "_attachment", attachment)
    home = operator.root.parent.parent / "fixture-home"
    app = home / ".local/share/serverfs-agent-bridge/instances/fixture-owner"
    for directory in (
        home,
        home / ".local",
        home / ".local/share",
        home / ".local/share/serverfs-agent-bridge",
        app.parent,
        app,
    ):
        directory.mkdir(mode=0o700)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    from serverfs_mcp.linux_managed_core import OwnedCoreIdentity, plan_owned_core

    initial = plan_owned_core(
        original_capture(), (), owner=OwnedCoreIdentity("fixture", "fixture-owner", "a" * 32)
    )
    record = {
        "Id": "fixture-container",
        "State": {"Running": True, "StartedAt": "initial"},
        "Config": {
            "Labels": {_SLOTS: _slots(initial)},
            "Env": ["SERVERFS_CORE_POLICY_MODE=managed-" + operator.bridge_mode],
        },
        "Mounts": [
            {
                "Destination": binding.target,
                "Source": str(binding.source),
                "Type": "bind",
                "RW": not binding.read_only,
            }
            for binding in initial.bindings
        ]
        + [
            {"Destination": target, "Source": str(path), "Type": "bind", "RW": False}
            for target, path in {
                "/run/serverfs-policy": operator.derived,
                **operator._bridge_mounts(),
            }.items()
        ],
    }
    (operator.derived / "core.json").write_bytes(initial.payload)
    (operator.derived / "core.json").chmod(0o600)
    with hold_activation(operator.derived) as write:
        write(ActivationRecord("applied", initial.revision, "d" * 32))
    source.write_text(original_policy + "description = 'changed metadata'\n")
    if coordinated:
        source.write_text(source.read_text().replace("read_only = false", "read_only = true"))
    elif mode in {"file-add", "file-replace"}:
        target = replacement if mode == "file-replace" else extra
        source.write_text(
            source.read_text() + f"[[workdirs]]\nalias = 'extra'\npath = '{target}'\n"
        )
    calls = []
    monkeypatch.setattr(operator, "_image_check", lambda: None)
    monkeypatch.setattr(operator, "_network_check", lambda: None)
    monkeypatch.setattr(operator, "_container", lambda: record)
    monkeypatch.setattr(
        operator, "_validate_compose", lambda plan: json.dumps(operator._compose_document(plan))
    )
    monkeypatch.setattr(operator, "_anonymous_401", lambda: record["State"]["Running"])
    monkeypatch.setattr(operator, "_receipt", lambda _: read_record(operator.derived).revision)

    def docker(*args, **kwargs):
        assert lock_active(owner_state)
        if not coordinated:
            assert (owner_state / "activation.json").read_bytes() == owner_gate
        else:
            assert read_record(owner_state).phase in {"blocked", "authorized", "failed"}
        calls.append(args)
        if args[0] == "stop":
            record["State"]["Running"] = False
        elif args[0] == "start":
            record["State"].update(Running=True, StartedAt="new")
        else:
            pytest.fail("unexpected Docker operation")

    monkeypatch.setattr(operator, "_docker", docker)
    monkeypatch.setattr(
        managed_http_probe,
        "verify_owned_core",
        lambda port, token, workdirs, **kwargs: (
            workdirs[0].description == "changed metadata"
            and (
                bool(kwargs.get("probe_token")) if operator.bridge_mode == "shared" else not kwargs
            )
        ),
    )

    def worker(action, payload):
        nonlocal published
        assert lock_active(owner_state) and lock_active(operator.derived)
        calls.append((action,))
        gate = read_record(owner_state)
        if action == "apply":
            assert not record["State"]["Running"]
            assert gate.phase == "blocked"
            assert payload["transaction"] == gate.transaction
            assert payload["expected"]["next_generation"] == new_receipt["generation"]
            published = True
            return {"state": "published"}
        if action == "start":
            assert published and gate.phase == "authorized"
            if mode == "failure":
                raise OperatorRefusal("NOT_VERIFIED")
            return {"state": "start"}
        if action == "verify":
            assert published and gate.phase == "authorized"
            return new_receipt
        if action == "stop":
            assert gate.phase == "failed"
            return {"state": "stop"}
        pytest.fail("unexpected owner action")

    def compose(*args, document=None):
        assert mode != "metadata"
        assert read_record(owner_state).phase == ("authorized" if coordinated else "applied")
        assert read_record(operator.derived).phase == "authorized"
        assert args == (
            "up",
            "-d",
            "--no-deps",
            "--no-build",
            "--pull",
            "never",
            "--force-recreate",
            "serverfs-mcp",
        )
        calls.append(("recreate",))
        record["Id"] = "fixture-recreated"
        record["State"].update(Running=True, StartedAt="new")
        record["Config"]["Labels"][_SLOTS] = _slots(plan)
        record["Mounts"] = [
            {
                "Destination": item.target,
                "Source": str(item.source),
                "Type": "bind",
                "RW": not item.read_only,
            }
            for item in plan.bindings
        ] + [item for item in record["Mounts"] if not item["Destination"].startswith("/workdirs/")]

    monkeypatch.setattr(operator, "_owner_worker", worker)
    monkeypatch.setattr(operator, "_compose", compose)
    monkeypatch.setattr(operator, "_signed_owner_ready", lambda generation, slots: True)
    plan = operator._plan(operator._previous(record))
    assert plan.recreate_core == (mode != "metadata")
    service = operator._compose_document(plan)["services"]["serverfs-mcp"]
    assert service["environment"]["SERVERFS_CORE_POLICY_MODE"] == "managed-" + operator.bridge_mode
    assert len(service["volumes"]) == (6 if mode in {"file-add", "file-replace"} else 5)
    assert all(m["read_only"] for m in service["volumes"])
    if mode == "failure":
        with pytest.raises(ActivationFailed):
            operator.restart()
        assert read_record(owner_state).phase == "failed"
        assert read_record(operator.derived).phase == "failed"
        assert not record["State"]["Running"]
        assert calls[-1] == ("stop",)
        return
    result = operator.restart()
    assert result["effective_revision"] == plan.revision
    assert not result["configuration_changed"]
    if mode == "metadata":
        assert calls == [("stop", "-t", "10", "fixture-container"), ("start", "fixture-container")]
        assert (owner_state / "activation.json").read_bytes() == owner_gate
    elif not coordinated:
        assert calls == [("stop", "-t", "10", "fixture-container"), ("recreate",)]
        assert (owner_state / "activation.json").read_bytes() == owner_gate
        assert record["Id"] == "fixture-recreated"
    else:
        assert calls[:3] == [("stop", "-t", "10", "fixture-container"), ("apply",), ("start",)]
        assert ("recreate",) in calls and calls.index(("recreate",)) > calls.index(("verify",))
        gate = read_record(owner_state)
        assert gate.phase == "applied"
        assert (
            gate.revision
            == hashlib.sha256(
                b"serverfs-owner-generation-v1\0" + bytes.fromhex(new_receipt["generation"])
            ).hexdigest()
        )
        assert gate.transaction == read_record(operator.derived).transaction
        assert record["Id"] == "fixture-recreated"
    assert read_record(operator.derived).phase == "applied"
    assert operator.status()["configuration_state"] == "applied"

    # Widening access is deliberately refused before stopping any component.
    before = list(calls)
    applied = source.read_text()
    source.write_text(
        original_policy.replace("read_only = false", "").replace("read_only = true", "")
        + "read_only = false\n"
    )
    with pytest.raises(OperatorRefusal, match="OWNER_AUTH_REQUIRED"):
        operator.restart()
    assert calls == before
    # A parent/child alias could bypass the active owner's lease boundary.
    nested = initial.bindings[0].source / "nested"
    nested.mkdir()
    source.write_text(applied + f"[[workdirs]]\nalias = 'nested'\npath = '{nested}'\n")
    with pytest.raises(OperatorRefusal, match="ROOT_CONFLICT"):
        operator.restart()
    assert calls == before


def test_preview_uses_mount_plan_and_never_mutates(operator, monkeypatch):
    monkeypatch.setattr(operator, "_fresh_owned_staged", lambda: False)
    monkeypatch.setattr(operator, "_image_check", lambda: None)
    monkeypatch.setattr(operator, "_network_check", lambda: None)
    monkeypatch.setattr(operator, "_container", lambda: {"Id": "existing-container"})
    monkeypatch.setattr(operator, "_previous", lambda _record: ())
    plan = SimpleNamespace(revision="b" * 64, recreate_core=True)
    monkeypatch.setattr(
        operator,
        "_plan_with_candidate",
        lambda _previous, candidate, *, observation_only: (
            (candidate, plan) if observation_only else pytest.fail("preview took apply path")
        ),
    )
    monkeypatch.setattr(operator, "_validate_compose", lambda _plan: "validated")
    monkeypatch.setattr(operator, "_capability_diff", lambda *_: None)
    monkeypatch.setattr(
        operator,
        "status",
        lambda **kwargs: {
            "configured_revision": "b" * 64,
            "effective_revision": "a" * 64,
            "configuration_state": "pending",
            "component_state": "ready",
        },
    )
    monkeypatch.setattr(
        operator,
        "_docker",
        lambda *_args: pytest.fail("preview must not mutate Docker state"),
    )

    result = operator.preview()

    assert result["outcome"] == "ok"
    assert result["container_action"] == "recreate"
    assert result["container_recreation_required"] is True
    assert result["restart_required"] is True
    assert result["affected_components"] == ["core"]


def test_preview_does_not_contact_unverified_core(operator, monkeypatch):
    from serverfs_mcp import managed_http_probe

    candidate = operator._capture()
    monkeypatch.setattr(operator, "_network_check", lambda: None)
    monkeypatch.setattr(operator, "_container", lambda: None)
    monkeypatch.setattr(
        managed_http_probe,
        "read_effective_capabilities",
        lambda *_: pytest.fail("unverified origin must not receive credentials"),
    )
    assert operator._capability_diff(candidate, {"component_state": "stopped"}) is None
    assert (
        operator._capability_diff(
            candidate, {"component_state": "ready", "effective_revision": "a" * 64}
        )
        is None
    )


@pytest.mark.parametrize(
    "scenario",
    [
        "success",
        "pending",
        "wrong-version",
        "failed-start",
        "connector-drift",
        "ingress-success",
        "ingress-failure",
    ],
)
def test_explicit_file_only_upgrade_preserves_selector_and_fences_failure(
    operator, monkeypatch, scenario
):
    from serverfs_mcp import linux_managed_upgrade as upgrade
    from serverfs_mcp.instance_operator import _publish
    from serverfs_mcp.managed_activation import (
        ActivationChanged,
        ActivationFailed,
        ActivationRecord,
        hold_activation,
        read_record,
    )

    target = "sha256:" + "d" * 64
    paired = scenario.startswith("ingress-")
    if paired:
        (operator.root / ".env").write_bytes(
            operator.raw
            + b"SERVERFS_FILE_INGRESS_ENABLED=true\n"
            + b"SERVERFS_FILE_INGRESS_ALLOWED_HOSTS=files.example.invalid\n"
        )
        operator = LinuxOperator("fixture", base=operator.base)
    initial = operator._capture()
    plan = operator._plan_candidate(initial, (), None)
    _publish(operator.derived, "core.json", plan.payload)
    _publish(operator.root, "compose.json", IMAGE.encode())
    with hold_activation(operator.derived) as write:
        write(ActivationRecord("applied", plan.revision, "e" * 32))
    record = {"Id": "old", "Image": IMAGE, "State": {"Running": True, "StartedAt": "old"}}
    sidecar = {
        "Id": "old-ingress",
        "Image": IMAGE,
        "State": {"Running": True, "Health": {"Status": "healthy"}, "StartedAt": "old"},
    }
    calls = []
    connector_receipt = {"cloudflared": (("connector", True, "started"), (b"credential",))}

    def inspect(op, records):
        assert records["serverfs-mcp"] == record
        assert op.image == record["Image"]
        return record.copy()

    def inspect_ingress(op, records):
        assert paired and records[upgrade._INGRESS] == sidecar
        assert op.image == sidecar["Image"]
        return sidecar.copy()

    def inventory(op):
        return {"serverfs-mcp": record} | ({upgrade._INGRESS: sidecar} if paired else {})

    def docker(*args, **kwargs):
        assert not kwargs
        assert args[:3] == ("stop", "-t", "10")
        assert read_record(operator.derived).phase in {"blocked", "failed"}
        if paired and args[3] == sidecar["Id"]:
            assert not record["State"]["Running"]
            sidecar["State"]["Running"] = False
            calls.append("stop-ingress")
        else:
            assert args[3] == record["Id"]
            record["State"]["Running"] = False
            calls.append("stop")

    def compose(op, *args, document):
        assert args == (
            "up",
            "-d",
            "--no-deps",
            "--no-build",
            "--pull",
            "never",
            "--force-recreate",
            args[-1],
        )
        assert op.image == target and document == target
        assert read_record(operator.derived).phase == "authorized"
        assert record["State"]["Running"] is False
        if paired and args[-1] == upgrade._INGRESS:
            assert not sidecar["State"]["Running"]
            sidecar.update(
                Id="new-ingress",
                Image=target,
                State={"Running": True, "Health": {"Status": "healthy"}, "StartedAt": "new"},
            )
            calls.append("start-ingress")
            if scenario == "ingress-failure":
                raise OSError("injected sidecar startup failure")
            return
        assert args[-1] == "serverfs-mcp"
        if paired:
            assert sidecar["Image"] == target and sidecar["State"]["Running"]
        record.update(Id="new", Image=target, State={"Running": True, "StartedAt": "new"})
        calls.append("start")
        if scenario == "connector-drift":
            connector_receipt["cloudflared"] = (("connector", True, "changed"), (b"credential",))
        if scenario == "failed-start":
            raise OSError("injected failure")

    def status(op, *, observation_only):
        assert observation_only
        return {
            "configuration_state": "pending" if scenario == "pending" else "applied",
            "component_state": "ready",
            "effective_revision": plan.revision,
        }

    monkeypatch.setattr(LinuxOperator, "_image_check", lambda self: None)
    monkeypatch.setattr(LinuxOperator, "_core_record", inspect)
    monkeypatch.setattr(LinuxOperator, "_project_records", inventory)
    monkeypatch.setattr(LinuxOperator, "_ingress_record", inspect_ingress)
    monkeypatch.setattr(
        LinuxOperator,
        "_ingress_identity",
        lambda self: (sidecar["Id"], sidecar["State"]["StartedAt"]),
    )
    monkeypatch.setattr(LinuxOperator, "_previous", lambda self, row: plan.bindings)
    monkeypatch.setattr(LinuxOperator, "_validate_compose", lambda self, p: self.image)
    monkeypatch.setattr(LinuxOperator, "status", status)
    monkeypatch.setattr(LinuxOperator, "_docker", staticmethod(docker))
    monkeypatch.setattr(LinuxOperator, "_compose", compose)
    monkeypatch.setattr(LinuxOperator, "_anonymous_401", lambda self: True)
    monkeypatch.setattr(LinuxOperator, "_receipt", lambda self, row: plan.revision)
    monkeypatch.setattr(upgrade, "_network_identity", lambda op, cid: "network")
    monkeypatch.setattr(
        LinuxOperator, "_connector_identity", lambda self, *args: connector_receipt.copy()
    )
    monkeypatch.setattr(upgrade, "verify_file_core", lambda *args: True)
    monkeypatch.setattr(
        upgrade,
        "_image_version",
        lambda op: "0.30.0" if op.image == target or scenario == "wrong-version" else "0.29.0",
    )

    if scenario in {"pending", "wrong-version"}:
        with pytest.raises(OperatorRefusal, match="NOT_VERIFIED"):
            upgrade.upgrade_core("fixture", target, base=operator.base)
        assert calls == []
        assert (operator.root / ".env").read_bytes() == operator.raw
        assert read_record(operator.derived).phase == "applied"
    elif scenario in {"failed-start", "connector-drift"}:
        expected_error = ActivationChanged if scenario == "connector-drift" else ActivationFailed
        with pytest.raises(expected_error):
            upgrade.upgrade_core("fixture", target, base=operator.base)
        assert calls == ["stop", "start", "stop"]
        assert not record["State"]["Running"]
        assert read_record(operator.derived).phase == "failed"
        assert LinuxOperator("fixture", base=operator.base).image == target
    elif scenario == "ingress-failure":
        with pytest.raises(ActivationFailed):
            upgrade.upgrade_core("fixture", target, base=operator.base)
        assert calls == ["stop", "stop-ingress", "start-ingress", "stop-ingress"]
        assert not record["State"]["Running"] and not sidecar["State"]["Running"]
        assert read_record(operator.derived).phase == "failed"
        assert LinuxOperator("fixture", base=operator.base).image == target
    else:
        result = upgrade.upgrade_core("fixture", target, base=operator.base)
        assert result["configuration_state"] == "applied"
        if paired:
            assert calls == ["stop", "stop-ingress", "start-ingress", "start"]
        else:
            assert calls == ["stop", "start"]
        assert read_record(operator.derived).phase == "applied"
        new = LinuxOperator("fixture", base=operator.base)
        assert new.deployment == {**operator.deployment, "SERVERFS_IMAGE_ID": target}
        assert new._capture() == initial

    assert (operator.derived / "core.json").read_bytes() == plan.payload
    assert operator.config_path().read_bytes() == initial.snapshot.raw


def test_explicit_upgrade_refuses_unverified_bridge_before_native_mutation(operator, monkeypatch):
    from serverfs_mcp import linux_managed_upgrade as upgrade

    home = operator.base.parent / "isolated-home"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    selector = operator.raw + b"SERVERFS_BRIDGE_ID=owner\nSERVERFS_BRIDGE_MODE=owned\n"
    (operator.root / ".env").write_bytes(selector)
    target = "sha256:" + "d" * 64
    monkeypatch.setattr(
        upgrade, "_image_version", lambda op: "0.30.0" if op.image == target else "0.29.0"
    )
    monkeypatch.setattr(LinuxOperator, "_image_check", lambda self: None)
    monkeypatch.setattr(LinuxOperator, "_docker", lambda *args: pytest.fail("native mutation"))
    monkeypatch.setattr(LinuxOperator, "_project_records", lambda self: {})
    with pytest.raises((OSError, OperatorRefusal, upgrade.ActivationError)):
        upgrade.upgrade_core("fixture", target, base=operator.base)
    assert (operator.root / ".env").read_bytes() == selector
    assert not (operator.derived / "activation.json").exists()
    assert not list(home.iterdir())
