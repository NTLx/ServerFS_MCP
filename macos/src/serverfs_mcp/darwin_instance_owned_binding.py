"""macOS v0.25 owned Core -> Bridge startup identity and policy gate.

No launchd action. A named Core may only address its *own* independently
derived Bridge when its private manifest, TOML digest, Bridge policy and
environment all agree. Default macOS and all Windows wiring is unchanged.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import traceback
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from . import darwin_service
from .darwin_instance_bridge_identity import named_owned_bridge_resources
from .darwin_instance_owned_staging import check_owned_bridge_policy
from .darwin_instance_runtime import (
    DarwinInstanceRuntimeError,
    _check_dir,
    _check_path,
    _check_private_file,
    _managed_owned_protocol,
    _service_supported,
)
from .darwin_instances import instance_service_home
from .instance_identity import InstanceIdentity
from .native_config import load_native_config

OWNER = "v0.25-named-owned-core"
INSTANCE_ENV = "SERVERFS_MACOS_INSTANCE_ID"


class DarwinOwnedBindingError(ValueError):
    """The named Core's independent Bridge identity cannot be proven."""


def _owned_service_supported(key: str) -> bool:
    if key == "agent-bridge":
        return True
    try:
        return _service_supported(key)
    except DarwinInstanceRuntimeError:
        return False


def managed_owned_binding_snapshot(root: Path, manifest: dict, resources) -> dict:
    """Read the protocol-specific installed binding without creating authority."""
    from .darwin_owned_v2_bootstrap import _read_private_json

    protocol = _managed_owned_protocol(manifest)
    if protocol == "v2":
        return _read_private_json(root / "owned-bridge-v2-binding.json", max_bytes=16_384)
    if protocol != "v1" or os.path.lexists(root / "owned-bridge-v2-binding.json"):
        raise DarwinOwnedBindingError("managed Owned protocol differs")
    bridge = _read_private_json(resources.config_path, max_bytes=1_048_576)
    owner_root = resources.config_path.parent
    installation = _read_private_json(
        owner_root / "owner-installation.json",
        max_bytes=1_048_576,
        mode=0o400,
    )
    ledger = _read_private_json(owner_root / "owner-scope.json", max_bytes=1_048_576)
    generation = bridge.get("managed_generation")
    if (
        bridge.get("protocol_mode", "v1") != "v1"
        or bridge.get("bridge_id") is not None
        or installation
        != {
            "schema_version": 1,
            "owner_id": manifest["instance_id"],
            "protocol_mode": "v1",
            "bridge_mode": "owned",
        }
        or not isinstance(generation, str)
        or not re.fullmatch(r"[0-9a-f]{32}", generation)
        or ledger.get("prepared_generation") != generation
        or os.path.lexists(resources.state_dir / "core-grants.json")
    ):
        raise DarwinOwnedBindingError("managed v1 binding differs")
    return {"generation": generation, "installation": installation, "ledger": ledger}


@dataclass(frozen=True)
class ManagedV1Admission:
    core_root: Path
    owner_state: Path
    revision: str
    generation: str
    core_transaction: str
    owner_transaction: str

    def check(self, _scope=None):
        from .managed_activation import owner_generation_revision, require_activation

        core = require_activation(self.core_root, self.revision)
        owner = require_activation(self.owner_state, owner_generation_revision(self.generation))
        if (
            core.transaction != self.core_transaction
            or owner.transaction != self.owner_transaction
            or (
                owner.phase == "authorized"
                and (core.phase != "authorized" or core.transaction != owner.transaction)
            )
            or require_activation(self.core_root, self.revision) != core
            or require_activation(self.owner_state, owner_generation_revision(self.generation))
            != owner
        ):
            raise DarwinOwnedBindingError("managed v1 admission changed")


def resolve_owned_core_binding(
    identity: InstanceIdentity,
    config_path: Path,
    port: int,
    **kwargs,
) -> tuple[str, Path]:
    socket, locks, _ = resolve_owned_v1_startup(identity, config_path, port, **kwargs)
    return socket, locks


def resolve_owned_v1_startup(
    identity: InstanceIdentity,
    config_path: Path,
    port: int,
    *,
    home: Path | None = None,
    default_bridge_config: Path | None = None,
    environ: Mapping[str, str] | None = None,
    staged: bool = False,
    expected_policy: tuple | None = None,
) -> tuple[str, Path, ManagedV1Admission | None]:
    """Verify a named owned Core and return its immutable socket/lease identity.

    The instance ID comes from an explicit Core serve argument, not a stray
    ambient environment variable. Call this before any MCP/HTTP tool
    registration. The Bridge itself is never started by this function.
    """
    if identity.instance_id == "default" or identity.bridge_mode != "owned":
        raise DarwinOwnedBindingError("named owned Bridge identity required")
    if identity.bridge_id != identity.instance_id:
        raise DarwinOwnedBindingError("owned Bridge identity must equal Core identity")
    if type(port) is not int or not 1 <= port <= 65535:
        raise DarwinOwnedBindingError("owned Core HTTP port is invalid")
    root = instance_service_home(identity, home=home)
    try:
        _check_dir(root, private=True)
        manifest_path = root / "services.json"
        _check_private_file(manifest_path)
        document = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise DarwinOwnedBindingError("owned Core private manifest cannot be verified") from exc
    if (
        not isinstance(document, dict)
        or document.get("schema_version") != 1
        or document.get("owner") != OWNER
        or document.get("instance_id") != identity.instance_id
        or document.get("bridge_mode") != "owned"
        or document.get("bridge_id") != identity.instance_id
        or not isinstance(document.get("services"), dict)
        or not {"http-origin", "agent-bridge"} <= set(document["services"])
        or any(not _owned_service_supported(key) for key in document["services"])
        or not isinstance(document.get("core"), dict)
        or document["core"].get("port") != port
    ):
        raise DarwinOwnedBindingError("owned Core private manifest identity mismatch")

    core = document["core"]
    managed = core.get("policy_mode") == "managed-owned"
    bridge_spec = document["services"]["agent-bridge"]
    if not isinstance(bridge_spec, dict):
        raise DarwinOwnedBindingError("owned Bridge spec is invalid")
    marker = bridge_spec.get("protocol_mode")
    try:
        protocol = _managed_owned_protocol(document) if managed else None
    except DarwinInstanceRuntimeError as exc:
        raise DarwinOwnedBindingError("owned v1 protocol selection differs") from exc
    if (
        (managed and protocol != "v1")
        or (
            not managed
            and (
                marker is not None
                or "policy_mode" in core
                or "agent_protocol" in core
                or os.path.lexists(root / "activation.json")
            )
        )
        or (staged and not managed)
    ):
        raise DarwinOwnedBindingError("owned v1 protocol or activation marker differs")
    candidate = None
    raw_config = Path(config_path).expanduser()
    try:
        _check_path(raw_config, kind="owned Core TOML")
        resolved_config = raw_config.resolve(strict=True)
        if managed:
            from .darwin_instance_runtime import _managed_owned_candidate

            candidate = _managed_owned_candidate(identity, document, root)
            config_bytes = candidate.snapshot.raw
            workdirs, settings = candidate.workdirs, candidate.settings
        else:
            config_bytes = resolved_config.read_bytes()
            workdirs, settings = load_native_config(resolved_config)
        if expected_policy is not None and (
            tuple(workdirs) != tuple(expected_policy[0]) or settings != expected_policy[1]
        ):
            raise ValueError("loaded Core policy changed")
    except (OSError, ValueError) as exc:
        raise DarwinOwnedBindingError("owned Core TOML cannot be verified") from exc
    if not settings.bridge_required or not workdirs:
        raise DarwinOwnedBindingError("owned Core must enable Agent or Repo Ops in TOML")
    if (
        core.get("config") != str(resolved_config)
        or (managed and resolved_config != root / "serverfs.toml")
        or (not managed and core.get("sha256") != hashlib.sha256(config_bytes).hexdigest())
    ):
        raise DarwinOwnedBindingError("owned Core TOML digest or location drift")

    services = document["services"]
    core_spec = services["http-origin"]
    bridge_spec = services["agent-bridge"]
    if not isinstance(core_spec, dict) or not isinstance(bridge_spec, dict):
        raise DarwinOwnedBindingError("owned Core/Bridge service specs are invalid")
    expected_core_args = [
        "-m",
        "serverfs_mcp.cli",
        "serve",
        "--transport",
        "streamable-http",
        "--config",
        str(resolved_config),
        "--http-port",
        str(port),
        "--macos-instance",
        identity.instance_id,
    ]
    if (
        core_spec.get("arguments") != expected_core_args
        or core_spec.get("environment_file") != str(root / "http-origin-environment.json")
        or core_spec.get("origin_owner") != "independent-core"
    ):
        raise DarwinOwnedBindingError("owned Core launch arguments are untrusted")

    resources = named_owned_bridge_resources(identity, home=home)
    bridge_python_raw = bridge_spec.get("bridge_python")
    if not isinstance(bridge_python_raw, str) or not bridge_python_raw:
        raise DarwinOwnedBindingError("owned Bridge executable identity is invalid")
    bridge_python = Path(bridge_python_raw)
    if (
        not bridge_python.is_absolute()
        or not bridge_python.is_file()
        or not os.access(bridge_python, os.X_OK)
        or bridge_spec.get("executable") != core_spec.get("executable")
        or bridge_spec.get("arguments")
        != [
            "-B",
            "-m",
            "serverfs_mcp.darwin_owned_bridge_supervisor",
            "--instance",
            identity.instance_id,
        ]
        or bridge_spec.get("bridge_config") != str(resources.config_path)
        or bridge_spec.get("environment_file") is not None
        or bridge_spec.get("origin_owner") != "independent-bridge"
    ):
        raise DarwinOwnedBindingError("owned Bridge launch arguments are untrusted")
    try:
        _check_private_file(root / "http-origin-environment.json")
        snapshot = json.loads((root / "http-origin-environment.json").read_text())
    except (OSError, ValueError, UnicodeError) as exc:
        raise DarwinOwnedBindingError("owned Core private environment is invalid") from exc
    if (
        not isinstance(snapshot, dict)
        or snapshot.get("SERVERFS_DATA_HOME") != str(root / "data")
        or snapshot.get("SERVERFS_FILE_INGRESS_ENABLED") != "false"
    ):
        raise DarwinOwnedBindingError("owned Core private environment is not isolated")

    env = os.environ if environ is None else environ
    if env.get(INSTANCE_ENV, "") not in ("", identity.instance_id):
        raise DarwinOwnedBindingError("named Core environment identity disagrees")
    if env.get("SERVERFS_DATA_HOME", str(root / "data")) != str(root / "data"):
        raise DarwinOwnedBindingError("owned Core data home does not match manifest")
    if env.get("SERVERFS_FILE_INGRESS_ENABLED", "false") != "false":
        raise DarwinOwnedBindingError("owned Core must disable shared file ingress")
    expected_socket = str(resources.socket_path)
    if env.get("SERVERFS_AGENT_BRIDGE_SOCKET", expected_socket) != expected_socket:
        raise DarwinOwnedBindingError("owned Core socket injection disagrees")
    if env.get("SERVERFS_AGENT_LOCK_DIR", str(resources.lock_dir)) != str(resources.lock_dir):
        raise DarwinOwnedBindingError("owned Core lock directory injection disagrees")

    # Optional Connector entries are not arbitrary executable permissions:
    # validate their pinned argv, private credentials and Core port binding.
    from .darwin_instance_runtime import (
        _verify_cloudflare_spec,
        _verify_openai_spec,
    )

    try:
        _verify_cloudflare_spec(root, document, port)
        _verify_openai_spec(root, document, port)
    except (
        DarwinInstanceRuntimeError,
        darwin_service.DarwinServiceError,
        OSError,
        ValueError,
        TypeError,
    ) as exc:
        raise DarwinOwnedBindingError(
            "owned Connector arguments or credentials are invalid"
        ) from exc

    from .darwin_owned_v2_bootstrap import _read_private_json

    try:
        bridge_config = _read_private_json(resources.config_path, max_bytes=1_048_576)
    except (OSError, ValueError, UnicodeError) as exc:
        raise DarwinOwnedBindingError("owned Bridge protocol mode cannot be verified") from exc
    if (
        not isinstance(bridge_config, dict)
        or bridge_config.get("protocol_mode", "v1") != "v1"
        or bridge_config.get("bridge_id") is not None
    ):
        raise DarwinOwnedBindingError("owned v2 Bridge requires its signed Core client route")
    generation = bridge_config.get("managed_generation")
    if not managed and generation is not None:
        raise DarwinOwnedBindingError("managed v1 Bridge requires a managed Core")
    admission = None
    try:
        if managed:
            from .darwin_instance_runtime import _managed_owned_candidate
            from .managed_activation import (
                ActivationRecord,
                owner_generation_revision,
                read_record,
                require_activation,
            )
            from .managed_policy_input import owned_core_revision

            if not isinstance(generation, str) or not re.fullmatch(r"[0-9a-f]{32}", generation):
                raise ValueError("managed v1 generation differs")
            binding = managed_owned_binding_snapshot(root, document, resources)
            if binding["generation"] != generation:
                raise ValueError("managed v1 binding generation differs")
            revision = owned_core_revision(candidate, generation)
            owner_revision = owner_generation_revision(generation)
            if staged:
                core_gate = read_record(root)
                owner_gate = read_record(resources.state_dir)
                if core_gate != ActivationRecord(
                    "blocked", revision, generation
                ) or owner_gate != ActivationRecord("blocked", owner_revision, generation):
                    raise ValueError("managed v1 initial state differs")
            else:
                core_gate = require_activation(root, revision)
                owner_gate = require_activation(resources.state_dir, owner_revision)
                admission = ManagedV1Admission(
                    root,
                    resources.state_dir,
                    revision,
                    generation,
                    core_gate.transaction,
                    owner_gate.transaction,
                )
                admission.check()
        check_owned_bridge_policy(
            identity,
            resolved_config,
            bridge_python,
            home=home,
            default_bridge_config=default_bridge_config,
            **(
                {"staged_generation" if staged else "attached_generation": generation}
                if managed
                else {}
            ),
        )
        if managed and (
            _read_private_json(manifest_path, max_bytes=1_048_576) != document
            or _read_private_json(resources.config_path, max_bytes=1_048_576) != bridge_config
            or _managed_owned_candidate(identity, document, root) != candidate
            or managed_owned_binding_snapshot(root, document, resources) != binding
            or read_record(root) != core_gate
            or read_record(resources.state_dir) != owner_gate
        ):
            raise ValueError("managed v1 startup inputs changed")
        if admission is not None:
            admission.check()
    except (OSError, ValueError) as exc:
        detail = re.fullmatch(
            r"named Bridge policy is stale or its identity is invalid "
            r"\(([A-Za-z][A-Za-z0-9_]*) at ([A-Za-z0-9_.-]+:\d+)\)",
            str(exc),
        )
        overlap = re.fullmatch(
            r"(?:independent Bridges cannot claim overlapping writable workdirs|"
            r"same Bridge has overlapping writable workdir leases) "
            r"\('([^'\r\n]{1,64})', '([^'\r\n]{1,64})'\)",
            str(exc),
        )
        frames = traceback.extract_tb(exc.__traceback__)
        location = (
            f"{Path(frames[-1].filename).name}:{frames[-1].lineno}" if frames else "unknown:0"
        )
        reason = f" ({detail.group(1)} at {detail.group(2)})" if detail else ""
        if overlap:
            reason = f" (overlapping workdirs {overlap.group(1)!r} and {overlap.group(2)!r})"
        raise DarwinOwnedBindingError(
            f"owned Bridge policy or admission is unverified at {location}{reason}"
        ) from exc
    return expected_socket, resources.lock_dir, admission
