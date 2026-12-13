"""Public capability negotiation on the actual platform Core dispatch path."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from helpers import call_success
from serverfs_mcp.agent_client import project_signed_v2_capabilities
from serverfs_mcp.core_bridge_client_v2 import CoreBridgeRemoteError
from serverfs_mcp.darwin_shared_multi_agent_adapter import DarwinSharedMultiAgentAdapter
from test_agent_tools import FakeAgentClient, server_with_client

FLAG = "signed_v2_idempotency"
META = "signed_v2_capabilities"


def catalog(*, supported=True, available=True, name="codex"):
    result = {"runtimes": [{"name": name, "available": available}]}
    if supported is not None:
        result[META] = {name: {FLAG: supported}}
    return result


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("both", True),
        ("old-first", False),
        ("old-second", False),
        ("false", False),
        ("malformed", False),
        ("denied", False),
        ("unavailable", False),
        ("unrelated", True),
    ],
)
def test_multi_alias_runtime_capability_intersection(case, expected):
    first = catalog()
    second = catalog()
    if case == "old-first":
        first = catalog(supported=None)
    elif case == "old-second":
        second = catalog(supported=None)
    elif case == "false":
        second = catalog(supported=False)
    elif case == "malformed":
        second = catalog(supported=1)
    elif case == "unavailable":
        second = catalog(available=False)
    elif case == "unrelated":
        second = catalog(supported=None, name="claude")
    entries = {"Repo": first, "Docs": second}
    seen = []

    class ScopedClient:
        def __init__(self, alias):
            self._workdir_alias = alias

        async def call(self, method, params):
            assert method == "runtime.list" and params == {}
            alias = self._workdir_alias
            seen.append(alias)
            if alias == "Docs" and case == "denied":
                raise CoreBridgeRemoteError(
                    "CORE_NOT_AUTHORIZED", "Core capability is not authorized"
                )
            return entries[alias]

    adapter = DarwinSharedMultiAgentAdapter({alias: ScopedClient(alias) for alias in entries})

    result = asyncio.run(adapter.call("runtime.list", {}))
    assert seen == ["Repo", "Docs"]
    row = next(item for item in result["runtimes"] if item["name"] == "codex")
    assert (project_signed_v2_capabilities(row, result).get(FLAG) is True) == expected
    assert (FLAG in result.get(META, {}).get("codex", {})) == expected
    assert "signed_v2_continuation" not in str(result)
    assert FLAG not in first["runtimes"][0]


@pytest.mark.parametrize(
    ("supported", "available", "expected"),
    [
        (True, True, True),
        (None, True, False),
        (False, True, False),
        (1, True, False),
        ("true", True, False),
        (True, False, False),
    ],
)
def test_public_catalog_projects_only_verified_private_metadata(
    tmp_path: Path, supported, available, expected
):
    fake = FakeAgentClient()
    private = catalog(supported=supported, available=available)
    # Unnegotiated provider fields are not accepted as attachment capabilities.
    private["runtimes"][0][FLAG] = True
    private["runtimes"][0]["signed_v2_continuation"] = True
    fake.responses["runtime.list"] = private
    server = server_with_client(tmp_path, fake)
    result = call_success(server, "list_agent_runtimes", {})
    assert set(result) == {"runtimes"}
    row = result["runtimes"][0]
    assert (row.get(FLAG) is True) == expected
    assert "signed_v2_continuation" not in row
    # The old Core's frozen projection retains only runtimes[]; no capability
    # is advertised by a genuine new Bridge because it never embeds these
    # flags in the raw runtime entries.
    genuine = catalog(supported=True)
    legacy = {"runtimes": genuine["runtimes"]}
    assert FLAG not in legacy["runtimes"][0]
