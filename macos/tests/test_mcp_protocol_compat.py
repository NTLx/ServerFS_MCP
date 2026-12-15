from __future__ import annotations

import asyncio
import json
from pathlib import Path

from jsonschema import Draft202012Validator
from mcp import Client

from serverfs_mcp.config import Settings
from serverfs_mcp.main import create_server
from serverfs_mcp.workdirs import EffectiveWorkdirPolicy, Workdir, WorkdirRegistry


async def _exercise(mode: str) -> tuple[str, set[str], dict | None]:
    server = create_server(Settings(), WorkdirRegistry([]))
    async with Client(server, mode=mode, raise_exceptions=True) as client:
        tools = await client.list_tools()
        result = await client.call_tool("list_workdirs", {})
        return (
            str(client.protocol_version),
            {tool.name for tool in tools.tools},
            result.structured_content,
        )


async def _modern_capabilities():
    server = create_server(Settings(), WorkdirRegistry([]))
    async with Client(server, raise_exceptions=True) as client:
        return str(client.protocol_version), client.server_capabilities


def test_modern_protocol_uses_portable_serverfs_surface() -> None:
    protocol, tools, content = asyncio.run(_exercise("2026-07-28"))

    assert protocol == "2026-07-28"
    assert len(tools) == 12
    assert "list_workdirs" in tools
    assert "upload_binary_file" not in tools
    assert "submit_agent_task" not in tools
    assert "diagnostics.snapshot" not in tools
    assert "diagnostics.task" not in tools
    assert content == {"workdirs": []}


def test_legacy_protocol_uses_same_portable_serverfs_surface() -> None:
    protocol, tools, content = asyncio.run(_exercise("legacy"))

    assert protocol == "2025-11-25"
    assert len(tools) == 12
    assert "list_workdirs" in tools
    assert "upload_binary_file" not in tools
    assert "submit_agent_task" not in tools
    assert content == {"workdirs": []}


def test_modern_capabilities_do_not_advertise_dynamic_subscriptions() -> None:
    protocol, capabilities = asyncio.run(_modern_capabilities())

    assert protocol == "2026-07-28"
    assert capabilities.tools is not None
    assert capabilities.tools.list_changed is False
    assert capabilities.resources is not None
    assert capabilities.resources.list_changed is False
    assert capabilities.resources.subscribe is False


async def _read_capabilities_resource() -> tuple[set[str], str]:
    server = create_server(Settings(), WorkdirRegistry([]))
    resources = await server.list_resources()
    contents = await server.read_resource("serverfs://capabilities")
    return {str(item.uri) for item in resources}, contents[0].content


def _validate_capabilities_contract(document: dict) -> None:
    schema_path = (
        Path(__file__).resolve().parents[2]
        / "contracts"
        / "v0.29.0"
        / "capabilities-resource.schema.json"
    )
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(document)


def test_capabilities_resource_is_available_without_adding_tools() -> None:
    uris, content = asyncio.run(_read_capabilities_resource())
    document = json.loads(content)
    _validate_capabilities_contract(document)

    assert "serverfs://capabilities" in uris
    assert document["schema_version"] == 1
    assert document["server"]["name"] == "ServerFS"
    assert document["capabilities"]["filesystem"] == {
        "read": False,
        "write": False,
        "binary_transfer": False,
    }
    assert document["capabilities"]["agent_delegation"] == {
        "configured": False,
        "availability": "disabled",
    }
    assert document["capabilities"]["repo_ops"] == {
        "configured": False,
        "availability": "disabled",
    }
    assert document["workdirs"] == []


def test_capabilities_document_is_redacted_and_tracks_workdir_policy() -> None:
    from serverfs_mcp.main import _capabilities_document

    root = Path("/private/serverfs-capability-fixture")
    workdir = Workdir(
        "repo",
        root,
        "private description must not leave the Core",
        read_only=False,
        policy=EffectiveWorkdirPolicy(
            binary_transfer_enabled=True,
            repo_ops_enabled=True,
            agent_mode="workspace-write",
            agent_runtimes=frozenset({"codex", "acp-local"}),
        ),
    )
    document = _capabilities_document(
        WorkdirRegistry([workdir]),
        Settings(agent_bridge_enabled=True),
    )
    _validate_capabilities_contract(document)

    assert document["capabilities"]["filesystem"] == {
        "read": True,
        "write": True,
        "binary_transfer": True,
    }
    assert document["capabilities"]["agent_delegation"] == {
        "configured": True,
        "availability": "not_checked",
    }
    assert document["capabilities"]["repo_ops"] == {
        "configured": True,
        "availability": "not_checked",
    }
    assert document["workdirs"] == [
        {
            "alias": "repo",
            "access": "read-write",
            "binary_transfer": True,
            "repo_ops": True,
            "agent": {
                "enabled": True,
                "mode": "workspace-write",
                "runtimes": ["acp-local", "codex"],
            },
        }
    ]
    assert document["discovery"]["agent_runtimes_tool"] == "list_agent_runtimes"
    assert document["discovery"]["repo_ops_tools"] == [
        "inspect_repo",
        "run_repo_action",
        "commit_repo_changes",
        "push_repo",
    ]
    serialized = json.dumps(document)
    assert str(root) not in serialized
    assert "private description" not in serialized
