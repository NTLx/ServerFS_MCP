"""A signed task's interaction ID must not be a cross-task state oracle."""

from __future__ import annotations

from dataclasses import replace

import pytest

from serverfs_agent_bridge.models import TaskStatus
from test_core_retry_admission import signed_fixture
from test_runtime_reliability import make_service


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["approval", "question"])
async def test_signed_interaction_id_is_bound_to_owned_task(tmp_path, kind):
    service = make_service(tmp_path)
    request, dispatch, verifier = signed_fixture(service, tmp_path, include_verifier=True)
    methods = {"task.approval.respond", "task.question.answer"}
    verifier.replace_grants(
        tuple(replace(g, methods=g.methods | methods) for g in verifier._grants.values())
    )
    store = service.store
    method = "task.approval.respond" if kind == "approval" else "task.question.answer"
    waiting = (
        TaskStatus.WAITING_FOR_APPROVAL if kind == "approval" else TaskStatus.WAITING_FOR_QUESTION
    )
    payload = (
        {"category": "command", "available_decisions": ["approve_once", "deny"]}
        if kind == "approval"
        else {"questions": [{"question_id": "q", "allow_free_text": True}]}
    )
    args = (
        {"decision": "approve_once"}
        if kind == "approval"
        else {"answers": [{"question_id": "q", "text": "synthetic"}]}
    )

    def seed(label, core, state):
        task = "agt_" + label
        req = "req_" + label
        store.create_task(
            task_id=task,
            runtime="fake",
            workdir_alias="repo",
            workdir_slot=1,
            relative_cwd="",
            profile="review",
            continue_from_task_id=None,
            owner_core_id=core,
        )
        store.transition_task(task, TaskStatus.STARTING)
        store.transition_task(task, TaskStatus.RUNNING)
        store.create_pending_request(
            task_id=task, request_id=req, kind=kind, payload=payload, waiting_status=waiting
        )
        if state == "resolved":
            store.resolve_request(req, args)
        elif state == "stale":
            store.transition_task(task, TaskStatus.CANCELLED)
        assert store.get_request(req).status == state
        return task, req

    own, own_req = seed("own", "alpha", "pending")
    foreign = [seed(f"peer_{state}", "beta", state) for state in ("pending", "resolved", "stale")]
    same_core = seed("other_own", "alpha", "resolved")
    historical = seed("historical", None, "resolved")
    candidates = [("missing", "req_missing"), *foreign, same_core, historical]
    before = {tid: store.get_task(tid) for tid, _ in [*foreign, same_core, historical]}
    errors = []
    for nonce, (_, req) in enumerate(candidates, 1):
        envelope = request(nonce, method=method, task_id=own, request_id=req, **args)
        refused = await dispatch(envelope)
        assert not refused["ok"] and "result" not in refused
        errors.append(refused["error"])
        assert (await dispatch(envelope))["error"]["code"] == "CORE_NOT_AUTHORIZED"
    # Unknown, peer-owned, another same-Core task, and legacy unowned
    # interactions must be indistinguishable for this owned task.
    expected = {"code": "REQUEST_NOT_FOUND", "message": "interaction request is not available"}
    assert errors == [expected] * len(candidates)
    if kind == "approval":
        for nonce, (_, req) in enumerate(candidates, 40):
            for offset, decision in enumerate(("approve_task_readonly", "revoke_task_readonly")):
                refused = await dispatch(
                    request(
                        nonce * 2 + offset,
                        method=method,
                        task_id=own,
                        request_id=req,
                        decision=decision,
                    )
                )
                assert refused["error"] == expected
    assert {tid: store.get_task(tid) for tid in before} == before
    assert store.get_request(own_req).status == "pending"
    assert not service.read_events(own)["events"]
    for nonce, (tid, req) in enumerate(foreign, 20):
        denied = await dispatch(request(nonce, method=method, task_id=tid, request_id=req, **args))
        assert denied["error"]["code"] == "CORE_TASK_NOT_FOUND"

    accepted = await dispatch(request(30, method=method, task_id=own, request_id=own_req, **args))
    assert accepted["ok"] and accepted["result"]["resolved"]
    assert store.get_request(own_req).status == "resolved"
    duplicate = await dispatch(request(31, method=method, task_id=own, request_id=own_req, **args))
    assert duplicate["error"]["code"] == "REQUEST_ALREADY_RESOLVED"
    stale, stale_req = seed("stale_own", "alpha", "stale")
    refused = await dispatch(
        request(32, method=method, task_id=stale, request_id=stale_req, **args)
    )
    assert refused["error"]["code"] == "REQUEST_STALE"
    event = "approval.resolved" if kind == "approval" else "question.answered"
    assert [e["event_type"] for e in service.read_events(own)["events"]] == [event]
