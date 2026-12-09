"""macOS signed IPC with the real host activation writer and native flock.

The integration fixture uses the repository's independent Core dev venv.
Ordinary Bridge-only CI can run the pure journal rejection tests without it.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import select
import subprocess
import tempfile
import time
from dataclasses import replace
from pathlib import Path

import pytest

from serverfs_agent_bridge.core_grants import core_workdir_policy_digest, sign_core_request
from serverfs_agent_bridge.core_grants_private import provision_private_core_grants
from serverfs_agent_bridge.main import _serve
from serverfs_agent_bridge.managed_owner_gate import generation_revision, owner_admission
from serverfs_agent_bridge.store import TaskStore
from serverfs_agent_bridge.submission_identity import measure_root_identity
from test_core_grants_startup import _v2_config

BRIDGE_ID = "bridge-test"
CORE_ID = BRIDGE_ID
KEY_ID = "key-a"
SECRET = bytes(range(32))


def _digest(config):
    return core_workdir_policy_digest(config.policies.get("repo"))


def _load_client_class():
    source = Path(__file__).resolve().parents[2] / "src/serverfs_mcp/core_bridge_client_v2.py"
    spec = importlib.util.spec_from_file_location("macos_fixture_client", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.CoreBridgeClientV2, module.CoreBridgeRemoteError


def _signed(config, *, nonce):
    envelope = {
        "protocol_version": 2,
        "bridge_id": BRIDGE_ID,
        "core_id": CORE_ID,
        "key_id": KEY_ID,
        "request_id": "fixture-" + nonce[:12],
        "method": "bridge.ping",
        "params": {"workdir": "repo"},
        "policy_revision": _digest(config),
        "issued_at": int(time.time()),
        "nonce": nonce,
    }
    return {**envelope, "signature": sign_core_request(envelope, SECRET)}


async def _raw_rpc(path, request):
    reader, writer = await asyncio.open_unix_connection(str(path))
    try:
        writer.write(json.dumps(request).encode() + b"\n")
        await writer.drain()
        return json.loads(await reader.readline())
    finally:
        writer.close()
        await writer.wait_closed()


async def _start(config):
    stop = asyncio.Event()
    task = asyncio.create_task(_serve(config, shutdown_event=stop))
    for _ in range(300):
        if task.done():
            await task
        if config.socket_path.exists():
            return stop, task
        await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(task, timeout=5)
    raise AssertionError("Bridge listener unavailable")


async def _stop(stop, task):
    stop.set()
    await asyncio.wait_for(task, timeout=5)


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
    if not _PYTHON.is_file():
        pytest.skip("integration fixture requires the macOS Core dev venv")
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
        "bridge_id": BRIDGE_ID,
        "generation": generation,
        "grants": [
            {
                "core_id": BRIDGE_ID,
                "key_id": KEY_ID,
                "secret_hex": SECRET.hex(),
                "methods": ["bridge.ping"],
                "workdirs": [
                    {
                        "alias": "repo",
                        "policy_sha256": _digest(config),
                        "root_sha256": measure_root_identity(policy.host_path),
                    }
                ],
            }
        ],
    }
    parsed = _parse_grants(document, BRIDGE_ID, config.policies)
    if not (root / INSTALLATION).exists():
        stage_owner_state(root, owner_id=BRIDGE_ID, grants=parsed, generation=generation)
    else:
        previous = read_owner_state(root, owner_id=BRIDGE_ID)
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


@pytest.mark.parametrize(
    "name", ["activation.json", "shared-commit.required", "shared-commit.json", "shared-probe.json"]
)
def test_legacy_missing_state_allowed_but_retained_marker_refused(tmp_path, name):
    state = tmp_path.resolve() / "state"
    assert owner_admission(state, None, shared_commit_directory=state) is None
    state.mkdir(mode=0o700)
    (state / name).symlink_to(state / "missing")
    with pytest.raises(ValueError, match="requires a generation"):
        owner_admission(state, None, shared_commit_directory=state)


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
    runtime = tempfile.TemporaryDirectory(prefix="sfs-gate-", dir="/private/tmp")
    root = tmp_path.resolve() / "owner"
    root.mkdir(mode=0o700)
    config = replace(
        _v2_config(root),
        socket_path=Path(runtime.name) / "b.sock",
    )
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
            workdir_alias="repo",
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
        ledger_path = config.state_dir.parent / "owner-scope.json"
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
        runtime.cleanup()


def _private_file(path: Path, raw: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())


def _shared_record(directory: Path, phase: str, revision: str, transaction: str) -> None:
    path = directory / "shared-commit.json"
    if path.exists():
        path.unlink()
    _private_file(
        path,
        json.dumps(
            {
                "schema": 1,
                "phase": phase,
                "owner_revision": revision,
                "core_ids": [CORE_ID],
                "transaction": transaction,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode(),
    )


@pytest.mark.skipif(not _PYTHON.is_file(), reason="local Core dev venv required for native writer")
def test_pending_shared_owner_allows_only_transaction_bound_probe(tmp_path):
    root = tmp_path.resolve() / "owner"
    root.mkdir(mode=0o700)
    generation = "a" * 32
    revision = generation_revision(generation)
    token = "b" * 64
    child = _manager(root, generation)
    try:
        _read_marker(child, "BLOCKED")
        _send(child, "authorize")
        _read_marker(child, "AUTHORIZED")
        _private_file(root / "shared-commit.required", b"1")
        _shared_record(root, "pending", revision, generation)
        _private_file(
            root / "shared-probe.json",
            json.dumps(
                {"schema": 1, "transaction": generation, "token": token},
                sort_keys=True,
                separators=(",", ":"),
            ).encode(),
        )

        current = owner_admission(root, generation, shared_commit_directory=root)
        assert current is not None
        assert current(allow_pending=True)
        assert not current()
        assert current(probe=(CORE_ID, token))
        assert not current(probe=("other-core", token))
        assert not current(probe=(CORE_ID, "0" * 64))

        _send(child, "apply")
        assert child.wait(timeout=10) == 0
        assert not current()
        _shared_record(root, "committed", revision, generation)
        assert current()
        assert not current(probe=(CORE_ID, token))
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)
        for stream in (child.stdin, child.stdout, child.stderr):
            stream.close()


@pytest.mark.skipif(not _PYTHON.is_file(), reason="local Core dev venv required for native writer")
def test_native_v1_generation_fences_existing_socket_and_awaited_submission(tmp_path, monkeypatch):
    from serverfs_agent_bridge.errors import BridgeError
    from serverfs_agent_bridge.protocol import BridgeProtocolServer
    from test_core_grants_macos_ipc import _service

    root = tmp_path.resolve() / "owner"
    root.mkdir(mode=0o700)
    store = TaskStore(root / "state")
    service, _ = _service(root, store)
    children = []

    def manager(generation):
        child = _manager(store.state_dir, generation)
        children.append(child)
        _read_marker(child, "BLOCKED")
        return child

    async def exercise(path):
        generation = "1" * 32
        child = manager(generation)
        blocked = BridgeProtocolServer(
            service=service, socket_path=path, v1_admission=lambda: False
        )
        with pytest.raises(BridgeError, match="not authorized"):
            await blocked.start()
        assert not path.exists()
        _send(child, "authorize")
        _read_marker(child, "AUTHORIZED")
        current = owner_admission(store.state_dir, generation)
        assert current is not None
        server = BridgeProtocolServer(service=service, socket_path=path, v1_admission=current)
        await service.start()
        await server.start()
        reader, writer = await asyncio.open_unix_connection(str(path))

        async def rpc(method, params):
            writer.write(
                json.dumps(
                    {
                        "protocol_version": 1,
                        "request_id": "fixture",
                        "method": method,
                        "params": params,
                    }
                ).encode()
                + b"\n"
            )
            await writer.drain()
            return json.loads(await asyncio.wait_for(reader.readline(), 5))

        try:
            assert (await rpc("bridge.ping", {}))["result"] == {"status": "ok"}
            _send(child, "apply")
            assert child.wait(timeout=10) == 0
            assert (await rpc("bridge.ping", {}))["ok"] is True
            entered, release = asyncio.Event(), asyncio.Event()
            adapter = service.adapters["fake"]
            original_probe = adapter.probe

            async def paused_probe():
                entered.set()
                await release.wait()
                return await original_probe()

            monkeypatch.setattr(adapter, "probe", paused_probe)
            submission = asyncio.create_task(
                rpc(
                    "task.submit",
                    {
                        "runtime": "fake",
                        "workdir": "Repo",
                        "path": "",
                        "profile": "review",
                        "prompt": "synthetic",
                        "idempotency_key": "legacy-test",
                    },
                )
            )
            await asyncio.wait_for(entered.wait(), 5)
            replacement = manager("2" * 32)
            release.set()
            response = await submission
            assert response["error"]["code"] == "CORE_NOT_AUTHORIZED"
            assert store.count_nonterminal_tasks() == 0
            assert store.get_task_by_idempotency_key("legacy-test") is None
            assert (await rpc("bridge.ping", {}))["error"]["code"] == "CORE_NOT_AUTHORIZED"
            _send(replacement, "authorize")
            _read_marker(replacement, "AUTHORIZED")
            _send(replacement, "apply")
            assert replacement.wait(timeout=10) == 0
            assert owner_admission(store.state_dir, "2" * 32)()
            assert (await rpc("bridge.ping", {}))["error"]["code"] == "CORE_NOT_AUTHORIZED"
        finally:
            writer.close()
            await writer.wait_closed()
            await server.close()
            await service.close()

    try:
        with tempfile.TemporaryDirectory(prefix="sf-v1-", dir="/private/tmp") as directory:
            asyncio.run(exercise(Path(directory) / "b.sock"))
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
            for stream in (child.stdin, child.stdout, child.stderr):
                stream.close()


@pytest.mark.skipif(not _PYTHON.is_file(), reason="local Core dev venv required for native writer")
def test_managed_v1_staging_and_real_bridge_startup(tmp_path, monkeypatch):
    from serverfs_agent_bridge.config import BridgeConfig
    from serverfs_agent_bridge.macos_managed_v1 import read_v1_records
    from serverfs_agent_bridge.macos_owned_config import (
        check_named_owned_config,
        stage_named_owned_config,
    )
    from serverfs_agent_bridge.managed_owner_state import INSTALLATION, LEDGER
    from test_macos_owned_config import _home, _request

    root = tmp_path.resolve()
    identifier = "managed-v1-native"
    home = _home(root, identifier)
    repo = root / "repo"
    repo.mkdir()
    policy = _request(repo)
    children = []

    async def exercise(socket_path):
        monkeypatch.setattr(
            "serverfs_agent_bridge.macos_owned_config.named_socket_path", lambda _: socket_path
        )
        result = stage_named_owned_config(
            identifier,
            home,
            policy,
            allow_test_fake=True,
            managed_owned=True,
        )
        generation = result["generation"]
        path = home / "bridge.json"
        document = json.loads(path.read_bytes())
        config = BridgeConfig.from_document(document)
        assert config.protocol_mode == "v1" and config.bridge_id is None
        assert config.managed_generation == generation
        assert not (config.state_dir / "core-grants.json").exists()
        assert (home / INSTALLATION).stat().st_mode & 0o777 == 0o400
        assert (
            check_named_owned_config(identifier, home, policy, allow_test_fake=True)["policy"]
            == "synced"
        )
        records = read_v1_records(identifier, home, document)
        with pytest.raises(ValueError, match="activation"):
            await _serve(config)
        assert not socket_path.exists()
        child = _manager(config.state_dir, generation)
        children.append(child)
        _read_marker(child, "BLOCKED")
        _send(child, "authorize")
        _read_marker(child, "AUTHORIZED")
        stop, task = await _start(config)
        request = {
            "protocol_version": 1,
            "request_id": "v1-test",
            "method": "bridge.ping",
            "params": {},
        }
        try:
            assert (await _raw_rpc(socket_path, request))["result"] == {"status": "ok"}
            _send(child, "apply")
            assert child.wait(timeout=10) == 0
            assert (await _raw_rpc(socket_path, request))["ok"]
            # Neither generation stripping, a different loaded policy, nor a
            # same-generation ledger/root alteration is a valid v1 admission.
            legacy = dict(document)
            legacy.pop("managed_generation")
            with pytest.raises(ValueError, match="managed owner"):
                await _serve(BridgeConfig.from_document(legacy))
            path.write_text(json.dumps({**document, "enable_fake_runtime": False}))
            assert not (await _raw_rpc(socket_path, request))["ok"]
            path.write_text(json.dumps(document))
            assert (await _raw_rpc(socket_path, request))["ok"]
            ledger = home / LEDGER
            original = ledger.read_bytes()
            ledger.write_text(json.dumps({**records[1], "prepared_generation": "f" * 32}))
            assert not (await _raw_rpc(socket_path, request))["ok"]
            ledger.write_bytes(original)
            assert (await _raw_rpc(socket_path, request))["ok"]
            repo.rename(root / "old-repo")
            repo.mkdir()
            assert not (await _raw_rpc(socket_path, request))["ok"]
        finally:
            await _stop(stop, task)

    try:
        with tempfile.TemporaryDirectory(prefix="sf-v1-stage-", dir="/private/tmp") as directory:
            asyncio.run(exercise(Path(directory) / "socket" / "bridge.sock"))
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
            for stream in (child.stdin, child.stdout, child.stderr):
                stream.close()
