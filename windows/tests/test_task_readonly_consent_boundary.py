"""P0-04 public reserved decision contract with no unsafe downgrade."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from helpers import call_error, error_code
from serverfs_mcp.agent_client import AgentBridgeRemoteError
from test_agent_tools import FakeAgentClient, server_with_client

DECISIONS = [
    "approve_once",
    "approve_session",
    "deny",
    "cancel_task",
    "approve_task_readonly",
    "revoke_task_readonly",
]


def test_readonly_decisions_are_optional_additive_schema(tmp_path: Path):
    server = server_with_client(tmp_path, FakeAgentClient())
    tool = next(t for t in asyncio.run(server.list_tools()) if t.name == "respond_agent_approval")
    schema = tool.model_dump(mode="json", by_alias=True, exclude_none=True)["inputSchema"]
    prop = schema["properties"]["decision"]
    assert any(branch.get("enum") == DECISIONS for branch in prop["anyOf"])
    assert prop["default"] is None
    assert schema["required"] == ["task_id", "request_id"]


@pytest.mark.parametrize("decision", DECISIONS[-2:])
@pytest.mark.parametrize(
    "extra",
    [{"option_id": "choice"}, {"granted_permission_ids": []}, {"granted_permission_ids": ["fs"]}],
)
def test_readonly_decision_cannot_mix_provider_options(tmp_path: Path, decision, extra):
    fake = FakeAgentClient()
    server = server_with_client(tmp_path, fake)
    message = call_error(
        server,
        "respond_agent_approval",
        {"task_id": "agt_test", "request_id": "req_1", "decision": decision, **extra},
    )
    assert error_code(message) == "INVALID_APPROVAL_DECISION"
    assert not fake.calls


@pytest.mark.parametrize(
    ("decision", "code"),
    [
        ("approve_task_readonly", "INVALID_APPROVAL_DECISION"),
        ("revoke_task_readonly", "REQUEST_NOT_FOUND"),
    ],
)
def test_unsupported_bridge_refusal_never_downgrades(tmp_path: Path, decision, code):
    fake = FakeAgentClient()
    fake.error = AgentBridgeRemoteError(code, "bounded consent not available")
    server = server_with_client(tmp_path, fake)
    args = {"task_id": "agt_test", "request_id": "req_1", "decision": decision}
    assert error_code(call_error(server, "respond_agent_approval", args)) == code
    assert fake.calls == [("task.approval.respond", args)]
