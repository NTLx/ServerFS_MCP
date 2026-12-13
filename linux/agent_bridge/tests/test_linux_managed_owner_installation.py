"""Create-only managed owned Bridge staging, without activating any service."""

from __future__ import annotations

import asyncio
import json
import stat
from dataclasses import replace
from pathlib import Path

import pytest

from serverfs_agent_bridge.config import BridgeConfig
from serverfs_agent_bridge.core_grants_private import provision_private_core_grants
from serverfs_agent_bridge.linux_v0250_provision import provision
from serverfs_agent_bridge.main import _serve
from serverfs_agent_bridge.managed_owner_gate import generation_revision
from serverfs_agent_bridge.managed_owner_state import (
    INSTALLATION,
    LEDGER,
    publish_prepared_ledger,
    read_owner_state,
    require_blocked_owner,
    verify_prepared_grants,
)
from serverfs_agent_bridge.managed_reconciliation import ReconciliationPlan
from serverfs_agent_bridge.store import TaskStore
from serverfs_agent_bridge.submission_identity import measure_root_identity
from test_linux_v0250_provision import (
    Workdir,
    _fixture,
    load_linux_core_client,
    short_home,  # noqa: F401
)


@pytest.fixture(autouse=True)
def private_installation_ancestors(short_home):  # noqa: F811
    # The legacy fixture creates intermediate directories using the ambient
    # umask. Managed provisioning requires owner-controlled ancestors.
    for directory in (Path.home() / ".config", Path.home() / ".config/serverfs-agent-bridge"):
        directory.mkdir(mode=0o700)
        directory.chmod(0o700)


def test_shared_staging_preserves_all_independent_core_credentials(tmp_path, monkeypatch):
    from serverfs_agent_bridge.core_grants_private import _parse_grants
    from serverfs_agent_bridge.managed_shared_owner_state import read_shared_owner_state
    from serverfs_agent_bridge.managed_shared_reconciliation import verify_shared_grants

    manifest, root, _, _ = _fixture(tmp_path, monkeypatch)
    first = manifest.pop("core")
    manifest["cores"] = [first, {**first, "instance_id": "core-green"}]
    with pytest.raises(ValueError, match="exactly one Core"):
        provision(manifest, managed_owned=True)
    assert not root.exists()
    with pytest.raises(ValueError, match="invalid provisioning mode"):
        provision(manifest, managed_owned=True, managed_shared=True)
    assert not root.exists()
    assert provision(manifest, managed_shared=True) == root
    config = BridgeConfig.load(root / "config.json")
    state = read_shared_owner_state(root, bridge_id="bridge-blue")
    document = json.loads((config.state_dir / "core-grants.json").read_text())
    assert config.managed_generation == state.prepared_generation == document["generation"]
    verify_shared_grants(
        state.expected_grants(), _parse_grants(document, config.bridge_id, config.policies)
    )
    assert tuple(g.core_id for g in state.credentials) == ("core-blue", "core-green")
    assert len({g.key_id for g in state.credentials}) == 2
    assert len({g.secret for g in state.credentials}) == 2
    for grant in state.credentials:
        binding = json.loads(
            (root / "core-bindings" / grant.core_id / "core-bridge-binding.json").read_text()
        )
        assert binding["schema_version"] == 3 and binding["generation"] == state.prepared_generation
        assert binding["core_id"] == grant.core_id
        assert binding["key_id"] == grant.key_id and binding["secret_hex"] == grant.secret.hex()
    with pytest.raises(ValueError, match="owner activation"):
        asyncio.run(_serve(config))
    assert not config.socket_path.exists()
    with pytest.raises(ValueError, match="installed owner state"):
        read_owner_state(root, bridge_id="bridge-blue", core_id="core-blue")


def test_shared_core_attachment_is_read_only_and_exact(tmp_path, monkeypatch, capsys):
    import io
    import sys
    from contextlib import contextmanager
    from types import SimpleNamespace

    from serverfs_mcp.managed_activation import ActivationRecord, hold_activation

    from serverfs_agent_bridge import linux_managed_attachment as attachment
    from serverfs_agent_bridge.linux_managed_owner_update import main

    manifest, root, _, path = _fixture(tmp_path, monkeypatch)
    document = json.loads(path.read_text())
    peer_root = tmp_path / "peer"
    peer_root.mkdir()
    repo = document["workdirs"][0]
    peer = {**repo, "alias": "Peer", "host_path": str(peer_root)}
    document["workdirs"].append(peer)
    path.write_text(json.dumps(document))
    first = manifest.pop("core")
    manifest["cores"] = [
        first,
        {**first, "instance_id": "core-green", "alias": "Peer", "host_path": str(peer_root)},
    ]
    provision(manifest, managed_shared=True)
    config = BridgeConfig.load(root / "config.json")
    generation = config.managed_generation
    request = {"workdirs": [repo], "runtimes": ["codex"]}
    with hold_activation(config.state_dir) as write:
        write(ActivationRecord("applied", generation_revision(generation), generation))

    @contextmanager
    def running(bridge_id):
        assert bridge_id == "bridge-blue"
        yield SimpleNamespace(invocation="1" * 32)

    monkeypatch.setattr(attachment, "capture_running_owner", running)
    files = [
        root / name
        for name in (
            INSTALLATION,
            LEDGER,
            "config.json",
            "bridge/state/activation.json",
            "bridge/state/core-grants.json",
            "core-bindings/core-blue/core-bridge-binding.json",
            "core-bindings/core-green/core-bridge-binding.json",
        )
    ]
    before = {p: p.read_bytes() for p in files}

    def inspect(candidate, slots, core_id="core-blue"):
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "worker",
                "inspect-shared",
                "--bridge-id",
                "bridge-blue",
                "--core-id",
                core_id,
            ],
        )
        monkeypatch.setattr(
            sys,
            "stdin",
            SimpleNamespace(
                buffer=io.BytesIO(
                    json.dumps({"request": candidate, "slots": slots}).encode(),
                )
            ),
        )
        return main(), capsys.readouterr()

    result, output = inspect(request, {"Repo": "/workdirs/01"})
    assert result == 0
    receipt = json.loads(output.out)
    assert receipt["generation"] == generation and receipt["invocation"] == "1" * 32
    assert receipt["slots"] == {"Repo": "/workdirs/01"}
    assert set(receipt) == {"generation", "invocation", "slots", "revision"}
    for candidate, slots, core in (
        (None, {}, "core-blue"),
        ({**request, "workdirs": [peer]}, {"Peer": "/workdirs/01"}, "core-blue"),
        ({**request, "workdirs": [repo, peer]}, {"Repo": "/workdirs/01"}, "core-blue"),
        (
            {**request, "workdirs": [{**repo, "read_only": True, "agent_mode": "review"}]},
            {"Repo": "/workdirs/01"},
            "core-blue",
        ),
        (request, {"Repo": "/workdirs/02"}, "core-blue"),
        (request, {"Repo": "/workdirs/01"}, "foreign"),
    ):
        result, output = inspect(candidate, slots, core)
        assert result == 2 and not output.out
    with pytest.raises(ValueError):
        attachment.inspect_attachment("bridge-blue", "core-blue", request)
    with pytest.raises(ValueError):
        attachment.inspect_attachment(
            "bridge-blue",
            "core-blue",
            request,
            transaction=generation,
            shared=True,
        )
    assert {p: p.read_bytes() for p in files} == before


def test_managed_installation_refuses_group_writable_ancestor(tmp_path, monkeypatch):
    manifest, root, _, _ = _fixture(tmp_path, monkeypatch)
    root.parent.parent.chmod(0o775)
    with pytest.raises(ValueError, match="unsafe owner activation directory"):
        provision(manifest, managed_owned=True)
    assert not root.exists()
    assert stat.S_IMODE(root.parent.parent.stat().st_mode) == 0o775


@pytest.mark.parametrize("managed", [False, True])
def test_provision_cli_explicit_managed_opt_in(tmp_path, monkeypatch, capsys, managed):
    import sys

    from serverfs_agent_bridge.linux_v0250_provision import main

    manifest, root, _, _ = _fixture(tmp_path, monkeypatch)
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest))
    path.chmod(0o600)
    monkeypatch.setattr(
        sys, "argv", ["provision", str(path)] + (["--managed-owned"] if managed else [])
    )
    assert main() == 0
    assert json.loads(capsys.readouterr().out)["provisioned"]
    binding = json.loads((root / "core-bindings/core-blue/core-bridge-binding.json").read_text())
    assert (binding["schema_version"] == 3) is managed
    assert (root / INSTALLATION).exists() is managed
    assert (root / "bridge/state/activation.json").exists() is managed
    if managed:
        from serverfs_agent_bridge.leases import hold_existing_owner_leases

        # New managed provisioning must supply the idle lease inventory
        # required by first activation without needing a legacy start.
        with hold_existing_owner_leases(root / "bridge/locks", ("Repo",)):
            assert not list((root / "bridge/locks/active").iterdir())
    else:
        assert not list((root / "bridge/locks").iterdir())


@pytest.mark.parametrize(
    "proposed",
    [
        None,
        {"Repo": "/workdirs/01"},
        {"Repo": "/workdirs/01", "New": "/workdirs/01"},
        {"Repo": "/workdirs/02", "New": "/workdirs/01"},
        {"Repo": "/workdirs/01", "New": "/workdirs/17"},
        {"Repo": "/workdirs/01", "New": "/workdirs/02", "Foreign": "/workdirs/03"},
    ],
)
def test_owner_slot_map_refuses_incomplete_or_foreign_allocation(proposed):
    from serverfs_agent_bridge.linux_managed_owner_update import _next_slot_map

    old = {"Repo": "/workdirs/01"}
    with pytest.raises(ValueError, match="slot mapping"):
        _next_slot_map(old, {"Repo", "New"}, proposed)
    assert _next_slot_map(
        old, {"Repo", "New"}, {"Repo": "/workdirs/01", "New": "/workdirs/04"}
    ) == {"New": "/workdirs/04", "Repo": "/workdirs/01"}


def test_managed_installation_retains_credential_independent_of_grants(tmp_path, monkeypatch):
    manifest, root, work, _ = _fixture(tmp_path, monkeypatch)
    assert provision(manifest, managed_owned=True) == root
    config = BridgeConfig.load(root / "config.json")
    grant_file = config.state_dir / "core-grants.json"
    binding_file = root / "core-bindings/core-blue/core-bridge-binding.json"
    grant_document = json.loads(grant_file.read_text())
    binding = json.loads(binding_file.read_text())
    assert grant_document["schema_version"] == binding["schema_version"] == 3
    generation = config.managed_generation
    assert generation == grant_document["generation"] == binding["generation"]
    state = read_owner_state(root, bridge_id="bridge-blue", core_id="core-blue")
    assert state.prepared_generation == generation
    assert state.credential.secret.hex() == binding["secret_hex"]
    assert state.credential.key_id == binding["key_id"]
    assert state.prepared_scope == state.retained_scope
    assert dict(state.credential.root_pins) == {"Repo": measure_root_identity(work)}
    assert stat.S_IMODE((root / "bridge").stat().st_mode) == 0o700
    assert stat.S_IMODE((root / INSTALLATION).stat().st_mode) == 0o400
    assert stat.S_IMODE((root / LEDGER).stat().st_mode) == 0o600
    assert state.credential.secret.hex() not in repr(state)

    client, alias = load_linux_core_client(
        str(binding_file),
        instance_id="core-blue",
        bridge_id="bridge-blue",
        socket_path=binding["socket_path"],
        workdirs=[Workdir("Repo", Path("/workdirs/01"), None, agent_mode="review")],
    )
    assert alias == "Repo" and client._managed_generation == generation
    with pytest.raises(ValueError, match="owner activation"):
        asyncio.run(_serve(config))
    assert not config.socket_path.exists()

    # Empty active grants must not erase or rotate the installed credential.
    installation_bytes = (root / INSTALLATION).read_bytes()
    ledger_bytes = (root / LEDGER).read_bytes()
    provision_private_core_grants(
        store=TaskStore(config.state_dir),
        bridge_id="bridge-blue",
        policies=config.policies,
        document={**grant_document, "grants": []},
    )
    assert read_owner_state(root, bridge_id="bridge-blue", core_id="core-blue") == state
    assert (root / INSTALLATION).read_bytes() == installation_bytes
    assert (root / LEDGER).read_bytes() == ledger_bytes
    with pytest.raises(FileExistsError):
        provision(manifest, managed_owned=True)
    assert (root / INSTALLATION).read_bytes() == installation_bytes


def test_prepared_grants_must_match_installation_and_ledger(tmp_path, monkeypatch):
    manifest, root, _, _ = _fixture(tmp_path, monkeypatch)
    provision(manifest, managed_owned=True)
    state = read_owner_state(root, bridge_id="bridge-blue", core_id="core-blue")
    generation = state.prepared_generation
    grant = state.credential
    verify_prepared_grants(state, generation=generation, grants=(grant,))
    for altered in (
        replace(grant, key_id="other-key"),
        replace(grant, secret=b"x" * 32),
        replace(grant, methods=frozenset({"bridge.ping"})),
        replace(grant, root_pins=(("Repo", "f" * 64),)),
        replace(grant, workdirs=(("Repo", "f" * 64),)),
    ):
        with pytest.raises(ValueError, match="prepared owner grants"):
            verify_prepared_grants(state, generation=generation, grants=(altered,))
    with pytest.raises(ValueError, match="prepared owner grants"):
        verify_prepared_grants(state, generation="f" * 32, grants=(grant,))
    with pytest.raises(ValueError, match="prepared owner grants"):
        verify_prepared_grants(state, generation=generation, grants=())
    with pytest.raises(ValueError, match="prepared owner grants"):
        verify_prepared_grants(state, generation=generation, grants=(grant, grant))
    disabled = replace(state, prepared_scope=(), prepared_methods=frozenset())
    verify_prepared_grants(disabled, generation=generation, grants=())
    with pytest.raises(ValueError, match="prepared owner grants"):
        verify_prepared_grants(disabled, generation=generation, grants=(grant,))


def test_publish_disabled_and_reenabled_ledger_under_real_manager_lock(tmp_path, monkeypatch):
    from serverfs_mcp.managed_activation import ActivationRecord, hold_activation

    manifest, root, _, _ = _fixture(tmp_path, monkeypatch)
    provision(manifest, managed_owned=True)
    config = BridgeConfig.load(root / "config.json")
    original = read_owner_state(root, bridge_id="bridge-blue", core_id="core-blue")
    installed_bytes = (root / INSTALLATION).read_bytes()
    disabled = ReconciliationPlan((), True, (), ())
    next_generation = "1" * 32
    transaction = "2" * 32
    with hold_activation(config.state_dir) as write:
        with pytest.raises(ValueError, match="activation transaction differs"):
            publish_prepared_ledger(
                root,
                previous=original,
                plan=disabled,
                generation=next_generation,
                transaction=transaction,
            )
        write(ActivationRecord("blocked", generation_revision(next_generation), transaction))
        prior_ledger = (root / LEDGER).read_bytes()
        for wrong_generation, wrong_transaction in (
            ("f" * 32, transaction),
            (next_generation, "f" * 32),
        ):
            with pytest.raises(ValueError, match="activation transaction differs"):
                require_blocked_owner(
                    config.state_dir, generation=wrong_generation, transaction=wrong_transaction
                )
            with pytest.raises(ValueError, match="activation transaction differs"):
                publish_prepared_ledger(
                    root,
                    previous=original,
                    plan=disabled,
                    generation=wrong_generation,
                    transaction=wrong_transaction,
                )
            assert (root / LEDGER).read_bytes() == prior_ledger
            assert (root / INSTALLATION).read_bytes() == installed_bytes
        from serverfs_agent_bridge import managed_owner_state

        create = managed_owner_state._create_at

        def changed_candidate(parent, name, document, *, mode):
            create(parent, name, {**document, "prepared_generation": "f" * 32}, mode=mode)

        with monkeypatch.context() as patch:
            patch.setattr(managed_owner_state, "_create_at", changed_candidate)
            with pytest.raises(ValueError, match="candidate changed"):
                publish_prepared_ledger(
                    root,
                    previous=original,
                    plan=disabled,
                    generation=next_generation,
                    transaction=transaction,
                )
        assert (root / LEDGER).read_bytes() == prior_ledger
        assert (root / INSTALLATION).read_bytes() == installed_bytes
        assert not list(root.glob(".owner-scope-*"))
        state = publish_prepared_ledger(
            root,
            previous=original,
            plan=disabled,
            generation=next_generation,
            transaction=transaction,
        )
        assert state.prepared_scope == ()
        assert state.retained_scope == original.retained_scope
        verify_prepared_grants(state, generation=next_generation, grants=())
        with pytest.raises(ValueError, match="state changed"):
            publish_prepared_ledger(
                root,
                previous=original,
                plan=disabled,
                generation=next_generation,
                transaction=transaction,
            )
    assert (root / INSTALLATION).read_bytes() == installed_bytes
    next_generation = "3" * 32
    restored = ReconciliationPlan(original.prepared_scope, True, ("Repo",), (original.credential,))
    with hold_activation(config.state_dir) as write:
        write(ActivationRecord("blocked", generation_revision(next_generation), transaction))
        state = publish_prepared_ledger(
            root, previous=state, plan=restored, generation=next_generation, transaction=transaction
        )
    assert state.credential == original.credential
    assert state.prepared_scope == original.prepared_scope
    assert (root / INSTALLATION).read_bytes() == installed_bytes


@pytest.mark.parametrize(
    "blocker",
    [
        "none",
        "guard",
        "lease",
        "provider",
        "models",
        "list",
        "interaction",
        "process",
        "task",
        "config-candidate",
        "grant-candidate",
    ],
)
def test_blocked_owner_update_publishes_matching_config_ledger_and_grants(
    tmp_path, monkeypatch, blocker
):
    from types import SimpleNamespace

    from serverfs_mcp.managed_activation import ActivationRecord, hold_activation

    from serverfs_agent_bridge import linux_managed_owner_update as update
    from serverfs_agent_bridge.lease_identity import alias_lease_id
    from serverfs_agent_bridge.leases import LeaseManager
    from serverfs_agent_bridge.recovery import ActiveGuardManager

    manifest, root, _, _ = _fixture(tmp_path, monkeypatch)
    # Base fixture grants runtime.list, which can actually probe a provider.
    # Only the dedicated discovery blocker should retain it here.
    manifest["core"]["methods"] = ["bridge.ping"]
    if blocker in {"provider", "models", "list", "interaction"}:
        manifest["core"]["methods"].append(
            {
                "provider": "task.submit",
                "models": "runtime.models",
                "list": "runtime.list",
                "interaction": "task.cancel",
            }[blocker]
        )
    provision(manifest, managed_owned=True)
    config = BridgeConfig.load(root / "config.json")
    previous = read_owner_state(root, bridge_id="bridge-blue", core_id="core-blue")
    store = TaskStore(config.state_dir)
    database_before = store.db_path.read_bytes()

    def no_initialize(*args, **kwargs):
        raise AssertionError("owner publication must not construct or migrate TaskStore")

    monkeypatch.setattr(TaskStore, "__init__", no_initialize)
    lease_manager = LeaseManager(
        config.lock_dir, shared_gid=config.allowed_peer_gid, lease_ids=config.policies.lease_ids()
    )
    guards = ActiveGuardManager(config.lock_dir, shared_gid=config.allowed_peer_gid)
    lease_id = alias_lease_id("Repo")
    lease = None
    if blocker == "guard":
        guards.create(
            lease_id=lease_id,
            task_id="fixture",
            runtime="codex",
            workdir_alias="Repo",
            correlation_id=None,
        )
    elif blocker == "lease":
        lease = lease_manager.acquire_exclusive(lease_id)
    elif blocker == "task":
        monkeypatch.setattr(
            TaskStore,
            "inspect_managed_transition_blockers",
            staticmethod(lambda *_, **__: frozenset({"task"})),
        )
    evidence = SimpleNamespace(unit="serverfs-agent-bridge@bridge-blue.service")
    checked = []

    def verify_native_stop(value):
        assert value is evidence
        checked.append(value)
        if blocker == "process":
            raise ValueError("fixture process remains active")

    # The actual native systemd/pidfd proof has a separate real-host test.
    # This test verifies its composition with the real persistent gate,
    # task store, lease and grant publication, not a fake OS exit proof.
    monkeypatch.setattr(update, "require_owner_stopped", verify_native_stop)
    if blocker in {"config-candidate", "grant-candidate"}:
        create = update._create_at
        prefix = ".owner-config-" if blocker == "config-candidate" else ".owner-grants-"

        def changed_candidate(parent, name, document, *, mode):
            if name.startswith(prefix):
                document = {**document, "generation_override": "unexpected"}
            create(parent, name, document, mode=mode)

        monkeypatch.setattr(update, "_create_at", changed_candidate)
    original = {
        path: path.read_bytes()
        for path in (
            root / INSTALLATION,
            root / LEDGER,
            root / "config.json",
            config.state_dir / "core-grants.json",
        )
    }
    candidate = json.loads(original[root / "config.json"])
    candidate["managed_generation"] = "4" * 32
    candidate["workdirs"][0].update(agent_mode="disabled", agent_runtimes=[], read_only=True)
    journal = config.state_dir / "activation.json"
    old_journal = journal.read_bytes()
    try:
        # Preflight must not publish a new generation or fence an existing owner.
        if blocker in {"provider", "models", "list", "interaction"}:
            with pytest.raises(ValueError, match="provider execution"):
                update.preflight_owner_update(root, previous=previous, candidate_document=candidate)
        else:
            prepared = update.preflight_owner_update(
                root, previous=previous, candidate_document=candidate
            )
            assert prepared.prepared.prepared_scope == ()
            assert prepared.grants["grants"] == []
        assert journal.read_bytes() == old_journal
        assert all(path.read_bytes() == data for path, data in original.items())
        with hold_activation(config.state_dir) as write:
            write(ActivationRecord("blocked", generation_revision("4" * 32), "5" * 32))
            kwargs = dict(
                previous=previous,
                candidate_document=candidate,
                transaction="5" * 32,
                evidence=evidence,
            )
            if blocker != "none":
                reason = {
                    "guard": "recovery guard",
                    "lease": "lease remains held",
                    "provider": "provider execution",
                    "models": "provider execution",
                    "list": "provider execution",
                    "interaction": "provider execution",
                    "process": "process remains active",
                    "task": "durable task state",
                    "config-candidate": "publication candidate changed",
                    "grant-candidate": "publication candidate changed",
                }[blocker]
                with pytest.raises(ValueError, match=reason):
                    update.publish_stopped_owner_update(root, **kwargs)
                assert all(path.read_bytes() == data for path, data in original.items())
                assert not list(root.glob(".owner-config-*"))
                assert not list(config.state_dir.glob(".owner-grants-*"))
            else:
                observed = update.publish_stopped_owner_update(root, **kwargs)
                assert len(checked) >= 3
                assert observed.prepared_generation == "4" * 32
                assert observed.prepared_scope == ()
                assert observed.retained_scope == previous.retained_scope
                assert observed.credential == previous.credential
                assert json.loads((config.state_dir / "core-grants.json").read_text()) == {
                    "schema_version": 3,
                    "bridge_id": "bridge-blue",
                    "generation": "4" * 32,
                    "grants": [],
                }
                assert json.loads((root / "config.json").read_text()) == candidate
                assert (root / INSTALLATION).read_bytes() == original[root / INSTALLATION]
                assert (
                    read_owner_state(root, bridge_id="bridge-blue", core_id="core-blue") == observed
                )
                assert (
                    json.loads((config.state_dir / "activation.json").read_text())["phase"]
                    == "blocked"
                )
        assert store.db_path.read_bytes() == database_before
    finally:
        if lease is not None:
            lease.release()


def test_native_owner_policy_restart_with_signed_binding(tmp_path, monkeypatch):
    """Actual Bridge process and manager gates; no production unit or Docker mutation."""
    import os
    import secrets
    import shutil
    import subprocess
    import sys
    import time

    from serverfs_mcp.core_bridge_client_v2 import (
        CoreBridgeClientV2,
        CoreBridgeRemoteError,
        CoreBridgeUnavailable,
    )
    from serverfs_mcp.managed_activation import (
        ActivationRecord,
        apply_owned_activation,
        hold_activation,
        read_record,
    )

    from serverfs_agent_bridge import linux_managed_owner_process, linux_managed_owner_update
    from serverfs_agent_bridge.linux_managed_owner_process import (
        capture_running_owner,
        require_owner_stopped,
    )
    from serverfs_agent_bridge.linux_managed_owner_update import (
        apply_request,
        prepare_request,
    )

    systemctl, systemd_run = shutil.which("systemctl"), shutil.which("systemd-run")
    if not systemctl or not systemd_run:
        pytest.skip("native systemd user manager required")
    monkeypatch.setenv(
        "XDG_RUNTIME_DIR", os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    )

    def ctl(*args):
        return subprocess.run(
            [systemctl, "--user", *args], capture_output=True, text=True, timeout=25
        )

    if ctl("show", "--property=Version").returncode:
        pytest.skip("native systemd user manager unavailable")
    manifest, old_root, work, source = _fixture(tmp_path, monkeypatch)
    # Git subprocesses run in the real service cgroup (even when setsid is used).
    git = shutil.which("git")
    assert git is not None
    subprocess.run([git, "init", "--quiet", str(work)], check=True, capture_output=True)
    subprocess.run(
        [
            git,
            "-C",
            str(work),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@invalid",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "--allow-empty",
            "--quiet",
            "-m",
            "fixture",
        ],
        check=True,
        capture_output=True,
    )
    bridge_id = "t-" + secrets.token_hex(3)
    root = old_root.with_name(bridge_id)
    unit = f"serverfs-v28-owner-fixture-{secrets.token_hex(12)}.service"

    # The host may have the production template installed. Substitute only
    # the unit name in this fixture, never the process/containment verifier.
    def fixture_unit(identifier):
        assert identifier == bridge_id
        return unit

    monkeypatch.setattr(linux_managed_owner_process, "owner_unit_name", fixture_unit)
    monkeypatch.setattr(linux_managed_owner_update, "owner_unit_name", fixture_unit)
    # Never touch a pre-existing registration, even a stopped one.
    if ctl("show", unit, "--property=LoadState", "--value").stdout.strip() != "not-found":
        pytest.skip("unique transient owner unit name is already defined")
    document = json.loads(source.read_text())
    document.update(
        bridge_id=bridge_id,
        state_dir=str(root / "bridge/state"),
        lock_dir=str(root / "bridge/locks"),
        socket_path=str(root / "bridge/run/bridge.sock"),
        enable_fake_runtime=True,
    )
    document.pop("codex")
    document["workdirs"][0].update(agent_runtimes=["fake"], repo_ops_enabled=True)
    from serverfs_agent_bridge.sync_config import _merged_document

    document = _merged_document(
        document, {"workdirs": document["workdirs"], "enable_fake_runtime": True}
    )
    source.write_text(json.dumps(document))
    manifest.update(bridge_id=bridge_id, root=str(root))
    manifest["core"]["methods"].extend(["task.submit", "task.get", "task.cancel", "repo.inspect"])
    provision(manifest, managed_owned=True)
    config = BridgeConfig.load(root / "config.json")
    previous = read_owner_state(root, bridge_id=bridge_id, core_id="core-blue")
    generation = previous.prepared_generation
    binding_path = root / "core-bindings/core-blue/core-bridge-binding.json"
    installed = (root / INSTALLATION).read_bytes()

    def client(binding):
        return CoreBridgeClientV2(
            config.socket_path,
            bridge_id=bridge_id,
            core_id=binding["core_id"],
            key_id=binding["key_id"],
            secret=bytes.fromhex(binding["secret_hex"]),
            workdir_alias="Repo",
            policy_revision=binding["workdirs"][0]["policy_revision"],
            managed_generation=binding["generation"],
            timeout_seconds=2,
        )

    old_binding = json.loads(binding_path.read_text())
    old_client = client(old_binding)

    def wait_ping(signed):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            try:
                assert asyncio.run(signed.call("bridge.ping", {})) == {"status": "ok"}
                return
            except CoreBridgeUnavailable:
                time.sleep(0.1)
        pytest.fail("managed fixture signed readiness unavailable")

    def start():
        result = subprocess.run(
            [
                systemd_run,
                "--user",
                "--unit",
                unit,
                "--property=Type=exec",
                "--property=KillMode=control-group",
                "--property=SendSIGKILL=yes",
                "--property=Delegate=no",
                "--setenv=HOME=" + str(Path.home()),
                "--setenv=PYTHONPATH=" + str(Path(__file__).resolve().parents[1] / "src"),
                sys.executable,
                "-B",
                "-m",
                "serverfs_agent_bridge.main",
                "--config",
                str(root / "config.json"),
            ],
            capture_output=True,
            text=True,
            timeout=25,
        )
        assert result.returncode == 0, "fixture start refused"

    try:
        with hold_activation(config.state_dir) as write:
            write(ActivationRecord("authorized", generation_revision(generation), generation))
            start()
            wait_ping(old_client)
            write(ActivationRecord("applied", generation_revision(generation), generation))

        from serverfs_agent_bridge.linux_managed_attachment import inspect_attachment

        request = {"workdirs": document["workdirs"], "enable_fake_runtime": True}
        before = inspect_attachment(bridge_id, "core-blue", request)
        assert before["generation"] == generation
        assert before["slots"] == {"Repo": "/workdirs/01"}
        assert set(before) == {"generation", "slots", "revision", "invocation"}
        assert old_binding["secret_hex"] not in json.dumps(before)
        assert inspect_attachment(bridge_id, "core-blue", request) == before
        with pytest.raises(ValueError):
            inspect_attachment(bridge_id, "foreign", request)
        with pytest.raises(ValueError, match="policy change"):
            inspect_attachment(
                bridge_id,
                "core-blue",
                {
                    **request,
                    "workdirs": [
                        {**request["workdirs"][0], "read_only": True, "agent_mode": "review"}
                    ],
                },
            )
        assert inspect_attachment(bridge_id, "core-blue", request) == before

        observed_repo = asyncio.run(old_client.call("repo.inspect", {"view": "status"}))
        assert observed_repo["view"] == "status"
        candidate = {
            **request,
            "limits": {"max_active_tasks": 2},
            "workdirs": [
                {
                    **request["workdirs"][0],
                    "agent_mode": "review",
                    "read_only": True,
                    "repo_ops_enabled": False,
                }
            ],
        }
        # A real signed request starts a long-running FakeAdapter task inside
        # the disposable native Bridge. Invalid preflight must not fence it.
        active = asyncio.run(
            old_client.call(
                "task.submit",
                {
                    "runtime": "fake",
                    "profile": "workspace-write",
                    "path": "",
                    "prompt": "wait:managed-owner-preflight",
                },
            )
        )
        task_id = active["task_id"]
        owner_gate = (config.state_dir / "activation.json").read_bytes()
        with pytest.raises(ValueError, match="guard|lease|durable task state"):
            prepare_request(bridge_id, "core-blue", candidate)
        assert (config.state_dir / "activation.json").read_bytes() == owner_gate
        assert inspect_attachment(bridge_id, "core-blue", request) == before
        assert "next_generation" not in prepare_request(bridge_id, "core-blue", request)
        asyncio.run(old_client.call("task.cancel", {"task_id": task_id}))
        deadline = time.monotonic() + 10
        while True:
            try:
                expected = prepare_request(bridge_id, "core-blue", candidate)
                break
            except ValueError as exc:
                if time.monotonic() >= deadline or not any(
                    word in str(exc) for word in ("guard", "lease", "durable task state")
                ):
                    raise
                time.sleep(0.1)
        assert expected["generation"] == generation
        assert expected["slots"] == before["slots"]
        assert prepare_request(bridge_id, "core-blue", candidate) == expected
        assert "next_generation" not in prepare_request(bridge_id, "core-blue", request)
        next_generation = expected["next_generation"]
        assert next_generation != generation
        revision = generation_revision(next_generation)
        core_directory = root / "fixture-core-journal"
        core_directory.mkdir(mode=0o700)
        core_revision = "e" * 64
        with hold_activation(core_directory) as write:
            write(ActivationRecord("applied", "d" * 64, generation))
        core_started = False
        new_client = None
        with capture_running_owner(bridge_id) as old_process:
            old_invocation = old_process.invocation

            def stop_core():
                nonlocal core_started
                core_started = False
                assert read_record(core_directory).phase in {"blocked", "failed"}

            def stop_owner():
                assert read_record(config.state_dir).phase in {"blocked", "failed"}
                if read_record(config.state_dir).phase == "blocked":
                    with pytest.raises(CoreBridgeRemoteError, match="CORE_NOT_AUTHORIZED"):
                        asyncio.run(old_client.call("bridge.ping", {}))
                gate = read_record(config.state_dir)
                if gate.phase == "failed":
                    assert ctl("stop", unit).returncode == 0
                    return

                def stop_selected(selected):
                    assert selected == unit
                    assert ctl("stop", selected).returncode == 0

                apply_request(
                    bridge_id,
                    "core-blue",
                    candidate,
                    expected=expected,
                    transaction=gate.transaction,
                    stop=stop_selected,
                )
                require_owner_stopped(old_process)

            def publish_pair(value, transaction):
                nonlocal new_client
                assert value == candidate
                assert read_record(config.state_dir).transaction == transaction
                new_binding = json.loads(binding_path.read_text())
                assert new_binding["generation"] == next_generation
                assert new_binding["secret_hex"] == old_binding["secret_hex"]
                assert new_binding["key_id"] == old_binding["key_id"]
                assert (
                    new_binding["workdirs"][0]["workdir_path"]
                    == old_binding["workdirs"][0]["workdir_path"]
                )
                assert (root / INSTALLATION).read_bytes() == installed
                new_client = client(new_binding)

            def verify_owner(expected):
                assert expected == revision
                assert new_client is not None
                wait_ping(new_client)
                observed = inspect_attachment(
                    bridge_id,
                    "core-blue",
                    candidate,
                    transaction=read_record(config.state_dir).transaction,
                )
                assert observed["invocation"] != old_invocation
                assert observed["generation"] == next_generation
                with pytest.raises(CoreBridgeRemoteError, match="CORE_NOT_AUTHORIZED"):
                    asyncio.run(old_client.call("bridge.ping", {}))
                return True

            def start_core():
                nonlocal core_started
                assert read_record(config.state_dir).phase == "authorized"
                core_started = True

            def verify_core(expected):
                assert expected == core_revision
                return core_started and read_record(core_directory).phase == "authorized"

            result = apply_owned_activation(
                core_directory,
                config.state_dir,
                capture=lambda: candidate,
                revisions_of=lambda value: (core_revision, revision),
                stop_core=stop_core,
                stop_owner=stop_owner,
                publish=publish_pair,
                start_owner=start,
                verify_owner=verify_owner,
                start_core=start_core,
                verify_core=verify_core,
            )
        assert result.revision == core_revision and not result.configuration_changed
        journal = read_record(config.state_dir)
        assert journal == ActivationRecord(
            "applied", revision, read_record(core_directory).transaction
        )
        assert read_record(core_directory).phase == "applied"
        wait_ping(new_client)
        with pytest.raises(CoreBridgeRemoteError, match="CORE_NOT_AUTHORIZED"):
            asyncio.run(new_client.call("repo.inspect", {"view": "status"}))
        assert "next_generation" not in prepare_request(bridge_id, "core-blue", candidate)
        assert prepare_request(bridge_id, "core-blue", candidate)["generation"] == next_generation
        assert TaskStore(config.state_dir).get_task(task_id).status == "cancelled"
        assert BridgeConfig.load(root / "config.json").limits.max_active_tasks == 2
    finally:
        ctl("stop", unit)


@pytest.mark.parametrize("mutation", ["foreign", "root", "removed", "mode", "duplicate"])
def test_managed_owner_ledger_fails_closed(tmp_path, monkeypatch, mutation):
    manifest, root, _work, _ = _fixture(tmp_path, monkeypatch)
    provision(manifest, managed_owned=True)
    path = root / LEDGER
    data = json.loads(path.read_text())
    if mutation == "foreign":
        data["core_id"] = "other"
    elif mutation == "root":
        data["retained_scope"][0]["root_sha256"] = "f" * 64
    elif mutation == "removed":
        data["retained_scope"] = []
    elif mutation == "mode":
        path.chmod(0o644)
    else:
        data["retained_scope"].append(data["retained_scope"][0])
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="installed owner state"):
        read_owner_state(root, bridge_id="bridge-blue", core_id="core-blue")


def test_managed_owned_provision_does_not_adopt_two_core_topology(tmp_path, monkeypatch):
    manifest, root, _, _ = _fixture(tmp_path, monkeypatch)
    core = manifest.pop("core")
    manifest["cores"] = [core, {**core, "instance_id": "other-core"}]
    with pytest.raises(ValueError, match="exactly one Core"):
        provision(manifest, managed_owned=True)
    assert not root.exists()


def test_provision_refuses_caller_supplied_generation(tmp_path, monkeypatch):
    manifest, root, _, config_path = _fixture(tmp_path, monkeypatch)
    data = json.loads(config_path.read_text())
    data["managed_generation"] = "a" * 32
    config_path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="allocated only"):
        provision(manifest, managed_owned=True)
    assert not root.exists()


def test_observation_only_prepare_checks_durable_tasks_without_writer_leases(monkeypatch):
    from types import SimpleNamespace

    from serverfs_agent_bridge import linux_managed_attachment, linux_managed_owner_update

    module = linux_managed_owner_update
    config = SimpleNamespace(state_dir=Path("/private/bridge/state"))
    previous = SimpleNamespace(credential=SimpleNamespace(core_id="core-blue"))
    candidate = {}
    receipt = {"generation": "a" * 32, "slots": {}, "revision": "b" * 64}
    old = {**receipt, "invocation": None}
    monkeypatch.setattr(linux_managed_attachment, "inspect_attachment", lambda *a, **kw: old)
    update = (None, config, previous, candidate)
    monkeypatch.setattr(module, "_request_candidate", lambda *a, **kw: (receipt, update))
    monkeypatch.setattr(
        module,
        "preflight_owner_update",
        lambda *a, **kw: SimpleNamespace(plan=SimpleNamespace(rebound_aliases=())),
    )
    monkeypatch.setattr(
        module, "_require_idle", lambda *a: pytest.fail("preview acquired a writer lease")
    )
    monkeypatch.setattr(
        module.TaskStore, "inspect_managed_transition_blockers", lambda *a, **kw: frozenset()
    )
    assert module.prepare_request("owner", "core-blue", {}, observation_only=True) == old
    monkeypatch.setattr(
        module.TaskStore,
        "inspect_managed_transition_blockers",
        lambda *a, **kw: frozenset({"nonterminal-task"}),
    )
    with pytest.raises(ValueError, match="durable task state"):
        module.prepare_request("owner", "core-blue", {}, observation_only=True)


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
    monkeypatch, capsys, blocker, exit_code
):
    import io
    import sys

    from serverfs_agent_bridge import linux_managed_owner_update as module
    from serverfs_agent_bridge.errors import ManagedTaskStateBlocked

    def refuse(*args, **kwargs):
        raise ManagedTaskStateBlocked(frozenset({blocker}), "private task content")

    monkeypatch.setattr(module, "prepare_request", refuse)
    for action, expected in (("preview", exit_code), ("prepare", 2)):
        monkeypatch.setattr(
            sys, "argv", ["worker", action, "--bridge-id", "owner", "--core-id", "core-blue"]
        )
        monkeypatch.setattr(
            sys, "stdin", io.TextIOWrapper(io.BytesIO(b'{"request": {}, "slots": {}}'))
        )
        assert module.main() == expected
        output = capsys.readouterr()
        assert output.out == ""
        assert "private task content" not in output.err
