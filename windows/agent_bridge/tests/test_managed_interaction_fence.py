"""A response already admitted to an async handler must recheck current authority."""

from __future__ import annotations

import asyncio

import pytest

from serverfs_agent_bridge.errors import BridgeError
from test_service import make_service, wait_for_status


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["approval", "question"])
async def test_interaction_revocation_during_async_wait_preserves_pending_state(
    tmp_path, monkeypatch, kind
):
    service = make_service(tmp_path)
    await service.start()
    try:
        submitted = await service.submit_task(
            runtime="fake",
            workdir="repo",
            path="",
            profile="workspace-write" if kind == "approval" else "review",
            prompt="approval:pytest" if kind == "approval" else "question:Which?",
        )
        task = await wait_for_status(service, submitted["task_id"], f"waiting_for_{kind}")
        request_id = task["pending_request"]["request_id"]
        entered = asyncio.Event()
        resume = asyncio.Event()
        authorized = True
        checks = 0
        original = service._expire_request_if_needed

        async def pause(*args):
            entered.set()
            await resume.wait()
            return await original(*args)

        def require_grant():
            nonlocal checks
            checks += 1
            if not authorized:
                raise BridgeError("CORE_NOT_AUTHORIZED", "Core capability is not authorized")

        monkeypatch.setattr(service, "_expire_request_if_needed", pause)
        respond = service.respond_approval if kind == "approval" else service.answer_question
        kwargs = (
            {"decision": "approve_once"}
            if kind == "approval"
            else {"answers": [{"question_id": "q1", "selected_option_ids": ["b"]}]}
        )
        inflight = asyncio.create_task(
            respond(
                task_id=task["task_id"],
                request_id=request_id,
                require_current_core_grant=require_grant,
                **kwargs,
            )
        )
        try:
            await asyncio.wait_for(entered.wait(), timeout=3)
            assert checks == 1
            authorized = False
            resume.set()
            with pytest.raises(BridgeError) as denied:
                await asyncio.wait_for(inflight, timeout=3)
            assert denied.value.code == "CORE_NOT_AUTHORIZED"
            assert service.store.get_request(request_id).status == "pending"
            assert service.store.get_task(task["task_id"]).pending_request_id == request_id
            assert not service._pending_waiters[request_id].done()
            assert checks == 2
        finally:
            if not inflight.done():
                inflight.cancel()
                await asyncio.gather(inflight, return_exceptions=True)

        authorized = True
        await respond(
            task_id=task["task_id"],
            request_id=request_id,
            require_current_core_grant=require_grant,
            **kwargs,
        )
        await wait_for_status(service, task["task_id"], "succeeded")
        assert service.store.get_request(request_id).status == "resolved"
    finally:
        await service.close()
