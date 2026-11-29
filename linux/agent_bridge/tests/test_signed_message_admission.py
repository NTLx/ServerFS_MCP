"""Signed steer admission must survive both asynchronous provider boundaries."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from serverfs_agent_bridge.adapters.codex import CodexAdapter
from serverfs_agent_bridge.adapters.codex_transport import CodexConnection
from serverfs_agent_bridge.policy import PolicyRegistry
from test_core_retry_admission import VerifiedFake, signed_fixture
from test_runtime_reliability import make_service


class ObservedEvent(asyncio.Event):
    def __init__(self):
        super().__init__()
        self.entered = asyncio.Event()

    async def wait(self):
        self.entered.set()
        return await super().wait()


class ObservedLock(asyncio.Lock):
    def __init__(self):
        super().__init__()
        self.entered = asyncio.Event()

    async def __aenter__(self):
        self.entered.set()
        return await super().__aenter__()


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["turn-ready", "send-lock"])
@pytest.mark.parametrize(
    "change", ["rotate", "remove", "readd", "remove-method", "policy-removed", "refresh"]
)
async def test_signed_steer_admission(tmp_path, monkeypatch, boundary, change):
    fake = VerifiedFake()
    service = make_service(tmp_path, adapter=fake)
    request, dispatch, verifier = signed_fixture(service, tmp_path, include_verifier=True)
    grants = tuple(
        replace(g, methods=g.methods | {"task.message.send"}) for g in verifier._grants.values()
    )
    verifier.replace_grants(grants)
    owner = next(g for g in grants if g.core_id == "alpha")
    peers = tuple(g for g in grants if g.core_id != "alpha")
    policies = service.policies
    ready = ObservedEvent()
    lock = ObservedLock()
    frames = []

    # Exercise the real request/_send machinery, not a mock that skips its lock.
    # Only the final WebSocket I/O is synthetic.
    connection = CodexConnection(endpoint=None, client_name="fixture", client_version="0")
    connection._send_lock = lock

    async def send(encoded):
        frame = json.loads(encoded)
        frames.append(frame)
        connection._pending[frame["id"]].set_result({})

    connection._ws = SimpleNamespace(send=send)
    codex = object.__new__(CodexAdapter)
    codex._active = {}
    codex._cancel_requested = set()
    monkeypatch.setattr(fake, "send_message", codex.send_message)
    monkeypatch.setattr(
        fake, "send_message_authorized", codex.send_message_authorized, raising=False
    )
    await service.start()
    pending = None
    try:
        submitted = await dispatch(request(1))
        assert submitted["ok"], submitted
        task_id = submitted["result"]["task_id"]
        await asyncio.wait_for(fake.started.wait(), timeout=5)
        active = SimpleNamespace(
            turn_ready=ready,
            thread_id="fixture-thread",
            turn_id="fixture-turn",
            connection=connection,
            require_connection=lambda: connection,
        )
        codex._active[task_id] = active
        if boundary == "send-lock":
            ready.set()
            await lock.acquire()
        envelope = request(2, method="task.message.send", task_id=task_id, message="steer")
        pending = asyncio.create_task(dispatch(envelope))
        entered = ready.entered if boundary == "turn-ready" else lock.entered
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert not pending.done()
        if change == "rotate":
            verifier.replace_grants((*peers, replace(owner, secret=b"Z" * 32)))
        elif change == "remove":
            verifier.replace_grants(peers)
        elif change == "readd":
            verifier.replace_grants(peers)
            verifier.replace_grants(grants)
        elif change == "remove-method":
            verifier.replace_grants(
                (*peers, replace(owner, methods=owner.methods - {"task.message.send"}))
            )
        elif change == "policy-removed":
            service.policies = PolicyRegistry([])
        else:
            verifier.replace_grants(grants)
        ready.set()
        if lock.locked():
            lock.release()
        response = await asyncio.wait_for(pending, timeout=5)
        events = service.read_events(task_id)["events"]
        sent = [e for e in events if e["event_type"] == "user.message"]
        if change == "refresh":
            assert response["ok"], response
            assert len(frames) == len(sent) == 1
        else:
            assert response.get("error", {}).get("code") == "CORE_NOT_AUTHORIZED", response
            assert "result" not in response
            assert not frames and not sent
        assert not connection._pending and not lock.locked()
        verifier.replace_grants(grants)
        service.policies = policies
        assert (await dispatch(envelope))["error"]["code"] == "CORE_NOT_AUTHORIZED"
        fresh = await dispatch(
            request(3, method="task.message.send", task_id=task_id, message="fresh")
        )
        assert fresh["ok"], fresh
        assert frames[-1]["method"] == "turn/steer"
        assert frames[-1]["params"]["expectedTurnId"] == "fixture-turn"
        assert frames[-1]["params"]["input"] == [{"type": "text", "text": "fresh"}]
        assert len(frames) == (2 if change == "refresh" else 1)
        assert not connection._pending and not lock.locked()
        # The unsigned/v1 adapter call retains its ordinary wire behavior.
        await codex.send_message(task_id, "legacy")
        assert frames[-1]["params"]["input"] == [{"type": "text", "text": "legacy"}]
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        if lock.locked():
            lock.release()
        service.policies = policies
        verifier.replace_grants(grants)
        fake.release.set()
        await service.close()
