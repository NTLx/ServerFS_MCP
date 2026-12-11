"""Read-only authenticated MCP proof for a local managed file-only Core."""

from __future__ import annotations

import asyncio
import json
import re

from .workdirs import PUBLIC_AGENT_RUNTIMES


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


def _normalize_capabilities_document(document: object) -> dict | None:
    """Accept only the small public projection needed for a policy comparison."""
    if not isinstance(document, dict) or document.get("schema_version") != 1:
        return None
    server = document.get("server")
    components = document.get("components")
    capabilities = document.get("capabilities")
    workdirs = document.get("workdirs")
    if (
        not isinstance(server, dict)
        or server.get("name") != "ServerFS"
        or not isinstance(server.get("version"), str)
        or not isinstance(components, dict)
        or not isinstance(capabilities, dict)
        or not isinstance(workdirs, list)
        or len(workdirs) > 16
    ):
        return None
    bridge = components.get("agent_bridge")
    if not isinstance(bridge, dict) or type(bridge.get("configured")) is not bool:
        return None
    bridge_configured = bridge["configured"]
    if bridge.get("availability") != ("not_checked" if bridge_configured else "disabled"):
        return None

    selected = []
    aliases = set()
    for item in workdirs:
        if not isinstance(item, dict) or set(item) != {
            "alias",
            "access",
            "binary_transfer",
            "repo_ops",
            "agent",
        }:
            return None
        alias = item.get("alias")
        agent = item.get("agent")
        if (
            not isinstance(alias, str)
            or re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", alias) is None
            or alias in aliases
            or item.get("access") not in {"read-only", "read-write"}
            or type(item.get("binary_transfer")) is not bool
            or type(item.get("repo_ops")) is not bool
            or not isinstance(agent, dict)
            or set(agent) != {"enabled", "mode", "runtimes"}
            or type(agent.get("enabled")) is not bool
            or agent.get("mode") not in {"disabled", "review", "workspace-write"}
            or not isinstance(agent.get("runtimes"), list)
            or len(agent["runtimes"]) > 16
            or any(
                not isinstance(runtime, str)
                or runtime not in PUBLIC_AGENT_RUNTIMES
                for runtime in agent["runtimes"]
            )
            or len(set(agent["runtimes"])) != len(agent["runtimes"])
            or agent["enabled"] != (bridge_configured and agent["mode"] != "disabled")
            or item["repo_ops"]
            and not bridge_configured
        ):
            return None
        aliases.add(alias)
        selected.append(
            {
                "alias": alias,
                "access": item["access"],
                "binary_transfer": item["binary_transfer"],
                "repo_ops": item["repo_ops"],
                "agent": {
                    "enabled": agent["enabled"],
                    "mode": agent["mode"],
                    "runtimes": sorted(agent["runtimes"]),
                },
            }
        )
    selected.sort(key=lambda row: row["alias"])

    filesystem = capabilities.get("filesystem")
    agent_capability = capabilities.get("agent_delegation")
    repo_capability = capabilities.get("repo_ops")
    if (
        not isinstance(filesystem, dict)
        or set(filesystem) != {"read", "write", "binary_transfer"}
        or any(type(filesystem.get(key)) is not bool for key in filesystem)
        or not isinstance(agent_capability, dict)
        or set(agent_capability) != {"configured", "availability"}
        or type(agent_capability.get("configured")) is not bool
        or not isinstance(repo_capability, dict)
        or set(repo_capability) != {"configured", "availability"}
        or type(repo_capability.get("configured")) is not bool
    ):
        return None
    expected_filesystem = {
        "read": bool(selected),
        "write": any(row["access"] == "read-write" for row in selected),
        "binary_transfer": any(row["binary_transfer"] for row in selected),
    }
    expected_agent = any(row["agent"]["enabled"] for row in selected)
    expected_repo = any(row["repo_ops"] for row in selected)
    if (
        filesystem != expected_filesystem
        or agent_capability["configured"] is not expected_agent
        or agent_capability["availability"] != ("not_checked" if expected_agent else "disabled")
        or repo_capability["configured"] is not expected_repo
        or repo_capability["availability"] != ("not_checked" if expected_repo else "disabled")
    ):
        return None
    return {
        "components": {"agent_bridge": {"configured": bridge_configured}},
        "capabilities": {
            "filesystem": expected_filesystem,
            "agent_delegation": {"configured": expected_agent},
            "repo_ops": {"configured": expected_repo},
        },
        "workdirs": selected,
    }


def read_effective_capabilities(port: int, token: str) -> dict | None:
    """Read the live Core's redacted capability resource over authenticated loopback HTTP.

    This is a resource read only: it does not dispatch a tool, call the Bridge,
    enumerate providers, or follow a proxy/redirect. The caller must separately
    prove the native Core process and must re-capture its configured candidate.
    """
    if type(port) is not int or not 1 <= port <= 65535 or not isinstance(token, str) or not token:
        return None

    async def probe() -> dict | None:
        import httpx2
        from mcp import Client
        from mcp.client.streamable_http import streamable_http_client

        async with httpx2.AsyncClient(
            headers={"Authorization": f"Bearer {token}"},
            timeout=5,
            trust_env=False,
            follow_redirects=False,
        ) as http:
            transport = streamable_http_client(
                f"http://127.0.0.1:{port}/mcp",
                http_client=http,
                terminate_on_close=False,
            )
            async with Client(transport, mode="2026-07-28", raise_exceptions=True) as client:
                result = await client.read_resource("serverfs://capabilities")
                if len(result.contents) != 1:
                    return None
                content = result.contents[0]
                raw = getattr(content, "text", None)
                if (
                    getattr(content, "mime_type", None) != "application/json"
                    or not isinstance(raw, str)
                    or len(raw.encode("utf-8")) > 16_384
                ):
                    return None
                return _normalize_capabilities_document(json.loads(raw))

    try:
        return asyncio.run(asyncio.wait_for(probe(), timeout=12))
    except Exception:  # noqa: BLE001 - never expose local auth or private response details
        return None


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
