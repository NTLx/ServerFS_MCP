"""Strict private provider evidence using the actual Codex 0.172.0 wire shape."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from pathlib import Path

import pytest

from serverfs_agent_bridge.adapters.codex_identity import (
    observe_codex_context,
    observe_codex_session,
)

KEY = b"x" * 32


def account():
    return {
        "requiresOpenaiAuth": True,
        "account": {"type": "chatgpt", "email": "private@example.invalid"},
        "userId": "synthetic-user",
        "workspaceRouting": {
            "chatgptAccountId": "synthetic-workspace",
            "backendOrigin": "https://chatgpt.example.invalid",
            "accountRoutingOverride": "NO_CONSTRAINT",
        },
    }


class Connection:
    server_version = "0.172.0"

    def __init__(self, root):
        self.codex_home = str(root)
        self.account = account()
        self.second_account = None
        self.config = {
            "config": {
                "model_provider": "openai",
                "sandbox_mode": "workspace-write",
                "synthetic_secret": "not-for-output",
            },
            "origins": {},
        }
        self.requirements = {"requirements": None}
        self.providers = {"defaultProviderId": "openai"}
        self.thread = {
            "id": "thread-1",
            "cwd": str(root),
            "ephemeral": False,
            "modelProvider": "openai",
            "status": {"type": "idle"},
            "turns": [{"id": "turn-1", "status": "completed"}],
        }
        self.calls = []
        self.account_reads = 0

    async def request(self, method, params):
        self.calls.append((method, params))
        if method == "account/read":
            assert params == {"refreshToken": False}
            self.account_reads += 1
            return deepcopy(
                self.second_account
                if self.account_reads == 2 and self.second_account is not None
                else self.account
            )
        if method == "config/read":
            assert params["includeLayers"] is False
            return deepcopy(self.config)
        if method == "configRequirements/read":
            return deepcopy(self.requirements)
        if method == "modelProvider/list":
            assert params == {}
            return deepcopy(self.providers)
        if method == "thread/read":
            assert params == {"threadId": "thread-1", "includeTurns": True}
            return {"thread": deepcopy(self.thread)}
        raise AssertionError("unexpected RPC")


async def context(conn, root, *, key=KEY, proxy=False):
    return await observe_codex_context(
        conn, cwd=root, expected_home=root, binding_key=key, use_proxy=proxy
    )


@pytest.mark.asyncio
async def test_context_is_stable_keyed_and_binds_workspace_config_routing(tmp_path: Path):
    root = tmp_path.resolve()
    conn = Connection(root)
    first = await context(conn, root)
    assert isinstance(first, str) and len(first) == 64
    assert await context(Connection(root), root) == first
    implicit = Connection(root)
    implicit.config["config"]["model_provider"] = None
    assert await context(implicit, root) is not None
    implicit.providers["defaultProviderId"] = "custom"
    assert await context(implicit, root) is None
    implicit.providers = {}
    assert await context(implicit, root) is None
    implicit.providers = {"defaultProviderId": "openai"}
    implicit.config["config"].pop("model_provider")
    assert await context(implicit, root) is None
    assert await context(Connection(root), root, key=b"y" * 32) != first
    assert await context(Connection(root), root, proxy=True) != first
    for field, value in (
        ("chatgptAccountId", "different-workspace"),
        ("backendOrigin", "https://different.example.invalid"),
        ("accountRoutingOverride", "us"),
    ):
        changed = Connection(root)
        changed.account["workspaceRouting"][field] = value
        assert await context(changed, root) not in (None, first)
    changed = Connection(root)
    changed.account["userId"] = "different-user"
    assert await context(changed, root) not in (None, first)
    changed = Connection(root)
    changed.config["config"]["sandbox_mode"] = "read-only"
    assert await context(changed, root) not in (None, first)
    changed = Connection(root)
    changed.requirements = {"requirements": {"allowedSandboxModes": ["read-only"]}}
    assert await context(changed, root) not in (None, first)
    assert [method for method, _ in conn.calls] == [
        "account/read",
        "config/read",
        "configRequirements/read",
        "modelProvider/list",
        "account/read",
    ]
    assert "private@example" not in first and "not-for-output" not in first


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "no-user",
        "api-key",
        "missing-workspace",
        "bad-origin",
        "unknown-routing",
        "custom-provider",
        "missing-origin-map",
        "missing-requirements",
        "changed-account",
        "wrong-home",
        "bad-key",
        "no-version",
        "rpc-failure",
        "nonfinite-config",
    ],
)
async def test_context_refuses_incomplete_or_changed_evidence(tmp_path: Path, case):
    root = tmp_path.resolve()
    conn = Connection(root)
    key = KEY
    if case == "no-user":
        conn.account["userId"] = None
    elif case == "api-key":
        conn.account["account"] = {"type": "apiKey"}
    elif case == "missing-workspace":
        conn.account["workspaceRouting"] = None
    elif case == "bad-origin":
        conn.account["workspaceRouting"]["backendOrigin"] = "https://user:pass@host.invalid"
    elif case == "unknown-routing":
        conn.account["workspaceRouting"]["accountRoutingOverride"] = "unknown"
    elif case == "custom-provider":
        conn.config["config"]["model_provider"] = "custom"
    elif case == "missing-origin-map":
        conn.config.pop("origins")
    elif case == "missing-requirements":
        conn.requirements = {}
    elif case == "changed-account":
        conn.second_account = account()
        conn.second_account["userId"] = "changed"
    elif case == "wrong-home":
        other = root / "other"
        other.mkdir()
        conn.codex_home = str(other)
    elif case == "bad-key":
        key = b"short"
    elif case == "no-version":
        conn.server_version = None
    elif case == "rpc-failure":

        async def fail(*args):
            raise RuntimeError("private provider error")

        conn.request = fail
    elif case == "nonfinite-config":
        conn.config["config"]["bad"] = float("nan")
    assert await context(conn, root, key=key) is None


@pytest.mark.asyncio
async def test_observation_propagates_cancellation(tmp_path: Path):
    root = tmp_path.resolve()
    conn = Connection(root)

    async def cancelled(*args):
        raise asyncio.CancelledError

    conn.request = cancelled
    with pytest.raises(asyncio.CancelledError):
        await context(conn, root)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "idle",
        "notLoaded",
        "active",
        "unknown",
        "legacy-status",
        "different-thread",
        "different-cwd",
        "ephemeral",
        "custom-provider",
        "missing-turn",
        "later-turn",
        "inprogress-earlier",
        "duplicate-turn",
        "unknown-turn-status",
    ],
)
async def test_session_requires_exact_latest_terminal_turn(tmp_path: Path, case):
    root = tmp_path.resolve()
    conn = Connection(root)
    thread = conn.thread
    if case in ("notLoaded", "active", "unknown"):
        thread["status"] = {"type": case}
    elif case == "legacy-status":
        thread["status"] = "idle"
    elif case == "different-thread":
        thread["id"] = "other"
    elif case == "different-cwd":
        other = root / "other"
        other.mkdir()
        thread["cwd"] = str(other)
    elif case == "ephemeral":
        thread["ephemeral"] = True
    elif case == "custom-provider":
        thread["modelProvider"] = "custom"
    elif case == "missing-turn":
        thread["turns"] = []
    elif case == "later-turn":
        thread["turns"].append({"id": "turn-2", "status": "completed"})
    elif case == "inprogress-earlier":
        thread["turns"].insert(0, {"id": "other", "status": "inProgress"})
    elif case == "duplicate-turn":
        thread["turns"].append({"id": "turn-1", "status": "completed"})
    elif case == "unknown-turn-status":
        thread["turns"][0]["status"] = "unknown"
    assert await observe_codex_session(
        conn, native_session_id="thread-1", native_turn_id="turn-1", cwd=root
    ) is (case in ("idle", "notLoaded"))
    assert [method for method, _ in conn.calls] == ["thread/read"]
