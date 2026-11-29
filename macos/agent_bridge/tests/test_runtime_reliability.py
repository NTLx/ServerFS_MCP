from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from importlib.metadata import version as distribution_version
from pathlib import Path

import pytest

from platform_contract import WINDOWS, linux_only
from serverfs_agent_bridge.adapters.base import (
    AdapterResult,
    ReconcileResult,
    TaskContext,
)
from serverfs_agent_bridge.adapters.fake import FakeAdapter
from serverfs_agent_bridge.errors import BridgeError
from serverfs_agent_bridge.lease_identity import alias_lease_id, slot_lease_id
from serverfs_agent_bridge.leases import LeaseManager
from serverfs_agent_bridge.models import AgentMode, ReconciliationStatus, TaskStatus
from serverfs_agent_bridge.policy import PolicyRegistry, WorkdirAgentPolicy
from serverfs_agent_bridge.protocol import BridgeProtocolServer
from serverfs_agent_bridge.service import BridgeLimits, BridgeService
from serverfs_agent_bridge.store import TaskStore
from serverfs_agent_bridge.util import utc_after, utc_before

# Portable since Phase C: the reliability evidence used to depend on two Linux mechanisms —
# a flock lease and UID/mode private state — and both now have Windows twins behind the same
# seams (LockFileEx, owner SID plus an explicit DACL). The cases that remain Linux-only are
# marked individually.

REPO_LEASE_ID = alias_lease_id("repo") if WINDOWS else slot_lease_id(1)


class LargeResultAdapter(FakeAdapter):
    async def run_task(self, context: TaskContext) -> AdapterResult:
        if context.prompt.startswith("large:"):
            repeats = int(context.prompt.removeprefix("large:"))
            text = "界abc" * repeats
            return AdapterResult(
                final_response=text,
                native_session_id=f"large-session-{context.task_id}",
                native_turn_id=f"large-turn-{context.task_id}",
            )
        if context.prompt == "oversize":
            text = "x" * (8 * 1024 * 1024 + 1)
            return AdapterResult(
                final_response=text,
                native_session_id=f"large-session-{context.task_id}",
                native_turn_id=f"large-turn-{context.task_id}",
            )
        return await super().run_task(context)


class LargeEventResultAdapter(FakeAdapter):
    async def run_task(self, context: TaskContext) -> AdapterResult:
        text = '界"\\' * 4000
        await context.emit_event("agent.message", {"text": text})
        return AdapterResult(
            final_response=text,
            native_session_id=f"event-session-{context.task_id}",
            native_turn_id=f"event-turn-{context.task_id}",
        )


class CheckpointAdapter(FakeAdapter):
    def __init__(self, *, mode: str = "success") -> None:
        super().__init__()
        self.mode = mode
        self.advance = asyncio.Event()
        self.finish = asyncio.Event()
        self.first = asyncio.Event()
        self.second = asyncio.Event()

    async def run_task(self, context: TaskContext) -> AdapterResult:
        assert context.publish_checkpoint is not None
        await context.record_native_ids("private-session-checkpoint", None)
        # Existing event stream is not a checkpoint input channel.
        await context.emit_event("agent.message", {"text": "ambiguous event"})
        await context.publish_checkpoint(f"Read {context.workdir_root}/notes.txt")
        self.first.set()
        await self.advance.wait()
        await context.publish_checkpoint("password = synthetic-private")
        await context.publish_checkpoint("path /outside/private.txt")
        await context.publish_checkpoint("private-session-checkpoint")
        # Rejected candidates do not replace the first snapshot.
        await context.publish_checkpoint("第二阶段")
        self.second.set()
        if self.mode == "failed":
            raise BridgeError("AGENT_PROVIDER_ERROR", "synthetic failure")
        await self.finish.wait()
        return AdapterResult(final_response="complete:" + "界" * 1000)


async def _submit_checkpoint_task(service: BridgeService) -> str:
    submitted = await service.submit_task(
        runtime="fake",
        workdir="repo",
        path="",
        profile="review",
        prompt="checkpoint",
        correlation_id="checkpoint-run",
    )
    return submitted["task_id"]


@pytest.mark.asyncio
async def test_checkpoint_public_projection_and_final_replacement(tmp_path: Path) -> None:
    adapter = CheckpointAdapter()
    service = make_service(
        tmp_path,
        adapter=adapter,
        limits=BridgeLimits(max_final_response_bytes=128, result_preview_bytes=128),
    )
    await service.start()
    try:
        task_id = await _submit_checkpoint_task(service)
        await asyncio.wait_for(adapter.first.wait(), timeout=5)
        task = service.get_task(task_id)
        result = task["result"]
        assert task["status"] == "running" and task["final_response"] is None
        assert result["completeness"] == "partial" and result["retrievable"] is True
        first_id = result["snapshot_id"]
        first = service.read_result(task_id, max_bytes=8)
        assert first["snapshot_id"] == first_id
        page = service.read_result(
            task_id, offset_bytes=first["next_offset_bytes"], snapshot_id=first_id
        )
        text = first["text"] + page["text"]
        assert text == "Read <workdir>/notes.txt" or text == "Read <outside-workdir>"
        assert str(tmp_path) not in text
        with pytest.raises(BridgeError) as exc:
            service.read_result(task_id, offset_bytes=1)
        assert exc.value.code == "AGENT_RESULT_SNAPSHOT_REQUIRED"

        adapter.advance.set()
        await asyncio.wait_for(adapter.second.wait(), timeout=5)
        current = service.get_task(task_id)["result"]
        assert current["checkpoint_seq"] == 2
        assert current["snapshot_id"] != first_id
        with pytest.raises(BridgeError) as exc:
            service.read_result(task_id, snapshot_id=first_id)
        assert exc.value.code == "AGENT_RESULT_SNAPSHOT_STALE"
        protocol = BridgeProtocolServer(
            service=service, socket_path=tmp_path / "run" / "unused.sock"
        )
        chunk = await protocol._dispatch(
            "task.result.read", {"task_id": task_id, "snapshot_id": current["snapshot_id"]}
        )
        assert chunk["text"] == "第二阶段" and chunk["completeness"] == "partial"
        assert chunk["correlation_id"] == "checkpoint-run"
        events = [
            event["payload"]
            for event in service.read_events(task_id)["events"]
            if event["event_type"] == "task.result_checkpoint"
        ]
        assert len(events) == 2
        assert all("text" not in event for event in events)

        adapter.finish.set()
        done = await wait_for_status(service, task_id, "succeeded")
        final = done["result"]
        assert final["completeness"] == "complete"
        assert final["storage"] == "spool"
        assert final["snapshot_id"] != current["snapshot_id"]
        with pytest.raises(BridgeError) as exc:
            service.read_result(task_id, snapshot_id=current["snapshot_id"])
        assert exc.value.code == "AGENT_RESULT_SNAPSHOT_STALE"
        bound = service.read_result(task_id, snapshot_id=final["snapshot_id"], max_bytes=15)
        legacy = service.read_result(task_id, max_bytes=15)
        assert bound == legacy and bound["completeness"] == "complete"
        assert bound["snapshot_id"] == final["snapshot_id"]
        # Same-size tampering must never be returned under a committed identity.
        path = service.result_spool.results_dir / f"{task_id}.txt"
        data = path.read_bytes()
        path.write_bytes(b"x" + data[1:])
        with pytest.raises(BridgeError) as exc:
            service.read_result(task_id, snapshot_id=final["snapshot_id"])
        assert exc.value.code == "AGENT_RESULT_STORAGE_ERROR"
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["timeout", "failed", "cancel"])
async def test_checkpoint_retained_after_terminal_and_reopen(tmp_path: Path, mode: str) -> None:
    adapter = CheckpointAdapter(mode=mode)
    service = make_service(
        tmp_path,
        adapter=adapter,
        limits=BridgeLimits(task_timeout_seconds=2 if mode == "timeout" else 60),
    )
    await service.start()
    try:
        task_id = await _submit_checkpoint_task(service)
        await asyncio.wait_for(adapter.first.wait(), timeout=5)
        adapter.advance.set()
        await asyncio.wait_for(adapter.second.wait(), timeout=5)
        snapshot = service.get_task(task_id)["result"]["snapshot_id"]
        if mode == "cancel":
            await service.cancel_task(task_id)
        state = await wait_for_status(
            service,
            task_id,
            {"timeout": "interrupted", "failed": "failed", "cancel": "cancelled"}[mode],
        )
        assert state["result"]["completeness"] == "partial"
        assert state["final_response"] is None
        if mode == "timeout":
            assert state["error_code"] == "AGENT_TASK_TIMED_OUT"
        assert service.read_result(task_id, snapshot_id=snapshot)["text"] == "第二阶段"
    finally:
        await service.close()
    reopened = make_service(tmp_path)
    await reopened.start()
    try:
        assert reopened.get_task(task_id)["result"]["snapshot_id"] == snapshot
        assert reopened.read_result(task_id, snapshot_id=snapshot)["text"] == "第二阶段"
    finally:
        await reopened.close()


@pytest.mark.asyncio
async def test_signed_snapshot_read_requires_owned_task_and_current_grant(tmp_path: Path) -> None:
    import time

    from serverfs_agent_bridge.core_grants import (
        CoreGrant,
        CoreGrantVerifier,
        core_workdir_policy_digest,
        sign_core_request,
    )

    service = make_service(tmp_path)
    policy = service.policies.get("repo")
    digest = core_workdir_policy_digest(policy)
    secret_a, secret_b = bytes(range(32)), bytes(range(32, 64))
    methods = frozenset({"task.get", "task.result.read"})
    verifier = CoreGrantVerifier(
        "bridge-test",
        (
            CoreGrant("alpha", "key-a", secret_a, (("repo", digest),), methods),
            CoreGrant("beta", "key-b", secret_b, (("repo", digest),), methods),
        ),
        nonce_claim=service.store.claim_core_nonce,
    )
    server = BridgeProtocolServer(
        service=service,
        socket_path=tmp_path / "unused.sock",
        v2_only=True,
        core_grant_verifier=verifier,
    )
    task_id = "agt_owned_checkpoint"
    service.store.create_task(
        task_id=task_id,
        runtime="fake",
        workdir_alias="repo",
        workdir_slot=1,
        relative_cwd="",
        profile="review",
        continue_from_task_id=None,
        owner_core_id="alpha",
    )
    service.store.transition_task(task_id, TaskStatus.STARTING)
    service.store.transition_task(task_id, TaskStatus.RUNNING)
    snapshot = service.store.save_result_checkpoint(task_id, "owned checkpoint", max_bytes=100)
    assert snapshot is not None

    async def call(
        nonce: int,
        *,
        owner: bool,
        target: str = task_id,
        snapshot_id: str = snapshot.snapshot_id,
        revision: str = digest,
        method: str = "task.result.read",
    ):
        params = {"workdir": "repo", "task_id": target}
        if method == "task.result.read":
            params["snapshot_id"] = snapshot_id
        unsigned = {
            "protocol_version": 2,
            "bridge_id": "bridge-test",
            "core_id": "alpha" if owner else "beta",
            "key_id": "key-a" if owner else "key-b",
            "request_id": f"request-{nonce}",
            "method": method,
            "params": params,
            "policy_revision": revision,
            "issued_at": int(time.time()),
            "nonce": f"{nonce:032x}",
        }
        request = {
            **unsigned,
            "signature": sign_core_request(unsigned, secret_a if owner else secret_b),
        }
        return await server._dispatch_raw(json.dumps(request).encode() + b"\n")

    try:
        allowed = await call(1, owner=True)
        assert allowed["ok"] is True
        assert allowed["result"]["text"] == "owned checkpoint"
        assert allowed["result"]["snapshot_id"] == snapshot.snapshot_id
        denied = await call(2, owner=False)
        unknown = await call(3, owner=False, target="agt_unknown")
        assert denied["error"] == unknown["error"]
        assert denied["error"]["code"] == "CORE_TASK_NOT_FOUND"
        assert (await call(4, owner=False, method="task.get"))["error"] == denied["error"]
        assert (await call(5, owner=True, revision="0" * 64))["error"][
            "code"
        ] == "CORE_NOT_AUTHORIZED"
        assert (await call(6, owner=True, snapshot_id="res_stale"))["error"][
            "code"
        ] == "AGENT_RESULT_SNAPSHOT_STALE"
        assert (await call(1, owner=True))["error"]["code"] == "CORE_NOT_AUTHORIZED"
    finally:
        await service.close()


class UnknownRecoveryAdapter(FakeAdapter):
    async def run_task(self, context: TaskContext) -> AdapterResult:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def cancel(self, task_id: str) -> None:
        return None

    async def reconcile_task(self, task) -> ReconcileResult:
        return ReconcileResult(
            status=ReconciliationStatus.UNKNOWN,
            provider_active=None,
            detail="provider stop cannot be proven",
        )


class InactiveRecoveryAdapter(FakeAdapter):
    async def reconcile_task(self, task) -> ReconcileResult:
        return ReconcileResult(
            status=ReconciliationStatus.NOT_RECOVERABLE,
            provider_active=False,
            detail="provider is no longer active",
        )


class CountingFakeAdapter(FakeAdapter):
    def __init__(self) -> None:
        super().__init__()
        self.runs = 0

    async def run_task(self, context: TaskContext) -> AdapterResult:
        self.runs += 1
        return await super().run_task(context)

    async def reconcile_task(self, task) -> ReconcileResult:
        return ReconcileResult(
            status=ReconciliationStatus.UNKNOWN,
            provider_active=None,
            detail="provider stop cannot be proven after restart",
        )


def make_service(
    tmp_path: Path,
    *,
    adapter: FakeAdapter | None = None,
    limits: BridgeLimits | None = None,
) -> BridgeService:
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    # Each platform keys the lease the way its own deployment does (§5.3), and the artifacts are
    # pre-created for exactly that key.
    policy = WorkdirAgentPolicy(
        slot=None if WINDOWS else 1,
        alias="repo",
        host_path=repo,
        mode=AgentMode.WORKSPACE_WRITE,
        runtimes=frozenset({"fake"}),
        read_only=False,
    )
    return BridgeService(
        store=TaskStore(tmp_path / "state"),
        policies=PolicyRegistry([policy]),
        adapters={"fake": adapter or FakeAdapter()},
        lease_manager=LeaseManager(tmp_path / "locks", lease_ids=[policy.lease_id]),
        limits=limits,
    )


async def wait_for_status(service: BridgeService, task_id: str, *statuses: str) -> dict:
    for _ in range(700):
        task = service.get_task(task_id)
        if task["status"] in statuses:
            return task
        await asyncio.sleep(0.01)
    raise AssertionError(f"task did not reach {statuses}: {service.get_task(task_id)}")


@pytest.mark.asyncio
async def test_correlation_event_envelope_and_manifest_hash(tmp_path: Path) -> None:
    service = make_service(tmp_path)
    await service.start()
    correlation_id = "batch-α-42"
    submitted = await service.submit_task(
        runtime="fake",
        workdir="repo",
        path="",
        profile="review",
        prompt="complete:hello",
        correlation_id=correlation_id,
    )
    assert submitted["correlation_id"] == correlation_id

    task = await wait_for_status(service, submitted["task_id"], "succeeded")
    assert task["correlation_id"] == correlation_id
    assert task["manifest"]["schema_version"] == 2
    assert task["manifest"]["model"] == {"requested": None}
    assert task["manifest"]["bridge_version"] == distribution_version("serverfs-agent-bridge")
    assert task["manifest"]["protocol_version"] == 1
    assert task["manifest"]["correlation_id"] == correlation_id
    assert task["manifest"]["runtime"]["name"] == "fake"
    assert task["manifest"]["workspace"]["alias"] == "repo"
    assert "host_path" not in json.dumps(task["manifest"])

    canonical = json.dumps(
        task["manifest"],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    assert task["manifest_sha256"] == hashlib.sha256(canonical.encode()).hexdigest()

    event_page = service.read_events(submitted["task_id"])
    assert event_page["correlation_id"] == correlation_id
    events = event_page["events"]
    assert events
    assert all(event["schema_version"] == 1 for event in events)
    assert all(event["correlation_id"] == correlation_id for event in events)

    with pytest.raises(BridgeError) as too_large:
        await service.submit_task(
            runtime="fake",
            workdir="repo",
            path="",
            profile="review",
            prompt="complete:no",
            correlation_id="界" * 86,
        )
    assert too_large.value.code == "INVALID_REQUEST"

    with pytest.raises(BridgeError) as control:
        await service.submit_task(
            runtime="fake",
            workdir="repo",
            path="",
            profile="review",
            prompt="complete:no",
            correlation_id="bad\nvalue",
        )
    assert control.value.code == "INVALID_REQUEST"
    await service.close()


@pytest.mark.asyncio
async def test_large_result_spool_exact_utf8_retrieval_and_protocol_dispatch(
    tmp_path: Path,
) -> None:
    service = make_service(tmp_path, adapter=LargeResultAdapter())
    await service.start()
    submitted = await service.submit_task(
        runtime="fake",
        workdir="repo",
        path="",
        profile="review",
        prompt="large:50000",
        correlation_id="result-run-1",
    )
    task = await wait_for_status(service, submitted["task_id"], "succeeded")
    expected = ("界abc" * 50000).encode("utf-8")
    assert len(expected) > service.limits.max_final_response_bytes
    assert task["final_response_truncated"] is True
    assert task["result"] == {
        "storage": "spool",
        "size_bytes": len(expected),
        "sha256": hashlib.sha256(expected).hexdigest(),
        "retrievable": True,
        "completeness": "complete",
        "snapshot_id": task["result"]["snapshot_id"],
    }
    assert task["result"]["snapshot_id"].startswith("res_final_")
    assert len(task["final_response"].encode("utf-8")) <= service.limits.result_preview_bytes

    reconstructed = bytearray()
    offset = 0
    while True:
        chunk = service.read_result(
            submitted["task_id"],
            offset_bytes=offset,
            max_bytes=65_535,
        )
        reconstructed.extend(str(chunk["text"]).encode("utf-8"))
        assert chunk["correlation_id"] == "result-run-1"
        assert chunk["offset_bytes"] == offset
        offset = int(chunk["next_offset_bytes"])
        if chunk["eof"]:
            break
    assert bytes(reconstructed) == expected

    protocol = BridgeProtocolServer(
        service=service,
        socket_path=tmp_path / "run" / "unused.sock",
    )
    final_chunk = await protocol._dispatch(
        "task.result.read",
        {
            "task_id": submitted["task_id"],
            "offset_bytes": 0,
            "max_bytes": 7,
        },
    )
    assert final_chunk["correlation_id"] == "result-run-1"
    assert final_chunk["next_offset_bytes"] <= 7
    assert final_chunk["text"].encode("utf-8") == expected[: final_chunk["next_offset_bytes"]]
    await service.close()


@pytest.mark.asyncio
async def test_large_agent_message_event_is_bounded_without_truncating_spooled_result(
    tmp_path: Path,
) -> None:
    limits = BridgeLimits(
        max_final_response_bytes=1024,
        result_preview_bytes=1024,
        max_event_bytes=2048,
    )
    service = make_service(tmp_path, adapter=LargeEventResultAdapter(), limits=limits)
    await service.start()
    submitted = await service.submit_task(
        runtime="fake",
        workdir="repo",
        path="",
        profile="review",
        prompt="large-event",
    )
    task = await wait_for_status(service, submitted["task_id"], "succeeded")
    expected = ('界"\\' * 4000).encode("utf-8")
    assert task["result"]["storage"] == "spool"
    assert task["result"]["size_bytes"] == len(expected)
    assert task["result"]["sha256"] == hashlib.sha256(expected).hexdigest()

    message_events = [
        event
        for event in service.read_events(submitted["task_id"])["events"]
        if event["event_type"] == "agent.message"
    ]
    assert len(message_events) == 1
    payload = message_events[0]["payload"]
    assert payload["truncated"] is True
    assert payload["size_bytes"] == len(expected)
    assert payload["sha256"] == hashlib.sha256(expected).hexdigest()
    assert len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) <= limits.max_event_bytes

    chunk = service.read_result(submitted["task_id"], offset_bytes=0, max_bytes=65_536)
    assert chunk["text"].encode("utf-8") == expected
    assert chunk["eof"] is True
    await service.close()


@pytest.mark.asyncio
async def test_result_above_spool_limit_fails(tmp_path: Path) -> None:
    service = make_service(tmp_path, adapter=LargeResultAdapter())
    await service.start()
    submitted = await service.submit_task(
        runtime="fake",
        workdir="repo",
        path="",
        profile="review",
        prompt="oversize",
    )
    task = await wait_for_status(service, submitted["task_id"], "failed")
    assert task["error_code"] == "AGENT_RESULT_TOO_LARGE"
    await service.close()


@pytest.mark.asyncio
async def test_task_timeout_stales_interaction_and_rejects_late_response(tmp_path: Path) -> None:
    service = make_service(
        tmp_path,
        limits=BridgeLimits(task_timeout_seconds=1),
    )
    await service.start()
    submitted = await service.submit_task(
        runtime="fake",
        workdir="repo",
        path="",
        profile="review",
        prompt="approval:echo timeout",
    )
    waiting = await wait_for_status(
        service,
        submitted["task_id"],
        "waiting_for_approval",
    )
    request = waiting["pending_request"]
    assert request["expires_at"] == waiting["deadline_at"]

    timed_out = await wait_for_status(service, submitted["task_id"], "interrupted")
    assert timed_out["error_code"] == "AGENT_TASK_TIMED_OUT"
    assert service.store.get_request(request["request_id"]).status == "stale"

    with pytest.raises(BridgeError) as late:
        await service.respond_approval(
            task_id=submitted["task_id"],
            request_id=request["request_id"],
            decision="approve_once",
        )
    assert late.value.code == "REQUEST_STALE"
    await service.close()


@pytest.mark.asyncio
async def test_timeout_keeps_recovery_guard_when_provider_stop_is_unproven(
    tmp_path: Path,
) -> None:
    service = make_service(
        tmp_path,
        adapter=UnknownRecoveryAdapter(),
        limits=BridgeLimits(task_timeout_seconds=1),
    )
    await service.start()
    submitted = await service.submit_task(
        runtime="fake",
        workdir="repo",
        path="",
        profile="workspace-write",
        prompt="never-finish",
    )

    timed_out = await wait_for_status(service, submitted["task_id"], "interrupted")
    assert timed_out["error_code"] == "AGENT_TASK_TIMED_OUT"
    guard = service.guard_manager.read(REPO_LEASE_ID)
    assert guard is not None
    assert guard.payload["task_id"] == submitted["task_id"]

    lease = service.lease_manager.acquire_exclusive(REPO_LEASE_ID)
    lease.release()

    with pytest.raises(BridgeError) as blocked:
        await service.submit_task(
            runtime="fake",
            workdir="repo",
            path="",
            profile="workspace-write",
            prompt="must-not-start",
        )
    assert blocked.value.code == "WORKDIR_RECOVERY_REQUIRED"
    await service.close()


@pytest.mark.asyncio
async def test_interaction_timeout_keeps_guard_when_provider_stop_is_unproven(
    tmp_path: Path,
) -> None:
    class UnknownApprovalAdapter(UnknownRecoveryAdapter):
        async def run_task(self, context: TaskContext) -> AdapterResult:
            return await FakeAdapter.run_task(self, context)

    service = make_service(
        tmp_path,
        adapter=UnknownApprovalAdapter(),
        limits=BridgeLimits(task_timeout_seconds=30, interaction_timeout_seconds=1),
    )
    await service.start()
    submitted = await service.submit_task(
        runtime="fake",
        workdir="repo",
        path="",
        profile="workspace-write",
        prompt="approval:never-answered",
    )

    interrupted = await wait_for_status(service, submitted["task_id"], "interrupted")
    assert interrupted["error_code"] == "AGENT_INTERACTION_TIMED_OUT"

    for _ in range(200):
        try:
            lease = service.lease_manager.acquire_exclusive(REPO_LEASE_ID)
        except BridgeError as exc:
            assert exc.code == "WORKDIR_BUSY"
            await asyncio.sleep(0.01)
            continue
        lease.release()
        break
    else:
        raise AssertionError("writer lease was not released")

    guard = service.guard_manager.read(REPO_LEASE_ID)
    assert guard is not None
    assert guard.payload["task_id"] == submitted["task_id"]
    with pytest.raises(BridgeError) as blocked:
        await service.submit_task(
            runtime="fake",
            workdir="repo",
            path="",
            profile="workspace-write",
            prompt="must-not-start",
        )
    assert blocked.value.code == "WORKDIR_RECOVERY_REQUIRED"
    await service.close()


@pytest.mark.asyncio
async def test_lazy_guard_reconciliation_terminalizes_inactive_running_task(
    tmp_path: Path,
) -> None:
    service = make_service(tmp_path, adapter=InactiveRecoveryAdapter())
    await service.start()
    task_id = "agt_inactive_running"
    service.store.create_task(
        task_id=task_id,
        runtime="fake",
        workdir_alias="repo",
        workdir_slot=1,
        relative_cwd="",
        profile="workspace-write",
        continue_from_task_id=None,
        deadline_at=utc_after(60),
    )
    service.store.transition_task(task_id, TaskStatus.STARTING)
    service.store.transition_task(task_id, TaskStatus.RUNNING)
    service.guard_manager.create(
        lease_id=REPO_LEASE_ID,
        task_id=task_id,
        runtime="fake",
        workdir_alias="repo",
        correlation_id=None,
    )

    result = await service._reconcile_guard(REPO_LEASE_ID)

    assert result is not None
    assert result.provider_active is False
    task = service.get_task(task_id)
    assert task["status"] == "interrupted"
    assert task["error_code"] == "AGENT_PROVIDER_INACTIVE"
    assert service.guard_manager.read(REPO_LEASE_ID) is None
    events = service.read_events(task_id)["events"]
    assert any(
        event["event_type"] == "task.interrupted"
        and event["payload"]["error_code"] == "AGENT_PROVIDER_INACTIVE"
        for event in events
    )
    await service.close()


@pytest.mark.asyncio
async def test_lazy_guard_reconciliation_stales_pending_request_when_provider_inactive(
    tmp_path: Path,
) -> None:
    service = make_service(tmp_path, adapter=InactiveRecoveryAdapter())
    await service.start()
    task_id = "agt_inactive_waiting"
    request_id = "req_inactive_waiting"
    service.store.create_task(
        task_id=task_id,
        runtime="fake",
        workdir_alias="repo",
        workdir_slot=1,
        relative_cwd="",
        profile="workspace-write",
        continue_from_task_id=None,
        deadline_at=utc_after(60),
    )
    service.store.transition_task(task_id, TaskStatus.STARTING)
    service.store.transition_task(task_id, TaskStatus.RUNNING)
    service.store.create_pending_request(
        task_id=task_id,
        request_id=request_id,
        kind="approval",
        payload={"command_display": "noop"},
        waiting_status=TaskStatus.WAITING_FOR_APPROVAL,
        expires_at=utc_after(60),
    )
    service.guard_manager.create(
        lease_id=REPO_LEASE_ID,
        task_id=task_id,
        runtime="fake",
        workdir_alias="repo",
        correlation_id=None,
    )

    result = await service._reconcile_guard(REPO_LEASE_ID)

    assert result is not None
    assert result.provider_active is False
    task = service.get_task(task_id)
    assert task["status"] == "interrupted"
    assert task["pending_request_id"] is None
    assert task["error_code"] == "AGENT_PROVIDER_INACTIVE"
    assert service.store.get_request(request_id).status == "stale"
    assert service.guard_manager.read(REPO_LEASE_ID) is None
    await service.close()


@pytest.mark.asyncio
async def test_provider_failure_clears_guard_when_reconciliation_proves_stopped(
    tmp_path: Path,
) -> None:
    class FailingFakeAdapter(FakeAdapter):
        async def run_task(self, context: TaskContext) -> AdapterResult:
            raise RuntimeError("provider failed")

    service = make_service(tmp_path, adapter=FailingFakeAdapter())
    await service.start()
    submitted = await service.submit_task(
        runtime="fake",
        workdir="repo",
        path="",
        profile="workspace-write",
        prompt="fail",
    )
    failed = await wait_for_status(service, submitted["task_id"], "failed")
    assert failed["error_code"] == "AGENT_PROVIDER_ERROR"
    assert service.guard_manager.read(REPO_LEASE_ID) is None
    await service.close()


@pytest.mark.asyncio
async def test_retention_gc_deletes_task_events_requests_and_spooled_result(tmp_path: Path) -> None:
    service = make_service(
        tmp_path,
        adapter=LargeResultAdapter(),
        limits=BridgeLimits(retention_seconds=1),
    )
    await service.start()
    submitted = await service.submit_task(
        runtime="fake",
        workdir="repo",
        path="",
        profile="review",
        prompt="large:50000",
    )
    await wait_for_status(service, submitted["task_id"], "succeeded")
    spool_path = service.result_spool.results_dir / f"{submitted['task_id']}.txt"
    assert spool_path.is_file()
    assert service.store.count_events(submitted["task_id"]) > 0

    with service.store._connect() as con:
        con.execute(
            "UPDATE tasks SET completed_at = ? WHERE task_id = ?",
            (utc_before(2), submitted["task_id"]),
        )
    assert service._gc_retained() == 1
    assert not spool_path.exists()
    with pytest.raises(BridgeError) as missing:
        service.store.get_task(submitted["task_id"])
    assert missing.value.code == "AGENT_TASK_NOT_FOUND"
    await service.close()


@pytest.mark.asyncio
async def test_restart_reconciliation_never_blindly_reruns_and_keeps_unknown_guard(
    tmp_path: Path,
) -> None:
    adapter = CountingFakeAdapter()
    service = make_service(tmp_path, adapter=adapter)
    task_id = "agt_recovery"
    service.store.create_task(
        task_id=task_id,
        runtime="fake",
        workdir_alias="repo",
        workdir_slot=1,
        relative_cwd="",
        profile="workspace-write",
        continue_from_task_id=None,
        deadline_at=utc_after(60),
        correlation_id="recover-1",
        manifest_json="{}",
        manifest_sha256=hashlib.sha256(b"{}").hexdigest(),
    )
    service.store.transition_task(task_id, TaskStatus.STARTING)
    service.store.transition_task(task_id, TaskStatus.RUNNING)
    service.guard_manager.create(
        lease_id=REPO_LEASE_ID,
        task_id=task_id,
        runtime="fake",
        workdir_alias="repo",
        correlation_id="recover-1",
    )

    assert await service.start() == 1
    task = service.get_task(task_id)
    assert task["status"] == "interrupted"
    assert task["error_code"] == "BRIDGE_RESTARTED"
    assert adapter.runs == 0
    assert service.guard_manager.read(REPO_LEASE_ID) is not None

    events = service.read_events(task_id)["events"]
    types = [event["event_type"] for event in events]
    assert "runtime.reconcile_started" in types
    assert "runtime.reconcile_finished" in types
    assert "task.reconciled" in types
    await service.close()


@linux_only(
    "the fixture pre-creates a 0700 state directory; Windows private state must create its own "
    "tree, because %TEMP% inheritance carries foreign grants the Bridge refuses to repair (§25)"
)
def test_v06_sqlite_schema_migrates_additively_without_fabricating_evidence(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    db_path = state_dir / "state.sqlite3"
    con = sqlite3.connect(db_path)
    try:
        con.executescript(
            """
            CREATE TABLE tasks (
                task_id TEXT PRIMARY KEY,
                runtime TEXT NOT NULL,
                workdir_alias TEXT NOT NULL,
                workdir_slot INTEGER NOT NULL,
                relative_cwd TEXT NOT NULL,
                profile TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                started_at TEXT,
                updated_at TEXT NOT NULL,
                completed_at TEXT,
                continue_from_task_id TEXT,
                native_session_id TEXT,
                native_turn_id TEXT,
                final_response TEXT,
                error_code TEXT,
                error_message TEXT,
                pending_request_id TEXT,
                event_count INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
                event_type TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE pending_requests (
                request_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
                kind TEXT NOT NULL,
                status TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                resolved_at TEXT,
                resolution_json TEXT
            );
            """
        )
        con.execute(
            """
            INSERT INTO tasks (
                task_id, runtime, workdir_alias, workdir_slot, relative_cwd,
                profile, status, created_at, updated_at, completed_at,
                final_response, event_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "agt_legacy",
                "fake",
                "repo",
                1,
                "",
                "review",
                "succeeded",
                "2026-09-22T00:00:00Z",
                "2026-09-22T00:00:01Z",
                "2026-09-22T00:00:01Z",
                "legacy-result",
                0,
            ),
        )
        con.commit()
    finally:
        con.close()

    store = TaskStore(state_dir)
    task = store.get_task("agt_legacy")

    assert task.deadline_at is None
    assert task.correlation_id is None
    assert task.manifest is None
    assert task.manifest_sha256 is None
    assert task.result_storage == "inline"
    assert task.result_size_bytes is None
    assert task.result_sha256 is None

    with store._connect() as migrated:
        task_columns = {row[1] for row in migrated.execute("PRAGMA table_info(tasks)").fetchall()}
        request_columns = {
            row[1] for row in migrated.execute("PRAGMA table_info(pending_requests)").fetchall()
        }
    assert {
        "deadline_at",
        "correlation_id",
        "result_storage",
        "result_size_bytes",
        "result_sha256",
        "manifest_json",
        "manifest_sha256",
    } <= task_columns
    assert "expires_at" in request_columns
