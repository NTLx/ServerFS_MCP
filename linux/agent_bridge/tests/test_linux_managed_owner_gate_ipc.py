"""Linux signed IPC with the real host activation writer and native flock.

The integration fixture uses the repository's independent Core dev venv.
Ordinary Bridge-only CI can run the pure journal rejection tests without it.
"""

from __future__ import annotations

import asyncio
import json
import os
import select
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from serverfs_agent_bridge.core_grants_private import provision_private_core_grants
from serverfs_agent_bridge.main import _serve
from serverfs_agent_bridge.managed_owner_gate import generation_revision, owner_admission
from serverfs_agent_bridge.store import TaskStore
from serverfs_agent_bridge.submission_identity import measure_root_identity
from test_linux_v0250_core_grants_ipc import (
    BRIDGE_ID,
    CORE_ID,
    KEY_ID,
    SECRET,
    _config,
    _digest,
    _load_client_class,
    _raw_rpc,
    _signed,
    _start,
    _stop,
)

_CORE = Path(__file__).resolve().parents[2]
_PYTHON = _CORE / ".venv/bin/python"
_CHILD = """
import os, sys
from pathlib import Path
from serverfs_mcp.managed_activation import ActivationRecord, hold_activation

directory, revision, transaction = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
with hold_activation(directory) as write:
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


def _read_marker(child, expected):
    assert select.select([child.stdout], [], [], 10)[0], "owner did not reach expected phase"
    assert child.stdout.readline().strip() == expected


def _send(child, message):
    child.stdin.write(message + "\n")
    child.stdin.flush()


def _manager(directory, generation):
    child = subprocess.Popen(
        [
            str(_PYTHON),
            "-B",
            "-c",
            _CHILD,
            str(directory),
            generation_revision(generation),
            generation,
        ],
        env={**os.environ, "PYTHONPATH": str(_CORE / "src")},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return child


def _publish(config, generation):
    store = TaskStore(config.state_dir)
    policy = config.policies.get("Repo")
    from serverfs_agent_bridge.core_grants_private import _parse_grants
    from serverfs_agent_bridge.managed_owner_state import (
        INSTALLATION,
        publish_prepared_ledger,
        read_owner_state,
        stage_owner_state,
    )
    from serverfs_agent_bridge.managed_reconciliation import ReconciliationPlan, capture_scope

    root = config.state_dir.parent.parent
    document = {
        "schema_version": 3,
        "bridge_id": BRIDGE_ID,
        "generation": generation,
        "grants": [
            {
                "core_id": CORE_ID,
                "key_id": KEY_ID,
                "secret_hex": SECRET.hex(),
                "methods": ["bridge.ping"],
                "workdirs": [
                    {
                        "alias": "Repo",
                        "policy_sha256": _digest(config),
                        "root_sha256": measure_root_identity(policy.host_path),
                    }
                ],
            }
        ],
    }
    parsed = _parse_grants(document, BRIDGE_ID, config.policies)
    if not (root / INSTALLATION).exists():
        stage_owner_state(
            root, bridge_id=BRIDGE_ID, grant=document["grants"][0], generation=generation
        )
    else:
        previous = read_owner_state(root, bridge_id=BRIDGE_ID, core_id=CORE_ID)
        plan = ReconciliationPlan(
            capture_scope(tuple(config.policies._by_alias.values())), True, (), parsed
        )
        publish_prepared_ledger(
            root, previous=previous, plan=plan, generation=generation, transaction=generation
        )
    provision_private_core_grants(
        store=store,
        bridge_id=BRIDGE_ID,
        policies=config.policies,
        document=document,
    )
    return replace(config, managed_generation=generation)


def test_missing_and_unsafe_owner_gate_refused(tmp_path):
    home = tmp_path.resolve() / "state"
    home.mkdir(mode=0o700)
    assert owner_admission(home, None) is None
    with pytest.raises(ValueError):
        owner_admission(home, "a" * 32)
    (home / "activation.json").symlink_to(home / "absent")
    with pytest.raises(ValueError):
        owner_admission(home, None)
    with pytest.raises(ValueError):
        owner_admission(home, "a" * 32)


@pytest.mark.skipif(not _PYTHON.is_file(), reason="local Core dev venv required for native writer")
def test_real_owner_journal_fences_native_bridge_ipc(tmp_path):
    root = tmp_path.resolve() / "owner"
    root.mkdir(mode=0o700)
    (root / "bridge").mkdir(mode=0o700)
    config = _config(tmp_path.resolve())
    config = replace(config, state_dir=root / "bridge/state", lock_dir=root / "bridge/locks")
    config.socket_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    first, second, third = "1" * 32, "2" * 32, "3" * 32
    client_type, remote_error = _load_client_class()
    children = []

    def manager(generation):
        child = _manager(config.state_dir, generation)
        children.append(child)
        _read_marker(child, "BLOCKED")
        return child

    def client(generation):
        return client_type(
            config.socket_path,
            bridge_id=BRIDGE_ID,
            core_id=CORE_ID,
            key_id=KEY_ID,
            secret=SECRET,
            workdir_alias="Repo",
            policy_revision=_digest(config),
            managed_generation=generation,
            timeout_seconds=3,
        )

    async def exercise():
        candidate = _publish(config, first)
        with pytest.raises(ValueError, match="owner activation"):
            await _serve(candidate)
        assert not config.socket_path.exists()
        broken = manager(first)
        _send(broken, "authorize")
        _read_marker(broken, "AUTHORIZED")
        _send(broken, "crash")
        assert broken.wait(timeout=10) == 17
        with pytest.raises(ValueError, match="owner activation"):
            await _serve(candidate)
        assert not config.socket_path.exists()
        # Config + grants alone cannot bypass an interrupted transaction.
        with pytest.raises(ValueError, match="managed owner"):
            await _serve(config)

        activating = manager(second)
        candidate = _publish(config, second)
        _send(activating, "authorize")
        _read_marker(activating, "AUTHORIZED")
        stop, task = await _start(candidate)
        old = client(second)
        unused = _signed(config, nonce=second + "a" * 32)
        try:
            assert await old.call("bridge.ping", {}) == {"status": "ok"}
            _send(activating, "crash")
            assert activating.wait(timeout=10) == 17
            with pytest.raises(remote_error, match="CORE_NOT_AUTHORIZED"):
                await old.call("bridge.ping", {})
            assert (await _raw_rpc(config.socket_path, unused))["error"]["code"] == (
                "CORE_NOT_AUTHORIZED"
            )
        finally:
            await _stop(stop, task)

        recovery = manager(third)
        candidate = _publish(config, third)
        _send(recovery, "authorize")
        _read_marker(recovery, "AUTHORIZED")
        stop, task = await _start(candidate)
        try:
            current = client(third)
            assert await current.call("bridge.ping", {}) == {"status": "ok"}
            _send(recovery, "apply")
            assert recovery.wait(timeout=10) == 0
            assert await current.call("bridge.ping", {}) == {"status": "ok"}
            with pytest.raises(remote_error, match="CORE_NOT_AUTHORIZED"):
                await old.call("bridge.ping", {})
            assert (await _raw_rpc(config.socket_path, unused))["error"]["code"] == (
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
                await _serve(candidate)
        finally:
            grant_path.write_bytes(original_grants)

        # Applied generation survives manager exit; ledger drift fences live RPC.
        stop, task = await _start(candidate)
        ledger_path = config.state_dir.parent.parent / "owner-scope.json"
        original_ledger = ledger_path.read_bytes()
        try:
            assert await client(third).call("bridge.ping", {}) == {"status": "ok"}
            ledger_doc = json.loads(original_ledger)
            ledger_doc["prepared_generation"] = "f" * 32
            ledger_path.write_text(json.dumps(ledger_doc))
            with pytest.raises(remote_error, match="CORE_NOT_AUTHORIZED"):
                await client(third).call("bridge.ping", {})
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
