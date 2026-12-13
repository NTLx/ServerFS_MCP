"""Windows Named Pipe client for the host-side ServerFS Agent Bridge.

Verify server SID and, when configured, owner generation before writing a request.
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = 1
MAX_REQUEST_BYTES = 1_048_576
MAX_RESPONSE_BYTES = 1_048_576
PIPE_PREFIX = "\\\\.\\pipe\\"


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
        if sys.platform != "win32":
            raise ValueError("Windows Agent Bridge client requires Windows")
        if not socket_path.is_absolute():
            raise ValueError("agent bridge socket path must be absolute")
        if not str(socket_path).startswith(PIPE_PREFIX):
            raise ValueError("agent bridge endpoint must be a named pipe on Windows")
        if timeout_seconds <= 0:
            raise ValueError("agent bridge timeout must be positive")
        if server_pid_validator is not None and not callable(server_pid_validator):
            raise ValueError("Bridge process validation is only available on Windows")
        self.socket_path = socket_path
        self.timeout_seconds = timeout_seconds
        self._server_pid_validator = server_pid_validator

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
        return await self._exchange_pipe(encoded, request_id)

    async def _exchange_pipe(self, encoded: bytes, request_id: str) -> dict[str, Any]:
        """Exchange over the Named Pipe after verifying the server identity.

        Every Win32 call is blocking, so it runs on a worker thread against one deadline for
        the whole request: the event loop stays free, and no thread can outlive the timeout.
        The server's SID is measured and asserted before a request byte is written, because
        being able to open the pipe proves nothing (§12).
        """
        from . import windows_agent_pipe as transport

        deadline = time.monotonic() + self.timeout_seconds
        connection = await asyncio.to_thread(
            transport.BridgePipe.open, str(self.socket_path), deadline=deadline
        )
        try:
            identity = await asyncio.to_thread(connection.server_identity)
            expected_sid = await asyncio.to_thread(transport.current_user_sid)
            if identity.user_sid != expected_sid:
                # Deliberately no SID, PID or path in the message: identity is measured evidence,
                # not something to publish through the MCP surface (§11).
                raise AgentBridgeUnavailable("the agent bridge pipe is owned by another identity")
            if self._server_pid_validator is not None:
                try:
                    same_generation = await asyncio.to_thread(
                        self._server_pid_validator, identity.process_id
                    )
                except Exception as exc:  # noqa: BLE001 - private OS details never escape
                    raise AgentBridgeUnavailable(
                        "the agent bridge owner generation could not be verified"
                    ) from exc
                if not same_generation:
                    # A live same-SID legacy Bridge must NEVER pass new-owner readiness.
                    raise AgentBridgeUnavailable(
                        "the agent bridge pipe belongs to a different owner generation"
                    )
            await asyncio.to_thread(connection.write_all, encoded, deadline=deadline)
            raw = await asyncio.to_thread(
                connection.read_line, limit=MAX_RESPONSE_BYTES + 1, deadline=deadline
            )
        finally:
            connection.close()
        return _response_result(raw, request_id)


def _response_result(raw: bytes, request_id: str) -> dict[str, Any]:
    if not raw:
        raise ConnectionError("agent bridge closed the connection")
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError("agent bridge response exceeds configured limit")
    response = json.loads(raw, parse_constant=_reject_json_constant)
    return _parse_response(response, request_id)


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
