"""Opt-in real SDK elicitation on the existing ServerFS approval tool."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import ElicitResult

from serverfs_mcp.config import Settings, settings_from_env
from serverfs_mcp.http_auth import StaticAPIKeyMiddleware
from serverfs_mcp.main import create_server, create_streamable_http_app
from serverfs_mcp.workdirs import WorkdirRegistry
from test_agent_tools import FakeAgentClient, agent_workdir
from test_mcp_http_wire_compat import _serve

KEY = "fixture-key"
ARGS = {"task_id": "agt_fixture", "request_id": "req_fixture"}


def make(tmp_path: Path):
    registry = WorkdirRegistry([agent_workdir(tmp_path)])
    fake = FakeAgentClient()
    fake.responses["task.get"] = {
        "task_id": ARGS["task_id"],
        "workdir_alias": "repo",
        "runtime": "codex",
        "profile": "workspace-write",
        "status": "waiting_for_approval",
        "pending_request_id": ARGS["request_id"],
        "pending_request": {
            **ARGS,
            "kind": "approval",
            "status": "pending",
            "payload": {
                "category": "command",
                "command_display": "fixture only",
                "available_decisions": ["approve_once", "deny", "approve_session"],
            },
        },
    }
    fake.responses["task.approval.respond"] = {**ARGS, "resolved": True}
    settings = Settings(
        agent_bridge_enabled=True,
        agent_elicitation_enabled=True,
        http_api_key=KEY,
        http_allowed_hosts=("127.0.0.1:*",),
    )
    server = create_server(settings, registry, fake)
    return server, settings, registry, fake


def definitions(server):
    return {
        item.name: item.model_dump(mode="json", by_alias=True, exclude_none=True)
        for item in asyncio.run(server.list_tools())
    }


def test_elicitation_opt_in_keeps_exact_registration(tmp_path):
    server, settings, registry, fake = make(tmp_path)
    before = create_server(replace(settings, agent_elicitation_enabled=False), registry, fake)
    assert definitions(server) == definitions(before)
    assert not fake.calls
    assert not settings_from_env({}).agent_elicitation_enabled
    assert settings_from_env(
        {"SERVERFS_AGENT_ELICITATION_ENABLED": "true"}
    ).agent_elicitation_enabled
    with pytest.raises(ValueError, match="SERVERFS_AGENT_ELICITATION_ENABLED"):
        settings_from_env({"SERVERFS_AGENT_ELICITATION_ENABLED": "maybe"})


@pytest.mark.parametrize("mode", ["legacy", "auto"])
@pytest.mark.parametrize("action", ["accept", "decline", "cancel"])
def test_real_approval_elicitation(tmp_path, mode, action):
    server, settings, registry, fake = make(tmp_path)
    app = StaticAPIKeyMiddleware(create_streamable_http_app(server, settings, registry), KEY)
    prompts = []

    async def answer(ctx, params):
        prompts.append(params.message)
        assert "fixture only" in params.message and ARGS["request_id"] in params.message
        assert all(method != "task.approval.respond" for method, _ in fake.calls)
        return ElicitResult(
            action=action, content={"decision": "deny"} if action == "accept" else None
        )

    async def exercise(url):
        async with httpx2.AsyncClient(
            trust_env=False, headers={"Authorization": "Bearer " + KEY}
        ) as http:
            async with Client(
                streamable_http_client(url, http_client=http),
                mode=mode,
                elicitation_callback=answer,
            ) as client:
                result = await client.call_tool("respond_agent_approval", ARGS)
                assert not result.is_error
                assert result.structured_content["resolved"] is (action == "accept")

    with _serve(app) as (url, _):
        asyncio.run(exercise(url))
    assert len(prompts) == 1
    mutations = [entry for entry in fake.calls if entry[0] == "task.approval.respond"]
    assert mutations == (
        [("task.approval.respond", {**ARGS, "decision": "deny"})] if action == "accept" else []
    )
    assert all(method in {"task.get", "task.approval.respond"} for method, _ in fake.calls)


def test_explicit_decision_unchanged_and_no_capability_fallback(tmp_path):
    server, settings, registry, fake = make(tmp_path)
    app = StaticAPIKeyMiddleware(create_streamable_http_app(server, settings, registry), KEY)

    async def exercise(url):
        async with httpx2.AsyncClient(
            trust_env=False, headers={"Authorization": "Bearer " + KEY}
        ) as http:
            async with Client(
                streamable_http_client(url, http_client=http), mode="auto", raise_exceptions=False
            ) as client:
                result = await client.call_tool(
                    "respond_agent_approval", {**ARGS, "decision": "approve_once"}
                )
                assert not result.is_error
                assert fake.calls == [
                    ("task.approval.respond", {**ARGS, "decision": "approve_once"})
                ]
                fake.calls.clear()
                with pytest.raises(Exception, match="elicitation capability"):
                    await client.call_tool("respond_agent_approval", ARGS)
                assert all(method == "task.get" for method, _ in fake.calls)

    with _serve(app) as (url, _):
        asyncio.run(exercise(url))


@pytest.mark.parametrize("mode", ["legacy", "auto"])
def test_request_changes_during_elicitation_never_resolve_old_consent(tmp_path, mode):
    server, settings, registry, fake = make(tmp_path)
    app = StaticAPIKeyMiddleware(create_streamable_http_app(server, settings, registry), KEY)
    prompts = []

    async def answer(ctx, params):
        prompts.append(params.message)
        if len(prompts) == 1:
            fake.responses["task.get"]["pending_request"]["payload"]["command_display"] = "changed"
            return ElicitResult(action="accept", content={"decision": "approve_once"})
        assert "changed" in params.message
        return ElicitResult(action="decline")

    async def exercise(url):
        async with httpx2.AsyncClient(
            trust_env=False, headers={"Authorization": "Bearer " + KEY}
        ) as http:
            async with Client(
                streamable_http_client(url, http_client=http),
                mode=mode,
                elicitation_callback=answer,
                raise_exceptions=False,
            ) as client:
                result = await client.call_tool("respond_agent_approval", ARGS)
                assert result.is_error or result.structured_content["resolved"] is False

    with _serve(app) as (url, _):
        asyncio.run(exercise(url))
    assert prompts
    assert all(method == "task.get" for method, _ in fake.calls)


@pytest.mark.parametrize(
    "field,value",
    [
        ("response_options", []),
        ("requested_permissions", []),
        ("readonly_scope", {}),
        ("readonly_grant", {}),
        ("scope_status", "outside_workdir_write_blocked"),
        ("available_decisions", ["deny"]),
        ("command_display", "x" * 9000),
    ],
)
def test_unverified_or_large_request_stays_on_explicit_path(tmp_path, field, value):
    from mcp.server.mcpserver.exceptions import ToolError

    from serverfs_mcp.agent_approval_elicitation import _review_payload

    _, _, _, fake = make(tmp_path)
    task = fake.responses["task.get"]
    task["pending_request"]["payload"][field] = value
    with pytest.raises(ToolError, match="INVALID_APPROVAL_DECISION"):
        _review_payload(task, **ARGS)


def test_actual_tool_mrtr_token_cannot_change_request_or_replay(tmp_path):
    from mcp.types import InputRequiredResult

    server, settings, registry, fake = make(tmp_path)
    app = StaticAPIKeyMiddleware(create_streamable_http_app(server, settings, registry), KEY)

    async def never_dispatch(ctx, params):
        raise AssertionError("manual MRTR must not dispatch a client callback")

    async def exercise(url):
        async with httpx2.AsyncClient(
            trust_env=False, headers={"Authorization": "Bearer " + KEY}
        ) as http:
            async with Client(
                streamable_http_client(url, http_client=http),
                mode="auto",
                elicitation_callback=never_dispatch,
            ) as client:
                first = await client.session.call_tool(
                    "respond_agent_approval", ARGS, allow_input_required=True
                )
                assert isinstance(first, InputRequiredResult)
                assert len(first.input_requests) == 1
                token = first.request_state
                assert token and ARGS["request_id"] not in token
                response = {
                    next(iter(first.input_requests)): ElicitResult(
                        action="accept", content={"decision": "approve_once"}
                    )
                }
                assert all(method == "task.get" for method, _ in fake.calls)
                middle = len(token) // 2
                tampered = (
                    token[:middle] + ("A" if token[middle] != "A" else "B") + token[middle + 1 :]
                )
                for args, state in [(ARGS, tampered), ({**ARGS, "request_id": "req_other"}, token)]:
                    with pytest.raises(Exception) as refused:
                        await client.session.call_tool(
                            "respond_agent_approval",
                            args,
                            input_responses=response,
                            request_state=state,
                            allow_input_required=True,
                        )
                    assert getattr(getattr(refused.value, "error", None), "code", None) == -32602
                assert all(method == "task.get" for method, _ in fake.calls)
                final = await client.session.call_tool(
                    "respond_agent_approval",
                    ARGS,
                    input_responses=response,
                    request_state=token,
                    allow_input_required=True,
                )
                assert final.structured_content["resolved"] is True
                assert [row for row in fake.calls if row[0] == "task.approval.respond"] == [
                    ("task.approval.respond", {**ARGS, "decision": "approve_once"})
                ]
                # Model the Bridge's durable resolution for a subsequent call;
                # real CAS/foreign-scope semantics are separately IPC-tested.
                fake.responses["task.get"]["status"] = "running"
                stale = await client.session.call_tool(
                    "respond_agent_approval",
                    ARGS,
                    input_responses=response,
                    request_state=token,
                    allow_input_required=True,
                )
                assert stale.is_error
                assert len([row for row in fake.calls if row[0] == "task.approval.respond"]) == 1

    with _serve(app) as (url, _):
        asyncio.run(exercise(url))
