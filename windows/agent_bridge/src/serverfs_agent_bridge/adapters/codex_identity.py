"""Private Codex app-server evidence, never public authorization on its own.

A connection exposes observations, not an atomic reservation of provider state.
The service must bind the observation to durable task identity and revalidate it
on the execution connection before starting/resuming a thread and a turn.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .codex_transport import CodexConnection

_TIMEOUT_SECONDS = 10
_TERMINAL_TURNS = ("completed", "failed", "interrupted")


def _bounded_id(value: Any) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= 512
        and value == value.strip()
        and not any(ord(c) < 32 or ord(c) == 127 for c in value)
    )


def _account_snapshot(value: Any) -> dict[str, str] | None:
    if not isinstance(value, dict) or value.get("requiresOpenaiAuth") is not True:
        return None
    account = value.get("account")
    routing = value.get("workspaceRouting")
    if (
        not isinstance(account, dict)
        or account.get("type") != "chatgpt"
        or not _bounded_id(value.get("userId"))
        or not isinstance(routing, dict)
        or not _bounded_id(routing.get("chatgptAccountId"))
        or routing.get("accountRoutingOverride") not in ("us", "us_cr", "NO_CONSTRAINT")
    ):
        return None
    origin = routing.get("backendOrigin")
    if not _bounded_id(origin):
        return None
    parsed = urlsplit(origin)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        return None
    # Accessing port also rejects malformed/out-of-range ports.
    port = parsed.port or 443
    return {
        "mode": "chatgpt",
        "user": value["userId"],
        "workspace": routing["chatgptAccountId"],
        "backend_origin": f"{parsed.hostname.lower()}:{port}",
        "routing": routing["accountRoutingOverride"],
    }


async def observe_codex_context(
    connection: CodexConnection,
    *,
    cwd: Path,
    expected_home: Path,
    use_proxy: bool,
    binding_key: bytes,
) -> str | None:
    """Return a private keyed digest of a stable observed Codex context.

    Only ChatGPT-authenticated built-in OpenAI routing is covered initially.
    The RPC response may contain private configuration values: keep it in
    memory, never log/return them, and HMAC rather than persist raw values or
    an unkeyed digest. The key must be stable and private to the Bridge.
    Missing/redacted identity, unsupported account modes, transport failures,
    or a changing account snapshot are not accepted as evidence.
    """
    if type(binding_key) is not bytes or len(binding_key) < 32 or type(use_proxy) is not bool:
        return None
    try:
        if (
            not _bounded_id(connection.server_version)
            or not _bounded_id(connection.codex_home)
            or Path(connection.codex_home).resolve(strict=True)
            != expected_home.resolve(strict=True)
            or cwd.resolve(strict=True) != cwd
            or not cwd.is_dir()
        ):
            return None
        async with asyncio.timeout(_TIMEOUT_SECONDS):
            before = _account_snapshot(
                await connection.request("account/read", {"refreshToken": False})
            )
            if before is None:
                return None
            config = await connection.request(
                "config/read", {"cwd": str(cwd), "includeLayers": False}
            )
            requirements = await connection.request("configRequirements/read", {})
            # config/read may expose null for an implicit provider. Resolve
            # the actual default through the provider's supported read API.
            providers = await connection.request("modelProvider/list", {})
            after = _account_snapshot(
                await connection.request("account/read", {"refreshToken": False})
            )
        if (
            before != after
            or not isinstance(config, dict)
            or not isinstance(config.get("config"), dict)
            or "model_provider" not in config["config"]
            or config["config"]["model_provider"] not in (None, "openai")
            or not isinstance(providers, dict)
            or providers.get("defaultProviderId") != "openai"
            or not isinstance(config.get("origins"), dict)
            or not isinstance(requirements, dict)
            or "requirements" not in requirements
            or (
                requirements["requirements"] is not None
                and not isinstance(requirements["requirements"], dict)
            )
        ):
            return None
        encoded = json.dumps(
            {
                "format": 1,
                "account": before,
                "effective_config": config["config"],
                "config_origins": config["origins"],
                "selected_provider": providers["defaultProviderId"],
                "requirements": requirements["requirements"],
                "server_version": connection.server_version,
                "codex_home": str(expected_home.resolve(strict=True)),
                "cwd": str(cwd),
                "use_proxy": use_proxy,
            },
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        return hmac.new(
            binding_key, b"serverfs-codex-context\\0" + encoded, hashlib.sha256
        ).hexdigest()
    except Exception:
        # No provider error or private input is returned through this boundary.
        # asyncio.CancelledError inherits BaseException and is not swallowed.
        return None


async def observe_codex_session(
    connection: CodexConnection,
    *,
    native_session_id: str,
    native_turn_id: str,
    cwd: Path,
) -> bool:
    """Observe the exact latest terminal native turn and unchanged cwd.

    This intentionally does not prove account identity or exclusive access;
    callers must establish those independently, and never reuse this bool as
    a durable capability. Read-only RPC; no thread/resume or turn/start.
    """
    if not _bounded_id(native_session_id) or not _bounded_id(native_turn_id):
        return False
    try:
        async with asyncio.timeout(_TIMEOUT_SECONDS):
            result = await connection.request(
                "thread/read", {"threadId": native_session_id, "includeTurns": True}
            )
        thread = result.get("thread") if isinstance(result, dict) else None
        if (
            not isinstance(thread, dict)
            or thread.get("id") != native_session_id
            or thread.get("ephemeral") is not False
            or thread.get("modelProvider") != "openai"
            or not isinstance(thread.get("cwd"), str)
            or Path(thread["cwd"]).resolve(strict=True) != cwd
            or cwd.resolve(strict=True) != cwd
        ):
            return False
        status = thread.get("status")
        # New signed-v2 evidence requires the actual tagged protocol, not a
        # legacy string or merely the generic recovery classification.
        if not isinstance(status, dict) or status.get("type") not in ("idle", "notLoaded"):
            return False
        turns = thread.get("turns")
        if not isinstance(turns, list) or not turns:
            return False
        seen = set()
        for turn in turns:
            if (
                not isinstance(turn, dict)
                or not _bounded_id(turn.get("id"))
                or turn["id"] in seen
                or turn.get("status") not in _TERMINAL_TURNS
            ):
                return False
            seen.add(turn["id"])
        return turns[-1]["id"] == native_turn_id
    except Exception:
        return False
