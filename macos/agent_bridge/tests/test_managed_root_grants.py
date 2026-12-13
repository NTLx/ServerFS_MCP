"""Managed grant schema: use native root pins without changing signed wire v2."""

from __future__ import annotations

from dataclasses import replace

import pytest

from serverfs_agent_bridge.core_grants import core_workdir_policy_digest
from serverfs_agent_bridge.core_grants_private import (
    load_private_core_grants,
    provision_private_core_grants,
)
from serverfs_agent_bridge.errors import BridgeError
from serverfs_agent_bridge.models import AgentMode
from serverfs_agent_bridge.policy import PolicyRegistry, WorkdirAgentPolicy
from serverfs_agent_bridge.store import TaskStore
from serverfs_agent_bridge.submission_identity import measure_root_identity
from test_core_grants import _request


@pytest.fixture
def pinned(tmp_path):
    root = tmp_path.resolve() / "repo"
    root.mkdir()
    policy = WorkdirAgentPolicy(
        slot=None,
        alias="repo",
        host_path=root,
        mode=AgentMode.DISABLED,
        repo_ops_enabled=True,
    )
    store = TaskStore(tmp_path.resolve() / "private-state")
    policies = PolicyRegistry([policy])
    data = {
        "schema_version": 2,
        "bridge_id": "bridge-v2",
        "grants": [
            {
                "core_id": "alpha",
                "key_id": "key-a",
                "secret_hex": "ab" * 32,
                "methods": ["repo.inspect", "bridge.ping"],
                "workdirs": [
                    {
                        "alias": "repo",
                        "policy_sha256": core_workdir_policy_digest(policy),
                        "root_sha256": measure_root_identity(root),
                    }
                ],
            }
        ],
    }
    return root, store, policies, data


def install(store, policies, data):
    provision_private_core_grants(
        store=store,
        bridge_id="bridge-v2",
        policies=policies,
        document=data,
    )


def load(store, policies, *, required=True):
    return load_private_core_grants(
        store=store,
        bridge_id="bridge-v2",
        policies=policies,
        require_root_pins=required,
    )


def test_native_root_replacement_denies_loaded_and_restarted_verifier(pinned):
    root, store, policies, data = pinned
    install(store, policies, data)
    verifier = load(store, policies)
    (grant,) = verifier._grants.values()
    revision = grant.revision_for("repo")
    assert grant.root_pins == (("repo", measure_root_identity(root)),)
    request = _request(
        grant, bridge_id="bridge-v2", workdir="repo", policy=revision, nonce="c" * 32
    )
    auth = verifier.authorize(request, now=1_800_000_000)
    assert verifier.permits_method(auth, revision, "repo.inspect")

    root.rename(root.with_name("retired"))
    root.mkdir()
    assert core_workdir_policy_digest(policies.get("repo")) == revision
    assert measure_root_identity(root) != dict(grant.root_pins)["repo"]
    assert not verifier.permits_method(auth, revision, "repo.inspect")
    with pytest.raises(BridgeError) as denied:
        verifier.authorize(
            _request(grant, bridge_id="bridge-v2", workdir="repo", policy=revision, nonce="d" * 32),
            now=1_800_000_000,
        )
    assert denied.value.code == "CORE_NOT_AUTHORIZED"
    with pytest.raises(ValueError, match="invalid or not private"):
        load(TaskStore(store.state_dir), policies)
    # Recovery/repair must be owner-directed. No loader may rewrite the pin.
    assert (store.state_dir / "core-grants.json").exists()


@pytest.mark.parametrize("malformed", ["missing", "wrong", "duplicate"])
def test_bad_pin_documents_refused_before_publication(pinned, malformed):
    _, store, policies, data = pinned
    entry = data["grants"][0]["workdirs"][0]
    if malformed == "missing":
        entry.pop("root_sha256")
    elif malformed == "wrong":
        entry["root_sha256"] = "f" * 64
    else:
        data["grants"][0]["workdirs"].append(dict(entry))
    with pytest.raises(ValueError, match="invalid or not private"):
        install(store, policies, data)
    assert not (store.state_dir / "core-grants.json").exists()


def test_managed_mode_requires_pins_without_changing_legacy_schema(pinned):
    _, store, policies, data = pinned
    data["schema_version"] = 1
    data["grants"][0]["workdirs"][0].pop("root_sha256")
    install(store, policies, data)
    assert load(store, policies, required=False).durable_replay_protection
    with pytest.raises(ValueError, match="invalid or not private"):
        load(store, policies)


def test_pinned_grant_epoch_and_replay_are_preserved(pinned):
    _, store, policies, data = pinned
    install(store, policies, data)
    verifier = load(store, policies)
    (grant,) = verifier._grants.values()
    rev = grant.revision_for("repo")
    request = _request(grant, bridge_id="bridge-v2", workdir="repo", policy=rev)
    auth = verifier.authorize(request, now=1_800_000_000)
    verifier.replace_grants((grant,))
    assert verifier.permits_method(auth, rev, "repo.inspect")
    with pytest.raises(ValueError, match="native root grant mode mismatch"):
        verifier.replace_grants((replace(grant, root_pins=()),))
    assert verifier.permits_method(auth, rev, "repo.inspect")
    with pytest.raises(BridgeError):
        load(TaskStore(store.state_dir), policies).authorize(request, now=1_800_000_000)
    verifier.replace_grants(())
    verifier.replace_grants((grant,))
    assert not verifier.permits_method(auth, rev, "repo.inspect")


def test_owner_plan_derives_pins_for_new_scope_without_rotating_key(pinned):
    from serverfs_agent_bridge.managed_reconciliation import capture_scope, plan_transition

    root, store, policies, data = pinned
    install(store, policies, data)
    (grant,) = load(store, policies)._grants.values()
    original = policies.get("repo")
    scope = capture_scope((original,))
    added = root.with_name("another")
    added.mkdir()
    second = replace(original, alias="another", host_path=added)
    result = plan_transition(
        mode="owned",
        installed_credential=grant,
        applied_scope=scope,
        retained_scope=scope,
        applied_grants=(grant,),
        candidate_policies=(original, second),
    )
    (revised,) = result.grants
    assert result.owner_restart
    assert revised.secret == grant.secret and revised.key_id == grant.key_id
    assert dict(revised.root_pins) == {
        "repo": measure_root_identity(root),
        "another": measure_root_identity(added),
    }
