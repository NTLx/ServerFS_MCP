from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

from serverfs_mcp import core_bridge_client_v2 as client_module
from serverfs_mcp.core_bridge_client_v2 import (
    CoreBridgeClientV2,
    CoreBridgeClientV2Error,
    CoreBridgeRemoteError,
    CoreBridgeUnavailable,
)

AGENT_BRIDGE_SRC = Path(__file__).parents[1] / "agent_bridge" / "src"
sys.path.insert(0, str(AGENT_BRIDGE_SRC))
from serverfs_agent_bridge.core_grants import sign_core_request  # noqa: E402


def _client(path: Path, **overrides: Any) -> CoreBridgeClientV2:
    options: dict[str, Any] = {
        "bridge_id": "shared-one",
        "core_id": "core-blue",
        "key_id": "key-blue",
        "secret": bytes(range(32)),
        "workdir_alias": "Repo",
        "policy_revision": "a" * 64,
        "timeout_seconds": 1,
    }
    options.update(overrides)
    return CoreBridgeClientV2(path, **options)


def test_canonical_signature_matches_v2_verifier_and_frozen_vector() -> None:
    secret = bytes(range(32))
    envelope = {
        "protocol_version": 2,
        "bridge_id": "shared-one",
        "core_id": "core-blue",
        "key_id": "grant-blue-1",
        "request_id": "req-1",
        "method": "bridge.ping",
        "params": {},
        "policy_revision": "a" * 64,
        "issued_at": 1794672000,
        "nonce": bytes(range(16)).hex(),
    }
    expected = hmac.new(
        secret,
        json.dumps(
            envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
        ).encode(),
        hashlib.sha256,
    ).hexdigest()
    assert (
        client_module._canonical_message(envelope)
        == json.dumps(
            envelope,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode()
    )
    assert sign_core_request(envelope, secret) == expected
    assert expected == "bb0fcd07622dc9f7ac10c6fc90b7abdd1d07caf1c0a49390d39c8d54ebf54b0f"


def test_client_validates_credentials_and_never_reprs_secret(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(client_module.sys, "platform", "darwin")
    secret = b"s" * 32
    client = _client(tmp_path / "bridge.sock", secret=secret)
    assert secret.decode() not in repr(client)
    with pytest.raises(ValueError, match="32 bytes"):
        _client(tmp_path / "bridge.sock", secret=b"short")
    with pytest.raises(ValueError, match="identity"):
        _client(tmp_path / "bridge.sock", core_id="../x")


def test_signed_unix_exchange_and_mismatched_response_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(client_module.sys, "platform", "darwin")
    seen: list[dict[str, Any]] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = json.loads(await reader.readline())
        seen.append(request)
        signature = request.pop("signature")
        assert signature == sign_core_request(request, b"k" * 32)
        request_id = request["request_id"]
        if len(seen) == 1:
            response = {"request_id": request_id, "ok": True, "result": {"pong": True}}
        else:
            response = {"request_id": "wrong", "ok": True, "result": {}}
        writer.write(json.dumps(response).encode() + b"\n")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async def run() -> None:
        server = await asyncio.start_unix_server(serve, path=str(path))
        try:
            client = _client(path, secret=b"k" * 32)
            assert await client.call("bridge.ping", {}) == {"pong": True}
            request = seen[0]
            assert request["protocol_version"] == 2
            assert request["params"] == {"workdir": "Repo"}
            assert len(request["nonce"]) == 32
            assert isinstance(request["issued_at"], int)
            with pytest.raises(CoreBridgeClientV2Error, match="invalid response"):
                await client.call("bridge.ping", {})
        finally:
            server.close()
            await server.wait_closed()
            path.unlink(missing_ok=True)

    with tempfile.TemporaryDirectory(prefix="cb2-", dir="/tmp") as socket_dir:
        path = Path(socket_dir) / "bridge.sock"
        asyncio.run(run())


def test_sync_writer_lease_requires_explicit_signed_proof_acknowledgment(monkeypatch) -> None:
    monkeypatch.setattr(client_module.sys, "platform", "darwin")
    seen = []

    async def serve(reader, writer):
        request = json.loads(await reader.readline())
        signature = request.pop("signature")
        assert signature == sign_core_request(request, bytes(range(32)))
        assert request["method"] == "bridge.ping"
        assert request["params"] == {"workdir": "Repo", "lease_probe": "f" * 64}
        seen.append(request["nonce"])
        # A historical liveness pong is insufficient to authorize a mutation.
        result = {"status": "ok"}
        if len(seen) == 1:
            result["lease_verified"] = True
        writer.write(
            json.dumps({"request_id": request["request_id"], "ok": True, "result": result}).encode()
            + b"\n"
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async def run(path):
        server = await asyncio.start_unix_server(serve, path=str(path))
        try:
            client = _client(path)
            await asyncio.to_thread(client.verify_writer_lease, "f" * 64)
            with pytest.raises(CoreBridgeClientV2Error, match="could not be verified"):
                await asyncio.to_thread(client.verify_writer_lease, "f" * 64)
            assert len(set(seen)) == 2
        finally:
            server.close()
            await server.wait_closed()
            path.unlink(missing_ok=True)

    with tempfile.TemporaryDirectory(prefix="cb2-lease-", dir="/tmp") as root:
        asyncio.run(run(Path(root) / "bridge.sock"))


def test_timeout_remote_error_and_invalid_calls_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(client_module.sys, "platform", "darwin")

    async def slow(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readline()
        await asyncio.sleep(0.2)
        writer.close()

    async def run() -> None:
        server = await asyncio.start_unix_server(slow, path=str(path))
        try:
            with pytest.raises(CoreBridgeUnavailable, match="timed out"):
                await _client(path, timeout_seconds=0.01).call("bridge.ping", {})
        finally:
            server.close()
            await server.wait_closed()
            path.unlink(missing_ok=True)

    with tempfile.TemporaryDirectory(prefix="cb2-", dir="/tmp") as socket_dir:
        path = Path(socket_dir) / "bridge.sock"
        asyncio.run(run())
        with pytest.raises(ValueError, match="method"):
            asyncio.run(_client(path).call("shell.exec", {}))
        with pytest.raises(ValueError, match="params"):
            asyncio.run(_client(path).call("bridge.ping", {"workdir": "Elsewhere"}))
    with pytest.raises(CoreBridgeRemoteError, match="NOPE"):
        client_module._parse_response(
            b'{"request_id":"r","ok":false,"error":{"code":"NOPE","message":"denied"}}', "r"
        )


def test_task_list_is_signed_on_the_clients_bound_workdir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = _client(tmp_path / "bridge.sock")
    captured: list[dict[str, Any]] = []

    async def exchange(encoded: bytes) -> bytes:
        request = json.loads(encoded)
        captured.append(request)
        return json.dumps(
            {
                "request_id": request["request_id"],
                "ok": True,
                "result": {"tasks": [], "next_cursor": None},
            }
        ).encode()

    client._exchange = exchange  # type: ignore[method-assign]
    result = asyncio.run(client.call("task.list", {"status": "active", "limit": 20}))
    assert result == {"tasks": [], "next_cursor": None}
    assert captured[0]["method"] == "task.list"
    assert captured[0]["params"] == {"status": "active", "limit": 20, "workdir": "Repo"}
    with pytest.raises(ValueError, match="configured workdir"):
        asyncio.run(client.call("task.list", {"workdir": "Other"}))


def test_diagnostics_task_is_signed_for_the_bound_workdir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(client_module.sys, "platform", "darwin")
    client = _client(tmp_path / "bridge.sock")
    captured: list[dict[str, Any]] = []

    async def exchange(encoded: bytes) -> bytes:
        request = json.loads(encoded)
        captured.append(request)
        return json.dumps(
            {
                "request_id": request["request_id"],
                "ok": True,
                "result": {"disposition": "unknown_task"},
            }
        ).encode()

    client._exchange = exchange  # type: ignore[method-assign]
    result = asyncio.run(
        client.call("diagnostics.task", {"task_id": "agt_private", "workdir": "Repo"})
    )
    assert result == {"disposition": "unknown_task"}
    assert captured[0]["method"] == "diagnostics.task"
    assert captured[0]["params"] == {"task_id": "agt_private", "workdir": "Repo"}
    with pytest.raises(ValueError, match="bound alias"):
        asyncio.run(client.call("diagnostics.task", {"task_id": "agt_private", "workdir": "Other"}))


def test_retry_key_is_signed_and_legacy_refusal_never_retries(
    tmp_path: Path,
) -> None:
    from serverfs_mcp.agent_client import AgentBridgeRemoteError
    from serverfs_mcp.darwin_shared_agent_adapter import DarwinSharedAgentAdapter

    client = _client(tmp_path / "bridge.sock")
    adapter = DarwinSharedAgentAdapter(client, "Repo")
    sent = []
    key = "v2.1999999999." + "a" * 32
    params = {"workdir": "Repo", "runtime": "codex", "idempotency_key": key}

    async def exchange(encoded):
        request = json.loads(encoded)
        signature = request.pop("signature")
        assert signature == sign_core_request(request, bytes(range(32)))
        sent.append(request)
        response = {"request_id": request["request_id"]}
        if len(sent) == 3:
            response.update(
                ok=False,
                error={
                    "code": "CORE_NOT_AUTHORIZED",
                    "message": "Core capability is not authorized",
                },
            )
        else:
            response.update(ok=True, result={"task_id": "agt_original"})
        return json.dumps(response).encode()

    client._exchange = exchange  # type: ignore[method-assign]

    async def run():
        for _ in range(2):
            assert await adapter.call("task.submit", params) == {"task_id": "agt_original"}
        with pytest.raises(AgentBridgeRemoteError) as exc:
            await adapter.call("task.submit", params)
        assert exc.value.code == "CORE_NOT_AUTHORIZED"

    asyncio.run(run())
    assert len(sent) == 3
    assert len({item["nonce"] for item in sent}) == 3
    assert all(item["protocol_version"] == 2 and item["params"] == params for item in sent)


@pytest.mark.parametrize("platform", ["darwin"])
def test_v2_client_accepts_native_platform(
    platform: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(client_module.sys, "platform", platform)
    assert isinstance(_client(tmp_path / "bridge.sock"), CoreBridgeClientV2)


@pytest.mark.parametrize("platform", ["linux", "win32", "freebsd"])
def test_v2_client_rejects_unsupported_platforms(
    platform: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(client_module.sys, "platform", platform)
    with pytest.raises(ValueError, match="only on macOS"):
        _client(tmp_path / "bridge.sock")
