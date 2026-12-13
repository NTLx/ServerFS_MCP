"""Native Shared owner private state and generation-fenced publication tests."""

import json
import stat
from contextlib import contextmanager
from dataclasses import replace

import pytest

import test_linux_v0250_provision  # noqa: F401 - existing Core source test bootstrap
from serverfs_agent_bridge import managed_shared_owner_state as shared
from serverfs_agent_bridge.managed_owner_gate import generation_revision, owner_admission
from serverfs_agent_bridge.managed_owner_state import INSTALLATION, LEDGER, read_owner_state
from serverfs_agent_bridge.managed_shared_reconciliation import (
    SharedAttachment,
    plan_shared_owner_transition,
    verify_shared_grants,
)
from test_managed_shared_reconciliation import inputs  # noqa: F401


@contextmanager
def _blocked_manager(directory, generation):
    from serverfs_mcp.managed_activation import ActivationRecord, hold_activation

    with hold_activation(directory) as write:
        write(ActivationRecord("blocked", generation_revision(generation), generation))
        yield


@pytest.fixture
def owner(tmp_path, inputs):  # noqa: F811
    home = tmp_path.resolve() / "owner"
    state_dir = home / "bridge/state"
    for directory in (home, home / "bridge", state_dir):
        directory.mkdir(mode=0o700)
    state = shared.stage_shared_owner_state(
        home,
        bridge_id="owner",
        grants=inputs["installed_credentials"],
        scope=inputs["applied_scope"],
        generation="1" * 32,
    )
    return home, state_dir, state


def _plan(state, policies, attachments):
    return plan_shared_owner_transition(
        bridge_id=state.bridge_id,
        installed_credentials=state.credentials,
        retained_scope=state.retained_scope,
        applied_scope=state.prepared_scope,
        applied_attachments=state.prepared_attachments,
        applied_grants=state.expected_grants(),
        candidate_policies=policies,
        candidate_attachments=attachments,
    )


def test_shared_initial_records_are_private_create_only_and_not_owned(owner):
    home, state_dir, state = owner
    assert shared.read_shared_owner_state(home, bridge_id="owner") == state
    verify_shared_grants(state.expected_grants(), state.credentials)
    with pytest.raises(ValueError):
        owner_admission(state_dir, "1" * 32)
    with pytest.raises(ValueError):
        read_owner_state(home, bridge_id="owner", core_id="alpha")
    with pytest.raises(FileExistsError):
        shared.stage_shared_owner_state(
            home,
            bridge_id="owner",
            grants=state.credentials,
            scope=state.prepared_scope,
            generation=state.prepared_generation,
        )
    assert shared.read_shared_owner_state(home, bridge_id="owner") == state
    assert "secret" not in repr(state)
    assert stat.S_IMODE((home / INSTALLATION).stat().st_mode) == 0o400
    assert stat.S_IMODE((home / LEDGER).stat().st_mode) == 0o600


def test_shared_ledger_rejects_incomplete_inventory_and_root_tampering(owner):
    home, _, state = owner
    path = home / LEDGER
    original = path.read_bytes()
    doc = json.loads(original)
    for bad in (
        {**doc, "attachments": doc["attachments"][:1]},
        {**doc, "attachments": [doc["attachments"][0], doc["attachments"][0]]},
        {
            **doc,
            "retained_scope": [
                {**doc["retained_scope"][0], "root_sha256": "f" * 64},
                *doc["retained_scope"][1:],
            ],
        },
        {**doc, "bridge_mode": "owned"},
    ):
        path.write_text(json.dumps(bad))
        with pytest.raises(ValueError, match="installed Shared owner"):
            shared.read_shared_owner_state(home, bridge_id="owner")
    path.write_bytes(original)
    assert shared.read_shared_owner_state(home, bridge_id="owner") == state


def test_shared_publish_requires_native_fence(owner, inputs, monkeypatch):  # noqa: F811
    home, state_dir, state = owner
    installation = (home / INSTALLATION).read_bytes()
    ledger = (home / LEDGER).read_bytes()
    revoked = tuple(
        SharedAttachment(item.core_id, (), frozenset()) for item in state.prepared_attachments
    )
    plan = _plan(state, (), revoked)
    generation = "2" * 32
    # No native activation lock has been created; the open must fail closed.
    with pytest.raises((OSError, ValueError)):
        shared.publish_shared_owner_ledger(
            home,
            previous=state,
            plan=plan,
            generation=generation,
            transaction=generation,
        )
    assert (home / LEDGER).read_bytes() == ledger
    with _blocked_manager(state_dir, generation):
        with pytest.raises(ValueError):
            shared.publish_shared_owner_ledger(
                home,
                previous=state,
                plan=plan,
                generation=generation,
                transaction="f" * 32,
            )
        create = shared._create_at

        def inject(parent, name, document, mode):
            create(parent, name, {**document, "prepared_generation": "f" * 32}, mode=mode)

        with monkeypatch.context() as m:
            m.setattr(shared, "_create_at", inject)
            with pytest.raises(ValueError, match="candidate changed"):
                shared.publish_shared_owner_ledger(
                    home,
                    previous=state,
                    plan=plan,
                    generation=generation,
                    transaction=generation,
                )
        assert (home / LEDGER).read_bytes() == ledger
        assert not list(home.glob(".owner-scope-*"))
        assert not list(home.glob(".owner-record-*"))
        disabled = shared.publish_shared_owner_ledger(
            home,
            previous=state,
            plan=plan,
            generation=generation,
            transaction=generation,
        )
        with pytest.raises(ValueError, match="state changed"):
            shared.publish_shared_owner_ledger(
                home,
                previous=state,
                plan=plan,
                generation=generation,
                transaction=generation,
            )
    assert disabled.credentials == state.credentials
    assert disabled.retained_scope == state.retained_scope
    assert disabled.expected_grants() == ()
    assert disabled == shared.read_shared_owner_state(home, bridge_id="owner")
    assert (home / INSTALLATION).read_bytes() == installation
    restore = _plan(disabled, inputs["candidate_policies"], state.prepared_attachments)
    generation = "3" * 32
    with _blocked_manager(state_dir, generation):
        restored = shared.publish_shared_owner_ledger(
            home,
            previous=disabled,
            plan=restore,
            generation=generation,
            transaction=generation,
        )
    assert restored.expected_grants() == state.expected_grants()
    assert restored.retained_scope == state.retained_scope
    assert restored.prepared_generation == generation
    assert (home / INSTALLATION).read_bytes() == installation
    assert not list(home.glob(".owner-scope-*"))
    assert not list(home.glob(".owner-record-*"))


def test_managed_shared_verifier_requires_exact_installed_inventory(owner, inputs):  # noqa: F811
    from serverfs_agent_bridge.core_grants_private import (
        load_private_core_grants,
        provision_private_core_grants,
    )
    from serverfs_agent_bridge.errors import BridgeError
    from serverfs_agent_bridge.policy import PolicyRegistry
    from serverfs_agent_bridge.store import TaskStore
    from test_core_grants import _request

    home, state_dir, state = owner
    store = TaskStore(state_dir)
    policies = PolicyRegistry(list(inputs["candidate_policies"]))
    generation = state.prepared_generation
    document = {
        "schema_version": 3,
        "bridge_id": state.bridge_id,
        "generation": generation,
        "grants": [
            {
                "core_id": grant.core_id,
                "key_id": grant.key_id,
                "secret_hex": grant.secret.hex(),
                "methods": sorted(grant.methods),
                "workdirs": [
                    {
                        "alias": alias,
                        "policy_sha256": revision,
                        "root_sha256": dict(grant.root_pins)[alias],
                    }
                    for alias, revision in grant.workdirs
                ],
            }
            for grant in state.expected_grants()
        ],
    }

    def publish(doc):
        provision_private_core_grants(
            store=store,
            bridge_id=state.bridge_id,
            policies=policies,
            document=doc,
        )

    # Isolate the installed-ledger check from the independent native
    # activation gate (covered by the real owner gate IPC tests).
    def load():
        return load_private_core_grants(
            store=store,
            bridge_id=state.bridge_id,
            policies=policies,
            managed_generation=generation,
            match_generation=True,
            owner_current=lambda **kwargs: True,
        )

    publish(document)
    verifier = load()
    a, b = state.expected_grants()

    def signed(grant, tail):
        return _request(
            grant,
            bridge_id=state.bridge_id,
            method="task.get",
            workdir="one",
            policy=grant.revision_for("one"),
            nonce=generation + tail * 32,
        )

    assert verifier.authorize(signed(a, "a"), now=1_800_000_000).core_id == a.core_id
    assert verifier.authorize(signed(b, "b"), now=1_800_000_000).core_id == b.core_id
    # A well-formed but incomplete active grant file is not owner authority.
    publish({**document, "grants": document["grants"][:1]})
    with pytest.raises(ValueError, match="invalid or not private"):
        load()
    with pytest.raises(BridgeError):
        verifier.authorize(signed(b, "c"), now=1_800_000_000)
    publish(document)
    verifier = load()
    ledger = home / LEDGER
    original = ledger.read_bytes()
    changed = json.loads(original)
    changed["prepared_generation"] = "f" * 32
    ledger.write_text(json.dumps(changed))
    with pytest.raises(ValueError, match="invalid or not private"):
        load()
    with pytest.raises(BridgeError):
        verifier.authorize(signed(a, "d"), now=1_800_000_000)
    ledger.write_bytes(original)
    # A single remaining Shared grant must still use Shared topology;
    # it must not accidentally adopt the installed Owned path.
    revoked = SharedAttachment(a.core_id, (), frozenset())
    peer = next(item for item in state.prepared_attachments if item.core_id == b.core_id)
    plan = _plan(state, inputs["candidate_policies"], (revoked, peer))
    next_generation = "2" * 32
    with _blocked_manager(state_dir, next_generation):
        prepared = shared.publish_shared_owner_ledger(
            home,
            previous=state,
            plan=plan,
            generation=next_generation,
            transaction=next_generation,
        )
    publish({**document, "generation": next_generation, "grants": document["grants"][1:]})
    verified = load_private_core_grants(
        store=store,
        bridge_id=state.bridge_id,
        policies=policies,
        managed_generation=next_generation,
        match_generation=True,
        owner_current=lambda **kwargs: True,
    )
    assert tuple(verified._grants.values()) == prepared.expected_grants() == (b,)


def test_shared_preparation_refuses_incomplete_affected_core_set(owner):
    _, _, state = owner
    revoked = tuple(
        SharedAttachment(item.core_id, (), frozenset()) for item in state.prepared_attachments
    )
    plan = _plan(state, (), revoked)
    with pytest.raises(ValueError, match="plan scope"):
        shared.prepare_shared_owner_state(
            state,
            plan=replace(plan, affected_core_ids=("alpha",)),
            generation="2" * 32,
        )
