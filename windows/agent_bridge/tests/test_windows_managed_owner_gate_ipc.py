"""Real native Windows owner activation writer, managed startup and Named Pipe."""

from __future__ import annotations

import asyncio
import json
import os
import queue
import secrets
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from serverfs_agent_bridge.config import BridgeConfig
from serverfs_agent_bridge.core_grants import core_workdir_policy_digest, sign_core_request
from serverfs_agent_bridge.core_grants_private import provision_private_core_grants
from serverfs_agent_bridge.main import _serve
from serverfs_agent_bridge.managed_owner_gate import generation_revision, owner_admission
from serverfs_agent_bridge.store import TaskStore
from serverfs_agent_bridge.submission_identity import measure_root_identity

_CORE = Path(__file__).resolve().parents[2]
_PYTHON = _CORE / ".venv/Scripts/python.exe"
pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="native Windows owner gate")
_CHILD = """
import os, sys
from pathlib import Path
from serverfs_mcp.managed_activation import ActivationRecord, hold_activation
from serverfs_mcp.native_endpoint import current_user_sid
directory, revision, transaction = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
with hold_activation(directory, sid=current_user_sid()) as write:
    write(ActivationRecord("blocked", revision, transaction))
    print("BLOCKED", flush=True)
    assert sys.stdin.readline().strip() == "authorize"
    write(ActivationRecord("authorized", revision, transaction))
    print("AUTHORIZED", flush=True)
    command = sys.stdin.readline().strip()
    if command == "crash":
        os._exit(17)
    assert command == "apply"
    write(ActivationRecord("applied", revision, transaction))
"""


def _marker(child, expected):
    result = queue.Queue()
    threading.Thread(target=lambda: result.put(child.stdout.readline()), daemon=True).start()
    assert result.get(timeout=15).strip() == expected


def _send(child, value):
    child.stdin.write(value + "\n")
    child.stdin.flush()


def _config(root):
    from pipe_support import new_pipe_name

    workdir = root / "repo"
    workdir.mkdir()
    document = {
        "socket_path": new_pipe_name(),
        "state_dir": str(root / "state"),
        "lock_dir": str(root / "locks"),
        "core_grants_enabled": True,
        "bridge_id": "bridge-test",
        "lease_key": "alias",
        "enable_fake_runtime": True,
        "workdirs": [
            {
                "alias": "repo",
                "host_path": str(workdir),
                "read_only": True,
                "agent_mode": "review",
                "agent_runtimes": ["fake"],
            }
        ],
    }
    path = root / "bridge.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return BridgeConfig.load(path)


def _publish(config, generation):
    store = TaskStore(config.state_dir)
    policy = config.policies.get("repo")
    from serverfs_agent_bridge.core_grants_private import _parse_grants
    from serverfs_agent_bridge.managed_owner_state import (
        INSTALLATION,
        publish_prepared_ledger,
        read_owner_state,
        stage_owner_state,
    )
    from serverfs_agent_bridge.managed_reconciliation import ReconciliationPlan, capture_scope

    root = config.state_dir.parent
    document = {
        "schema_version": 3,
        "bridge_id": "bridge-test",
        "generation": generation,
        "grants": [
            {
                "core_id": "bridge-test",
                "key_id": "key-a",
                "secret_hex": "ab" * 32,
                "methods": ["bridge.ping"],
                "workdirs": [
                    {
                        "alias": "repo",
                        "policy_sha256": core_workdir_policy_digest(policy),
                        "root_sha256": measure_root_identity(policy.host_path),
                    }
                ],
            }
        ],
    }
    parsed = _parse_grants(document, "bridge-test", config.policies)
    if not (root / INSTALLATION).exists():
        stage_owner_state(
            root, bridge_id="bridge-test", grant=document["grants"][0], generation=generation
        )
    else:
        previous = read_owner_state(root, bridge_id="bridge-test", core_id="bridge-test")
        plan = ReconciliationPlan(
            capture_scope(tuple(config.policies._by_alias.values())), True, (), parsed
        )
        publish_prepared_ledger(
            root, previous=previous, plan=plan, generation=generation, transaction=generation
        )
    provision_private_core_grants(
        store=store,
        bridge_id="bridge-test",
        policies=config.policies,
        document=document,
    )
    return replace(config, managed_generation=generation)


def _request(config, generation):
    envelope = {
        "protocol_version": 2,
        "bridge_id": "bridge-test",
        "core_id": "bridge-test",
        "key_id": "key-a",
        "request_id": secrets.token_hex(16),
        "method": "bridge.ping",
        "params": {"workdir": "repo"},
        "nonce": generation + secrets.token_hex(16),
        "issued_at": int(time.time()),
        "policy_revision": core_workdir_policy_digest(config.policies.get("repo")),
    }
    return {**envelope, "signature": sign_core_request(envelope, bytes.fromhex("ab" * 32))}


def _rpc(config, request):
    from pipe_support import PipeClient

    with PipeClient(str(config.socket_path), deadline_seconds=5) as client:
        client.write(json.dumps(request).encode() + b"\n")
        return client.read_frame()


async def _start(config):
    stop = asyncio.Event()
    task = asyncio.create_task(_serve(config, shutdown_event=stop, supervised=True))
    try:
        response = await asyncio.wait_for(
            asyncio.to_thread(_rpc, config, _request(config, config.managed_generation)), 10
        )
        assert response["ok"] and response["result"] == {"status": "ok"}
    except BaseException:
        stop.set()
        await asyncio.wait_for(task, 10)
        raise
    return stop, task


async def _stop(stop, task):
    stop.set()
    await asyncio.wait_for(task, 10)


@pytest.mark.skipif(not _PYTHON.is_file(), reason="local Core dev venv required for native writer")
def test_native_owner_gate_crash_and_recovery(tmp_path):
    from serverfs_agent_bridge import private_state

    root = tmp_path.resolve() / "owner"
    private_state.ensure_private_directory(
        root,
        mode=0o700,
        messages=private_state.DirectoryMessages("not directory", "not owner", "not private"),
    )
    config = _config(root)
    one, two, three = "1" * 32, "2" * 32, "3" * 32
    children = []

    def manager(generation):
        child = subprocess.Popen(
            [
                str(_PYTHON),
                "-B",
                "-c",
                _CHILD,
                str(config.state_dir),
                generation_revision(generation),
                generation,
            ],
            env={**os.environ, "PYTHONPATH": str(_CORE / "src")},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        children.append(child)
        _marker(child, "BLOCKED")
        return child

    async def exercise():
        first = _publish(config, one)
        with pytest.raises(ValueError, match="owner activation"):
            await _serve(first)
        child = manager(one)
        _send(child, "authorize")
        _marker(child, "AUTHORIZED")
        assert owner_admission(config.state_dir, one)()
        _send(child, "crash")
        assert child.wait(timeout=10) == 17
        with pytest.raises(ValueError, match="owner activation"):
            await _serve(first)
        with pytest.raises(ValueError, match="managed owner"):
            await _serve(config)

        child = manager(two)
        second = _publish(config, two)
        _send(child, "authorize")
        _marker(child, "AUTHORIZED")
        stop, task = await _start(second)
        unused = _request(second, two)
        try:
            _send(child, "crash")
            assert child.wait(timeout=10) == 17
            denied = await asyncio.to_thread(_rpc, second, unused)
            assert denied["error"]["code"] == "CORE_NOT_AUTHORIZED"
        finally:
            await _stop(stop, task)

        child = manager(three)
        third = _publish(config, three)
        _send(child, "authorize")
        _marker(child, "AUTHORIZED")
        stop, task = await _start(third)
        try:
            _send(child, "apply")
            assert child.wait(timeout=10) == 0
            assert (await asyncio.to_thread(_rpc, third, _request(third, three)))["ok"]
            assert (await asyncio.to_thread(_rpc, third, unused))["error"]["code"] == (
                "CORE_NOT_AUTHORIZED"
            )
        finally:
            await _stop(stop, task)
        # A matching generation alone must not legitimize a different key.
        grant_path = config.state_dir / "core-grants.json"
        original_grants = grant_path.read_bytes()
        grant_doc = json.loads(original_grants)
        grant_doc["grants"][0]["secret_hex"] = "f0" * 32
        grant_path.write_text(json.dumps(grant_doc))
        try:
            with pytest.raises(ValueError, match="Core grants file"):
                await _serve(third)
        finally:
            grant_path.write_bytes(original_grants)

        # Applied generation survives manager exit; ledger drift fences live RPC.
        stop, task = await _start(third)
        ledger_path = config.state_dir.parent / "owner-scope.json"
        original_ledger = ledger_path.read_bytes()
        try:
            assert (await asyncio.to_thread(_rpc, third, _request(third, three)))["ok"]
            ledger_doc = json.loads(original_ledger)
            ledger_doc["prepared_generation"] = "f" * 32
            ledger_path.write_text(json.dumps(ledger_doc))
            denied = await asyncio.to_thread(_rpc, third, _request(third, three))
            assert denied["error"]["code"] == "CORE_NOT_AUTHORIZED"
        finally:
            ledger_path.write_bytes(original_ledger)
            await _stop(stop, task)

    try:
        asyncio.run(exercise())
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
            for stream in (child.stdin, child.stdout, child.stderr):
                stream.close()


@pytest.mark.skipif(not _PYTHON.is_file(), reason="local Core dev venv required for native writer")
def test_pending_shared_owner_allows_only_transaction_bound_probe(tmp_path):
    from serverfs_agent_bridge import private_state

    root = tmp_path.resolve() / "owner"
    private_state.ensure_private_directory(
        root,
        mode=0o700,
        messages=private_state.DirectoryMessages("not directory", "not owner", "not private"),
    )
    config = _config(root)
    generation = "a" * 32
    revision = generation_revision(generation)
    token = "b" * 64
    _publish(config, generation)
    child = subprocess.Popen(
        [
            str(_PYTHON),
            "-B",
            "-c",
            _CHILD,
            str(config.state_dir),
            revision,
            generation,
        ],
        env={**os.environ, "PYTHONPATH": str(_CORE / "src")},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        _marker(child, "BLOCKED")
        _send(child, "authorize")
        _marker(child, "AUTHORIZED")

        def private_write(path: Path, raw: bytes) -> None:
            private_state.ensure_private_file(
                path, mode=0o600, not_regular="invalid Shared commit artifact"
            )
            path.write_bytes(raw)

        private_write(config.state_dir / "shared-commit.required", b"1")

        def write_marker(phase: str) -> None:
            path = config.state_dir / "shared-commit.json"
            if path.exists():
                path.unlink()
            private_write(
                path,
                json.dumps(
                    {
                        "schema": 1,
                        "phase": phase,
                        "owner_revision": revision,
                        "core_ids": ["bridge-test"],
                        "transaction": generation,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode(),
            )

        write_marker("pending")
        private_write(
            config.state_dir / "shared-probe.json",
            json.dumps(
                {"schema": 1, "transaction": generation, "token": token},
                sort_keys=True,
                separators=(",", ":"),
            ).encode(),
        )

        current = owner_admission(
            config.state_dir, generation, shared_commit_directory=config.state_dir
        )
        assert current is not None
        assert current(allow_pending=True)
        assert not current()
        assert current(probe=("bridge-test", token))
        assert not current(probe=("other-core", token))
        assert not current(probe=("bridge-test", "0" * 64))

        _send(child, "apply")
        assert child.wait(timeout=10) == 0
        assert not current()
        write_marker("committed")
        assert current()
        assert not current(probe=("bridge-test", token))
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)
        for stream in (child.stdin, child.stdout, child.stderr):
            stream.close()
