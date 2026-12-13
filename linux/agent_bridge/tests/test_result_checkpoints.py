"""Durable partial snapshot storage contract (no provider or production state)."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from serverfs_agent_bridge.errors import BridgeError
from serverfs_agent_bridge.models import TaskStatus
from serverfs_agent_bridge.store import TaskStore


def running(store: TaskStore, task_id: str = "agt_partial") -> None:
    store.create_task(
        task_id=task_id,
        runtime="fake",
        workdir_alias="repo",
        workdir_slot=1,
        relative_cwd="",
        profile="review",
        continue_from_task_id=None,
    )
    store.transition_task(task_id, TaskStatus.STARTING)
    store.transition_task(task_id, TaskStatus.RUNNING)


def test_reopen_replace_and_bound_pages(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "state")
    running(store)
    assert store.get_result_checkpoint("agt_partial", max_bytes=100) is None
    first = store.save_result_checkpoint("agt_partial", "abc中文xyz", max_bytes=100)
    assert first is not None and first.checkpoint_seq == 1
    assert not first.truncated
    assert store.save_result_checkpoint("agt_partial", "abc中文xyz", max_bytes=100) == first
    reopened = TaskStore(tmp_path / "state")
    assert reopened.get_result_checkpoint("agt_partial", max_bytes=100) == first
    page = first.read_chunk(offset_bytes=0, max_bytes=5)
    assert page["text"] == "abc" and page["next_offset_bytes"] == 3
    assert page["snapshot_id"] == first.snapshot_id
    with pytest.raises(BridgeError) as e:
        first.read_chunk(offset_bytes=3, max_bytes=3)
    assert e.value.code == "AGENT_RESULT_SNAPSHOT_REQUIRED"
    page = first.read_chunk(offset_bytes=3, max_bytes=3, snapshot_id=first.snapshot_id)
    assert page["text"] == "中" and page["next_offset_bytes"] == 6
    with pytest.raises(BridgeError) as e:
        first.read_chunk(offset_bytes=4, max_bytes=5, snapshot_id=first.snapshot_id)
    assert e.value.code == "INVALID_RESULT_OFFSET"
    with pytest.raises(BridgeError) as e:
        first.read_chunk(offset_bytes=3, max_bytes=2, snapshot_id=first.snapshot_id)
    assert e.value.code == "INVALID_RESULT_LIMIT"
    second = reopened.save_result_checkpoint("agt_partial", "新内容", max_bytes=100)
    assert second is not None and second.checkpoint_seq == 2
    assert second.snapshot_id != first.snapshot_id
    with pytest.raises(BridgeError) as e:
        second.read_chunk(offset_bytes=0, max_bytes=100, snapshot_id=first.snapshot_id)
    assert e.value.code == "AGENT_RESULT_SNAPSHOT_STALE"


@pytest.mark.parametrize(
    "terminal", [TaskStatus.INTERRUPTED, TaskStatus.CANCELLED, TaskStatus.FAILED]
)
def test_terminal_retains_checkpoint(tmp_path: Path, terminal: TaskStatus) -> None:
    store = TaskStore(tmp_path / "state")
    running(store)
    first = store.save_result_checkpoint("agt_partial", "partial", max_bytes=100)
    store.transition_task("agt_partial", terminal)
    assert store.save_result_checkpoint("agt_partial", "late", max_bytes=100) is None
    reopened = TaskStore(tmp_path / "state")
    assert first is not None
    assert reopened.get_result_checkpoint("agt_partial", max_bytes=100) == first
    assert reopened.delete_tasks(["agt_partial"]) == 1
    assert reopened.get_result_checkpoint("agt_partial", max_bytes=100) is None


def test_success_atomically_supersedes_partial(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "state")
    running(store)
    assert store.save_result_checkpoint("agt_partial", "partial", max_bytes=100)
    store.transition_task("agt_partial", TaskStatus.SUCCEEDED, final_response="done")
    assert store.get_task("agt_partial").final_response == "done"
    assert store.get_result_checkpoint("agt_partial", max_bytes=100) is None


def test_failed_completion_preserves_snapshot_and_state(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "state")
    running(store)
    first = store.save_result_checkpoint("agt_partial", "prior", max_bytes=100)
    with store._connect() as con:
        con.execute(
            "CREATE TRIGGER refuse_checkpoint_delete BEFORE DELETE ON result_checkpoints "
            "BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        store.transition_task("agt_partial", TaskStatus.SUCCEEDED, final_response="done")
    assert store.get_task("agt_partial").status == "running"
    assert store.get_result_checkpoint("agt_partial", max_bytes=100) == first


def test_bounded_utf8_and_integrity(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "state")
    running(store)
    first = store.save_result_checkpoint("agt_partial", "a中文", max_bytes=5)
    assert first is not None and first.truncated and first.content == "a中".encode()
    assert first.size_bytes == 4
    assert store.save_result_checkpoint("agt_partial", "中", max_bytes=1) is None
    assert store.get_result_checkpoint("agt_partial", max_bytes=5) == first
    with pytest.raises(BridgeError) as e:
        store.get_result_checkpoint("agt_partial", max_bytes=3)
    assert e.value.code == "AGENT_RESULT_STORAGE_ERROR"
    with store._connect() as con:
        con.execute(
            "UPDATE result_checkpoints SET sha256 = 'invalid' WHERE task_id = ?", ("agt_partial",)
        )
    with pytest.raises(BridgeError) as e:
        store.get_result_checkpoint("agt_partial", max_bytes=5)
    assert e.value.code == "AGENT_RESULT_STORAGE_ERROR"


def test_failed_publish_preserves_previous(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "state")
    running(store)
    first = store.save_result_checkpoint("agt_partial", "prior", max_bytes=100)
    with store._connect() as con:
        con.execute(
            "CREATE TRIGGER refuse_checkpoint BEFORE UPDATE ON result_checkpoints "
            "BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        store.save_result_checkpoint("agt_partial", "new", max_bytes=100)
    assert store.get_result_checkpoint("agt_partial", max_bytes=100) == first


def test_concurrent_publications_are_serialized(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "state")
    running(store)

    def publish(i: int):
        return store.save_result_checkpoint("agt_partial", f"snapshot-{i}", max_bytes=100)

    with ThreadPoolExecutor(max_workers=4) as executor:
        snapshots = list(executor.map(publish, range(8)))
    assert all(s is not None for s in snapshots)
    assert sorted(s.checkpoint_seq for s in snapshots) == list(range(1, 9))
    latest = store.get_result_checkpoint("agt_partial", max_bytes=100)
    assert latest is not None and latest.checkpoint_seq == 8
    assert len({s.snapshot_id for s in snapshots}) == 8


def test_task_scoped_snapshot(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "state")
    running(store, "agt_one")
    running(store, "agt_two")
    first = store.save_result_checkpoint("agt_one", "one", max_bytes=100)
    other = store.save_result_checkpoint("agt_two", "two", max_bytes=100)
    assert first is not None and other is not None
    with pytest.raises(BridgeError) as e:
        other.read_chunk(offset_bytes=0, max_bytes=100, snapshot_id=first.snapshot_id)
    assert e.value.code == "AGENT_RESULT_SNAPSHOT_STALE"
