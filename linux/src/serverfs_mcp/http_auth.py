"""Static API Key authentication for the optional Streamable HTTP ingress."""

from __future__ import annotations

import hmac
from urllib.parse import parse_qsl

from starlette.types import ASGIApp, Receive, Scope, Send


class _InvalidCredential(ValueError):
    """Internal marker for missing, malformed or ambiguous credentials."""


def _authorization_values(scope: Scope) -> list[str]:
    return [
        value.decode("latin-1")
        for name, value in scope.get("headers", [])
        if name.lower() == b"authorization"
    ]


def _query_key_values(scope: Scope) -> list[str]:
    try:
        raw_query = scope.get("query_string", b"").decode("ascii")
        pairs = parse_qsl(
            raw_query,
            keep_blank_values=True,
            encoding="utf-8",
            errors="strict",
        )
    except (UnicodeDecodeError, ValueError) as exc:
        raise _InvalidCredential from exc
    return [value for name, value in pairs if name == "key"]


def _credential_from_scope(scope: Scope) -> str:
    authorization = _authorization_values(scope)
    query_keys = _query_key_values(scope)

    if len(authorization) > 1 or len(query_keys) > 1:
        raise _InvalidCredential
    if authorization and query_keys:
        raise _InvalidCredential

    if authorization:
        parts = authorization[0].split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1]:
            raise _InvalidCredential
        return parts[1]

    if query_keys and query_keys[0]:
        return query_keys[0]

    raise _InvalidCredential


async def _send_unauthorized(send: Send) -> None:
    body = b"Unauthorized"
    await send(
        {
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"text/plain; charset=utf-8"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class PrivateHTTPResponseMiddleware:
    """Do not allow private MCP response data to be stored by HTTP caches."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        async def private_send(message):
            if message["type"] == "http.response.start":
                headers = [
                    (name, value)
                    for name, value in message.get("headers", [])
                    if name.lower() != b"cache-control"
                ]
                # Retain no-transform for legacy SSE while prohibiting storage
                # of both legacy streams and modern JSON responses.
                headers.append((b"cache-control", b"private, no-store, no-transform"))
                message = {**message, "headers": headers}
            await send(message)

        await self._app(scope, receive, private_send)


def managed_probe_token(scope: Scope) -> str | None:
    """Read the readiness token only from a stateless modern MCP POST."""
    headers = scope.get("headers", [])
    tokens = [value for name, value in headers if name.lower() == b"x-serverfs-managed-probe"]
    if not tokens:
        return None
    versions = [value for name, value in headers if name.lower() == b"mcp-protocol-version"]
    if (
        len(tokens) != 1
        or scope.get("method") != "POST"
        or versions != [b"2026-07-28"]
        or any(name.lower() == b"mcp-session-id" for name, _ in headers)
    ):
        raise ValueError("invalid Shared readiness transport")
    try:
        return tokens[0].decode("ascii")
    except UnicodeDecodeError:
        raise ValueError("invalid Shared readiness probe") from None


async def restrict_managed_probe(ctx, call_next):
    """Enforce the exact RPC allowlist on the SDK-decoded message, not claimed headers."""
    from mcp.shared.exceptions import MCPError
    from mcp_types import INVALID_REQUEST
    from starlette.requests import Request

    if not isinstance(ctx.request, Request):
        raise MCPError(INVALID_REQUEST, "managed Shared request transport is unverified")
    try:
        token = managed_probe_token(ctx.request.scope)
    except ValueError:
        raise MCPError(INVALID_REQUEST, "invalid Shared readiness transport") from None
    if token is not None:
        params = ctx.params or {}
        allowed = ctx.method == "tools/list" or (
            ctx.method == "tools/call"
            and params.get("name") == "list_workdirs"
            and params.get("arguments", {}) == {}
        )
        if not allowed:
            raise MCPError(INVALID_REQUEST, "operation outside Shared readiness scope")
    return await call_next(ctx)


class StaticAPIKeyMiddleware:
    """Require one configured API Key before dispatching an HTTP request."""

    def __init__(self, app: ASGIApp, api_key: str) -> None:
        if not api_key:
            raise ValueError("StaticAPIKeyMiddleware requires a non-empty API key")
        self._app = app
        self._api_key = api_key

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        try:
            candidate = _credential_from_scope(scope)
        except _InvalidCredential:
            await _send_unauthorized(send)
            return

        if not hmac.compare_digest(candidate, self._api_key):
            await _send_unauthorized(send)
            return

        await self._app(scope, receive, send)


class ManagedActivationMiddleware:
    """Refuse new HTTP admissions when the loaded managed revision is fenced.

    This does not cancel requests admitted earlier. The operator must still
    stop the exact Core process and prove quiescence before publication.
    Authentication stays outside this middleware.
    """

    def __init__(
        self,
        app: ASGIApp,
        directory,
        revision: str,
        *,
        shared_commit: tuple[object, str, str] | None = None,
    ) -> None:
        self._app = app
        self._directory = directory
        self._revision = revision
        self._shared_commit = shared_commit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            from .managed_activation import (
                require_activation,
                require_shared_commit_admission,
                require_shared_probe_admission,
            )

            try:
                if self._shared_commit is None:
                    require_activation(self._directory, self._revision)
                else:
                    commit_directory, core_id, owner_revision = self._shared_commit
                    probe_token = managed_probe_token(scope)
                    if probe_token is not None:
                        require_shared_probe_admission(
                            commit_directory,
                            self._directory,
                            core_id,
                            owner_revision,
                            self._revision,
                            probe_token,
                        )
                    else:
                        require_shared_commit_admission(
                            commit_directory,
                            self._directory,
                            core_id,
                            owner_revision,
                            self._revision,
                        )
            except (ValueError, OSError):
                body = b"Service Unavailable"
                await send(
                    {
                        "type": "http.response.start",
                        "status": 503,
                        "headers": [
                            (b"content-type", b"text/plain; charset=utf-8"),
                            (b"content-length", str(len(body)).encode("ascii")),
                            (b"cache-control", b"no-store"),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
        await self._app(scope, receive, send)
