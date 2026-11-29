"""Native scope, signed retry admission and no-repeat dispatch tests."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from serverfs_agent_bridge import store as store_module
from serverfs_agent_bridge.adapters.base import AdapterResult, TaskContext
from serverfs_agent_bridge.adapters.fake import FakeAdapter
from serverfs_agent_bridge.core_grants import (
    CoreGrant,
    CoreGrantVerifier,
    core_workdir_policy_digest,
    sign_core_request,
)
from serverfs_agent_bridge.errors import BridgeError
from serverfs_agent_bridge.models import AgentMode, TaskStatus
from serverfs_agent_bridge.native_directory_identity import directory_identity
from serverfs_agent_bridge.policy import PolicyRegistry
from serverfs_agent_bridge.protocol import BridgeProtocolServer
from serverfs_agent_bridge.store import TaskStore
from serverfs_agent_bridge.submission_identity import measure_execution_identity
from test_core_retry_store import create, key, lookup
from test_runtime_reliability import make_service, wait_for_status


class VerifiedFake(FakeAdapter):
    """Test-only verified identity. No production adapter claims this capability."""

    def __init__(self):
        super().__init__()
        self.digest = hashlib.sha256(b"verified synthetic account").hexdigest()
        self.runs = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    def verified_submission_context_digest(self) -> str | None:
        return self.digest

    async def run_task(self, context: TaskContext) -> AdapterResult:
        self.runs += 1
        self.started.set()
        await self.release.wait()
        return AdapterResult(final_response="finished")


def test_native_scope_detects_root_and_cwd_replacement(tmp_path: Path):
    service = make_service(tmp_path)
    policy = service.policies.get("repo")
    root = policy.host_path
    cwd = root / "child"
    cwd.mkdir()
    revision = core_workdir_policy_digest(policy)

    def measure():
        return measure_execution_identity(
            policy=policy,
            cwd=cwd,
            relative_cwd="child",
            runtime="fake",
            profile="review",
            provider_digest="a" * 64,
            policy_revision=revision,
        )

    native = directory_identity(root)
    initial = measure()
    (cwd / "ordinary.txt").write_text("content", encoding="utf-8")
    assert directory_identity(root) == native
    assert measure() == initial
    cwd.rename(root / "child-old")
    cwd.mkdir()
    changed_cwd = measure()
    assert changed_cwd.root_digest == initial.root_digest
    assert changed_cwd.execution_digest != initial.execution_digest
    root.rename(root.with_name("repo-old"))
    root.mkdir()
    cwd.mkdir()
    changed_root = measure()
    assert changed_root.root_digest != initial.root_digest
    assert changed_root.execution_digest != changed_cwd.execution_digest
    with pytest.raises(BridgeError) as exc:
        directory_identity(root / "missing")
    assert exc.value.code == "CORE_NOT_AUTHORIZED"
    assert str(root) not in exc.value.message


def test_retry_expiry_survives_clock_rollback_and_reopen(tmp_path: Path, monkeypatch):
    now = int(time.time())
    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(store_module, "time", clock)
    store = TaskStore(tmp_path / "state")
    retry = key(now, 30)
    create(store, "agt_retained", retry=retry)
    store.transition_task("agt_retained", TaskStatus.STARTING)
    store.transition_task("agt_retained", TaskStatus.RUNNING)
    store.transition_task("agt_retained", TaskStatus.SUCCEEDED, final_response="done")
    clock.time = lambda: now + 31
    assert store.delete_tasks(["agt_retained"]) == 1
    clock.time = lambda: now - 5
    reopened = TaskStore(tmp_path / "state")
    for action in (
        lambda: lookup(reopened, retry),
        lambda: create(reopened, "agt_revived", retry=retry),
    ):
        with pytest.raises(BridgeError) as exc:
            action()
        assert exc.value.code == "AGENT_IDEMPOTENCY_EXPIRED"
    # Even a refused expired lookup (without a retained row) persists the observation.
    other = key(now, 60)
    clock.time = lambda: now + 61
    with pytest.raises(BridgeError) as exc:
        lookup(reopened, other)
    assert exc.value.code == "AGENT_IDEMPOTENCY_EXPIRED"
    clock.time = lambda: now
    with pytest.raises(BridgeError) as exc:
        create(TaskStore(tmp_path / "state"), "agt_expired", retry=other)
    assert exc.value.code == "AGENT_IDEMPOTENCY_EXPIRED"


def signed_fixture(service, tmp_path, *, include_verifier=False):
    policy = service.policies.get("repo")
    revision = core_workdir_policy_digest(policy)
    secret_a, secret_b = bytes(range(32)), bytes(range(32, 64))
    methods = frozenset(
        {
            "task.submit",
            "task.get",
            "task.list",
            "task.events",
            "task.result.read",
            "task.cancel",
            "runtime.list",
            "bridge.ping",
            "repo.inspect",
        }
    )
    verifier = CoreGrantVerifier(
        "bridge-test",
        (
            CoreGrant("alpha", "key-a", secret_a, (("repo", revision),), methods),
            CoreGrant("beta", "key-b", secret_b, (("repo", revision),), methods),
        ),
        nonce_claim=service.store.claim_core_nonce,
    )
    server = BridgeProtocolServer(
        service=service,
        socket_path=tmp_path / "unused.sock",
        v2_only=True,
        core_grant_verifier=verifier,
    )

    def request(nonce, *, core="alpha", method="task.submit", **params):
        unsigned = {
            "protocol_version": 2,
            "bridge_id": "bridge-test",
            "core_id": core,
            "key_id": "key-a" if core == "alpha" else "key-b",
            "request_id": f"req-{nonce}",
            "method": method,
            "params": {
                "workdir": "repo",
                **(
                    {"runtime": "fake", "path": "", "profile": "review", "prompt": "synthetic"}
                    if method == "task.submit"
                    else {}
                ),
                **params,
            },
            "policy_revision": revision,
            "issued_at": int(time.time()),
            "nonce": f"{nonce:032x}",
        }
        return {
            **unsigned,
            "signature": sign_core_request(unsigned, secret_a if core == "alpha" else secret_b),
        }

    async def dispatch(request_data):
        return await server._dispatch_raw(json.dumps(request_data).encode() + b"\n")

    return (request, dispatch, verifier) if include_verifier else (request, dispatch)


@pytest.mark.asyncio
async def test_signed_retry_once_conflict_fresh_nonce_and_peer_scope(tmp_path: Path):
    adapter = VerifiedFake()
    service = make_service(tmp_path, adapter=adapter)
    request, dispatch = signed_fixture(service, tmp_path)
    await service.start()
    try:
        retry = key(int(time.time()), 60)
        first = request(1, idempotency_key=retry)
        responses = await asyncio.gather(
            dispatch(first),
            dispatch(request(2, idempotency_key=retry)),
            dispatch(request(3, idempotency_key=retry)),
        )
        assert all(response["ok"] for response in responses), responses
        task_id = responses[0]["result"]["task_id"]
        assert {response["result"]["task_id"] for response in responses} == {task_id}
        await asyncio.wait_for(adapter.started.wait(), timeout=5)
        assert adapter.runs == 1
        assert (await dispatch(first))["error"]["code"] == "CORE_NOT_AUTHORIZED"
        changed = await dispatch(request(4, idempotency_key=retry, prompt="different"))
        assert changed["error"]["code"] == "AGENT_IDEMPOTENCY_CONFLICT"
        adapter.digest = "b" * 64
        changed = await dispatch(request(5, idempotency_key=retry))
        assert changed["error"]["code"] == "AGENT_IDEMPOTENCY_CONFLICT"
        adapter.digest = hashlib.sha256(b"verified synthetic account").hexdigest()
        # An existing unexpired claim survives shortened retention.
        service.limits = replace(service.limits, retention_seconds=1)
        assert (await dispatch(request(6, idempotency_key=retry)))["result"]["task_id"] == task_id
        too_far = await dispatch(request(7, idempotency_key=key(int(time.time()), 120)))
        assert too_far["error"]["code"] == "INVALID_REQUEST"
        service.limits = replace(service.limits, retention_seconds=120)
        peer = await dispatch(request(8, core="beta", idempotency_key=retry))
        assert peer["ok"] and peer["result"]["task_id"] != task_id
        adapter.release.set()
        await wait_for_status(service, task_id, "succeeded")
        await wait_for_status(service, peer["result"]["task_id"], "succeeded")
        assert adapter.runs == 2
        assert (await dispatch(request(9, idempotency_key=retry)))["result"][
            "status"
        ] == "succeeded"
        assert adapter.runs == 2
        with service.store._connect() as con:
            assert con.execute("SELECT COUNT(*) FROM core_task_execution").fetchone()[0] == 2
            assert (
                con.execute(
                    "SELECT COUNT(*) FROM tasks WHERE idempotency_key IS NOT NULL"
                ).fetchone()[0]
                == 0
            )
        # Simulate a new Bridge instance with same private store and verified provider context.
        await service.close()
        reopened_adapter = VerifiedFake()
        reopened = make_service(tmp_path, adapter=reopened_adapter)
        new_request, new_dispatch = signed_fixture(reopened, tmp_path)
        await reopened.start()
        try:
            restored = await new_dispatch(new_request(10, idempotency_key=retry))
            assert restored["ok"] and restored["result"]["task_id"] == task_id
            assert reopened_adapter.runs == 0
        finally:
            await reopened.close()
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_signed_retry_unsupported_provider_and_stale_policy(tmp_path: Path):
    service = make_service(tmp_path)
    request, dispatch = signed_fixture(service, tmp_path)
    await service.start()
    try:
        retry = key(int(time.time()), 60)
        rejected = await dispatch(request(1, idempotency_key=retry))
        assert rejected["error"]["code"] == "CORE_NOT_AUTHORIZED"
        valid_legacy = await dispatch(request(2))
        assert valid_legacy["ok"]
        await wait_for_status(service, valid_legacy["result"]["task_id"], "succeeded")
        # Change current policy after the grant was issued, but keep the signed grant.
        policy = service.policies.get("repo")
        service.policies = PolicyRegistry([replace(policy, read_only=True, mode=AgentMode.REVIEW)])
        rejected = await dispatch(request(3, idempotency_key=retry))
        assert rejected["error"]["code"] == "CORE_NOT_AUTHORIZED"
        with service.store._connect() as con:
            assert con.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1
            assert con.execute("SELECT COUNT(*) FROM core_task_execution").fetchone()[0] == 0
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_signed_retry_refuses_scope_change_during_probe(tmp_path: Path):
    class ReplacingAdapter(VerifiedFake):
        async def probe(self):
            cwd.rename(cwd.with_name("child-old"))
            cwd.mkdir()
            return await super().probe()

    adapter = ReplacingAdapter()
    service = make_service(tmp_path, adapter=adapter)
    cwd = service.policies.get("repo").host_path / "child"
    cwd.mkdir()
    request, dispatch = signed_fixture(service, tmp_path)
    await service.start()
    try:
        response = await dispatch(request(1, path="child", idempotency_key=key(int(time.time()))))
        assert response["error"]["code"] == "CORE_NOT_AUTHORIZED"
        assert adapter.runs == 0
        with service.store._connect() as con:
            assert con.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["retry", "keyed-probe", "unkeyed-probe", "writer-guard"])
@pytest.mark.parametrize("change", ["rotate", "revoke", "readd", "remove-method", "refresh"])
async def test_signed_submission_rechecks_grant_after_await(tmp_path, monkeypatch, stage, change):
    """Revocation before durable admission/retry lookup must not authorize a task."""
    adapter = VerifiedFake()
    service = make_service(tmp_path, adapter=adapter)
    request, dispatch, verifier = signed_fixture(service, tmp_path, include_verifier=True)
    await service.start()
    try:
        retry = key(int(time.time()), 60)
        prior_id = None
        if stage == "retry":
            initial = await dispatch(request(1, idempotency_key=retry))
            assert initial["ok"]
            prior_id = initial["result"]["task_id"]
            await asyncio.wait_for(adapter.started.wait(), timeout=5)
            adapter.release.set()
            await wait_for_status(service, prior_id, "succeeded")

        grants = tuple(verifier._grants.values())
        owner = next(g for g in grants if g.core_id == "alpha")
        peers = tuple(g for g in grants if g.core_id != "alpha")
        changed = False

        def update():
            nonlocal changed
            if changed:
                return
            changed = True
            if change == "rotate":
                verifier.replace_grants((*peers, replace(owner, secret=b"Z" * 32)))
            elif change == "revoke":
                verifier.replace_grants(peers)
            elif change == "readd":
                verifier.replace_grants(peers)
                verifier.replace_grants(grants)
            elif change == "remove-method":
                verifier.replace_grants(
                    (*peers, replace(owner, methods=owner.methods - {"task.submit"}))
                )
            else:
                verifier.replace_grants(grants)

        if stage == "retry":
            original = adapter.observe_submission_context

            async def observe(**kwargs):
                result = await original(**kwargs)
                await asyncio.sleep(0)
                update()
                return result

            monkeypatch.setattr(adapter, "observe_submission_context", observe)
        elif stage == "writer-guard":
            original_guard = service._reconcile_guard

            async def reconcile(lease_id):
                result = await original_guard(lease_id)
                await asyncio.sleep(0)
                update()
                return result

            monkeypatch.setattr(service, "_reconcile_guard", reconcile)
        else:
            original_probe = adapter.probe

            async def probe():
                result = await original_probe()
                await asyncio.sleep(0)
                update()
                return result

            monkeypatch.setattr(adapter, "probe", probe)

        kwargs = {}
        if stage != "unkeyed-probe":
            kwargs["idempotency_key"] = retry
        if stage == "writer-guard":
            kwargs["profile"] = "workspace-write"
        envelope = request(2, **kwargs)
        response = await dispatch(envelope)
        assert changed
        if change == "refresh":
            assert response["ok"], response
            if prior_id is not None:
                assert response["result"]["task_id"] == prior_id
        else:
            assert not response["ok"], response
            assert response["error"]["code"] == "CORE_NOT_AUTHORIZED"
            assert adapter.runs == (1 if prior_id is not None else 0)
            with service.store._connect() as con:
                assert con.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == (
                    1 if prior_id is not None else 0
                )
            if stage == "writer-guard":
                lease = service.lease_manager.acquire_exclusive(
                    service.policies.get("repo").lease_id
                )
                lease.release()
        # The original authenticated envelope's nonce remains consumed even on refusal.
        assert (await dispatch(envelope))["error"]["code"] == "CORE_NOT_AUTHORIZED"
    finally:
        adapter.release.set()
        await service.close()
