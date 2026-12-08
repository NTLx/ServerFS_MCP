"""Native-root-aware planning and durable task-state blockers for managed owners."""

from __future__ import annotations

from dataclasses import replace

import pytest

from serverfs_agent_bridge.core_grants import CoreGrant, CoreGrantVerifier
from serverfs_agent_bridge.errors import BridgeError
from serverfs_agent_bridge.managed_reconciliation import (
    ReconciliationError,
    capture_scope,
    plan_transition,
)
from serverfs_agent_bridge.models import AgentMode, TaskStatus
from serverfs_agent_bridge.policy import WorkdirAgentPolicy
from serverfs_agent_bridge.store import TaskStore
from test_core_grants import _request
from test_core_retry_store import create


@pytest.fixture
def fixture(tmp_path):
    root = tmp_path.resolve() / "repo"
    root.mkdir()
    policy = WorkdirAgentPolicy(
        slot=None,
        alias="repo",
        host_path=root,
        mode=AgentMode.WORKSPACE_WRITE,
        runtimes=frozenset({"codex"}),
        read_only=False,
        repo_ops_enabled=True,
    )
    scope = capture_scope((policy,))
    grant = CoreGrant(
        core_id="alpha",
        key_id="key-a",
        secret=b"a" * 32,
        workdirs=tuple((x.alias, x.policy_revision) for x in scope),
        methods=frozenset(
            {"bridge.ping", "repo.inspect", "repo.commit", "task.get", "task.list", "task.submit"}
        ),
    )
    return policy, scope, grant


def plan(fixture, candidate, **overrides):
    _, scope, grant = fixture
    settings = {
        "mode": "owned",
        "installed_credential": grant,
        "applied_scope": scope,
        "retained_scope": scope,
        "applied_grants": (grant,),
        "candidate_policies": candidate,
    }
    settings.update(overrides)
    return plan_transition(**settings)


def test_core_only_change_keeps_owner_and_exact_grant(fixture):
    policy, _, grant = fixture
    assert not plan(fixture, (policy,)).owner_restart
    narrowed = replace(grant, methods=frozenset({"bridge.ping", "repo.inspect"}))
    result = plan(fixture, (policy,), applied_grants=(narrowed,))
    assert not result.owner_restart and result.grants == (narrowed,)
    changed = plan(fixture, (policy,), applied_grants=(narrowed,), owner_settings_changed=True)
    assert changed.owner_restart and changed.grants == (narrowed,)


def test_owned_revocation_preserves_identity_and_rejects_stale_signed_policy(fixture):
    policy, old, grant = fixture
    new = replace(policy, read_only=True, mode=AgentMode.REVIEW)
    result = plan(fixture, (new,))
    assert result.owner_restart and not result.rebound_aliases
    (revised,) = result.grants
    assert revised.key_id == grant.key_id and revised.secret == grant.secret
    assert revised.core_id == grant.core_id
    assert "repo.commit" not in revised.methods
    assert revised.revision_for("repo") != grant.revision_for("repo")
    assert result.scope[0].root_digest == old[0].root_digest
    verifier = CoreGrantVerifier("bridge-v2", result.grants)
    stale = _request(
        grant, bridge_id="bridge-v2", workdir="repo", policy=old[0].policy_revision, nonce="e" * 32
    )
    with pytest.raises(BridgeError):
        verifier.authorize(stale, now=1_800_000_000)


def test_disable_and_reenable_keep_installed_key(fixture):
    policy, _, grant = fixture
    disabled = replace(
        policy, mode=AgentMode.DISABLED, runtimes=frozenset(), repo_ops_enabled=False
    )
    result = plan(fixture, (disabled,))
    assert result.owner_restart and result.scope == result.grants == ()
    revived = plan(fixture, (policy,), applied_scope=(), applied_grants=())
    assert revived.owner_restart and revived.grants == (grant,)
    assert revived.rebound_aliases == ("repo",)


def test_shared_never_authorizes_owner_changes(fixture):
    policy, _, grant = fixture
    unchanged = plan(fixture, (policy,), mode="shared")
    assert not unchanged.owner_restart and unchanged.grants == (grant,)
    for candidate in ((), (replace(policy, read_only=True, mode=AgentMode.REVIEW),)):
        with pytest.raises(ReconciliationError, match="OWNER_AUTH_REQUIRED"):
            plan(fixture, candidate, mode="shared")
    with pytest.raises(ReconciliationError, match="OWNER_AUTH_REQUIRED"):
        plan(fixture, (policy,), mode="shared", owner_settings_changed=True)


def test_root_replacement_detected_even_with_same_path_and_policy_digest(fixture):
    policy, old, _ = fixture
    policy.host_path.rename(policy.host_path.with_name("retired"))
    policy.host_path.mkdir()
    candidate = capture_scope((policy,))
    assert candidate[0].policy_revision == old[0].policy_revision
    assert candidate[0].root_digest != old[0].root_digest
    with pytest.raises(ReconciliationError, match="ROOT_CONFLICT"):
        plan(fixture, (policy,))
    with pytest.raises(ReconciliationError, match="ROOT_CONFLICT"):
        plan(fixture, (policy,), applied_scope=(), applied_grants=())
    with pytest.raises(ReconciliationError, match="NOT_VERIFIED"):
        plan(fixture, (policy,), retained_scope=())


def test_grant_identity_and_scope_must_match_installed_owner(fixture):
    policy, _, grant = fixture
    for other in (
        replace(grant, core_id="foreign"),
        replace(grant, secret=b"b" * 32),
        replace(grant, workdirs=(("repo", "f" * 64),)),
    ):
        with pytest.raises(ReconciliationError, match="OWNER_AUTH_REQUIRED"):
            plan(fixture, (policy,), applied_grants=(other,))


def test_foreign_active_tasks_block_owner_restart(tmp_path):
    store = TaskStore(tmp_path / "state")
    create(store, "agt_other", core="beta")
    assert store.managed_transition_blockers(core_id="alpha", rebound_aliases=()) == {
        "nonterminal-task"
    }
    store.transition_task("agt_other", TaskStatus.INTERRUPTED)
    assert not store.managed_transition_blockers(core_id="alpha", rebound_aliases=())
    assert store.get_task("agt_other").status == TaskStatus.INTERRUPTED.value


def test_legacy_unbound_history_blocks_readded_alias_without_deleting_task(tmp_path):
    store = TaskStore(tmp_path / "state")
    create(store, "agt_legacy", identity=None)
    store.transition_task("agt_legacy", TaskStatus.INTERRUPTED)
    assert not store.managed_transition_blockers(core_id="alpha", rebound_aliases=())
    assert store.managed_transition_blockers(core_id="alpha", rebound_aliases=("repo",)) == {
        "unbound-history"
    }
    assert not store.managed_transition_blockers(core_id="beta", rebound_aliases=("repo",))
    assert not store.managed_transition_blockers(core_id="alpha", rebound_aliases=("other",))
    store.require_core_task_owner("agt_legacy", core_id="alpha", workdir_alias="repo")


def test_terminal_unsettled_session_blocks_until_existing_cas_proof(tmp_path):
    store = TaskStore(tmp_path / "state")
    create(store, "agt_first")
    store.transition_task("agt_first", TaskStatus.STARTING)
    store.transition_task("agt_first", TaskStatus.RUNNING)
    store.set_native_ids("agt_first", native_session_id="fixture", native_turn_id="turn")
    prior = store.transition_task("agt_first", TaskStatus.SUCCEEDED, final_response="done")
    assert store.managed_transition_blockers(core_id="alpha", rebound_aliases=()) == {
        "unsettled-session"
    }
    # Unit test only: emulate existing trusted provider proof; no actual
    # provider quiescence claim is made by the blocker query.
    assert store.mark_core_session_quiescent(prior)
    reopened = TaskStore(store.state_dir)
    assert not reopened.managed_transition_blockers(core_id="alpha", rebound_aliases=())
    assert reopened.get_task("agt_first").final_response == "done"


def test_read_only_preflight_never_repairs_or_initializes_state(tmp_path):
    import sqlite3

    from serverfs_agent_bridge import private_state

    directory = tmp_path.resolve() / "state"
    kwargs = {"core_id": "alpha", "rebound_aliases": ()}
    with pytest.raises((OSError, ValueError)):
        TaskStore.inspect_managed_transition_blockers(directory, **kwargs)
    assert not directory.exists()
    store = TaskStore(directory)
    create(store, "agt_active")
    with sqlite3.connect(store.db_path) as writer:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute(
            "UPDATE tasks SET status = ? WHERE task_id = ?",
            (TaskStatus.STARTING.value, "agt_active"),
        )
        writer.commit()
        assert TaskStore.inspect_managed_transition_blockers(directory, **kwargs) == {
            "nonterminal-task"
        }
    writer.close()
    store.transition_task("agt_active", TaskStatus.INTERRUPTED)
    before = store.db_path.read_bytes()
    assert not TaskStore.inspect_managed_transition_blockers(directory, **kwargs)
    assert store.db_path.read_bytes() == before
    # A missing or uninitialized database must not be silently adopted.
    empty = tmp_path.resolve() / "empty"
    private_state.ensure_private_directory(
        empty,
        mode=0o700,
        messages=private_state.DirectoryMessages("not directory", "not owner", "not private"),
    )
    db = empty / "state.sqlite3"
    private_state.ensure_private_file(db, mode=0o600, not_regular="unsafe database")
    with pytest.raises(sqlite3.DatabaseError):
        TaskStore.inspect_managed_transition_blockers(empty, **kwargs)
    assert db.read_bytes() == b""
