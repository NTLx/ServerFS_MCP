"""Durable native session head and signed continuation admission."""

from __future__ import annotations

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from serverfs_agent_bridge.adapters.base import AdapterResult, TaskContext
from serverfs_agent_bridge.errors import BridgeError
from serverfs_agent_bridge.models import TaskStatus
from serverfs_agent_bridge.store import TaskStore
from serverfs_agent_bridge.submission_identity import CoreExecutionIdentity
from serverfs_agent_bridge.util import utc_after
from test_core_retry_admission import VerifiedFake, signed_fixture
from test_core_retry_store import FINGERPRINT, IDENTITY, create, key
from test_runtime_reliability import make_service, wait_for_status


def finish(store, task_id, *, session="private-native-session", turn="turn-1"):
    store.transition_task(task_id, TaskStatus.STARTING)
    store.transition_task(task_id, TaskStatus.RUNNING)
    store.set_native_ids(task_id, native_session_id=session, native_turn_id=turn)
    return store.transition_task(task_id, TaskStatus.SUCCEEDED, final_response="done")


def candidate(store, task_id, *, identity=IDENTITY, core="alpha", alias="repo"):
    return store.get_core_continuation(
        task_id, core_id=core, workdir_alias=alias, identity=identity
    )


def resume(store, task_id, prior):
    return store.create_task(
        task_id=task_id,
        runtime="fake",
        workdir_alias="repo",
        workdir_slot=1,
        relative_cwd="",
        profile="review",
        continue_from_task_id=prior.task_id,
        owner_core_id="alpha",
        core_execution=IDENTITY,
        request_fingerprint=FINGERPRINT,
        core_resume=prior,
    )


def test_session_head_is_atomic_exclusive_and_survives_reopen(tmp_path: Path):
    store = TaskStore(tmp_path / "state")
    create(store, "agt_first")
    prior = finish(store, "agt_first")
    assert candidate(store, "agt_first").native_session_id == prior.native_session_id
    assert store.delete_tasks(["agt_first"]) == 0
    assert store.list_terminal_before(utc_after(3600)) == []
    with pytest.raises(BridgeError) as exc:
        resume(store, "agt_unproven", prior)
    assert exc.value.code == "AGENT_SESSION_NOT_RESUMABLE"
    assert store.mark_core_session_quiescent(prior)
    reopened = TaskStore(tmp_path / "state")

    def try_resume(i):
        try:
            return resume(reopened, f"agt_child_{i}", prior).task_id
        except BridgeError as exc:
            assert exc.code == "AGENT_SESSION_NOT_RESUMABLE"
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        winners = [v for v in pool.map(try_resume, range(8)) if v]
    assert len(winners) == 1
    child = reopened.get_task(winners[0])
    assert child.continue_from_task_id == prior.task_id
    assert child.native_session_id == prior.native_session_id
    assert child.native_turn_id is None
    assert not reopened.mark_core_session_quiescent(prior)
    with pytest.raises(BridgeError):
        candidate(reopened, prior.task_id)
    # An interrupted new dispatch retains exclusive ownership, not the old head.
    reopened.transition_task(child.task_id, TaskStatus.INTERRUPTED)
    assert reopened.delete_tasks([child.task_id]) == 0
    assert candidate(reopened, child.task_id).task_id == child.task_id
    assert reopened.delete_tasks([prior.task_id]) == 1
    assert reopened.mark_core_session_quiescent(reopened.get_task(child.task_id))
    assert reopened.delete_tasks([child.task_id]) == 1


def test_scope_collision_mutation_and_failed_transfer(tmp_path: Path):
    store = TaskStore(tmp_path / "state")
    create(store, "agt_first")
    prior = finish(store, "agt_first")
    for task_id, core, alias, identity in [
        ("agt_first", "beta", "repo", IDENTITY),
        ("agt_first", "alpha", "other", IDENTITY),
        ("agt_first", "alpha", "repo", CoreExecutionIdentity("b" * 64, IDENTITY.execution_digest)),
        ("agt_missing", "alpha", "repo", IDENTITY),
    ]:
        with pytest.raises(BridgeError) as exc:
            candidate(store, task_id, identity=identity, core=core, alias=alias)
        assert exc.value.code == "CORE_TASK_NOT_FOUND"
    create(store, "agt_peer", core="beta")
    store.transition_task("agt_peer", TaskStatus.STARTING)
    store.transition_task("agt_peer", TaskStatus.RUNNING)
    with pytest.raises(BridgeError):
        store.set_native_ids("agt_peer", native_session_id=prior.native_session_id)
    assert store.get_task("agt_peer").native_session_id is None
    assert store.mark_core_session_quiescent(prior)
    with store._connect() as con:
        con.execute(
            "CREATE TRIGGER fail_transfer BEFORE UPDATE ON core_session_heads "
            "WHEN NEW.task_id != OLD.task_id BEGIN SELECT RAISE(ABORT,'synthetic'); END"
        )
    with pytest.raises(BridgeError):
        resume(store, "agt_rolled_back", prior)
    assert candidate(store, prior.task_id).task_id == prior.task_id
    with store._connect() as con:
        assert (
            con.execute("SELECT COUNT(*) FROM tasks WHERE task_id='agt_rolled_back'").fetchone()[0]
            == 0
        )
        con.execute("DROP TRIGGER fail_transfer")
    child = resume(store, "agt_child", prior)
    store.transition_task(child.task_id, TaskStatus.STARTING)
    store.transition_task(child.task_id, TaskStatus.RUNNING)
    with pytest.raises(BridgeError):
        store.set_native_ids(child.task_id, native_session_id="other-session")
    assert store.get_task(child.task_id).native_session_id == prior.native_session_id


def test_bound_native_turn_cannot_be_replaced_or_detached(tmp_path: Path):
    store = TaskStore(tmp_path / "state")
    create(store, "agt_first")
    store.transition_task("agt_first", TaskStatus.STARTING)
    store.transition_task("agt_first", TaskStatus.RUNNING)

    # A turn cannot be attributed to a task without a claimed session.
    with pytest.raises(BridgeError) as exc:
        store.set_native_ids("agt_first", native_turn_id="orphan-turn")
    assert exc.value.code == "AGENT_SESSION_NOT_RESUMABLE"
    assert store.get_task("agt_first").native_turn_id is None

    store.set_native_ids("agt_first", native_session_id="session-1")
    with pytest.raises(BridgeError):
        store.set_native_ids("agt_first", native_turn_id="")
    # Recording the turn after the thread handshake, and repeating the
    # identical pair at finalization, must remain supported.
    store.set_native_ids("agt_first", native_turn_id="turn-1")
    store.set_native_ids("agt_first", native_session_id="session-1", native_turn_id="turn-1")
    for session in (None, "session-1"):
        with pytest.raises(BridgeError) as exc:
            store.set_native_ids("agt_first", native_session_id=session, native_turn_id="turn-2")
        assert exc.value.code == "AGENT_SESSION_NOT_RESUMABLE"
    assert store.get_task("agt_first").native_turn_id == "turn-1"

    prior = store.transition_task("agt_first", TaskStatus.SUCCEEDED, final_response="done")
    assert store.mark_core_session_quiescent(prior)
    reopened = TaskStore(tmp_path / "state")
    # A delayed turn-only callback must not mutate a terminal head even
    # after reopening the database or transferring the session to a child.
    with pytest.raises(BridgeError):
        reopened.set_native_ids("agt_first", native_turn_id="late-turn")
    child = resume(reopened, "agt_child", prior)
    reopened.transition_task(child.task_id, TaskStatus.STARTING)
    reopened.transition_task(child.task_id, TaskStatus.RUNNING)
    with pytest.raises(BridgeError):
        reopened.set_native_ids("agt_first", native_turn_id="stale-turn")
    reopened.set_native_ids(child.task_id, native_turn_id="child-turn")
    assert reopened.get_task(prior.task_id).native_turn_id == "turn-1"
    assert reopened.get_task(child.task_id).native_turn_id == "child-turn"
    assert not reopened.mark_core_session_quiescent(prior)


def test_legacy_native_id_updates_remain_compatible(tmp_path: Path):
    store = TaskStore(tmp_path / "state")
    store.create_task(
        task_id="agt_legacy",
        runtime="fake",
        workdir_alias="repo",
        workdir_slot=1,
        relative_cwd="",
        profile="review",
        continue_from_task_id=None,
    )
    store.set_native_ids("agt_legacy", native_turn_id="turn-a")
    store.set_native_ids("agt_legacy", native_session_id="session-a", native_turn_id="turn-b")
    task = store.get_task("agt_legacy")
    assert (task.native_session_id, task.native_turn_id) == ("session-a", "turn-b")


class SessionFake(VerifiedFake):
    def __init__(self):
        super().__init__()
        self.proven = True
        self.resume_calls = 0
        self.hold = asyncio.Event()

    async def run_task(self, context: TaskContext) -> AdapterResult:
        self.runs += 1
        await context.record_native_ids("session-test-only", "turn-initial")
        return AdapterResult("initial", "session-test-only", "turn-initial")

    async def verify_native_continuation(self, task, *, cwd):
        return self.proven and task.native_session_id == "session-test-only"

    async def continue_task(self, context: TaskContext) -> AdapterResult:
        self.resume_calls += 1
        assert context.continue_native_session_id == "session-test-only"
        await context.record_native_ids("session-test-only", "turn-resume")
        await self.hold.wait()
        return AdapterResult("continued", "session-test-only", "turn-resume")


async def settled(service, task_id):
    await wait_for_status(service, task_id, "succeeded")
    async with asyncio.timeout(5):
        while task_id in service._background:
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_signed_continuation_provenance_head_and_retry(tmp_path: Path):
    adapter = SessionFake()
    service = make_service(tmp_path, adapter=adapter)
    request, dispatch = signed_fixture(service, tmp_path)
    await service.start()
    try:
        initial = await dispatch(request(1))
        assert initial["ok"], initial
        first = initial["result"]["task_id"]
        await settled(service, first)
        for nonce, predecessor, core in [(2, "agt_unknown", "alpha"), (3, first, "beta")]:
            denied = await dispatch(request(nonce, core=core, continue_from_task_id=predecessor))
            assert denied["error"]["code"] == "CORE_TASK_NOT_FOUND", denied
        adapter.proven = False
        denied = await dispatch(request(4, continue_from_task_id=first))
        assert denied["error"]["code"] == "AGENT_SESSION_NOT_RESUMABLE", denied
        adapter.proven = True
        retry = key(int(time.time()))
        results = await asyncio.gather(
            dispatch(request(5, continue_from_task_id=first, idempotency_key=retry)),
            dispatch(request(6, continue_from_task_id=first, idempotency_key=retry)),
        )
        assert all(r["ok"] for r in results), results
        child = results[0]["result"]["task_id"]
        assert child != first and results[1]["result"]["task_id"] == child
        await wait_for_status(service, child, "running")
        denied = await dispatch(request(7, continue_from_task_id=first))
        assert denied["error"]["code"] == "AGENT_SESSION_NOT_RESUMABLE", denied
        denied = await dispatch(request(8, continue_from_task_id=child))
        assert denied["error"]["code"] == "AGENT_SESSION_NOT_RESUMABLE", denied
        adapter.hold.set()
        await settled(service, child)
        assert adapter.resume_calls == 1
        # Replay old predecessor with same key returns original child, not a new turn.
        result = await dispatch(request(9, continue_from_task_id=first, idempotency_key=retry))
        assert result["result"]["task_id"] == child
        assert "session-test-only" not in str(result)
        assert service.store.get_task(child).continue_from_task_id == first
        assert adapter.resume_calls == 1
    finally:
        adapter.hold.set()
        await service.close()


@pytest.mark.asyncio
async def test_legacy_owner_without_provenance_cannot_continue(tmp_path: Path):
    service = make_service(tmp_path, adapter=SessionFake())
    request, dispatch = signed_fixture(service, tmp_path)
    create(service.store, "agt_historical", identity=None)
    finish(service.store, "agt_historical")
    await service.start()
    try:
        denied = await dispatch(request(1, continue_from_task_id="agt_historical"))
        assert denied["error"]["code"] == "CORE_TASK_NOT_FOUND", denied
    finally:
        await service.close()
