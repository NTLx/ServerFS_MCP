"""Shared owner planning: no native service or credential writes."""

from dataclasses import replace

import pytest

from serverfs_agent_bridge.core_grants import CoreGrant, CoreGrantVerifier
from serverfs_agent_bridge.errors import BridgeError
from serverfs_agent_bridge.managed_reconciliation import ReconciliationError, capture_scope
from serverfs_agent_bridge.managed_shared_reconciliation import (
    SharedAttachment,
    plan_shared_owner_transition,
)
from serverfs_agent_bridge.models import AgentMode
from serverfs_agent_bridge.policy import WorkdirAgentPolicy
from test_core_grants import _request

METHODS = frozenset({"bridge.ping", "task.get", "task.list", "task.submit"})
NARROW = frozenset({"bridge.ping", "task.get"})


def _policy(tmp_path, alias):
    root = tmp_path / alias
    root.mkdir()
    return WorkdirAgentPolicy(
        slot=None,
        alias=alias,
        host_path=root,
        mode=AgentMode.WORKSPACE_WRITE,
        runtimes=frozenset({"codex"}),
        read_only=False,
    )


def _grant(core, key, secret, scope, methods=METHODS):
    return CoreGrant(
        core,
        key,
        secret,
        tuple((s.alias, s.policy_revision) for s in scope),
        methods,
        tuple((s.alias, s.root_digest) for s in scope),
    )


@pytest.fixture
def inputs(tmp_path):
    policies = tuple(_policy(tmp_path.resolve(), alias) for alias in ("one", "two"))
    scope = capture_scope(policies)
    a = _grant("alpha", "key-a", b"a" * 32, scope[:1])
    b = _grant("beta", "key-b", b"b" * 32, scope)
    attachments = (
        SharedAttachment("alpha", ("one",), METHODS),
        SharedAttachment("beta", ("one", "two"), NARROW),
    )
    return dict(
        bridge_id="owner",
        installed_credentials=(a, b),
        retained_scope=scope,
        applied_scope=scope,
        applied_attachments=attachments,
        applied_grants=(a, replace(b, methods=NARROW)),
        candidate_policies=policies,
        candidate_attachments=attachments,
    )


def _plan(inputs, **updates):
    return plan_shared_owner_transition(**(inputs | updates))


def test_unchanged_owner_does_not_restart_or_reorder_authority(inputs):
    a, b = inputs["applied_grants"]
    result = _plan(
        inputs,
        applied_grants=(replace(b, workdirs=b.workdirs[::-1], root_pins=b.root_pins[::-1]), a),
        candidate_attachments=inputs["candidate_attachments"][::-1],
        candidate_policies=inputs["candidate_policies"][::-1],
    )
    assert not result.owner_restart
    assert result.grants == (a, b)
    assert result.affected_core_ids == result.rebound_aliases == ()
    assert "secret=" not in repr(result)


def test_revoke_one_core_without_dropping_the_peer(inputs):
    a, b = inputs["applied_grants"]
    _, peer = inputs["candidate_attachments"]
    revoked = SharedAttachment("alpha", (), frozenset())
    result = _plan(inputs, candidate_attachments=(revoked, peer))
    assert result.owner_restart
    assert result.grants == (b,)
    assert result.affected_core_ids == ("alpha", "beta")
    assert not result.rebound_aliases
    generation = "1" * 32
    root_ids = {e.alias: e.root_digest for e in result.scope}
    verifier = CoreGrantVerifier(
        "owner",
        result.grants,
        root_identity=root_ids.__getitem__,
        generation=generation,
        generation_current=lambda: True,
    )

    def signed(grant, nonce):
        return _request(
            grant,
            bridge_id="owner",
            method="task.get",
            workdir="one",
            policy=grant.revision_for("one"),
            nonce=nonce,
        )

    with pytest.raises(BridgeError):
        verifier.authorize(signed(a, generation + "2" * 32), now=1_800_000_000)
    with pytest.raises(BridgeError):
        verifier.authorize(signed(b, "0" * 32 + "2" * 32), now=1_800_000_000)
    assert verifier.authorize(signed(b, generation + "2" * 32), now=1_800_000_000).core_id == "beta"

    restored = _plan(inputs, applied_grants=result.grants, applied_attachments=(revoked, peer))
    assert restored.grants == (a, b)
    assert restored.rebound_aliases == (("alpha", ("one",)),)


def test_policy_change_updates_all_grants_sharing_alias(inputs):
    a, b = inputs["applied_grants"]
    one, two = inputs["candidate_policies"]
    result = _plan(
        inputs, candidate_policies=(replace(one, read_only=True, mode=AgentMode.REVIEW), two)
    )
    assert result.owner_restart and not result.rebound_aliases
    for old, new in zip((a, b), result.grants, strict=True):
        assert (old.core_id, old.key_id, old.secret, old.methods) == (
            new.core_id,
            new.key_id,
            new.secret,
            new.methods,
        )
        assert old.revision_for("one") != new.revision_for("one")
        assert old.root_pins == new.root_pins
    assert result.grants[1].revision_for("two") == b.revision_for("two")


def test_owner_must_name_every_installed_core_and_exact_methods(inputs):
    a, b = inputs["candidate_attachments"]
    for candidate in (
        (a,),
        (a, b, b),
        (a, replace(b, core_id="foreign")),
        (a, replace(b, aliases=("one", "one"))),
        (a, replace(b, methods=frozenset({"bridge.ping", "repo.push"}))),
        (a, replace(b, methods=frozenset({"bridge.ping", "task.list"}))),
        (a, replace(b, aliases=("unknown",))),
    ):
        with pytest.raises(ReconciliationError, match="OWNER_AUTH_REQUIRED"):
            _plan(inputs, candidate_attachments=candidate)


def test_old_grants_must_match_independently_retained_attachments(inputs):
    a, b = inputs["applied_grants"]
    for actual in (
        (a,),
        (a, a, b),
        (a, replace(b, core_id="foreign")),
        (a, replace(b, methods=METHODS)),
        (a, replace(b, secret=b"c" * 32)),
        (a, replace(b, root_pins=(("one", "f" * 64), b.root_pins[1]))),
    ):
        with pytest.raises(ReconciliationError, match="NOT_VERIFIED"):
            _plan(inputs, applied_grants=actual)


def test_installed_keys_are_independent_and_root_pinned(inputs):
    a, b = inputs["installed_credentials"]
    for credentials in (
        (a, replace(b, key_id=a.key_id)),
        (a, replace(b, secret=a.secret)),
        (a, replace(b, root_pins=())),
        (a, replace(b, core_id="owner")),
    ):
        with pytest.raises(ReconciliationError, match="OWNER_AUTH_REQUIRED"):
            _plan(inputs, installed_credentials=credentials)


def test_native_root_replacement_is_refused_even_with_same_path(inputs):
    one, _ = inputs["candidate_policies"]
    one.host_path.rename(one.host_path.with_name("old"))
    one.host_path.mkdir()
    with pytest.raises(ReconciliationError, match="ROOT_CONFLICT"):
        _plan(inputs)


def test_owner_settings_change_requires_all_active_cores_to_rebind(inputs):
    result = _plan(inputs, owner_settings_changed=True)
    assert result.owner_restart and result.affected_core_ids == ("alpha", "beta")
    assert result.grants == inputs["applied_grants"]


def test_per_core_workdir_limit_is_not_an_owner_wide_limit(tmp_path):
    policies = tuple(_policy(tmp_path.resolve(), f"alias{i:02}") for i in range(17))
    scope = capture_scope(policies[:16]) + capture_scope(policies[16:])
    a = _grant("alpha", "key-a", b"a" * 32, scope[:16])
    b = _grant("beta", "key-b", b"b" * 32, scope[16:])
    attachments = tuple(
        SharedAttachment(g.core_id, tuple(alias for alias, _ in g.workdirs), METHODS)
        for g in (a, b)
    )
    inputs = dict(
        bridge_id="owner",
        installed_credentials=(a, b),
        retained_scope=scope,
        applied_scope=scope,
        applied_attachments=attachments,
        applied_grants=(a, b),
        candidate_policies=policies,
        candidate_attachments=attachments,
    )
    assert not _plan(inputs).owner_restart
    with pytest.raises(ReconciliationError, match="INVALID_CONFIG"):
        _plan(inputs, candidate_policies=policies + policies[:1])


def test_windows_owner_can_retain_unassigned_owner_policy(inputs):
    a, b = inputs["candidate_attachments"]
    result = _plan(inputs, candidate_attachments=(a, replace(b, aliases=("one",))))
    assert result.owner_restart and len(result.scope) == 2
    assert result.grants[1].revision_for("two") is None
