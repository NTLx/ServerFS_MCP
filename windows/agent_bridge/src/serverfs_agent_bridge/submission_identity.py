"""Private signed-v2 admission identities; no provider-native IDs in public payloads."""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass
from pathlib import Path

from .core_grants import core_workdir_policy_digest
from .errors import BridgeError
from .manifest import canonical_json, sha256_text
from .native_directory_identity import directory_identity
from .policy import WorkdirAgentPolicy, resolve_relative_cwd

_DIGEST = re.compile(r"[0-9a-f]{64}")
_RETRY_KEY = re.compile(r"v2\.([1-9][0-9]{0,11})\.([0-9a-f]{32})")
MAX_NEW_RETRY_SECONDS = 24 * 60 * 60


@dataclass(frozen=True)
class CoreExecutionIdentity:
    """Opaque digests supplied only by trusted, platform-local admission logic.

    The root digest identifies the native root object, not just an alias/path.
    The execution digest covers the validated policy, cwd and provider context.
    This type does not itself establish those identities.
    """

    root_digest: str
    execution_digest: str

    def __post_init__(self) -> None:
        if any(
            not isinstance(value, str) or _DIGEST.fullmatch(value) is None
            for value in (self.root_digest, self.execution_digest)
        ):
            raise BridgeError("CORE_NOT_AUTHORIZED", "Core capability is not authorized")


def measure_root_identity(root: Path) -> str:
    """Native root scope without requiring a provider account proof."""
    return _root_identity_digest(root, directory_identity(root))


def _root_identity_digest(root: Path, native: tuple[int, int, str]) -> str:
    return sha256_text(canonical_json({"path": os.path.normcase(str(root)), "native": native}))


def measure_execution_identity(
    *,
    policy: WorkdirAgentPolicy,
    cwd: Path,
    relative_cwd: str,
    runtime: str,
    profile: str,
    provider_digest: str,
    policy_revision: str,
) -> CoreExecutionIdentity:
    """Measure current native scope and bind a trusted adapter context digest.

    The provider digest must come from an adapter with an independently
    verified configuration/account identity. A runtime name alone is not proof.
    No caller-supplied directory identifiers or native session IDs are accepted.
    """
    require_submission_digest(provider_digest)
    require_submission_digest(policy_revision)
    if core_workdir_policy_digest(policy) != policy_revision:
        raise BridgeError("CORE_NOT_AUTHORIZED", "Core capability is not authorized")
    try:
        root = policy.host_path
        if root.resolve(strict=True) != root or cwd.resolve(strict=True) != cwd:
            raise ValueError("noncanonical scope")
        cwd.relative_to(root)
        root_native = directory_identity(root)
        cwd_native = directory_identity(cwd)
        # Recheck the root after measuring the descendant, and ensure the
        # authoritative path still resolves to the measured cwd.
        if (
            directory_identity(root) != root_native
            or resolve_relative_cwd(root, relative_cwd) != cwd
        ):
            raise ValueError("scope changed during measurement")
    except (OSError, ValueError, RuntimeError) as exc:
        raise BridgeError("CORE_NOT_AUTHORIZED", "Core directory identity is unavailable") from exc

    root_digest = _root_identity_digest(root, root_native)
    execution_digest = sha256_text(
        canonical_json(
            {
                "root": root_digest,
                "cwd": os.path.normcase(str(cwd)),
                "cwd_native": cwd_native,
                "relative_cwd": relative_cwd,
                "runtime": runtime,
                "profile": profile,
                "provider": provider_digest,
                "policy": policy_revision,
            }
        )
    )
    return CoreExecutionIdentity(root_digest, execution_digest)


@dataclass(frozen=True)
class CoreRetryKey:
    value: str
    expires_at: int

    @classmethod
    def parse(cls, value: str, *, now: float) -> CoreRetryKey:
        match = _RETRY_KEY.fullmatch(value) if isinstance(value, str) else None
        if match is None:
            raise BridgeError("INVALID_REQUEST", "invalid signed v2 idempotency key")
        if type(now) not in (int, float) or not math.isfinite(now):
            raise BridgeError("CORE_NOT_AUTHORIZED", "Core capability is not authorized")
        expires_at = int(match.group(1))
        if expires_at <= now:
            raise BridgeError("AGENT_IDEMPOTENCY_EXPIRED", "idempotency key has expired")
        return cls(value, expires_at)

    def validate_new(self, *, now: float, retention_seconds: int) -> None:
        # Reparse to reject fabricated dataclass instances and expired claims.
        parsed = self.parse(self.value, now=now)
        if parsed.expires_at != self.expires_at:
            raise BridgeError("INVALID_REQUEST", "invalid signed v2 idempotency key")
        if type(retention_seconds) is not int or retention_seconds < 1:
            raise BridgeError("INVALID_REQUEST", "invalid retry retention duration")
        if self.expires_at > now + min(MAX_NEW_RETRY_SECONDS, retention_seconds):
            raise BridgeError("INVALID_REQUEST", "idempotency key expiration exceeds retry window")


def require_submission_digest(value: str | None) -> str:
    if not isinstance(value, str) or _DIGEST.fullmatch(value) is None:
        raise BridgeError("INVALID_REQUEST", "invalid submission fingerprint")
    return value
