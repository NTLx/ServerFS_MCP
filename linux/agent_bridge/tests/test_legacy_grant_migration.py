"""Exact legacy signed-grant conversion and native ledger compatibility."""

from __future__ import annotations

import copy
from dataclasses import replace

import pytest

from serverfs_agent_bridge.core_grants import CoreGrant, CoreGrantVerifier
from serverfs_agent_bridge.core_grants_private import _parse_grants
from serverfs_agent_bridge.legacy_grant_migration import prepare_legacy_grant_candidate
from serverfs_agent_bridge.managed_owner_gate import owner_admission
from serverfs_agent_bridge.managed_reconciliation import ReconciliationError, capture_scope
from serverfs_agent_bridge.managed_shared_owner_state import stage_shared_owner_state
from serverfs_agent_bridge.models import AgentMode
from serverfs_agent_bridge.policy import PolicyRegistry, WorkdirAgentPolicy
from serverfs_agent_bridge.submission_identity import measure_root_identity
from test_core_grants import _request

GENERATION = "7" * 32


@pytest.fixture
def legacy(tmp_path):
    policies = []
    for alias in ("alpha", "beta"):
        root = tmp_path.resolve() / alias
        root.mkdir(mode=0o700)
        policies.append(
            WorkdirAgentPolicy(
                slot=None,
                alias=alias,
                host_path=root,
                mode=AgentMode.WORKSPACE_WRITE,
                runtimes=frozenset({"claude"}),
                read_only=False,
            )
        )
    scope = capture_scope(tuple(policies))
    bindings = tuple(
        CoreGrant(
            f"core-{entry.alias}",
            f"key-{entry.alias}",
            bytes([i + 31]) * 32,
            ((entry.alias, entry.policy_revision),),
            frozenset({"bridge.ping", "task.get", "task.list"}),
        )
        for i, entry in enumerate(scope)
    )
    doc = _legacy_document("owner", bindings)
    return dict(
        document=doc,
        bridge_id="owner",
        policies=PolicyRegistry(policies),
        verified_bindings=bindings,
        verified_old_scope=scope,
        generation=GENERATION,
    )


def _legacy_document(bridge_id, grants):
    return {
        "schema_version": 1,
        "bridge_id": bridge_id,
        "grants": [
            {
                "core_id": grant.core_id,
                "key_id": grant.key_id,
                "secret_hex": grant.secret.hex(),
                "methods": sorted(grant.methods),
                "workdirs": [
                    {"alias": alias, "policy_sha256": revision}
                    for alias, revision in grant.workdirs
                ],
            }
            for grant in grants
        ],
    }


def test_legacy_conversion_preserves_exact_grants_and_native_root_authority(legacy, tmp_path):
    old = copy.deepcopy(legacy["document"])
    before = tuple(sorted(p.name for p in tmp_path.iterdir()))
    old_grants = _parse_grants(old, "owner", legacy["policies"])
    candidate = prepare_legacy_grant_candidate(**legacy)
    assert legacy["document"] == old
    assert tuple(sorted(p.name for p in tmp_path.iterdir())) == before
    assert candidate.scope == legacy["verified_old_scope"]
    assert tuple(replace(g, root_pins=()) for g in candidate.grants) == old_grants
    assert _parse_grants(candidate.document, "owner", legacy["policies"]) == candidate.grants
    assert all(g.secret.hex() not in repr(candidate) for g in candidate.grants)
    assert candidate.document["generation"] == GENERATION
    assert candidate.document["schema_version"] == 3
    # Test existing ledger consumption only in a fresh, unpublished fixture.
    home = tmp_path.resolve() / "candidate-owner"
    home.mkdir(mode=0o700)
    (home / "bridge").mkdir(mode=0o700)
    state_dir = home / "bridge/state"
    state_dir.mkdir(mode=0o700)
    state = stage_shared_owner_state(
        home,
        bridge_id="owner",
        grants=candidate.grants,
        scope=candidate.scope,
        generation=GENERATION,
    )
    assert state.expected_grants() == candidate.grants
    assert state.credentials == candidate.grants
    with pytest.raises(ValueError, match="owner activation"):
        owner_admission(state_dir, GENERATION)
    with pytest.raises(ValueError, match="requires a generation"):
        owner_admission(state_dir, None)

    # Test the existing request verifier independently of native activation.
    # A schema-1 request must not be accepted by the new generation.
    grant = old_grants[0]
    request = dict(
        bridge_id="owner",
        method="task.get",
        workdir=grant.workdirs[0][0],
        policy=grant.workdirs[0][1],
    )
    verifier = CoreGrantVerifier("owner", old_grants)
    assert (
        verifier.authorize(_request(grant, **request), now=1_800_000_000).core_id == grant.core_id
    )
    current = CoreGrantVerifier(
        "owner",
        candidate.grants,
        root_identity=lambda alias: measure_root_identity(legacy["policies"].get(alias).host_path),
        generation=GENERATION,
        generation_current=lambda: True,
    )
    from serverfs_agent_bridge.errors import BridgeError

    with pytest.raises(BridgeError):
        current.authorize(_request(grant, **request), now=1_800_000_000)
    assert (
        current.authorize(
            _request(grant, nonce=GENERATION + "e" * 32, **request),
            now=1_800_000_000,
        ).core_id
        == grant.core_id
    )


@pytest.mark.parametrize(
    "change",
    [
        "missing-binding",
        "method-change",
        "secret-change",
        "missing-root",
        "wrong-root",
        "changed-schema",
        "foreign-core",
        "duplicate-key",
        "duplicate-secret",
        "revoked",
        "unbound-alias",
        "changed-policy",
        "missing-ping",
    ],
)
def test_legacy_conversion_rejects_unproven_or_changed_authority(legacy, change):
    doc = legacy["document"]
    bindings = legacy["verified_bindings"]
    scope = legacy["verified_old_scope"]
    if change == "missing-binding":
        legacy["verified_bindings"] = bindings[:1]
    elif change == "method-change":
        doc["grants"][0]["methods"].remove("task.list")
    elif change == "secret-change":
        doc["grants"][0]["secret_hex"] = "ff" * 32
    elif change == "missing-root":
        legacy["verified_old_scope"] = scope[:1]
    elif change == "wrong-root":
        legacy["verified_old_scope"] = (replace(scope[0], root_digest="f" * 64), scope[1])
    elif change == "changed-schema":
        doc["schema_version"] = 3
    elif change == "foreign-core":
        doc["grants"][0]["core_id"] = "foreign"
    elif change == "duplicate-key":
        legacy["verified_bindings"] = (bindings[0], replace(bindings[1], key_id=bindings[0].key_id))
        doc["grants"][1]["key_id"] = bindings[0].key_id
    elif change == "duplicate-secret":
        legacy["verified_bindings"] = (bindings[0], replace(bindings[1], secret=bindings[0].secret))
        doc["grants"][1]["secret_hex"] = bindings[0].secret.hex()
    elif change == "revoked":
        doc["grants"] = []
        legacy["verified_bindings"] = ()
    elif change == "unbound-alias":
        doc["grants"].pop()
        legacy["verified_bindings"] = bindings[:1]
    elif change == "changed-policy":
        doc["grants"][0]["workdirs"][0]["policy_sha256"] = "e" * 64
    elif change == "missing-ping":
        grant = replace(bindings[0], methods=frozenset({"task.get"}))
        legacy["verified_bindings"] = (grant, bindings[1])
        doc["grants"][0]["methods"] = ["task.get"]
    snapshot = copy.deepcopy(doc)
    with pytest.raises(ReconciliationError) as exc:
        prepare_legacy_grant_candidate(**legacy)
    assert doc == snapshot
    assert all(g.secret.hex() not in str(exc.value) for g in bindings)


def test_replaced_native_directory_cannot_be_pinned_from_same_path(legacy):
    root = legacy["policies"].get("alpha").host_path
    root.rename(root.with_name("original-alpha"))
    root.mkdir(mode=0o700)
    # The old path and policy digest still match. Only the native object changed.
    assert (
        _parse_grants(legacy["document"], "owner", legacy["policies"])
        == legacy["verified_bindings"]
    )
    with pytest.raises(ReconciliationError, match="ROOT_CONFLICT"):
        prepare_legacy_grant_candidate(**legacy)


def test_owned_candidate_matches_linux_installed_ledger(legacy, tmp_path):
    from serverfs_agent_bridge.managed_owner_state import read_owner_state, stage_owner_state

    scope = legacy["verified_old_scope"]
    binding = CoreGrant(
        "core-alpha",
        "owned-key",
        b"z" * 32,
        tuple((s.alias, s.policy_revision) for s in scope),
        frozenset({"bridge.ping", "task.get"}),
    )
    candidate = prepare_legacy_grant_candidate(
        **{
            **legacy,
            "document": _legacy_document("owner", (binding,)),
            "verified_bindings": (binding,),
        }
    )
    home = tmp_path.resolve() / "owned"
    home.mkdir(mode=0o700)
    (home / "bridge").mkdir(mode=0o700)
    (home / "bridge/state").mkdir(mode=0o700)
    stage_owner_state(
        home,
        bridge_id="owner",
        grant=candidate.document["grants"][0],
        generation=GENERATION,
    )
    state = read_owner_state(home, bridge_id="owner", core_id="core-alpha")
    assert state.credential == candidate.grants[0]
    assert state.prepared_scope == scope
    assert state.prepared_methods == binding.methods


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("matching", frozenset()),
        ("legacy-v1", frozenset()),
        ("active", {"nonterminal-task"}),
        ("foreign-core", {"foreign-history"}),
        ("foreign-alias", {"foreign-history"}),
        ("unbound", {"unbound-history"}),
        ("wrong-root", {"root-conflict"}),
        ("inconsistent", {"inconsistent-history"}),
    ],
)
def test_durable_history_preflight_preserves_old_state(legacy, tmp_path, case, expected):
    from serverfs_agent_bridge.legacy_grant_migration import inspect_legacy_migration_blockers
    from serverfs_agent_bridge.models import TaskStatus
    from serverfs_agent_bridge.store import TaskStore
    from serverfs_agent_bridge.submission_identity import CoreExecutionIdentity
    from test_core_retry_store import create

    candidate = prepare_legacy_grant_candidate(**legacy)
    state_dir = tmp_path.resolve() / "old-state"
    store = TaskStore(state_dir)
    grant = candidate.grants[0]
    alias, digest = grant.root_pins[0]
    core = grant.core_id
    if case == "wrong-root":
        digest = "f" * 64
    if case == "foreign-core":
        core = "foreign"
    if case == "foreign-alias":
        alias = "other"
    identity = CoreExecutionIdentity(digest, "c" * 64)
    if case == "unbound":
        identity = None
    elif case == "legacy-v1":
        core, identity = None, None
    task = "agt_history"
    create(store, task, core=core, alias=alias, identity=identity)
    if case != "active":
        store.transition_task(task, TaskStatus.INTERRUPTED)
    if case == "inconsistent":
        # Corrupt only this disposable fixture to model incompatible legacy rows.
        with store._connect() as con:
            con.execute("UPDATE core_task_execution SET workdir_alias = 'other'")
    before = store.db_path.read_bytes()
    assert inspect_legacy_migration_blockers(state_dir, candidate) == expected
    assert store.db_path.read_bytes() == before
    assert store.get_task(task).task_id == task
    if core is not None:
        store.require_core_task_owner(task, core_id=core, workdir_alias=alias)


def test_history_preflight_never_creates_missing_store(legacy, tmp_path):
    from serverfs_agent_bridge.legacy_grant_migration import inspect_legacy_migration_blockers

    candidate = prepare_legacy_grant_candidate(**legacy)
    absent = tmp_path.resolve() / "absent"
    with pytest.raises((OSError, ValueError)):
        inspect_legacy_migration_blockers(absent, candidate)
    assert not absent.exists()


def test_duplicate_core_alias_grant_cannot_be_adopted(legacy):
    original = legacy["verified_bindings"][0]
    duplicate = replace(original, key_id="other-key", secret=b"v" * 32)
    bindings = (*legacy["verified_bindings"], duplicate)
    with pytest.raises(ReconciliationError, match="OWNER_AUTH_REQUIRED"):
        prepare_legacy_grant_candidate(
            **{
                **legacy,
                "verified_bindings": bindings,
                "document": _legacy_document("owner", bindings),
            }
        )


@pytest.mark.parametrize("change", ["replace", "mode"])
def test_native_history_reader_refuses_database_changed_during_query(tmp_path, change):
    from serverfs_agent_bridge.store import TaskStore

    store = TaskStore(tmp_path.resolve() / "state")
    original = store.db_path.read_bytes()

    def query(con):
        assert con.execute("SELECT COUNT(*) FROM tasks").fetchone() == (0,)
        if change == "replace":
            store.db_path.rename(store.db_path.with_name("old.sqlite3"))
            store.db_path.touch(mode=0o600)
        else:
            store.db_path.chmod(0o644)
        return frozenset()

    with pytest.raises(ValueError, match="database (changed|is unsafe)"):
        TaskStore._inspect_transition_state(store.state_dir, query)
    if change == "replace":
        assert store.db_path.with_name("old.sqlite3").read_bytes() == original
        assert store.db_path.read_bytes() == b""
    else:
        assert store.db_path.stat().st_mode & 0o777 == 0o644
        assert store.db_path.read_bytes() == original
