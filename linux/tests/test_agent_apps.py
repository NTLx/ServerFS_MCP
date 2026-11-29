"""Opt-in Agent task monitor contract and real SDK transport acceptance."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import httpx2
import pytest
from mcp import Client
from mcp.client import advertise
from mcp.client.streamable_http import streamable_http_client
from mcp.server.apps import APP_MIME_TYPE, EXTENSION_ID

from serverfs_mcp.agent_apps import TASK_MONITOR_URI
from serverfs_mcp.agent_client import AgentBridgeRemoteError
from serverfs_mcp.config import Settings, settings_from_env
from serverfs_mcp.http_auth import StaticAPIKeyMiddleware
from serverfs_mcp.main import create_server, create_streamable_http_app
from serverfs_mcp.workdirs import WorkdirRegistry
from test_agent_tools import FakeAgentClient, agent_workdir
from test_mcp_http_wire_compat import _serve

KEY = "app-fixture-key"
ARGS = {"workdir": "repo", "status": "all", "limit": 10}
ROW = {
    "task_id": "agt_fixture",
    "runtime": "codex",
    "status": "waiting_for_approval",
    "workdir": "repo",
}
TASK = {
    "task_id": "agt_fixture",
    "workdir_alias": "repo",
    "status": "waiting_for_approval",
    "result": {"completeness": "partial", "snapshot_id": "fixture-snapshot", "retrievable": True},
    "pending_request": {
        "request_id": "req_fixture",
        "task_id": "agt_fixture",
        "kind": "approval",
        "status": "pending",
        "payload": {"available_decisions": ["approve_once", "deny"]},
    },
}


def definitions(server):
    return {
        tool.name: tool.model_dump(mode="json", by_alias=True, exclude_none=True)
        for tool in asyncio.run(server.list_tools())
    }


def test_apps_flag_is_strict_and_off_by_default():
    assert not settings_from_env({}).agent_apps_enabled
    assert settings_from_env({"SERVERFS_AGENT_APPS_ENABLED": "true"}).agent_apps_enabled
    with pytest.raises(ValueError, match="SERVERFS_AGENT_APPS_ENABLED"):
        settings_from_env({"SERVERFS_AGENT_APPS_ENABLED": "maybe"})


def test_opt_in_adds_only_ui_metadata_and_resource(tmp_path: Path):
    registry = WorkdirRegistry([agent_workdir(tmp_path)])
    client = FakeAgentClient()
    base = Settings(agent_bridge_enabled=True)
    before = create_server(base, registry, client)
    after = create_server(replace(base, agent_apps_enabled=True), registry, client)
    default = definitions(before)
    enabled = definitions(after)
    assert set(enabled) == set(default)
    assert enabled["list_agent_tasks"].pop("_meta") == {"ui": {"resourceUri": TASK_MONITOR_URI}}
    assert enabled == default
    assert not client.calls
    off = create_server(Settings(agent_apps_enabled=True), WorkdirRegistry([]))
    assert "list_agent_tasks" not in definitions(off)


# The same 12 variants as the frozen public contract; opt-in must not change any
# tool except for the existing task-list metadata in Agent-enabled variants.
@pytest.mark.parametrize(
    ("binary", "agent", "repo", "ingress"),
    [
        (b, a, r, i)
        for b in (False, True)
        for a in (False, True)
        for r in (False, True)
        for i in (False, True)
        if b or not i
    ],
)
def test_apps_opt_in_registration_matrix(tmp_path: Path, binary, agent, repo, ingress):
    from serverfs_mcp.workdirs import EffectiveWorkdirPolicy, Workdir

    root = tmp_path / "repo"
    root.mkdir()
    policy = EffectiveWorkdirPolicy(
        binary_transfer_enabled=binary,
        repo_ops_enabled=repo,
        agent_mode="workspace-write" if agent else "disabled",
        agent_runtimes=frozenset({"codex"}) if agent else frozenset(),
    )
    registry = WorkdirRegistry([Workdir("repo", root, None, read_only=False, policy=policy)])
    client = FakeAgentClient() if agent or repo else None
    settings = Settings(
        agent_bridge_enabled=agent or repo,
        file_ingress_enabled=ingress,
        agent_lock_dir=str(tmp_path / "locks"),
    )
    base = create_server(settings, registry, client)
    enabled = create_server(replace(settings, agent_apps_enabled=True), registry, client)
    actual = definitions(enabled)
    if agent:
        assert actual["list_agent_tasks"].pop("_meta") == {"ui": {"resourceUri": TASK_MONITOR_URI}}
    assert actual == definitions(base)

    async def resources(server):
        return {str(item.uri) for item in await server.list_resources()}

    assert TASK_MONITOR_URI not in asyncio.run(resources(base))
    assert (TASK_MONITOR_URI in asyncio.run(resources(enabled))) is agent
    if client is not None:
        assert not client.calls


@pytest.mark.parametrize("mode", ["legacy", "auto", "2026-07-28"])
@pytest.mark.parametrize("negotiated", [False, True])
def test_real_sdk_app_resource_and_text_fallback(tmp_path: Path, mode, negotiated):
    registry = WorkdirRegistry([agent_workdir(tmp_path)])
    fake = FakeAgentClient()
    fake.responses["task.list"] = {"tasks": [ROW], "next_cursor": None}
    fake.responses["task.get"] = TASK
    fake.responses["task.approval.respond"] = {
        "task_id": "agt_fixture",
        "request_id": "req_fixture",
        "resolved": True,
    }
    settings = Settings(
        agent_bridge_enabled=True,
        agent_apps_enabled=True,
        http_api_key=KEY,
        http_allowed_hosts=("127.0.0.1:*",),
    )
    server = create_server(settings, registry, fake)
    app = StaticAPIKeyMiddleware(create_streamable_http_app(server, settings, registry), KEY)

    async def exercise(url):
        options = (
            {"extensions": [advertise(EXTENSION_ID, {"mimeTypes": [APP_MIME_TYPE]})]}
            if negotiated
            else {}
        )
        async with httpx2.AsyncClient(
            trust_env=False, headers={"Authorization": "Bearer " + KEY}
        ) as http:
            transport = streamable_http_client(url, http_client=http)
            async with Client(transport, mode=mode, raise_exceptions=True, **options) as client:
                capabilities = client.server_capabilities.model_dump(
                    mode="json", by_alias=True, exclude_none=True
                )
                # SDK 2.3.0 modern discovery carries the actual extension map.
                # Forced modern mode synthesizes discovery; legacy initialize omits
                # extensions even in the SDK reference fixture. Resource metadata
                # and ordinary tool fallback must still work on all three modes.
                assert (EXTENSION_ID in capabilities.get("extensions", {})) is (mode == "auto")
                tools = await client.list_tools()
                definition = next(tool for tool in tools.tools if tool.name == "list_agent_tasks")
                assert (
                    definition.model_dump(mode="json", by_alias=True, exclude_none=True)["_meta"][
                        "ui"
                    ]["resourceUri"]
                    == TASK_MONITOR_URI
                )
                resource = await client.read_resource(TASK_MONITOR_URI)
                assert len(resource.contents) == 1
                item = resource.contents[0]
                assert item.mime_type == APP_MIME_TYPE
                metadata = item.model_dump(mode="json", by_alias=True, exclude_none=True)["_meta"][
                    "ui"
                ]
                assert all(
                    not metadata["csp"].get(key)
                    for key in (
                        "connectDomains",
                        "resourceDomains",
                        "frameDomains",
                        "baseUriDomains",
                    )
                )
                assert not metadata.get("permissions")
                assert "ServerFS Agent tasks" in item.text
                assert "connect-src 'none'" in item.text
                assert "<script src=" not in item.text
                assert "innerHTML" not in item.text
                assert "localStorage" not in item.text
                assert KEY not in item.text
                assert "agt_fixture" not in item.text
                data = await client.call_tool("list_agent_tasks", ARGS)
                assert data.structured_content == fake.responses["task.list"]
                assert data.content  # Non-UI clients still receive the normal tool response.
                result = await client.call_tool("get_agent_task", {"task_id": "agt_fixture"})
                assert result.structured_content == TASK
                decision = {
                    "task_id": "agt_fixture",
                    "request_id": "req_fixture",
                    "decision": "approve_once",
                }
                result = await client.call_tool("respond_agent_approval", decision)
                assert result.structured_content["resolved"] is True

    with _serve(app) as (url, _):
        asyncio.run(exercise(url))
    assert fake.calls == [
        ("task.list", ARGS),
        ("task.get", {"task_id": "agt_fixture"}),
        (
            "task.approval.respond",
            {"task_id": "agt_fixture", "request_id": "req_fixture", "decision": "approve_once"},
        ),
    ]


def test_apps_does_not_change_bridge_denial(tmp_path: Path):
    from helpers import call_error, error_code

    registry = WorkdirRegistry([agent_workdir(tmp_path)])
    fake = FakeAgentClient()
    fake.error = AgentBridgeRemoteError("CORE_TASK_NOT_FOUND", "not found")
    server = create_server(
        Settings(agent_bridge_enabled=True, agent_apps_enabled=True), registry, fake
    )
    args = {"task_id": "agt_foreign", "request_id": "req_foreign", "decision": "approve_once"}
    assert error_code(call_error(server, "respond_agent_approval", args)) == "CORE_TASK_NOT_FOUND"
    assert fake.calls == [("task.approval.respond", args)]
