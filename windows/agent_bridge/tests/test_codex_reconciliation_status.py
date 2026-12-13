"""Codex thread/read recovery must understand the actual tagged protocol status."""

from __future__ import annotations

from pathlib import Path

import pytest

from serverfs_agent_bridge.adapters.codex import CodexAdapter
from serverfs_agent_bridge.config import CodexSettings
from serverfs_agent_bridge.models import ReconciliationStatus
from serverfs_agent_bridge.store import TaskStore


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "turns", "turn_id", "active"),
    [
        (
            {"type": "active", "activeFlags": []},
            [{"id": "turn", "status": "inProgress"}],
            "turn",
            True,
        ),
        (
            {"type": "active", "activeFlags": []},
            [{"id": "turn", "status": "completed"}],
            "turn",
            True,
        ),
        ("active", [], None, True),
        ({"type": "idle"}, [{"id": "turn", "status": "completed"}], "turn", False),
        ({"type": "notLoaded"}, [{"id": "turn", "status": "interrupted"}], "turn", False),
        ("idle", [{"id": "turn", "status": "failed"}], "turn", False),
        ({"type": "idle"}, [], None, False),
        ({"type": "idle"}, [{"id": "turn", "status": "inProgress"}], "turn", True),
        ({"type": "notLoaded"}, [{"id": "other", "status": "inProgress"}], "turn", True),
        ({"type": "systemError"}, [{"id": "turn", "status": "completed"}], "turn", None),
        ({"type": "unrecognized"}, [], None, None),
        ({"type": {}}, [], None, None),
        (None, [], None, None),
        ({"type": "idle"}, None, None, None),
        ({"type": "idle"}, [{"id": "turn", "status": "unknown"}], "turn", None),
        ({"type": "idle"}, [{"id": "other", "status": "completed"}], "turn", None),
        (
            {"type": "idle"},
            [{"id": "turn", "status": "completed"}, {"id": "turn", "status": "completed"}],
            "turn",
            None,
        ),
    ],
)
async def test_codex_reconciliation_rejects_unproven_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status, turns, turn_id, active
):
    store = TaskStore(tmp_path / "state")
    store.create_task(
        task_id="agt_thread",
        runtime="codex",
        workdir_alias="repo",
        workdir_slot=1,
        relative_cwd="",
        profile="review",
        continue_from_task_id=None,
    )
    task = store.set_native_ids("agt_thread", native_session_id="thread-1", native_turn_id=turn_id)
    adapter = CodexAdapter(
        CodexSettings(enabled=True, autostart=False, codex_home=tmp_path),
        state_dir=tmp_path / "state",
    )

    class Connection:
        closed = False

        async def connect(self):
            pass

        async def request(self, method, params):
            assert method == "thread/read"
            assert params == {"threadId": "thread-1", "includeTurns": True}
            return {"thread": {"id": "thread-1", "status": status, "turns": turns}}

        async def close(self):
            self.closed = True

    connection = Connection()

    async def acquire():
        return connection

    monkeypatch.setattr(adapter, "_acquire_connection", acquire)
    try:
        result = await adapter.reconcile_task(task)
        assert result.provider_active is active
        assert result.status is (
            ReconciliationStatus.SESSION_RESUMABLE
            if active is False
            else ReconciliationStatus.UNKNOWN
        )
        assert connection.closed
    finally:
        await adapter.close()
