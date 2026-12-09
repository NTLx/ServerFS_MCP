"""Native Darwin owned-v2 credential ledger, without starting services."""

import json
from contextlib import contextmanager
from dataclasses import replace

import pytest

from serverfs_agent_bridge.core_grants import CoreGrant
from serverfs_agent_bridge.managed_owner_gate import owner_admission
from serverfs_agent_bridge.managed_owner_state import (
    INSTALLATION,
    LEDGER,
    publish_prepared_ledger,
    read_owner_state,
    require_blocked_owner,
    stage_owner_state,
    verify_prepared_grants,
)
from serverfs_agent_bridge.managed_reconciliation import ReconciliationPlan


@contextmanager
def _blocked_manager(directory, generation):
    from test_macos_managed_owner_gate_ipc import _PYTHON, _manager, _read_marker

    if not _PYTHON.is_file():
        pytest.skip("local Core dev venv required for native writer")

    child = _manager(directory, generation)
    try:
        _read_marker(child, "BLOCKED")
        yield
    finally:
        child.kill()
        child.communicate(timeout=10)


@pytest.mark.parametrize("native_manager", [False, True])
def test_native_owned_alias_ledger(tmp_path, native_manager, monkeypatch):
    home = tmp_path.resolve() / "owner"
    home.mkdir(mode=0o700)
    (home / "state").mkdir(mode=0o700)
    grants = tuple(
        CoreGrant(
            "alpha",
            f"key-{i}",
            bytes([i]) * 32,
            ((alias, "a" * 64),),
            frozenset({"bridge.ping", "repo.inspect"}),
            ((alias, "b" * 64),),
        )
        for i, alias in enumerate(("repo", "docs"), 1)
    )
    generation = "1" * 32
    state = stage_owner_state(home, owner_id="alpha", grants=grants, generation=generation)
    assert set(state.credentials) == set(grants)
    assert state == read_owner_state(home, owner_id="alpha")
    with pytest.raises(ValueError, match="owner activation"):
        owner_admission(home / "state", generation)
    verify_prepared_grants(state, generation=generation, grants=grants)
    with pytest.raises(ValueError, match="prepared owner grants"):
        verify_prepared_grants(
            state, generation=generation, grants=(replace(grants[0], secret=b"x" * 32), grants[1])
        )
    with pytest.raises(FileExistsError):
        stage_owner_state(home, owner_id="alpha", grants=grants, generation=generation)
    assert state == read_owner_state(home, owner_id="alpha")
    installation = (home / INSTALLATION).read_bytes()
    path = home / LEDGER
    if native_manager:
        # Exercise the real native manager in its own Core interpreter.
        disabled_plan = ReconciliationPlan((), True, (), ())
        next_generation = "2" * 32
        with _blocked_manager(home / "state", next_generation):
            prior_ledger = path.read_bytes()
            for wrong_generation, wrong_transaction in (
                ("f" * 32, next_generation),
                (next_generation, "f" * 32),
            ):
                with pytest.raises(ValueError, match="not blocked"):
                    require_blocked_owner(
                        home / "state", generation=wrong_generation, transaction=wrong_transaction
                    )
                with pytest.raises(ValueError, match="not blocked"):
                    publish_prepared_ledger(
                        home,
                        previous=state,
                        plan=disabled_plan,
                        generation=wrong_generation,
                        transaction=wrong_transaction,
                    )
                assert path.read_bytes() == prior_ledger
                assert (home / INSTALLATION).read_bytes() == installation
            from serverfs_agent_bridge import managed_owner_state

            create = managed_owner_state._create_at

            def changed_candidate(parent, name, document, mode):
                create(parent, name, {**document, "prepared_generation": "f" * 32}, mode)

            with monkeypatch.context() as patch:
                patch.setattr(managed_owner_state, "_create_at", changed_candidate)
                with pytest.raises(ValueError, match="candidate changed"):
                    publish_prepared_ledger(
                        home,
                        previous=state,
                        plan=disabled_plan,
                        generation=next_generation,
                        transaction=next_generation,
                    )
            assert path.read_bytes() == prior_ledger
            assert (home / INSTALLATION).read_bytes() == installation
            assert not list(home.glob(".owner-scope-*"))
            disabled = publish_prepared_ledger(
                home,
                previous=state,
                plan=disabled_plan,
                generation=next_generation,
                transaction=next_generation,
            )
            with pytest.raises(ValueError, match="state changed"):
                publish_prepared_ledger(
                    home,
                    previous=state,
                    plan=disabled_plan,
                    generation=next_generation,
                    transaction=next_generation,
                )
        with pytest.raises(ValueError, match="manager lock"):
            publish_prepared_ledger(
                home,
                previous=disabled,
                plan=disabled_plan,
                generation="3" * 32,
                transaction="3" * 32,
            )
        assert disabled == read_owner_state(home, owner_id="alpha")
        restore = ReconciliationPlan(state.prepared_scope, True, (), state.prepared_grants)
        with _blocked_manager(home / "state", "3" * 32):
            restored = publish_prepared_ledger(
                home, previous=disabled, plan=restore, generation="3" * 32, transaction="3" * 32
            )
        assert restored.prepared_scope == state.prepared_scope
        assert (home / INSTALLATION).read_bytes() == installation
    else:
        doc = json.loads(path.read_text())
        doc.update(prepared_scope=[], prepared_methods={}, prepared_generation="2" * 32)
        path.write_text(json.dumps(doc))
        disabled = read_owner_state(home, owner_id="alpha")
    doc = json.loads(path.read_text())
    assert disabled.credentials == state.credentials
    assert disabled.retained_scope == state.retained_scope
    verify_prepared_grants(disabled, generation="2" * 32, grants=())
    assert (home / INSTALLATION).read_bytes() == installation
    doc["retained_scope"][0]["root_sha256"] = "f" * 64
    path.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match="installed owner state"):
        read_owner_state(home, owner_id="alpha")


def test_owner_record_refuses_changed_candidate(tmp_path, monkeypatch):
    from serverfs_agent_bridge import managed_owner_state as owner

    home = tmp_path.resolve() / "owner"
    home.mkdir(mode=0o700)
    name = "bridge.json"
    previous, document = {"generation": "old"}, {"generation": "new"}
    owner._create(home, name, previous, 0o600)
    before = (home / name).read_bytes()
    create = owner._create_at

    def changed_candidate(parent, temporary, value, mode):
        create(parent, temporary, {"generation": "wrong"}, mode)

    with monkeypatch.context() as patch:
        patch.setattr(owner, "_create_at", changed_candidate)
        with pytest.raises(ValueError, match="candidate changed"):
            owner.replace_private_record(home, name, previous=previous, document=document)
    assert (home / name).read_bytes() == before
    assert not list(home.glob(".owner-record-*"))
    owner.replace_private_record(home, name, previous=previous, document=document)
    assert owner._read(home, name, 0o600) == document
