"""Source-only macOS v0.25 owned Bridge private config staging regressions."""

from __future__ import annotations

import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest

from serverfs_agent_bridge.config import BridgeConfig
from serverfs_agent_bridge.errors import BridgeError
from serverfs_agent_bridge.macos_owned_config import (
    check_named_owned_config,
    named_socket_path,
    stage_named_owned_config,
    stage_named_owned_v2_config,
)

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="native macOS only")


def _home(tmp_path: Path, identifier: str = "named-stage") -> Path:
    base = tmp_path / "Library/Application Support/ServerFS/instances"
    app = base / identifier / "service-manager" / "data"
    app.mkdir(parents=True, mode=0o700)
    for parent in (base, base / identifier, app.parent, app):
        parent.chmod(0o700)
    return app / "agent-bridge"


def _request(workdir: Path, *, fake: bool = True) -> dict:
    return {
        "enable_fake_runtime": fake,
        "workdirs": [
            {
                "alias": "repo",
                "host_path": str(workdir),
                "read_only": False,
                "agent_mode": "review",
                "agent_runtimes": ["fake"] if fake else [],
            }
        ],
    }


def test_owned_bridge_renders_valid_private_new_config(tmp_path: Path) -> None:
    workdir = tmp_path / "repo"
    workdir.mkdir()
    home = _home(tmp_path)
    result = stage_named_owned_config("named-stage", home, _request(workdir), allow_test_fake=True)
    assert result == {
        "instance_id": "named-stage",
        "state": "staged-not-registered",
        "private_config": "verified",
        "workdirs": 1,
    }
    config_path = home / "bridge.json"
    assert stat.S_IMODE(config_path.stat().st_mode) == 0o600
    assert all(
        stat.S_IMODE(folder.stat().st_mode) == 0o700
        for folder in (home, home / "state", home / "locks")
    )
    actual = BridgeConfig.load(config_path)
    assert actual.socket_path == named_socket_path("named-stage")
    assert actual.allowed_peer_uid == os.getuid()
    assert actual.allowed_peer_gid is None
    assert actual.state_dir == home / "state"
    assert actual.lock_dir == home / "locks"
    assert actual.enable_fake_runtime is True
    assert actual.policies.get("repo").host_path == workdir
    assert not actual.socket_path.exists()
    assert not actual.socket_path.parent.exists()
    assert "jev" not in json.loads(config_path.read_text())
    assert "proxy" not in json.loads(config_path.read_text())


def test_owned_bridge_refuses_fake_in_production_mode(tmp_path: Path) -> None:
    workdir = tmp_path / "repo"
    workdir.mkdir()
    home = _home(tmp_path)
    with pytest.raises(BridgeError, match="fake runtime"):
        stage_named_owned_config("named-stage", home, _request(workdir))
    assert not home.exists()


def test_owned_bridge_never_overwrites_existing_private_config(tmp_path: Path) -> None:
    workdir = tmp_path / "repo"
    workdir.mkdir()
    home = _home(tmp_path)
    stage_named_owned_config("named-stage", home, _request(workdir), allow_test_fake=True)
    previous = (home / "bridge.json").read_bytes()
    with pytest.raises(BridgeError, match="already exists"):
        stage_named_owned_config("named-stage", home, _request(workdir), allow_test_fake=True)
    assert (home / "bridge.json").read_bytes() == previous


def test_owned_bridge_refuses_wrong_owner_and_private_mode(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    home = _home(tmp_path)
    with pytest.raises(BridgeError, match="instance ID disagrees"):
        stage_named_owned_config("another", home, _request(root), allow_test_fake=True)
    parent = home.parent
    parent.chmod(0o755)
    with pytest.raises(BridgeError, match="not private"):
        stage_named_owned_config("named-stage", home, _request(root), allow_test_fake=True)
    assert not home.exists()


def test_owned_bridge_rejects_unowned_or_unsafe_socket_namespace(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    home = _home(tmp_path)
    occupied = named_socket_path("named-stage").parent
    if occupied.exists():
        pytest.skip("named test socket namespace already belongs to another process")
    try:
        occupied.mkdir(mode=0o700)
        with pytest.raises(BridgeError, match="occupied"):
            stage_named_owned_config("named-stage", home, _request(root), allow_test_fake=True)
        assert not home.exists()
    finally:
        occupied.rmdir()


def test_owned_bridge_private_config_rejects_invalid_workdirs(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    home = _home(tmp_path)
    invalid = _request(root)
    invalid["workdirs"][0]["read_only"] = "false"
    with pytest.raises(BridgeError):
        stage_named_owned_config("named-stage", home, invalid, allow_test_fake=True)
    assert not home.exists()


def test_owned_bridge_check_proves_policy_sync_and_no_mutation(tmp_path: Path) -> None:
    workdir = tmp_path / "repo"
    workdir.mkdir()
    home = _home(tmp_path)
    policy = _request(workdir)
    stage_named_owned_config("named-stage", home, policy, allow_test_fake=True)
    path = home / "bridge.json"
    before = path.read_bytes()
    result = check_named_owned_config("named-stage", home, policy, allow_test_fake=True)
    assert result == {
        "instance_id": "named-stage",
        "state": "verified-not-registered",
        "policy": "synced",
        "protocol_mode": "v1",
        "workdirs": 1,
    }
    assert path.read_bytes() == before


def test_owned_bridge_check_rejects_policy_drift_without_rewriting(tmp_path: Path) -> None:
    workdir = tmp_path / "repo"
    workdir.mkdir()
    home = _home(tmp_path)
    policy = _request(workdir)
    stage_named_owned_config("named-stage", home, policy, allow_test_fake=True)
    path = home / "bridge.json"
    before = path.read_bytes()
    changed = _request(workdir)
    changed["workdirs"][0]["read_only"] = True
    with pytest.raises(BridgeError, match="policy drift"):
        check_named_owned_config("named-stage", home, changed, allow_test_fake=True)
    assert path.read_bytes() == before


def test_owned_bridge_check_refuses_added_gid_shared_socket_mode(tmp_path: Path) -> None:
    workdir = tmp_path / "repo"
    workdir.mkdir()
    home = _home(tmp_path)
    policy = _request(workdir)
    stage_named_owned_config("named-stage", home, policy, allow_test_fake=True)
    path = home / "bridge.json"
    document = json.loads(path.read_text())
    document["allowed_peer_gid"] = os.getgid()
    path.write_text(json.dumps(document))
    path.chmod(0o600)
    with pytest.raises(BridgeError, match="identity drift"):
        check_named_owned_config("named-stage", home, policy, allow_test_fake=True)


def test_owned_bridge_cannot_expose_private_state_as_workdir(tmp_path: Path) -> None:
    home = _home(tmp_path)
    policy = _request(tmp_path)
    policy["workdirs"][0]["host_path"] = str(home.parent.parent)
    with pytest.raises(BridgeError, match="private service state"):
        stage_named_owned_config("named-stage", home, policy, allow_test_fake=True)
    assert not home.exists()


def test_owned_v2_staging_persists_self_only_agent_grants(tmp_path: Path, monkeypatch) -> None:
    from serverfs_agent_bridge import core_grants
    from serverfs_agent_bridge.core_grants import sign_core_request
    from serverfs_agent_bridge.core_grants_private import load_private_core_grants
    from serverfs_agent_bridge.store import TaskStore

    workdir = tmp_path / "repo"
    workdir.mkdir()
    disabled = tmp_path / "files"
    disabled.mkdir()
    second_workdir = tmp_path / "notes"
    second_workdir.mkdir()
    home = _home(tmp_path, "owned-v2")
    socket = tmp_path / "runtime" / "bridge.sock"
    monkeypatch.setattr(
        "serverfs_agent_bridge.macos_owned_config.named_socket_path", lambda _: socket
    )
    monkeypatch.setattr(
        core_grants, "_WORKDIR_METHODS", core_grants._WORKDIR_METHODS | {"task.list"}
    )
    request = {
        "enable_fake_runtime": True,
        "workdirs": [
            {
                "alias": "repo",
                "host_path": str(workdir),
                "read_only": False,
                "agent_mode": "review",
                "agent_runtimes": ["fake"],
            },
            {
                "alias": "files",
                "host_path": str(disabled),
                "read_only": True,
                "agent_mode": "disabled",
                "agent_runtimes": [],
            },
            {
                "alias": "notes",
                "host_path": str(second_workdir),
                "read_only": False,
                "agent_mode": "review",
                "agent_runtimes": ["fake"],
            },
        ],
    }
    material = [
        {"alias": "repo", "key_id": "owned-a", "secret_hex": "ab" * 32},
        {"alias": "notes", "key_id": "owned-b", "secret_hex": "cd" * 32},
    ]

    result = stage_named_owned_v2_config("owned-v2", home, request, material, allow_test_fake=True)

    config = BridgeConfig.load(home / "bridge.json")
    assert config.protocol_mode == "v2"
    assert config.bridge_id == "owned-v2"
    assert check_named_owned_config("owned-v2", home, request, allow_test_fake=True) == {
        "instance_id": "owned-v2",
        "state": "verified-not-registered",
        "policy": "synced",
        "protocol_mode": "v2",
        "workdirs": 3,
    }
    scopes = {scope["alias"]: scope for scope in result["grant_scopes"]}
    assert set(scopes) == {"repo", "notes"}
    grants_path = home / "state" / "core-grants.json"
    assert stat.S_IMODE(grants_path.stat().st_mode) == 0o600
    document = json.loads(grants_path.read_text())
    assert document["bridge_id"] == "owned-v2"
    assert len(document["grants"]) == 2
    for grant in document["grants"]:
        assert grant["core_id"] == "owned-v2"
        assert len(grant["workdirs"]) == 1
        alias = grant["workdirs"][0]["alias"]
        assert grant["key_id"] == {"repo": "owned-a", "notes": "owned-b"}[alias]
        assert grant["secret_hex"] == {"repo": "ab" * 32, "notes": "cd" * 32}[alias]
        assert "task.list" in grant["methods"]
        assert not any(method.startswith("repo.") for method in grant["methods"])
    assert {item["workdirs"][0]["alias"] for item in document["grants"]} == {
        "repo",
        "notes",
    }
    loaded = load_private_core_grants(
        store=TaskStore(config.state_dir), bridge_id="owned-v2", policies=config.policies
    )
    repo_unsigned = {
        "protocol_version": 2,
        "bridge_id": "owned-v2",
        "core_id": "owned-v2",
        "key_id": "owned-a",
        "request_id": "req-test",
        "method": "task.list",
        "params": {"workdir": "repo"},
        "policy_revision": scopes["repo"]["policy_revision"],
        "issued_at": int(time.time()),
        "nonce": "1" * 32,
    }
    envelope = {
        **repo_unsigned,
        "signature": sign_core_request(repo_unsigned, bytes.fromhex("ab" * 32)),
    }
    assert loaded.authorize(envelope).workdir == "repo"
    notes_unsigned = {
        **repo_unsigned,
        "request_id": "req-cross-alias",
        "params": {"workdir": "notes"},
        "nonce": "2" * 32,
    }
    with pytest.raises(BridgeError, match="not authorized"):
        loaded.authorize(
            {
                **notes_unsigned,
                "signature": sign_core_request(notes_unsigned, bytes.fromhex("ab" * 32)),
            }
        )
    assert "ab" * 32 not in json.dumps(result)


def test_managed_owned_v2_stages_pinned_grants_and_blocked_ledger(tmp_path, monkeypatch):
    from serverfs_agent_bridge.core_grants_private import _parse_grants
    from serverfs_agent_bridge.managed_owner_gate import owner_admission
    from serverfs_agent_bridge.managed_owner_state import read_owner_state, verify_prepared_grants
    from serverfs_agent_bridge.submission_identity import measure_root_identity

    root = tmp_path.resolve()
    workdir = root / "repo"
    workdir.mkdir()
    home = _home(root, "managed-v2")
    monkeypatch.setattr(
        "serverfs_agent_bridge.macos_owned_config.named_socket_path",
        lambda _: root / "runtime" / "bridge.sock",
    )
    result = stage_named_owned_v2_config(
        "managed-v2",
        home,
        _request(workdir),
        [{"alias": "repo", "key_id": "owned-a", "secret_hex": "ab" * 32}],
        allow_test_fake=True,
        managed_owned=True,
    )
    config = BridgeConfig.load(home / "bridge.json")
    generation = result["generation"]
    document = json.loads((home / "state/core-grants.json").read_text())
    assert config.managed_generation == document["generation"] == generation
    assert document["schema_version"] == 3
    assert document["grants"][0]["workdirs"][0]["root_sha256"] == measure_root_identity(workdir)
    state = read_owner_state(home, owner_id="managed-v2")
    verify_prepared_grants(
        state, generation=generation, grants=_parse_grants(document, "managed-v2", config.policies)
    )
    with pytest.raises(ValueError, match="owner activation"):
        owner_admission(config.state_dir, generation)
    assert not config.socket_path.exists()
    assert "ab" * 32 not in json.dumps(result)

    def no_reopen(*args, **kwargs):
        raise AssertionError("owner policy must be parsed from its captured document")

    monkeypatch.setattr(BridgeConfig, "load", no_reopen)
    assert (
        check_named_owned_config("managed-v2", home, _request(workdir), allow_test_fake=True)[
            "policy"
        ]
        == "synced"
    )
    config_path = home / "bridge.json"
    original_config = config_path.read_bytes()
    legacy = json.loads(original_config)
    legacy.pop("managed_generation")
    config_path.write_text(json.dumps(legacy))
    with pytest.raises(BridgeError, match="policy is unreadable"):
        check_named_owned_config("managed-v2", home, _request(workdir), allow_test_fake=True)
    config_path.write_bytes(original_config)
    # A valid-looking, same-generation grant file with a different signing
    # credential must not be accepted by the existing read-only owner checker.
    grant_path = home / "state/core-grants.json"
    original = grant_path.read_bytes()
    document["grants"][0]["secret_hex"] = "cd" * 32
    grant_path.write_text(json.dumps(document))
    with pytest.raises(ValueError, match="prepared owner grants"):
        check_named_owned_config("managed-v2", home, _request(workdir), allow_test_fake=True)
    grant_path.write_bytes(original)

    from serverfs_agent_bridge.macos_owned_config import preflight_named_owner_update
    from serverfs_agent_bridge.managed_owner_gate import generation_revision

    # Fixture-only applied record: planning must not be mistaken for a native stop proof.
    gate = config.state_dir / "activation.json"
    gate.write_text(
        json.dumps(
            {
                "schema": 1,
                "phase": "applied",
                "revision": generation_revision(generation),
                "transaction": generation,
            }
        )
    )
    from serverfs_agent_bridge.macos_owned_config import _binding_document
    from serverfs_agent_bridge.managed_owner_state import _create

    binding_path = home.parent.parent / "owned-bridge-v2-binding.json"
    _create(
        binding_path.parent,
        binding_path.name,
        _binding_document("managed-v2", home, json.loads(original_config), state),
        0o600,
    )
    paths = (
        config_path,
        grant_path,
        home / "owner-installation.json",
        home / "owner-scope.json",
        gate,
        config.state_dir / "state.sqlite3",
        binding_path,
    )
    before = tuple(p.read_bytes() for p in paths)
    request = _request(workdir)
    narrowed = {
        **request,
        "workdirs": [
            {
                **request["workdirs"][0],
                "agent_mode": "disabled",
                "agent_runtimes": [],
                "read_only": True,
                "repo_ops_enabled": False,
            }
        ],
    }
    from serverfs_agent_bridge.lease_identity import alias_lease_id
    from serverfs_agent_bridge.leases import LeaseManager
    from serverfs_agent_bridge.recovery import ActiveGuardManager

    def preflight():
        return preflight_named_owner_update(
            "managed-v2", home, request, narrowed, generation="f" * 32, allow_test_fake=True
        )

    # A merely staged installation has no lease inventory.
    with pytest.raises(ValueError, match="lease inventory"):
        preflight()
    assert not list(config.lock_dir.iterdir())
    lease_id = alias_lease_id("repo")
    leases = LeaseManager(config.lock_dir, lease_ids=(lease_id,))
    guards = ActiveGuardManager(config.lock_dir)
    with leases.acquire_exclusive(lease_id):
        with pytest.raises(ValueError, match="lease remains held"):
            preflight()
    guards.create(
        lease_id=lease_id,
        task_id="fixture",
        runtime="codex",
        workdir_alias="repo",
        correlation_id=None,
    )
    with pytest.raises(ValueError, match="recovery guard"):
        preflight()
    # Fixture cleanup; the preflight itself never removes guards.
    for item in (config.lock_dir / "active").iterdir():
        item.unlink()
    inventory = sorted(item.name for item in config.lock_dir.iterdir())
    prepared = preflight()
    assert sorted(item.name for item in config.lock_dir.iterdir()) == inventory
    assert prepared.prepared_scope == ()
    assert prepared.prepared_grants == ()
    assert prepared.credentials == state.credentials
    assert prepared.retained_scope == state.retained_scope
    assert prepared.prepared_generation == "f" * 32
    other = root / "other"
    other.mkdir()
    with pytest.raises(ValueError, match="scope expansion"):
        preflight_named_owner_update(
            "managed-v2",
            home,
            request,
            {**narrowed, "workdirs": [{**narrowed["workdirs"][0], "host_path": str(other)}]},
            generation="e" * 32,
            allow_test_fake=True,
        )
    assert tuple(p.read_bytes() for p in paths) == before

    # A real executing installation cannot be published even in fake mode.
    from serverfs_agent_bridge.macos_owned_config import (
        _capture_named_owner_update,
        publish_blocked_named_owner_update,
    )

    expected = _capture_named_owner_update(
        "managed-v2", home, request, narrowed, generation="f" * 32, allow_test_fake=True
    )
    with pytest.raises(ValueError, match="execution quiescence"):
        publish_blocked_named_owner_update(
            "managed-v2",
            home,
            request,
            narrowed,
            generation="f" * 32,
            transaction="f" * 32,
            expected=expected,
            require_stopped=lambda: None,
            allow_test_fake=True,
        )
    assert tuple(p.read_bytes() for p in paths) == before


@pytest.mark.parametrize("partial", [False, True, "runtime-list", "manager"])
def test_nonexecuting_owner_blocked_publication(tmp_path, monkeypatch, partial):
    from serverfs_agent_bridge.core_grants import CoreGrant, core_workdir_policy_digest
    from serverfs_agent_bridge.lease_identity import alias_lease_id
    from serverfs_agent_bridge.leases import LeaseManager
    from serverfs_agent_bridge.macos_owned_config import (
        _binding_document,
        _capture_named_owner_update,
        _config_document,
        prepare_installed_owner_update,
        publish_blocked_named_owner_update,
        publish_manager_update,
    )
    from serverfs_agent_bridge.managed_owner_gate import generation_revision, owner_admission
    from serverfs_agent_bridge.managed_owner_state import _create, stage_owner_state
    from serverfs_agent_bridge.recovery import ActiveGuardManager
    from serverfs_agent_bridge.store import TaskStore
    from serverfs_agent_bridge.submission_identity import measure_root_identity
    from test_managed_owner_installation import _blocked_manager

    # Test the native idle publication and refusal of external execution.
    root = tmp_path.resolve()
    workdir = root / "repo"
    workdir.mkdir()
    identifier = "managed-publish"
    home = _home(root, identifier)
    monkeypatch.setattr(
        "serverfs_agent_bridge.macos_owned_config.named_socket_path",
        lambda _: root / "runtime" / "bridge.sock",
    )
    for directory in (home, home / "state", home / "locks"):
        directory.mkdir(mode=0o700)
    request = _request(workdir, fake=False)
    if partial == "manager":
        request["runtimes"] = ["claude", "qoder"]
        request["workdirs"][0].update(
            agent_mode="workspace-write",
            agent_runtimes=["claude", "qoder"],
        )
    elif partial == "runtime-list":
        request["runtimes"] = ["codex"]
        request["workdirs"][0].update(agent_mode="workspace-write", agent_runtimes=["codex"])
    old_generation, generation = "a" * 32, "b" * 32
    document = _config_document(identifier, home, request, allow_test_fake=False)
    document.update(protocol_mode="v2", bridge_id=identifier, managed_generation=old_generation)
    if partial == "runtime-list":
        codex_home = root / "codex-home"
        codex_home.mkdir(mode=0o700)
        codex_settings = document.setdefault("codex", {})
        codex_settings["codex_home"] = str(codex_home)
    config = BridgeConfig.from_document(document)
    policy = config.policies.get("repo")
    digest = core_workdir_policy_digest(policy)
    pin = measure_root_identity(policy.host_path)
    methods = {"bridge.ping"}
    if partial == "runtime-list":
        methods.add("runtime.list")
    if partial == "manager":
        methods.update({"task.submit", "task.get", "task.list", "runtime.list"})
    grant = CoreGrant(
        identifier,
        "key-a",
        b"x" * 32,
        (("repo", digest),),
        frozenset(methods),
        (("repo", pin),),
    )
    state = stage_owner_state(home, owner_id=identifier, grants=(grant,), generation=old_generation)
    _create(home, "bridge.json", document, 0o600)
    _create(
        home / "state",
        "core-grants.json",
        {
            "schema_version": 3,
            "bridge_id": identifier,
            "generation": old_generation,
            "grants": [
                {
                    "core_id": identifier,
                    "key_id": grant.key_id,
                    "secret_hex": grant.secret.hex(),
                    "methods": sorted(methods),
                    "workdirs": [{"alias": "repo", "policy_sha256": digest, "root_sha256": pin}],
                }
            ],
        },
        0o600,
    )
    binding_path = home.parent.parent / "owned-bridge-v2-binding.json"
    _create(
        binding_path.parent,
        binding_path.name,
        _binding_document(identifier, home, document, state),
        0o600,
    )
    TaskStore(config.state_dir)
    lease_id = alias_lease_id("repo")
    leases = LeaseManager(config.lock_dir, lease_ids=(lease_id,))
    guards = ActiveGuardManager(config.lock_dir)
    gate = config.state_dir / "activation.json"
    gate.write_text(
        json.dumps(
            {
                "schema": 1,
                "phase": "applied",
                "revision": generation_revision(old_generation),
                "transaction": old_generation,
            }
        )
    )
    narrowed = {
        **request,
        "workdirs": [
            {
                **request["workdirs"][0],
                "agent_mode": "disabled",
                "read_only": True,
                "agent_runtimes": [],
            }
        ],
    }
    expected = _capture_named_owner_update(
        identifier, home, request, narrowed, generation=generation
    )
    paths = (
        home / "bridge.json",
        home / "owner-installation.json",
        home / "owner-scope.json",
        config.state_dir / "core-grants.json",
        config.state_dir / "state.sqlite3",
        binding_path,
    )
    before = tuple(p.read_bytes() for p in paths)
    if partial == "runtime-list":
        with pytest.raises(ValueError, match="execution quiescence"):
            prepare_installed_owner_update(identifier, home, narrowed)
        assert tuple(p.read_bytes() for p in paths) == before
        return
    if partial == "manager":
        request_next = {
            **request,
            "runtimes": ["claude"],
            "limits": {"max_active_tasks": 2},
            "workdirs": [{**request["workdirs"][0], "agent_runtimes": ["claude"]}],
        }
        receipt = prepare_installed_owner_update(identifier, home, request_next)
        assert receipt["aliases"] == ["repo"]
        transaction = receipt["generation"]
        envelope = {
            "request": request_next,
            "receipt": receipt,
            "transaction": transaction,
            "core_revision": generation_revision(transaction),
        }
        with _blocked_manager(config.state_dir, transaction):
            with pytest.raises(ValueError, match="manager lock"):
                publish_manager_update(identifier, home, envelope)
            assert tuple(p.read_bytes() for p in paths) == before
            with _blocked_manager(binding_path.parent, transaction):
                with pytest.raises(ValueError, match="receipt changed"):
                    publish_manager_update(
                        identifier,
                        home,
                        {
                            **envelope,
                            "receipt": {**receipt, "revision": "f" * 64},
                        },
                    )
                config.socket_path.parent.mkdir(mode=0o700)
                config.socket_path.touch()
                try:
                    with pytest.raises(ValueError, match="socket remains"):
                        publish_manager_update(identifier, home, envelope)
                finally:
                    config.socket_path.unlink()
                assert tuple(p.read_bytes() for p in paths) == before
                assert publish_manager_update(identifier, home, envelope) == {
                    "generation": transaction,
                    "aliases": ["repo"],
                }
                updated_binding = json.loads(binding_path.read_bytes())
                assert updated_binding["generation"] == transaction
                assert updated_binding["workdirs"][0]["key_id"] == grant.key_id
                updated = BridgeConfig.from_document(json.loads(paths[0].read_bytes()))
                assert updated.claude.enabled and not updated.qoder.enabled
                assert json.loads(paths[0].read_bytes())["limits"]["max_active_tasks"] == 2
                assert paths[1].read_bytes() == before[1]
                assert paths[4].read_bytes() == before[4]
                assert json.loads(gate.read_text())["phase"] == "blocked"
        return
    receipt = prepare_installed_owner_update(identifier, home, narrowed)
    assert set(receipt) == {"previous_generation", "generation", "revision", "aliases"}
    assert receipt["previous_generation"] == old_generation
    assert receipt["generation"] != old_generation
    assert receipt["aliases"] == []
    assert len(receipt["revision"]) == 64
    assert grant.secret.hex() not in json.dumps(receipt)
    assert str(workdir) not in json.dumps(receipt)
    assert prepare_installed_owner_update(identifier, home, narrowed) == receipt
    binding = json.loads(binding_path.read_bytes())
    binding["workdirs"][0]["secret_hex"] = "ef" * 32
    binding_path.write_text(json.dumps(binding))
    with pytest.raises(ValueError, match="Core binding differs"):
        prepare_installed_owner_update(identifier, home, narrowed)
    binding_path.write_bytes(before[-1])
    with leases.acquire_exclusive(lease_id):
        with pytest.raises(ValueError, match="lease remains held"):
            prepare_installed_owner_update(identifier, home, narrowed)
    assert tuple(p.read_bytes() for p in paths) == before
    checks = []

    def stopped():
        checks.append(True)

    def publish(**overrides):
        kwargs = dict(
            generation=generation,
            transaction=generation,
            expected=expected,
            require_stopped=stopped,
        )
        return publish_blocked_named_owner_update(
            identifier, home, request, narrowed, **{**kwargs, **overrides}
        )

    with _blocked_manager(config.state_dir, generation):
        with pytest.raises(ValueError, match="not blocked"):
            publish(transaction="c" * 32)
        with leases.acquire_exclusive(lease_id):
            with pytest.raises(ValueError, match="lease remains held"):
                publish()
        guards.create(
            lease_id=lease_id,
            task_id="fixture",
            runtime="codex",
            workdir_alias="repo",
            correlation_id=None,
        )
        with pytest.raises(ValueError, match="recovery guard"):
            publish()
        for item in (config.lock_dir / "active").iterdir():
            item.unlink()
        assert tuple(p.read_bytes() for p in paths) == before
        if partial:
            from serverfs_agent_bridge import managed_owner_state

            replace_record = managed_owner_state.replace_private_record

            def fail_grants(directory, name, **kwargs):
                if name == "core-grants.json":
                    raise OSError("fixture replacement failed")
                return replace_record(directory, name, **kwargs)

            monkeypatch.setattr(managed_owner_state, "replace_private_record", fail_grants)
            with pytest.raises(OSError, match="replacement failed"):
                publish()
            assert json.loads(paths[0].read_bytes())["managed_generation"] == generation
            assert json.loads(gate.read_text())["phase"] == "blocked"
            assert paths[1].read_bytes() == before[1]
            assert paths[3].read_bytes() == before[3]
            assert paths[4].read_bytes() == before[4]
            assert binding_path.read_bytes() == before[-1]
            with pytest.raises(ValueError):
                owner_admission(config.state_dir, generation)
            with pytest.raises(ValueError):
                owner_admission(config.state_dir, old_generation)
            with pytest.raises(ValueError):
                check_named_owned_config(identifier, home, narrowed)
            return
        observed = publish()
        assert observed == expected.prepared
        assert observed.credentials == state.credentials
        assert observed.retained_scope == state.retained_scope
        assert observed.prepared_scope == ()
        assert json.loads(paths[3].read_bytes())["grants"] == []
        assert json.loads(binding_path.read_bytes()) == {
            **json.loads(before[-1]),
            "generation": generation,
            "workdirs": [],
        }
        assert json.loads(paths[0].read_bytes())["managed_generation"] == generation
        assert paths[1].read_bytes() == before[1]
        assert paths[4].read_bytes() == before[4]
        assert json.loads(gate.read_text())["phase"] == "blocked"
        assert len(checks) >= 4
        with pytest.raises(ValueError, match="owner activation"):
            owner_admission(config.state_dir, generation)


def test_owned_v2_grants_separate_agent_repo_and_file_policies(tmp_path, monkeypatch):
    home = _home(tmp_path, "owned-v2")
    monkeypatch.setattr(
        "serverfs_agent_bridge.macos_owned_config.named_socket_path",
        lambda _: tmp_path / "runtime" / "bridge.sock",
    )
    workdirs = []
    materials = []
    for index, (alias, agent, repo, read_only) in enumerate(
        [
            ("Both", True, True, False),
            ("Agent", True, False, False),
            ("Repo", False, True, False),
            ("ReadRepo", False, True, True),
            ("Files", False, False, True),
        ]
    ):
        root = tmp_path / alias
        root.mkdir()
        workdirs.append(
            {
                "alias": alias,
                "host_path": str(root),
                "read_only": read_only,
                "agent_mode": "review" if agent else "disabled",
                "agent_runtimes": ["fake"] if agent else [],
                "repo_ops_enabled": repo,
            }
        )
        if agent or repo:
            materials.append(
                {"alias": alias, "key_id": f"key-{index}", "secret_hex": f"{index:02x}" * 32}
            )
    stage_named_owned_v2_config(
        "owned-v2",
        home,
        {"enable_fake_runtime": True, "workdirs": workdirs},
        materials,
        allow_test_fake=True,
    )
    document = json.loads((home / "state" / "core-grants.json").read_text())
    grants = {g["workdirs"][0]["alias"]: set(g["methods"]) for g in document["grants"]}
    repo_methods = {"repo.inspect", "repo.action", "repo.commit", "repo.push"}
    assert set(grants) == {"Both", "Agent", "Repo", "ReadRepo"}
    assert repo_methods <= grants["Both"]
    assert "task.list" in grants["Both"]
    assert "task.list" in grants["Agent"]
    assert not grants["Agent"] & repo_methods
    assert grants["Repo"] == {"bridge.ping"} | repo_methods
    assert grants["ReadRepo"] == {"bridge.ping", "repo.inspect"}


def test_owned_v2_staging_refuses_missing_public_task_list_before_writes(
    tmp_path: Path, monkeypatch
) -> None:
    from serverfs_agent_bridge import core_grants

    workdir = tmp_path / "repo"
    workdir.mkdir()
    home = _home(tmp_path, "owned-v2")
    socket = tmp_path / "runtime" / "bridge.sock"
    monkeypatch.setattr(
        "serverfs_agent_bridge.macos_owned_config.named_socket_path", lambda _: socket
    )
    methods = core_grants._WORKDIR_METHODS - {"task.list"}
    monkeypatch.setattr(core_grants, "_WORKDIR_METHODS", methods)
    with pytest.raises(BridgeError, match="task.list capability is unavailable"):
        stage_named_owned_v2_config(
            "owned-v2",
            home,
            _request(workdir),
            [{"alias": "repo", "key_id": "owned-key", "secret_hex": "cd" * 32}],
            allow_test_fake=True,
        )
    assert not (home / "bridge.json").exists()
    assert not (home / "state" / "core-grants.json").exists()


def test_owned_v2_grant_staging_never_overwrites_legacy_config(tmp_path: Path, monkeypatch) -> None:
    workdir = tmp_path / "repo"
    workdir.mkdir()
    home = _home(tmp_path, "owned-v2")
    socket = tmp_path / "runtime" / "bridge.sock"
    monkeypatch.setattr(
        "serverfs_agent_bridge.macos_owned_config.named_socket_path", lambda _: socket
    )
    stage_named_owned_config("owned-v2", home, _request(workdir), allow_test_fake=True)
    path = home / "bridge.json"
    previous = path.read_bytes()
    with pytest.raises(BridgeError, match="already exists"):
        stage_named_owned_v2_config(
            "owned-v2",
            home,
            _request(workdir),
            [{"alias": "repo", "key_id": "owned-key", "secret_hex": "cd" * 32}],
            allow_test_fake=True,
        )
    assert path.read_bytes() == previous


@pytest.mark.parametrize(
    ("blocker", "exit_code"),
    [
        ("nonterminal-task", 6),
        ("pending-interaction", 6),
        ("unsettled-session", 7),
        ("unbound-history", 7),
    ],
)
def test_preview_worker_reports_only_fixed_task_state_refusals(
    monkeypatch, capsys, tmp_path, blocker, exit_code
):
    import io

    from serverfs_agent_bridge import macos_owned_config as module
    from serverfs_agent_bridge.errors import ManagedTaskStateBlocked

    def refuse(*args, **kwargs):
        raise ManagedTaskStateBlocked(frozenset({blocker}), "private task content")

    monkeypatch.setattr(module, "prepare_installed_owner_update", refuse)
    for action, expected in (("--preview-update", exit_code), ("--prepare-update", 2)):
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"{}")))
        args = ["--instance", "owner", "--bridge-home", str(tmp_path), action]
        assert module.main(args) == expected
        output = capsys.readouterr()
        assert output.out == ""
        assert "private task content" not in output.err
