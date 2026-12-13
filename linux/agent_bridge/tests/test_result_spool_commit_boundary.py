"""P0-03 durability boundary: final spool exists before a committed final result."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from serverfs_agent_bridge.errors import BridgeError
from serverfs_agent_bridge.service import BridgeLimits
from serverfs_agent_bridge.util import utc_before
from test_runtime_reliability import (
    CheckpointAdapter,
    _submit_checkpoint_task,
    make_service,
    wait_for_status,
)


@pytest.mark.asyncio
async def test_spool_commit_failure_keeps_partial_and_gc_removes_uncommitted_spool(tmp_path: Path):
    limits = BridgeLimits(
        max_final_response_bytes=128, result_preview_bytes=128, retention_seconds=600
    )
    adapter = CheckpointAdapter()
    service = make_service(tmp_path, adapter=adapter, limits=limits)
    await service.start()
    try:
        task_id = await _submit_checkpoint_task(service)
        await asyncio.wait_for(adapter.first.wait(), timeout=5)
        adapter.advance.set()
        await asyncio.wait_for(adapter.second.wait(), timeout=5)
        checkpoint = service.get_task(task_id)["result"]
        assert checkpoint["completeness"] == "partial"
        with service.store._connect() as con:
            con.execute(
                "CREATE TRIGGER refuse_success BEFORE UPDATE OF status ON tasks "
                "WHEN NEW.status = 'succeeded' BEGIN SELECT RAISE(ABORT, 'fixture failure'); END"
            )
        adapter.finish.set()
        terminal = await wait_for_status(service, task_id, "failed")
        async with asyncio.timeout(5):
            while task_id in service._background:
                await asyncio.sleep(0.01)
        assert terminal["result"]["completeness"] == "partial"
        assert terminal["final_response"] is None
        spool = service.result_spool.results_dir / f"{task_id}.txt"
        assert spool.is_file(), "fixture must cross the final spool publication boundary"
        assert spool.read_text(encoding="utf-8").startswith("complete:")
        assert (
            service.read_result(task_id, snapshot_id=checkpoint["snapshot_id"])["text"]
            == "第二阶段"
        )
        with service.store._connect() as con:
            con.execute("DROP TRIGGER refuse_success")
    finally:
        await service.close()
    reopened = make_service(tmp_path, limits=limits)
    try:
        await reopened.start()
        observed = reopened.get_task(task_id)
        assert observed["status"] == "failed"
        assert observed["result"] == terminal["result"]
        assert (
            reopened.read_result(task_id, snapshot_id=checkpoint["snapshot_id"])["text"]
            == "第二阶段"
        )
        # A non-expired partial and its uncommitted final file are not GC candidates.
        assert reopened._gc_retained() == 0
        assert spool.exists()
        with reopened.store._connect() as con:
            con.execute(
                "UPDATE tasks SET completed_at = ? WHERE task_id = ?",
                (utc_before(601), task_id),
            )
        assert reopened._gc_retained() == 1
        assert not spool.exists(), "uncommitted final spool must be collected with its expired task"
        with pytest.raises(BridgeError) as missing:
            reopened.store.get_task(task_id)
        assert missing.value.code == "AGENT_TASK_NOT_FOUND"
        assert reopened.store.get_result_checkpoint(task_id, max_bytes=4096) is None
    finally:
        await reopened.close()
