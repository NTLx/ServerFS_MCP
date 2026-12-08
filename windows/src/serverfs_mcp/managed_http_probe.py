"""Read-only authenticated MCP proof for a local managed file-only Core."""

from __future__ import annotations

import asyncio


def verify_file_core(port: int, token: str, expected: tuple[tuple[str, str], ...]) -> bool:
    """Require a real MCP session, tool list and expected effective workdir scope.

    No remote endpoint, credentials in arguments/logs, redirects, or mutations.
    The caller must independently prove native process/listener ownership.
    """
    return _verify_core(port, token, expected, owned_scope=None)


def verify_owned_core(port: int, token: str, workdirs, *, probe_token: str | None = None) -> bool:
    expected = tuple(sorted((wd.alias, wd.access) for wd in workdirs))
    scope = {
        wd.alias: (wd.agent_mode, sorted(wd.agent_runtimes), wd.policy.repo_ops_enabled)
        for wd in workdirs
    }
    return _verify_core(port, token, expected, owned_scope=scope, probe_token=probe_token)


def _verify_core(port, token, expected, *, owned_scope, probe_token=None) -> bool:
    if type(port) is not int or not 1 <= port <= 65535 or not token:
        return False

    async def probe() -> bool:
        import httpx2
        from mcp import Client
        from mcp.client.streamable_http import streamable_http_client

        headers = {"Authorization": f"Bearer {token}"}
        if probe_token is not None:
            headers["X-ServerFS-Managed-Probe"] = probe_token
        async with httpx2.AsyncClient(
            headers=headers,
            timeout=5,
            trust_env=False,
            follow_redirects=False,
        ) as http:
            transport = streamable_http_client(
                f"http://127.0.0.1:{port}/mcp", http_client=http, terminate_on_close=False
            )
            async with Client(transport, mode="2026-07-28", raise_exceptions=True) as client:
                tools = {item.name for item in (await client.list_tools()).tools}
                agent = owned_scope is not None and any(
                    item[0] != "disabled" for item in owned_scope.values()
                )
                repo = owned_scope is not None and any(item[2] for item in owned_scope.values())
                if (
                    "list_workdirs" not in tools
                    or ("submit_agent_task" in tools) != agent
                    or ("list_agent_runtimes" in tools) != agent
                    or ("inspect_repo" in tools) != repo
                ):
                    return False
                result = await client.call_tool("list_workdirs", {})
                if result.is_error or not isinstance(result.structured_content, dict):
                    return False
                items = result.structured_content.get("workdirs")
                if not isinstance(items, list):
                    return False
                actual = tuple(sorted((item["alias"], item["access"]) for item in items))
                if actual != expected:
                    return False
                if owned_scope is None:
                    return True
                observed = {
                    item["alias"]: (item["agent_mode"], item["agent_runtimes"], item["repo_ops"])
                    for item in items
                }
                if observed != owned_scope:
                    return False
                # The transaction-bound HTTP probe is deliberately restricted
                # to tools/list and list_workdirs. Signed Bridge readiness is
                # independently proved by the native manager before admission.
                if agent and probe_token is None:
                    result = await client.call_tool("list_agent_runtimes", {})
                    if result.is_error:
                        return False
                return True

    async def bounded() -> bool:
        return await asyncio.wait_for(probe(), timeout=12)

    try:
        return asyncio.run(bounded())
    except Exception:  # noqa: BLE001 - no credential or private response logging
        return False
