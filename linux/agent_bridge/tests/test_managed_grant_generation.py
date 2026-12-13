"""Managed generation fences, without changing legacy signed policy identity."""

from __future__ import annotations

import copy

import pytest

from serverfs_agent_bridge.core_grants_private import (
    load_private_core_grants,
    provision_private_core_grants,
)
from serverfs_agent_bridge.errors import BridgeError
from serverfs_agent_bridge.store import TaskStore
from test_core_grants import _request
from test_managed_root_grants import pinned  # noqa: F401

GEN1 = "1" * 32
GEN2 = "2" * 32
FENCE = "f" * 32


def publish(store, policies, data):
    provision_private_core_grants(
        store=store,
        bridge_id="bridge-v2",
        policies=policies,
        document=data,
    )


def load(store, policies, generation):
    return load_private_core_grants(
        store=store,
        bridge_id="bridge-v2",
        policies=policies,
        managed_generation=generation,
        match_generation=True,
    )


def document(data, generation):
    result = copy.deepcopy(data)
    result["schema_version"] = 3
    result["generation"] = generation
    return result


def test_owner_publication_fences_live_verifier_and_old_unused_envelope(pinned):  # noqa: F811
    _, store, policies, data = pinned
    first = document(data, GEN1)
    publish(store, policies, first)
    verifier = load(store, policies, GEN1)
    (grant,) = verifier._grants.values()
    revision = grant.revision_for("repo")
    used = _request(
        grant, bridge_id="bridge-v2", workdir="repo", policy=revision, nonce=GEN1 + "a" * 32
    )
    unused = _request(
        grant, bridge_id="bridge-v2", workdir="repo", policy=revision, nonce=GEN1 + "b" * 32
    )
    auth = verifier.authorize(used, now=1_800_000_000)
    assert verifier.permits_method(auth, revision, "repo.inspect")

    blocked = document(data, FENCE)
    blocked["grants"] = []
    publish(store, policies, blocked)
    assert not verifier.permits_method(auth, revision, "repo.inspect")
    with pytest.raises(BridgeError):
        verifier.authorize(unused, now=1_800_000_000)
    for generation in (GEN1, FENCE, None):
        with pytest.raises(ValueError, match="invalid or not private"):
            load(store, policies, generation)

    second = document(data, GEN2)
    publish(store, policies, second)
    assert not verifier.permits_method(auth, revision, "repo.inspect")
    with pytest.raises(ValueError, match="invalid or not private"):
        load(store, policies, GEN1)
    reopened = load(TaskStore(store.state_dir), policies, GEN2)
    (next_grant,) = reopened._grants.values()
    assert next_grant == grant
    with pytest.raises(BridgeError):
        reopened.authorize(unused, now=1_800_000_000)
    fresh = _request(
        next_grant, bridge_id="bridge-v2", workdir="repo", policy=revision, nonce=GEN2 + "b" * 32
    )
    new_auth = reopened.authorize(fresh, now=1_800_000_000)
    assert reopened.permits_method(new_auth, revision, "repo.inspect")
    with pytest.raises(BridgeError):
        load(TaskStore(store.state_dir), policies, GEN2).authorize(
            fresh,
            now=1_800_000_000,
        )


@pytest.mark.parametrize("bad", [None, "", "A" * 32, "a" * 31, 1])
def test_invalid_generation_is_not_published(pinned, bad):  # noqa: F811
    _, store, policies, data = pinned
    with pytest.raises(ValueError, match="invalid or not private"):
        publish(store, policies, document(data, bad))
    assert not (store.state_dir / "core-grants.json").exists()


def test_legacy_and_managed_startup_cannot_mix(pinned):  # noqa: F811
    _, store, policies, data = pinned
    publish(store, policies, data)
    assert load(store, policies, None).durable_replay_protection
    with pytest.raises(ValueError, match="invalid or not private"):
        load(store, policies, GEN1)
    publish(store, policies, document(data, GEN1))
    with pytest.raises(ValueError, match="invalid or not private"):
        load(store, policies, None)


def test_missing_private_generation_file_denies_previously_loaded_authority(pinned):  # noqa: F811
    _, store, policies, data = pinned
    publish(store, policies, document(data, GEN1))
    verifier = load(store, policies, GEN1)
    (grant,) = verifier._grants.values()
    revision = grant.revision_for("repo")
    auth = verifier.authorize(
        _request(
            grant, bridge_id="bridge-v2", workdir="repo", policy=revision, nonce=GEN1 + "a" * 32
        ),
        now=1_800_000_000,
    )
    (store.state_dir / "core-grants.json").unlink()
    assert not verifier.permits_method(auth, revision, "repo.inspect")
    with pytest.raises(BridgeError):
        verifier.authorize(
            _request(
                grant, bridge_id="bridge-v2", workdir="repo", policy=revision, nonce=GEN1 + "b" * 32
            ),
            now=1_800_000_000,
        )
