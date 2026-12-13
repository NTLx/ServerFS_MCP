"""P1-03 private HTTP response cache policy through the actual Core ingress."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from serverfs_mcp.config import Settings
from serverfs_mcp.http_auth import PrivateHTTPResponseMiddleware, StaticAPIKeyMiddleware
from serverfs_mcp.main import create_server, create_streamable_http_app
from serverfs_mcp.workdirs import Workdir, WorkdirRegistry
from test_mcp_http_wire_compat import _serve
from test_oauth_resource import access_token, oauth_settings

KEY = "fixture-private-key"
MARKER = "SERVERFS_PRIVATE_CACHE_FIXTURE"
POLICY = "private, no-store, no-transform"


class Verifier:
    async def verify_token(self, token):
        return access_token() if token == KEY else None


class Capture:
    def __init__(self, app):
        self.app = app
        self.responses = []

    async def __call__(self, scope, receive, send):
        async def record(message):
            if message["type"] == "http.response.start":
                headers = [
                    value.decode("ascii")
                    for name, value in message.get("headers", [])
                    if name.lower() == b"cache-control"
                ]
                self.responses.append((message["status"], headers))
            await send(message)

        await self.app(scope, receive, record)


@pytest.mark.parametrize("auth", ["api_key", "oauth"])
def test_actual_ingress_private_cache_policy(tmp_path: Path, auth):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "marker.txt").write_text(MARKER, encoding="utf-8")
    registry = WorkdirRegistry([Workdir("repo", root, None, read_only=True)])
    settings = Settings(http_api_key=KEY) if auth == "api_key" else oauth_settings()
    settings = replace(settings, http_allowed_hosts=("127.0.0.1:*",))
    verifier = Verifier() if auth == "oauth" else None
    core = create_server(settings, registry, token_verifier=verifier)
    app = create_streamable_http_app(core, settings, registry)
    if auth == "api_key":
        app = StaticAPIKeyMiddleware(app, KEY)
    captured = Capture(app)

    async def roundtrip(url, mode):
        async with httpx2.AsyncClient(
            trust_env=False, headers={"Authorization": "Bearer " + KEY}
        ) as http:
            transport = streamable_http_client(url, http_client=http)
            async with Client(transport, mode=mode, raise_exceptions=True) as client:
                assert str(client.protocol_version) == (
                    "2025-11-25" if mode == "legacy" else "2026-07-28"
                )
                listing = await client.list_tools()
                result = await client.read_resource("serverfs://repo/marker.txt")
                assert any(getattr(row, "text", None) == MARKER for row in result.contents)
                assert "read_text_file" in {tool.name for tool in listing.tools}
                assert listing.ttl_ms == result.ttl_ms == 0
                assert listing.cache_scope == result.cache_scope == "private"
                data = await client.call_tool("list_workdirs", {})
                assert data.structured_content["workdirs"][0]["alias"] == "repo"

    async def raw(url):
        meta = {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientInfo": {"name": "fixture", "version": "1"},
            "io.modelcontextprotocol/clientCapabilities": {},
        }
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "resources/read",
            "params": {"uri": "serverfs://repo/marker.txt", "_meta": meta},
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2026-07-28",
            "Mcp-Method": "resources/read",
            "Mcp-Name": "serverfs://repo/marker.txt",
        }
        allowed = {**headers, "Authorization": "Bearer " + KEY}
        async with httpx2.AsyncClient(trust_env=False) as http:
            response = await http.post(url, headers=allowed, json=body)
            assert response.status_code == 200
            assert response.headers["cache-control"] == POLICY
            result = response.json()["result"]
            assert result["ttlMs"] == 0 and result["cacheScope"] == "private"
            assert result["contents"][0]["text"] == MARKER

            cases = [
                (headers, 401, None),
                ({**headers, "Authorization": "Bearer wrong"}, 401, None),
                ({**allowed, "Mcp-Name": "serverfs://repo/other.txt"}, 400, -32020),
                ({**allowed, "Mcp-Method": "tools/call"}, 400, -32020),
                ({**allowed, "Host": "evil.invalid"}, 421, None),
                ({**allowed, "Origin": "https://evil.invalid"}, 403, None),
            ]
            for request_headers, status, code in cases:
                response = await http.post(url, headers=request_headers, json=body)
                assert response.status_code == status
                assert "no-store" in response.headers["cache-control"]
                assert MARKER not in response.text
                if code is not None:
                    assert response.json()["error"]["code"] == code

    with _serve(captured) as (url, _):
        asyncio.run(roundtrip(url, "legacy"))
        asyncio.run(roundtrip(url, "2026-07-28"))
        asyncio.run(raw(url))
    assert captured.responses
    for status, values in captured.responses:
        # API Key rejects before reaching the inner middleware; its existing
        # explicit no-store response is sufficient and must remain unchanged.
        assert values == (["no-store"] if auth == "api_key" and status == 401 else [POLICY])


def test_private_cache_middleware_preserves_streaming_and_other_headers():
    sent = []
    scope = {"type": "http"}
    start = {
        "type": "http.response.start",
        "status": 200,
        "headers": [
            (b"Cache-Control", b"public, max-age=3600"),
            (b"cache-control", b"no-cache"),
            (b"content-type", b"text/event-stream"),
            (b"mcp-session-id", b"fixture"),
        ],
    }
    chunk = {"type": "http.response.body", "body": b"data: fixture", "more_body": True}
    end = {"type": "http.response.body", "body": b"", "more_body": False}

    async def app(scope, receive, send):
        await send(start)
        await send(chunk)
        await send(end)

    async def receive():
        raise AssertionError("middleware must not read or buffer the request")

    async def send(message):
        sent.append(message)

    asyncio.run(PrivateHTTPResponseMiddleware(app)(scope, receive, send))
    assert sent[0]["headers"] == [
        (b"content-type", b"text/event-stream"),
        (b"mcp-session-id", b"fixture"),
        (b"cache-control", POLICY.encode("ascii")),
    ]
    assert start["headers"][0] == (b"Cache-Control", b"public, max-age=3600")
    assert sent[1] is chunk and sent[2] is end
