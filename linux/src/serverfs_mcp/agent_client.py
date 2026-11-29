"""Linux Unix socket client for the host-side ServerFS Agent Bridge."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = 1
MAX_REQUEST_BYTES = 1_048_576
MAX_RESPONSE_BYTES = 1_048_576


class AgentBridgeClientError(Exception):
    """Base class for agent-bridge client failures."""


class AgentBridgeInvalidRequest(AgentBridgeClientError):
    """A locally rejected caller argument; messages must be fixed and public-safe."""


def validate_signed_v2_submission(method: str, params: dict[str, Any]) -> None:
    """Validate the v2 wire shape; authorization and expiry belong to the Bridge."""
    if method != "task.submit":
        return
    if params.get("continue_from_task_id") is not None:
        raise AgentBridgeInvalidRequest(
            "signed-v2 continuation is not supported; omit continue_from_task_id "
            "and use list_agent_tasks to rediscover an existing task"
        )
    key = params.get("idempotency_key")
    if key is not None and (
        not isinstance(key, str)
        or re.fullmatch(r"v2\.([1-9][0-9]{0,11})\.[0-9a-f]{32}", key) is None
    ):
        raise AgentBridgeInvalidRequest(
            "invalid signed v2 idempotency key; use list_agent_tasks to rediscover an existing task"
        )


def intersect_signed_v2_capabilities(
    catalogs: list[dict[str, Any]], *, expected_count: int
) -> dict[str, dict[str, bool]]:
    """Only advertise a feature common to every discovered attachment of a runtime.

    Missing/old metadata or an undiscovered alias cannot be treated as support.
    This is advisory; the signed submission still enforces its exact scope.
    """
    if len(catalogs) != expected_count:
        return {}
    result: dict[str, dict[str, bool]] = {}
    for catalog in catalogs:
        capabilities = catalog.get("signed_v2_capabilities")
        for entry in catalog["runtimes"]:
            name = entry["name"]
            flags = capabilities.get(name) if isinstance(capabilities, dict) else None
            supported = (
                entry.get("available") is True
                and isinstance(flags, dict)
                and flags.get("signed_v2_idempotency") is True
            )
            if name not in result:
                result[name] = {"signed_v2_idempotency": supported}
            elif not supported:
                result[name]["signed_v2_idempotency"] = False
    return {name: flags for name, flags in result.items() if flags["signed_v2_idempotency"]}


def project_signed_v2_capabilities(
    entry: dict[str, Any], catalog: dict[str, Any]
) -> dict[str, Any]:
    """Only the new Core projects the private Bridge negotiation into MCP."""
    result = dict(entry)
    result.pop("signed_v2_continuation", None)
    result.pop("signed_v2_idempotency", None)
    capabilities = catalog.get("signed_v2_capabilities")
    flags = capabilities.get(entry["name"]) if isinstance(capabilities, dict) else None
    if (
        entry.get("available") is True
        and isinstance(flags, dict)
        and flags.get("signed_v2_idempotency") is True
    ):
        result["signed_v2_idempotency"] = True
    return result


class AgentBridgeUnavailable(AgentBridgeClientError):
    """The local bridge socket could not be reached safely."""


class AgentBridgeRemoteError(AgentBridgeClientError):
    """A normalized error returned by the bridge."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class AgentBridgeClient:
    def __init__(
        self,
        socket_path: Path,
        *,
        timeout_seconds: float = 15.0,
        server_pid_validator: Callable[[int], bool] | None = None,
    ):
        if not sys.platform.startswith("linux"):
            raise ValueError("Linux Agent Bridge client requires Linux")
        if not socket_path.is_absolute():
            raise ValueError("agent bridge socket path must be absolute")
        if timeout_seconds <= 0:
            raise ValueError("agent bridge timeout must be positive")
        if server_pid_validator is not None:
            raise ValueError("Bridge process validation is only available on Windows")
        self.socket_path = socket_path
        self.timeout_seconds = timeout_seconds

    async def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(method, str) or not method:
            raise ValueError("bridge method must be a non-empty string")
        request_id = f"mcp_{secrets.token_hex(12)}"
        request = {
            "protocol_version": PROTOCOL_VERSION,
            "request_id": request_id,
            "method": method,
            "params": params,
        }
        try:
            encoded = (
                json.dumps(
                    request,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode("utf-8")
                + b"\n"
            )
        except (TypeError, ValueError) as exc:
            raise AgentBridgeClientError("invalid bridge request payload") from exc
        if len(encoded) > MAX_REQUEST_BYTES:
            raise AgentBridgeClientError("bridge request exceeds configured limit")

        try:
            async with asyncio.timeout(self.timeout_seconds):
                return await self._exchange(encoded, request_id)
        except AgentBridgeRemoteError:
            raise
        except TimeoutError as exc:
            raise AgentBridgeUnavailable("agent bridge request timed out") from exc
        except (ConnectionError, OSError) as exc:
            raise AgentBridgeUnavailable("agent bridge is unavailable") from exc
        except ValueError as exc:
            raise AgentBridgeClientError("agent bridge returned an invalid response") from exc

    async def _exchange(self, encoded: bytes, request_id: str) -> dict[str, Any]:
        reader: asyncio.StreamReader | None = None
        writer: asyncio.StreamWriter | None = None
        try:
            reader, writer = await asyncio.open_unix_connection(
                path=str(self.socket_path),
                limit=MAX_RESPONSE_BYTES + 1,
            )
            writer.write(encoded)
            await writer.drain()
            raw = await reader.readline()
            if not raw:
                raise ConnectionError("agent bridge closed the connection")
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ValueError("agent bridge response exceeds configured limit")
            response = json.loads(raw, parse_constant=_reject_json_constant)
            return _parse_response(response, request_id)
        finally:
            if writer is not None:
                writer.close()
                try:
                    await writer.wait_closed()
                except (ConnectionError, OSError):
                    pass


def _parse_response(response: Any, request_id: str) -> dict[str, Any]:
    if not isinstance(response, dict):
        raise ValueError("agent bridge returned a non-object response")
    if response.get("request_id") != request_id:
        raise ValueError("agent bridge response request_id mismatch")
    ok = response.get("ok")
    if type(ok) is not bool:
        raise ValueError("agent bridge response has invalid ok field")

    if ok:
        if set(response) != {"request_id", "ok", "result"}:
            raise ValueError("agent bridge success response fields do not match protocol")
        result = response.get("result")
        if not isinstance(result, dict):
            raise ValueError("agent bridge result must be an object")
        return result

    if set(response) != {"request_id", "ok", "error"}:
        raise ValueError("agent bridge error response fields do not match protocol")
    error = response.get("error")
    if not isinstance(error, dict):
        raise ValueError("agent bridge error must be an object")
    code = error.get("code")
    message = error.get("message")
    if not isinstance(code, str) or not code or not isinstance(message, str):
        raise ValueError("agent bridge error fields are invalid")
    raise AgentBridgeRemoteError(code, message)


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")
