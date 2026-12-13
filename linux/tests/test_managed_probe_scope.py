"""Shared readiness cannot use the authenticated Core as a general MCP client."""

from __future__ import annotations

import asyncio
from urllib.parse import urlsplit

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError

from serverfs_mcp.config import Settings
from serverfs_mcp.http_auth import StaticAPIKeyMiddleware, managed_probe_token
from serverfs_mcp.main import create_server, create_streamable_http_app
from serverfs_mcp.workdirs import Workdir, WorkdirRegistry
from test_mcp_http_wire_compat import _serve

KEY = "fixture-bearer"
PROBE = "fixture-readiness"


@pytest.mark.parametrize(
    "changes",
    [
        {"method": "GET"},
        {"method": "DELETE"},
        {"headers": [(b"x-serverfs-managed-probe", b"a")]},
        {
            "headers": [
                (b"x-serverfs-managed-probe", b"a"),
                (b"mcp-protocol-version", b"2025-11-25"),
            ]
        },
        {
            "headers": [
                (b"x-serverfs-managed-probe", b"a"),
                (b"x-serverfs-managed-probe", b"b"),
                (b"mcp-protocol-version", b"2026-07-28"),
            ]
        },
        {
            "headers": [
                (b"x-serverfs-managed-probe", b"a"),
                (b"mcp-protocol-version", b"2026-07-28"),
                (b"mcp-session-id", b"legacy-session"),
            ]
        },
    ],
)
def test_readiness_transport_rejects_legacy_or_ambiguous_requests(changes):
    scope = {
        "method": "POST",
        "headers": [
            (b"x-serverfs-managed-probe", b"a"),
            (b"mcp-protocol-version", b"2026-07-28"),
        ],
    }
    assert managed_probe_token(scope) == "a"
    with pytest.raises(ValueError):
        managed_probe_token(scope | changes)
    assert managed_probe_token({"method": "GET", "headers": []}) is None


def test_real_sdk_probe_can_list_but_cannot_dispatch_mutations(tmp_path):
    root = tmp_path.resolve()
    registry = WorkdirRegistry([Workdir("fixture", root, None, read_only=False)])
    settings = Settings(http_api_key=KEY, http_allowed_hosts=("127.0.0.1:*",))
    server = create_server(settings, registry, managed_shared=True)
    app = StaticAPIKeyMiddleware(create_streamable_http_app(server, settings, registry), KEY)

    async def exercise(url, probe):
        headers = {"Authorization": "Bearer " + KEY}
        if probe:
            headers["X-ServerFS-Managed-Probe"] = PROBE
        async with httpx2.AsyncClient(headers=headers, trust_env=False, timeout=5) as http:
            transport = streamable_http_client(url, http_client=http, terminate_on_close=False)
            async with Client(transport, mode="2026-07-28", raise_exceptions=True) as client:
                assert "create_text_file" in {t.name for t in (await client.list_tools()).tools}
                result = await client.call_tool("list_workdirs", {})
                assert not result.is_error
                assert result.structured_content["workdirs"][0]["access"] == "read-write"
                if probe:
                    with pytest.raises(MCPError, match="outside Shared readiness scope"):
                        await client.read_resource("serverfs://capabilities")
                else:
                    capability = await client.read_resource("serverfs://capabilities")
                    assert len(capability.contents) == 1
                    assert capability.contents[0].mime_type == "application/json"
                args = {"workdir": "fixture", "path": "new.txt", "content": "fixture"}
                if probe:
                    with pytest.raises(MCPError, match="outside Shared readiness scope"):
                        await client.call_tool("create_text_file", args)
                    with pytest.raises(MCPError, match="outside Shared readiness scope"):
                        await client.call_tool(
                            "read_text_file",
                            {
                                "workdir": "fixture",
                                "path": "new.txt",
                            },
                        )
                    assert not (root / "new.txt").exists()
                else:
                    assert not (await client.call_tool("create_text_file", args)).is_error
                    assert (root / "new.txt").read_text() == "fixture"

    with _serve(app) as (url, _):
        asyncio.run(exercise(url, True))
        asyncio.run(exercise(url, False))
        from serverfs_mcp.managed_http_probe import read_effective_capabilities

        effective = read_effective_capabilities(urlsplit(url).port, KEY)
        assert effective == {
            "components": {"agent_bridge": {"configured": False}},
            "capabilities": {
                "filesystem": {"read": True, "write": True, "binary_transfer": False},
                "agent_delegation": {"configured": False},
                "repo_ops": {"configured": False},
            },
            "workdirs": [
                {
                    "alias": "fixture",
                    "access": "read-write",
                    "binary_transfer": False,
                    "repo_ops": False,
                    "agent": {"enabled": False, "mode": "disabled", "runtimes": []},
                }
            ],
        }


def test_agent_enabled_readiness_respects_probe_rpc_scope(tmp_path):
    """A signed peer is proved separately; the HTTP probe must not call runtime.list."""
    from dataclasses import replace
    from urllib.parse import urlsplit

    from serverfs_mcp.managed_http_probe import verify_owned_core

    class ForbiddenBridge:
        async def call(self, method, params):
            pytest.fail("readiness probe dispatched a Bridge RPC")

    workdir = Workdir(
        "fixture",
        tmp_path.resolve(),
        None,
        read_only=False,
        agent_mode="workspace-write",
        agent_runtimes=frozenset({"claude"}),
    )
    registry = WorkdirRegistry([workdir])
    settings = Settings(
        http_api_key=KEY,
        http_allowed_hosts=("127.0.0.1:*",),
        agent_bridge_enabled=True,
    )
    server = create_server(settings, registry, agent_client=ForbiddenBridge(), managed_shared=True)
    app = StaticAPIKeyMiddleware(create_streamable_http_app(server, settings, registry), KEY)

    async def refuse_runtime_discovery(url):
        headers = {"Authorization": "Bearer " + KEY, "X-ServerFS-Managed-Probe": PROBE}
        async with httpx2.AsyncClient(headers=headers, trust_env=False, timeout=5) as http:
            transport = streamable_http_client(url, http_client=http, terminate_on_close=False)
            async with Client(transport, mode="2026-07-28", raise_exceptions=True) as client:
                assert "list_agent_runtimes" in {t.name for t in (await client.list_tools()).tools}
                with pytest.raises(MCPError, match="outside Shared readiness scope"):
                    await client.call_tool("list_agent_runtimes", {})

    with _serve(app) as (url, _):
        port = urlsplit(url).port
        assert verify_owned_core(port, KEY, [workdir], probe_token=PROBE)
        assert not verify_owned_core(
            port, KEY, [replace(workdir, read_only=True)], probe_token=PROBE
        )
        asyncio.run(refuse_runtime_discovery(url))
