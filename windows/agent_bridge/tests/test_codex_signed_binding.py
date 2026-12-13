"""Signed retry admission and actual Codex dispatch boundaries, with no live inference."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from serverfs_agent_bridge.adapters import codex as codex_module
from serverfs_agent_bridge.adapters.base import AdapterResult
from serverfs_agent_bridge.adapters.codex import CodexAdapter
from serverfs_agent_bridge.config import CodexSettings
from serverfs_agent_bridge.policy import PolicyRegistry
from serverfs_agent_bridge.store import TaskStore
from test_codex_identity import Connection
from test_core_retry_admission import signed_fixture
from test_core_retry_store import key
from test_runtime_reliability import make_service, wait_for_status


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "stable",
        "changed-before-thread",
        "changed-before-turn",
        "later-turn",
        "changed-at-quiescence",
    ],
)
async def test_signed_codex_dispatch_revalidates_actual_connection(
    tmp_path: Path, monkeypatch, case
):
    service = make_service(tmp_path)
    policy = service.policies.get("repo")
    service.policies = PolicyRegistry([replace(policy, runtimes=frozenset({"codex"}))])
    home = (tmp_path / "codex-home").resolve()
    home.mkdir()
    adapter = CodexAdapter(
        CodexSettings(enabled=True, codex_home=home), state_dir=tmp_path / "state"
    )
    service.adapters = {"codex": adapter}
    mutations = []
    opened = []

    class Wire(Connection):
        async def connect(self):
            opened.append(self)

        async def close(self):
            self.closed = True

        async def request(self, method, params):
            if method == "thread/start":
                mutations.append(("thread", self))
                if case == "changed-before-turn":
                    self.account["userId"] = "changed-private-user"
                return {"thread": {"id": "thread-test"}}
            if method == "turn/start":
                mutations.append(("turn", self))
                return {"turn": {"id": "turn-test"}}
            if method == "thread/read":
                assert params["threadId"] == "thread-test"
                turns = [{"id": "turn-test", "status": "completed"}]
                if case == "later-turn":
                    turns.append({"id": "external-turn", "status": "completed"})
                if case == "changed-at-quiescence":
                    self.account["userId"] = "changed-private-user"
                return {
                    "thread": {
                        "id": "thread-test",
                        "cwd": str(policy.host_path),
                        "ephemeral": False,
                        "modelProvider": "openai",
                        "status": {"type": "idle"},
                        "turns": turns,
                    }
                }
            return await super().request(method, params)

    def new_wire(*args, **kwargs):
        return Wire(home)

    async def acquire():
        return new_wire()

    async def execution_connection():
        wire = new_wire()
        if case == "changed-before-thread":
            wire.account["userId"] = "changed-private-user"
        await wire.connect()
        return wire

    async def consume(active):
        return AdapterResult("completed", active.thread_id, active.turn_id)

    def configure_adapter(target):
        async def close_runtime():
            pass

        target._windows_runtime = SimpleNamespace(endpoint=object(), close=close_runtime)
        monkeypatch.setattr(codex_module, "CodexConnection", new_wire)
        monkeypatch.setattr(target, "_acquire_connection", acquire)
        monkeypatch.setattr(target, "_connect_with_optional_start", execution_connection)
        monkeypatch.setattr(target, "_consume_turn", consume)

    configure_adapter(adapter)
    request, dispatch = signed_fixture(service, tmp_path)
    await service.start()
    try:
        retry = key(int(time.time()), 60)
        params = {"runtime": "codex", "profile": "workspace-write", "idempotency_key": retry}
        first = await dispatch(request(1, **params))
        assert first["ok"], first
        task_id = first["result"]["task_id"]
        finished = await wait_for_status(service, task_id, "succeeded", "failed", "interrupted")
        if case in ("stable", "later-turn", "changed-at-quiescence"):
            assert finished["status"] == "succeeded", finished
            assert [name for name, _ in mutations] == ["thread", "turn"]
            wire = mutations[0][1]
            assert mutations[1][1] is wire
            assert wire.account_reads == 4
        else:
            assert finished["status"] == "failed", finished
            assert finished["error_code"] == "CORE_NOT_AUTHORIZED"
            assert [name for name, _ in mutations] == (
                ["thread"] if case == "changed-before-turn" else []
            )
        async with asyncio.timeout(5):
            while task_id in service._background:
                await asyncio.sleep(0.01)
        with service.store._connect() as con:
            head = con.execute(
                "SELECT quiescent FROM core_session_heads WHERE task_id = ?", (task_id,)
            ).fetchone()
        if case == "changed-before-thread":
            assert head is None
        else:
            assert head is not None and head["quiescent"] == int(case == "stable")
        repeated = await dispatch(request(2, **params))
        assert repeated["ok"] and repeated["result"]["task_id"] == task_id
        if case == "stable":
            # Observation of an idle latest turn is not provider exclusion.
            # Neither a fresh request nor a replay may resume a shared thread.
            denied = await dispatch(
                request(
                    3, runtime="codex", profile="workspace-write", continue_from_task_id=task_id
                )
            )
            assert denied["error"]["code"] == "AGENT_SESSION_NOT_RESUMABLE"
            foreign = await dispatch(
                request(
                    4,
                    core="beta",
                    runtime="codex",
                    profile="workspace-write",
                    continue_from_task_id=task_id,
                )
            )
            assert foreign["error"]["code"] == "CORE_TASK_NOT_FOUND"
            conflict = await dispatch(request(5, prompt="different", **params))
            assert conflict["error"]["code"] == "AGENT_IDEMPOTENCY_CONFLICT"
            await service.close()

            # Reopen the durable state with a fresh service and adapter.
            # A fresh signed nonce must resolve the original claim, not start a turn.
            service = make_service(tmp_path)
            service.policies = PolicyRegistry([replace(policy, runtimes=frozenset({"codex"}))])
            adapter = CodexAdapter(
                CodexSettings(enabled=True, codex_home=home), state_dir=tmp_path / "state"
            )
            configure_adapter(adapter)
            service.adapters = {"codex": adapter}
            request, dispatch = signed_fixture(service, tmp_path)
            await service.start()
            replay = await dispatch(request(2, **params))
            assert replay["error"]["code"] == "CORE_NOT_AUTHORIZED"
            restored = await dispatch(request(6, **params))
            assert restored["ok"] and restored["result"]["task_id"] == task_id
            assert restored["result"]["status"] == "succeeded"
            denied = await dispatch(
                request(
                    7, runtime="codex", profile="workspace-write", continue_from_task_id=task_id
                )
            )
            assert denied["error"]["code"] == "AGENT_SESSION_NOT_RESUMABLE"
            with service.store._connect() as con:
                assert con.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1
                assert con.execute("SELECT COUNT(*) FROM core_task_execution").fetchone()[0] == 1
                assert (
                    con.execute("SELECT task_id FROM core_session_heads").fetchone()[0] == task_id
                )
        assert len(mutations) == (
            0 if case == "changed-before-thread" else 1 if case == "changed-before-turn" else 2
        )
        assert "changed-private-user" not in str(finished)
        assert "synthetic-user" not in str(finished)
        assert "thread-test" not in str(finished)
        assert (
            TaskStore(tmp_path / "state").provider_binding_key()
            == service.store.provider_binding_key()
        )
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_codex_unkeyed_observation_never_connects(tmp_path: Path, monkeypatch):
    adapter = CodexAdapter(
        CodexSettings(enabled=True, codex_home=tmp_path), state_dir=tmp_path / "state"
    )

    def forbidden(*args, **kwargs):
        raise AssertionError("unkeyed submission must not open identity connection")

    monkeypatch.setattr(codex_module, "CodexConnection", forbidden)
    try:
        assert (
            await adapter.observe_submission_context(
                cwd=tmp_path, binding_key=b"k" * 32, required=False
            )
            is None
        )
    finally:
        await adapter.close()
