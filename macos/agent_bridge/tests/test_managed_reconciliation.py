"""Native-root-aware planning and durable task-state blockers for managed owners."""

from __future__ import annotations

from dataclasses import replace

import pytest

from serverfs_agent_bridge.core_grants import CoreGrant, CoreGrantVerifier
from serverfs_agent_bridge.errors import BridgeError
from serverfs_agent_bridge.managed_reconciliation import (
    ReconciliationError,
    capture_scope,
    plan_owned_alias_transition,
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


def test_owned_alias_credentials_survive_disable_and_remain_independent(fixture, tmp_path):
    policy, _, grant = fixture
    other_root = tmp_path.resolve() / "docs"
    other_root.mkdir()
    other = replace(
        policy,
        alias="docs",
        host_path=other_root,
        mode=AgentMode.DISABLED,
        runtimes=frozenset(),
        read_only=True,
    )
    scope = capture_scope((policy, other))
    by_alias = {entry.alias: entry for entry in scope}
    first = replace(grant, root_pins=(("repo", by_alias["repo"].root_digest),))
    second = replace(
        grant,
        key_id="key-b",
        secret=b"b" * 32,
        workdirs=(("docs", by_alias["docs"].policy_revision),),
        root_pins=(("docs", by_alias["docs"].root_digest),),
        methods=frozenset({"bridge.ping", "repo.inspect"}),
    )
    kwargs = {
        "owner_id": "alpha",
        "installed_credentials": (first, second),
        "applied_scope": scope,
        "applied_grants": (first, second),
        "retained_scope": scope,
    }
    unchanged = plan_owned_alias_transition(**kwargs, candidate_policies=(policy, other))
    assert not unchanged.owner_restart
    narrowed_first = replace(first, methods=frozenset({"bridge.ping", "repo.inspect"}))
    owner_changed = plan_owned_alias_transition(
        **{**kwargs, "applied_grants": (narrowed_first, second)},
        candidate_policies=(policy, other),
        owner_settings_changed=True,
    )
    assert owner_changed.owner_restart
    assert {g.workdirs[0][0]: g for g in owner_changed.grants}["repo"] == narrowed_first
    disabled = plan_owned_alias_transition(**kwargs, candidate_policies=(other,))
    assert disabled.owner_restart and disabled.grants == (second,)
    revived = plan_owned_alias_transition(
        **{**kwargs, "applied_scope": disabled.scope, "applied_grants": disabled.grants},
        candidate_policies=(policy, other),
    )
    assert revived.rebound_aliases == ("repo",)
    assert {g.workdirs[0][0]: g for g in revived.grants} == {"repo": first, "docs": second}
    narrowed = plan_owned_alias_transition(
        **kwargs, candidate_policies=(replace(policy, read_only=True, mode=AgentMode.REVIEW), other)
    )
    assert {g.workdirs[0][0]: g for g in narrowed.grants}["docs"] == second
    assert "repo.commit" not in next(g for g in narrowed.grants if g.key_id == "key-a").methods
    with pytest.raises(ReconciliationError, match="OWNER_AUTH_REQUIRED"):
        plan_owned_alias_transition(
            **{**kwargs, "installed_credentials": (first, replace(second, secret=first.secret))},
            candidate_policies=(policy, other),
        )
    with pytest.raises(ReconciliationError, match="OWNER_AUTH_REQUIRED"):
        plan_owned_alias_transition(
            **kwargs,
            candidate_policies=(policy, other, replace(other, alias="unallocated")),
        )
    other_root.rename(other_root.with_name("old-docs"))
    other_root.mkdir()
    with pytest.raises(ReconciliationError, match="ROOT_CONFLICT"):
        plan_owned_alias_transition(**kwargs, candidate_policies=(policy, other))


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
    import os
    import sqlite3
    import subprocess
    import sys

    directory = tmp_path.resolve() / "state"
    kwargs = {"core_id": "alpha", "rebound_aliases": ()}
    with pytest.raises((OSError, ValueError)):
        TaskStore.inspect_managed_transition_blockers(directory, **kwargs)
    assert not directory.exists()
    store = TaskStore(directory)
    create(store, "agt_active")
    # Keep committed WAL content in a separate process; the inspector is a
    # local manager, not a second connection inside the running Bridge.
    command = (
        "import sqlite3,sys; "
        "c=sqlite3.connect(sys.argv[1]); "
        "c.execute('PRAGMA journal_mode=WAL'); "
        "c.execute(\"UPDATE tasks SET status='starting'\"); c.commit(); "
        "print('ready',flush=True); sys.stdin.readline(); c.close()"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", command, str(store.db_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout.readline().strip() == "ready"
        for suffix in ("-wal", "-shm"):
            os.chmod(str(store.db_path) + suffix, 0o600)
        assert TaskStore.inspect_managed_transition_blockers(directory, **kwargs) == {
            "nonterminal-task"
        }
    finally:
        child.communicate("\n", timeout=10)
    store.transition_task("agt_active", TaskStatus.INTERRUPTED)
    before = store.db_path.read_bytes()
    assert not TaskStore.inspect_managed_transition_blockers(directory, **kwargs)
    assert store.db_path.read_bytes() == before
    store.db_path.chmod(0o644)
    try:
        with pytest.raises(ValueError, match="database is unsafe"):
            TaskStore.inspect_managed_transition_blockers(directory, **kwargs)
        assert store.db_path.stat().st_mode & 0o777 == 0o644
    finally:
        store.db_path.chmod(0o600)
    # A preflight must not initialize even an existing empty database.
    empty = tmp_path.resolve() / "empty"
    empty.mkdir(mode=0o700)
    db = empty / "state.sqlite3"
    db.touch(mode=0o600)
    with pytest.raises(sqlite3.DatabaseError):
        TaskStore.inspect_managed_transition_blockers(empty, **kwargs)
    assert db.read_bytes() == b""


def test_owned_v1_preflight_refuses_alias_only_history(tmp_path):
    state = tmp_path.resolve() / "state"
    store = TaskStore(state)
    create(store, "agt_legacy", core=None, identity=None, legacy_key="legacy-key")
    inspect = TaskStore.inspect_owned_v1_transition_blockers
    assert inspect(state, changed_aliases=("repo",)) == {"nonterminal-task", "unbound-history"}
    store.transition_task("agt_legacy", TaskStatus.INTERRUPTED)
    before = store.db_path.read_bytes()
    assert not inspect(state, changed_aliases=())
    assert not inspect(state, changed_aliases=("other",))
    assert inspect(state, changed_aliases=("repo",)) == {"unbound-history"}
    assert store.db_path.read_bytes() == before
    assert store.get_task_by_idempotency_key("legacy-key").task_id == "agt_legacy"


def test_owned_v1_preflight_does_not_adopt_signed_history(tmp_path):
    state = tmp_path.resolve() / "state"
    store = TaskStore(state)
    create(store, "agt_signed")
    store.transition_task("agt_signed", TaskStatus.INTERRUPTED)
    assert TaskStore.inspect_owned_v1_transition_blockers(state, changed_aliases=()) == {
        "signed-history-in-v1"
    }


@pytest.mark.parametrize("aliases", [("repo", "repo"), ("../repo",), ["repo"], (1,)])
def test_owned_v1_preflight_rejects_invalid_alias_scope(tmp_path, aliases):
    state = tmp_path.resolve() / "state"
    TaskStore(state)
    with pytest.raises(ValueError, match="invalid managed v1 transition scope"):
        TaskStore.inspect_owned_v1_transition_blockers(state, changed_aliases=aliases)
