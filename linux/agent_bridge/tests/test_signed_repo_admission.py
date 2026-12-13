"""Signed Repo Ops recheck authorization after asynchronous admission/disclosure waits."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from serverfs_agent_bridge.policy import PolicyRegistry
from test_core_retry_admission import signed_fixture
from test_repo_ops_service import make_service


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,params",
    [
        ("repo.inspect", {"view": "status"}),
        ("repo.action", {"action": "fix"}),
        ("repo.commit", {"paths": ["fixture.txt"], "message": "synthetic"}),
        ("repo.push", {}),
    ],
)
@pytest.mark.parametrize(
    "change", ["rotate", "remove", "readd", "remove-method", "policy-removed", "refresh"]
)
async def test_signed_repo_ops_recheck_current_grant(tmp_path, monkeypatch, method, params, change):
    service, policy = make_service(tmp_path)
    request, dispatch, verifier = signed_fixture(service, tmp_path, include_verifier=True)
    grants = tuple(replace(g, methods=g.methods | {method}) for g in verifier._grants.values())
    verifier.replace_grants(grants)
    owner = next(g for g in grants if g.core_id == "alpha")
    peers = tuple(g for g in grants if g.core_id != "alpha")
    policies = service.policies
    entered, release = asyncio.Event(), asyncio.Event()
    repo = service.repo_ops
    reconcile = service._reconcile_guard
    inspect = repo.inspect

    async def blocked_guard(lease_id):
        entered.set()
        await release.wait()
        return await reconcile(lease_id)

    async def blocked_inspect(*args, **kwargs):
        result = await inspect(*args, **kwargs)
        entered.set()
        await release.wait()
        return result

    monkeypatch.setattr(service, "_reconcile_guard", blocked_guard)
    monkeypatch.setattr(repo, "inspect", blocked_inspect)
    await service.start()
    pending = None
    try:
        envelope = request(1, method=method, **params)
        pending = asyncio.create_task(dispatch(envelope))
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert not pending.done()
        if change == "rotate":
            verifier.replace_grants((*peers, replace(owner, secret=b"Z" * 32)))
        elif change == "remove":
            verifier.replace_grants(peers)
        elif change == "readd":
            verifier.replace_grants(peers)
            verifier.replace_grants(grants)
        elif change == "remove-method":
            verifier.replace_grants((*peers, replace(owner, methods=owner.methods - {method})))
        elif change == "policy-removed":
            service.policies = PolicyRegistry([])
        else:
            verifier.replace_grants(grants)
        release.set()
        response = await asyncio.wait_for(pending, timeout=5)
        if change == "refresh":
            assert response["ok"], response
            assert len(repo.calls) == 1
        else:
            assert response.get("error", {}).get("code") == "CORE_NOT_AUTHORIZED", response
            assert "result" not in response
            assert len(repo.calls) == (1 if method == "repo.inspect" else 0)
        verifier.replace_grants(grants)
        service.policies = policies
        assert (await dispatch(envelope))["error"]["code"] == "CORE_NOT_AUTHORIZED"
        # Admission refusal must release any writer lease it acquired.
        held = service.lease_manager.acquire_exclusive(policy.lease_id)
        held.release()
        fresh = await dispatch(request(2, method=method, **params))
        assert fresh["ok"], fresh
    finally:
        release.set()
        if pending is not None and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        verifier.replace_grants(grants)
        service.policies = policies
        await service.close()
