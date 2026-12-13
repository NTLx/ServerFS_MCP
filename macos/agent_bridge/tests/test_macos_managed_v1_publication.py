"""Managed Owned v1 publication under actual Darwin manager locks."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from serverfs_agent_bridge.config import BridgeConfig
from serverfs_agent_bridge.leases import LeaseManager
from serverfs_agent_bridge.macos_managed_v1 import (
    capture_legacy_v1_candidate,
    check_v1_attachment,
    prepare_v1_update,
    publish_blocked_legacy_v1,
    publish_v1_update,
    read_v1_records,
    v1_owner_admission,
)
from serverfs_agent_bridge.macos_owned_config import stage_named_owned_config
from serverfs_agent_bridge.managed_owner_gate import generation_revision
from serverfs_agent_bridge.managed_owner_state import INSTALLATION, LEDGER
from serverfs_agent_bridge.models import TaskStatus
from serverfs_agent_bridge.recovery import ActiveGuardManager
from serverfs_agent_bridge.store import TaskStore
from test_core_retry_store import create
from test_macos_managed_owner_gate_ipc import (
    _manager,
    _read_marker,
    _send,
)
from test_macos_owned_config import _home, _request
from test_managed_owner_installation import _blocked_manager


@pytest.fixture
def legacy(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    identifier = "legacy-v1"
    home = _home(root, identifier)
    repo = root / "repo"
    repo.mkdir()
    monkeypatch.setattr(
        "serverfs_agent_bridge.macos_owned_config.named_socket_path",
        lambda _: root / "runtime" / "bridge.sock",
    )
    request = _request(repo)
    stage_named_owned_config(identifier, home, request, allow_test_fake=True)
    config = BridgeConfig.load(home / "bridge.json")
    store = TaskStore(config.state_dir)
    LeaseManager(config.lock_dir, lease_ids=config.policies.lease_ids())
    ActiveGuardManager(config.lock_dir)
    return identifier, home, request, store


def _capture_legacy(legacy, request=None):
    identifier, home, original, _ = legacy
    return capture_legacy_v1_candidate(
        identifier,
        home,
        original if request is None else request,
        generation="a" * 32,
        allow_test_fake=True,
    )


def test_legacy_v1_capture_preserves_policy_and_terminal_history(legacy):
    identifier, home, _, store = legacy
    create(store, "agt_legacy", core=None, identity=None, legacy_key="legacy-key")
    store.transition_task("agt_legacy", TaskStatus.INTERRUPTED)
    before = (home / "bridge.json").read_bytes()
    old, candidate, installation, ledger = _capture_legacy(legacy)
    assert old == json.loads(before)
    assert candidate == {**old, "managed_generation": "a" * 32}
    assert installation["owner_id"] == identifier
    assert installation["protocol_mode"] == "v1"
    assert ledger["retained_scope"] == ledger["prepared_scope"]
    assert ledger["prepared_generation"] == "a" * 32
    assert _capture_legacy(legacy) == (old, candidate, installation, ledger)
    assert (home / "bridge.json").read_bytes() == before
    assert not any(
        (home / name).exists()
        for name in (
            INSTALLATION,
            LEDGER,
            "state/activation.json",
        )
    )
    assert store.get_task_by_idempotency_key("legacy-key").task_id == "agt_legacy"


def test_legacy_v1_capture_refuses_nonterminal_history(legacy):
    _, home, _, store = legacy
    create(store, "agt_active", core=None, identity=None, legacy_key="active-key")
    before = (home / "bridge.json").read_bytes()
    with pytest.raises(ValueError, match="durable task state"):
        _capture_legacy(legacy)
    assert (home / "bridge.json").read_bytes() == before
    assert store.get_task_by_idempotency_key("active-key").task_id == "agt_active"


def test_legacy_v1_capture_refuses_policy_change_and_partial_managed_state(legacy):
    _, home, request, _ = legacy
    before = (home / "bridge.json").read_bytes()
    with pytest.raises(Exception, match="policy drift"):
        _capture_legacy(legacy, _narrow(request))
    marker = home / LEDGER
    marker.write_text("{}")
    marker.chmod(0o600)
    with pytest.raises(ValueError):
        _capture_legacy(legacy)
    assert (home / "bridge.json").read_bytes() == before
    assert marker.read_text() == "{}"


@pytest.fixture
def migration_locks():
    """Real flock on the existing manager lock names, without journals."""
    import fcntl
    import os
    from contextlib import ExitStack, contextmanager

    @contextmanager
    def hold(*directories):
        with ExitStack() as stack:
            for directory in directories:
                fd = os.open(
                    directory / "activation.lock",
                    os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                    0o600,
                )
                stack.callback(os.close, fd)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    return hold


def test_legacy_v1_publish_requires_both_locks_and_preserves_history(legacy, migration_locks):
    identifier, home, request, store = legacy
    create(store, "agt_legacy", core=None, identity=None, legacy_key="legacy-key")
    store.transition_task("agt_legacy", TaskStatus.INTERRUPTED)
    expected = _capture_legacy(legacy)
    original = (home / "bridge.json").read_bytes()
    proofs = []

    def publish():
        return publish_blocked_legacy_v1(
            identifier,
            home,
            request,
            generation="a" * 32,
            expected=expected,
            verify_inhibited=lambda: proofs.append(True),
            allow_test_fake=True,
        )

    with pytest.raises(ValueError, match="manager lock"):
        publish()
    with migration_locks(home / "state"):
        with pytest.raises(ValueError, match="manager lock"):
            publish()
    assert (home / "bridge.json").read_bytes() == original
    assert not (home / "legacy-v027-migration").exists()
    with migration_locks(home.parent.parent, home / "state"):
        stage = publish()
        assert (stage / "backup/owner/bridge.json").read_bytes() == original
        assert read_v1_records(identifier, home, expected[1]) == expected[2:]
        assert len(proofs) >= 7
        assert not (home.parent.parent / "activation.json").exists()
        assert not (home / "state/core-grants.json").exists()
        with pytest.raises(ValueError, match="activation"):
            v1_owner_admission(BridgeConfig.load(home / "bridge.json"))
        with pytest.raises(ValueError):
            publish()
    assert store.get_task_by_idempotency_key("legacy-key").task_id == "agt_legacy"


def test_legacy_v1_partial_publication_refuses_retry(legacy, migration_locks, monkeypatch):
    from serverfs_agent_bridge import macos_legacy_migration_stage as migration

    identifier, home, request, _ = legacy
    expected = _capture_legacy(legacy)
    real_publish = migration._publish

    def interrupt(path, raw, mode, previous):
        if path == home / "state/activation.json":
            raise RuntimeError("fixture publication interrupted")
        real_publish(path, raw, mode, previous)

    monkeypatch.setattr(migration, "_publish", interrupt)

    def publish():
        return publish_blocked_legacy_v1(
            identifier,
            home,
            request,
            generation="a" * 32,
            expected=expected,
            verify_inhibited=lambda: None,
            allow_test_fake=True,
        )

    with migration_locks(home.parent.parent, home / "state"):
        with pytest.raises(RuntimeError, match="interrupted"):
            publish()
        assert json.loads((home / "bridge.json").read_bytes()) == expected[1]
        assert not (home / "state/activation.json").exists()
        assert not (home / INSTALLATION).exists()
        assert not (home / LEDGER).exists()
        with pytest.raises(FileNotFoundError):
            v1_owner_admission(BridgeConfig.load(home / "bridge.json"))
        with pytest.raises(ValueError):
            publish()


@pytest.fixture
def staged(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    home = _home(root, "managed-v1-pub")
    repo = root / "repo"
    repo.mkdir()
    monkeypatch.setattr(
        "serverfs_agent_bridge.macos_owned_config.named_socket_path",
        lambda _: root / "runtime" / "bridge.sock",
    )
    request = _request(repo)
    result = stage_named_owned_config(
        "managed-v1-pub",
        home,
        request,
        allow_test_fake=True,
        managed_owned=True,
    )
    generation = result["generation"]
    child = _manager(home / "state", generation)
    try:
        _read_marker(child, "BLOCKED")
        assert (
            check_v1_attachment(
                "managed-v1-pub",
                home,
                request,
                staged=True,
                allow_test_fake=True,
            )["generation"]
            == generation
        )
        _send(child, "authorize")
        _read_marker(child, "AUTHORIZED")
        _send(child, "apply")
        assert child.wait(timeout=10) == 0
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)
        for stream in (child.stdin, child.stdout, child.stderr):
            stream.close()
    return home, request, generation


def _narrow(request):
    return {**request, "workdirs": [{**request["workdirs"][0], "read_only": True}]}


def test_v1_publication_requires_exact_two_manager_fences(staged, monkeypatch):
    home, request, generation = staged
    identifier = "managed-v1-pub"
    old = BridgeConfig.load(home / "bridge.json")
    active = v1_owner_admission(old)
    assert active and active()
    narrowed = _narrow(request)
    receipt = prepare_v1_update(identifier, home, narrowed, allow_test_fake=True)
    next_generation = receipt["generation"]
    assert next_generation != generation
    envelope = {
        "request": narrowed,
        "receipt": receipt,
        "transaction": next_generation,
        "core_revision": generation_revision(next_generation),
    }
    names = (INSTALLATION, LEDGER, "bridge.json")
    before = {name: (home / name).read_bytes() for name in names}
    stopped = []

    def stop_proof():
        stopped.append(True)

    def publish(value=envelope):
        return publish_v1_update(
            identifier,
            home,
            value,
            require_stopped=stop_proof,
            allow_test_fake=True,
        )

    with pytest.raises(ValueError):
        publish()
    with _blocked_manager(home / "state", next_generation):
        assert not active()
        with pytest.raises(ValueError):
            publish()
        with _blocked_manager(home.parent.parent, next_generation):
            with pytest.raises(ValueError, match="receipt differs"):
                publish({**envelope, "receipt": {**receipt, "revision": "f" * 64}})
            assert {name: (home / name).read_bytes() for name in names} == before
            result = publish()
            assert result == {"generation": next_generation, "aliases": ["repo"]}
            document = json.loads((home / "bridge.json").read_bytes())
            _, ledger = read_v1_records(identifier, home, document)
            assert ledger["prepared_generation"] == next_generation
            assert BridgeConfig.from_document(document).policies.get("repo").read_only
            assert (home / INSTALLATION).read_bytes() == before[INSTALLATION]
            assert len(stopped) >= 4
            assert not (home / "state/core-grants.json").exists()
            with pytest.raises(ValueError, match="activation"):
                v1_owner_admission(BridgeConfig.from_document(document))
    assert not active()


def test_v1_retained_unbound_history_refuses_policy_change(staged):
    home, request, _ = staged
    store = TaskStore(home / "state")
    create(store, "agt_legacy", core=None, identity=None, legacy_key="legacy-key")
    store.transition_task("agt_legacy", TaskStatus.INTERRUPTED)
    names = (INSTALLATION, LEDGER, "bridge.json")
    before = {name: (home / name).read_bytes() for name in names}
    assert prepare_v1_update("managed-v1-pub", home, request, allow_test_fake=True)["aliases"] == [
        "repo"
    ]
    with pytest.raises(ValueError, match="history blocks"):
        prepare_v1_update("managed-v1-pub", home, _narrow(request), allow_test_fake=True)
    assert {name: (home / name).read_bytes() for name in names} == before
    assert store.get_task_by_idempotency_key("legacy-key").task_id == "agt_legacy"


def test_v1_scope_refuses_native_root_replacement(staged):
    home, request, _ = staged
    path = Path(request["workdirs"][0]["host_path"])
    path.rename(path.with_name("retired"))
    path.mkdir()
    with pytest.raises(ValueError, match="policy scope differs"):
        prepare_v1_update("managed-v1-pub", home, request, allow_test_fake=True)


def test_v1_installed_worker_dispatches_without_v2_credentials(tmp_path, monkeypatch, capsys):
    import io
    import sys
    from types import SimpleNamespace

    from serverfs_agent_bridge.macos_owned_config import main

    root = tmp_path.resolve()
    identifier = "managed-v1-worker"
    home = _home(root, identifier)
    repo = root / "repo"
    repo.mkdir()
    monkeypatch.setattr(
        "serverfs_agent_bridge.macos_owned_config.named_socket_path",
        lambda _: root / "runtime" / "bridge.sock",
    )
    request = _request(repo, fake=False)
    request["runtimes"] = ["claude", "qoder"]
    request["workdirs"][0].update(
        agent_mode="workspace-write",
        agent_runtimes=["claude", "qoder"],
    )

    def invoke(flag, payload):
        monkeypatch.setattr(
            sys, "stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(payload).encode()))
        )
        result = main(["--instance", identifier, "--bridge-home", str(home), flag])
        output = capsys.readouterr()
        assert result == 0, output.err
        return json.loads(output.out)

    staged = invoke("--managed-owned-v1", request)
    generation = staged["generation"]
    assert invoke("--check-staged", request)["generation"] == generation
    child = _manager(home / "state", generation)
    try:
        _read_marker(child, "BLOCKED")
        _send(child, "authorize")
        _read_marker(child, "AUTHORIZED")
        _send(child, "apply")
        assert child.wait(timeout=10) == 0
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)
        for stream in (child.stdin, child.stdout, child.stderr):
            stream.close()
    assert invoke("--check-attached", request)["generation"] == generation
    narrowed = {
        **request,
        "runtimes": ["claude"],
        "workdirs": [{**request["workdirs"][0], "agent_runtimes": ["claude"]}],
    }
    receipt = invoke("--prepare-update", narrowed)
    with monkeypatch.context() as patch:
        patch.setattr(
            "serverfs_agent_bridge.leases.hold_existing_owner_leases",
            lambda *a: pytest.fail("preview acquired a writer lease"),
        )
        assert invoke("--preview-update", narrowed) == receipt
    next_generation = receipt["generation"]
    with _blocked_manager(home / "state", next_generation):
        with _blocked_manager(home.parent.parent, next_generation):
            result = invoke(
                "--publish-update",
                {
                    "request": narrowed,
                    "receipt": receipt,
                    "transaction": next_generation,
                    "core_revision": generation_revision(next_generation),
                },
            )
            assert result == {"generation": next_generation, "aliases": ["repo"]}
    actual = BridgeConfig.load(home / "bridge.json")
    assert actual.claude.enabled and not actual.qoder.enabled
    assert actual.policies.get("repo").runtimes == frozenset({"claude"})
    assert not (home / "state/core-grants.json").exists()
