"""Signed cancellation must recheck the grant at the state-change boundary."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from serverfs_agent_bridge.policy import PolicyRegistry
from test_core_retry_admission import VerifiedFake, signed_fixture
from test_runtime_reliability import make_service, wait_for_status


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", [False, True], ids=["running", "retained"])
@pytest.mark.parametrize(
    "change", ["rotate", "remove", "readd", "remove-method", "policy-removed", "refresh"]
)
async def test_signed_cancel_rechecks_current_grant_inside_lock(
    tmp_path, monkeypatch, terminal, change
):
    adapter = VerifiedFake()
    service = make_service(tmp_path, adapter=adapter)
    request, dispatch, verifier = signed_fixture(service, tmp_path, include_verifier=True)
    grants = tuple(verifier._grants.values())
    owner = next(g for g in grants if g.core_id == "alpha")
    peers = tuple(g for g in grants if g.core_id != "alpha")
    policies = service.policies
    entered = asyncio.Event()
    cancel = service.cancel_task

    async def observed_cancel(*args, **kwargs):
        entered.set()
        return await cancel(*args, **kwargs)

    monkeypatch.setattr(service, "cancel_task", observed_cancel)
    await service.start()
    pending = None
    try:
        submitted = await dispatch(request(1))
        assert submitted["ok"], submitted
        task_id = submitted["result"]["task_id"]
        await asyncio.wait_for(adapter.started.wait(), timeout=5)
        if terminal:
            adapter.release.set()
            await wait_for_status(service, task_id, "succeeded")
        before = service.store.get_task(task_id)
        envelope = request(2, method="task.cancel", task_id=task_id)
        async with service._cancel_lock:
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
                verifier.replace_grants(
                    (*peers, replace(owner, methods=owner.methods - {"task.cancel"}))
                )
            elif change == "policy-removed":
                service.policies = PolicyRegistry([])
            else:
                verifier.replace_grants(grants)
        response = await asyncio.wait_for(pending, timeout=5)
        if change == "refresh":
            assert response["ok"], response
            assert response["result"]["status"] == ("succeeded" if terminal else "cancelled")
        else:
            assert response.get("error", {}).get("code") == "CORE_NOT_AUTHORIZED", response
            assert "result" not in response
            assert service.store.get_task(task_id) == before
            assert task_id not in service._user_cancelled
            assert not any(
                event["event_type"] == "task.cancelled"
                for event in service.read_events(task_id)["events"]
            )
        verifier.replace_grants(grants)
        service.policies = policies
        assert (await dispatch(envelope))["error"]["code"] == "CORE_NOT_AUTHORIZED"
        # A fresh authorized cancellation still works, including after refusal.
        fresh = await dispatch(request(3, method="task.cancel", task_id=task_id))
        assert fresh["ok"], fresh
        assert fresh["result"]["status"] == ("succeeded" if terminal else "cancelled")
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        service.policies = policies
        verifier.replace_grants(grants)
        adapter.release.set()
        await service.close()
