from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters

from serverfs_mcp.config import Settings
from serverfs_mcp.main import create_server
from serverfs_mcp.workdirs import WorkdirRegistry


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
    assert len(tools) == 11
    assert "list_workdirs" in tools
    assert "upload_binary_file" not in tools
    assert "submit_agent_task" not in tools
    assert "diagnostics.snapshot" not in tools
    assert "diagnostics.task" not in tools
    assert content == {"workdirs": []}


def test_legacy_protocol_uses_same_portable_serverfs_surface() -> None:
    protocol, tools, content = asyncio.run(_exercise("legacy"))

    assert protocol == "2025-11-25"
    assert len(tools) == 11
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


@pytest.mark.parametrize(("mode", "revision"), [("legacy", "2025-11-25"), ("auto", "2026-07-28")])
@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows CLI and backend")
def test_native_stdio_negotiates_and_enforces_readonly(
    tmp_path: Path, mode: str, revision: str
) -> None:
    root = tmp_path / "workdir"
    root.mkdir()
    (root / "hello.txt").write_text("stdio fixture\n", encoding="utf-8")
    config = tmp_path / "serverfs.toml"
    config.write_text(
        "[[workdirs]]\nalias = 'repo'\npath = " + json.dumps(str(root)) + "\nread_only = true\n",
        encoding="utf-8",
    )
    # Real native CLI in a separate interpreter, not an in-process transport.
    # In an installed-artifact gate this also uses the installed Core/native wheel.
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() in {"SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "TEMP", "TMP"}
    }
    env.update(USERPROFILE=str(tmp_path), LOCALAPPDATA=str(tmp_path), APPDATA=str(tmp_path))
    server = StdioServerParameters(
        command=sys.executable,
        args=[
            "-I",
            "-B",
            "-c",
            "from serverfs_mcp.cli import main; raise SystemExit(main())",
            "serve",
            "--config",
            str(config),
            "--transport",
            "stdio",
        ],
        env=env,
        cwd=str(tmp_path),
    )

    async def roundtrip():
        async with asyncio.timeout(20):
            async with Client(server, mode=mode, read_timeout_seconds=8) as client:
                assert str(client.protocol_version) == revision
                tools = {t.name for t in (await client.list_tools()).tools}
                assert len(tools) == 11
                assert "submit_agent_task" not in tools
                assert "upload_binary_file" not in tools
                listed = await client.call_tool("list_workdirs", {})
                assert not listed.is_error
                workdirs = listed.structured_content["workdirs"]
                assert len(workdirs) == 1
                assert workdirs[0]["alias"] == "repo"
                assert workdirs[0]["access"] == "read-only"
                read = await client.call_tool(
                    "read_text_file", {"workdir": "repo", "path": "hello.txt"}
                )
                assert not read.is_error
                assert "stdio fixture" in read.structured_content["content"]
                denied = await client.call_tool(
                    "create_text_file",
                    {"workdir": "repo", "path": "denied.txt", "content": "no"},
                )
                assert denied.is_error

    asyncio.run(roundtrip())
    assert (root / "hello.txt").read_text(encoding="utf-8") == "stdio fixture\n"
    assert not (root / "denied.txt").exists()
