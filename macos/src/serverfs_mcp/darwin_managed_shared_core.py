"""Local managed Shared Core lifecycle; the owner is never controlled here."""

from __future__ import annotations

import asyncio
import hashlib
import stat
from dataclasses import dataclass, field
from pathlib import Path

from . import darwin_instance_runtime as runtime
from .agent_lifecycle import render_request_from_config
from .darwin_instances import instance_service_home
from .darwin_owned_v2_bootstrap import _read_private_json
from .darwin_shared_binding_private import load_shared_core_binding
from .managed_activation import (
    ActivationError,
    apply_activation,
    read_record,
    read_shared_probe_token,
    require_shared_owner_admission,
    require_shared_owner_commit_admission,
    require_shared_topology,
)
from .managed_policy_input import PolicyCandidate, capture_candidate, owned_core_revision


@dataclass(frozen=True)
class SharedCapture:
    candidate: PolicyCandidate = field(repr=False)
    manifest: dict = field(repr=False)
    binding: object = field(repr=False)
    owner: dict = field(repr=False)
    auth: dict = field(repr=False)
    owner_directory: Path
    owner_gate: object
    socket_identity: tuple[int, int]
    revision: str


def require_shared_policy(candidate, binding, owner) -> None:
    """Exact local policy projection; independent of native process admission."""
    request = render_request_from_config(candidate.workdirs, candidate.settings)
    grants = binding.grants or (binding.grant,)
    aliases = {g.workdir_alias for g in grants}
    if aliases != {w.alias for w in candidate.workdirs}:
        raise ActivationError("managed Shared alias inventory differs")
    actual = owner.get("workdirs")
    if not isinstance(actual, list) or not all(isinstance(row, dict) for row in actual):
        raise ActivationError("managed Shared owner policy differs")
    selected = {row.get("alias"): row for row in actual if row.get("alias") in aliases}
    expected = {row["alias"]: row for row in request["workdirs"]}
    if (
        set(selected) != aliases
        or any(selected[name] != expected[name] for name in aliases)
        or len({row.get("alias") for row in actual}) != len(actual)
    ):
        raise ActivationError("managed Shared owner policy change requires owner authorization")
    for name in ("codex", "claude", "qoder"):
        wanted = request.get("runtimes", {}).get(name)
        existing = owner.get(name, {})
        if not isinstance(existing, dict) or (
            any(existing.get(k) != v for k, v in wanted.items())
            if wanted is not None
            else existing.get("enabled", False)
        ):
            raise ActivationError("managed Shared runtime policy differs")
    if any(
        owner.get("limits", {}).get(k) != v for k, v in request.get("limits", {}).items()
    ) or owner.get("acp_profiles", []) != request.get("acp_profiles", []):
        raise ActivationError("managed Shared lifecycle policy differs")
    for grant in grants:
        if str(grant.workdir_path) != expected[grant.workdir_alias]["host_path"]:
            raise ActivationError("managed Shared workdir identity differs")


def capture_managed_shared_core(
    identity, manifest, root, *, home=None, allow_coordinated=False
) -> SharedCapture:
    """Require exact independently admitted policy and native binding.

    First slice accepts only attached Agent workdirs (no unmanaged file roots
    or Repo Ops). Owner/runtime settings and write scope cannot change through
    a Core-only operation. The Bridge still independently verifies every RPC.
    """
    if (
        identity.bridge_mode != "shared"
        or identity.bridge_id in {None, "default", identity.instance_id}
        or root != instance_service_home(identity, home=home)
        or not runtime._shared_collision_owner_valid(manifest, identity.instance_id)
        or manifest["bridge_id"] != identity.bridge_id
        or manifest["core"].get("policy_mode") != "managed-shared"
        or manifest["core"]["config"] != str(root / "serverfs.toml")
        or _read_private_json(root / "services.json", max_bytes=1_048_576) != manifest
    ):
        raise ActivationError("managed Shared installation differs")
    binding_path = root / "shared-bridge-binding.json"
    raw = _read_private_json(binding_path, max_bytes=16_384)
    socket_path = Path(raw["socket_path"])
    binding = load_shared_core_binding(
        identity=identity,
        trusted_core_home=root,
        binding_path=binding_path,
        expected_socket_path=socket_path,
    )
    if binding.managed_generation is None:
        raise ActivationError("managed Shared binding lacks generation")
    owner_path = binding.bridge_config_path
    owner = _read_private_json(owner_path, max_bytes=1_048_576)
    owner_directory = owner_path.parent / "state"
    if (
        owner.get("bridge_id") != identity.bridge_id
        or owner.get("protocol_mode") != "v2"
        or owner.get("lease_key") != "alias"
        or owner.get("managed_generation") != binding.managed_generation
        or owner.get("state_dir") != str(owner_directory)
        or owner.get("lock_dir") != str(owner_path.parent / "locks")
        or owner.get("socket_path") != str(socket_path)
        or owner.get("enable_fake_runtime", False) is not False
    ):
        raise ActivationError("managed Shared owner identity differs")
    owner_revision = hashlib.sha256(
        b"serverfs-owner-generation-v1\0" + bytes.fromhex(binding.managed_generation)
    ).hexdigest()
    candidate = capture_candidate(
        root,
        protected_directories=(
            *runtime._managed_protected(root, identity.instance_id),
            Path(manifest["core"]["source_env_parent"]),
            owner_path.parent,
        ),
    )
    if (
        not candidate.settings.bridge_required
        or candidate.settings.repo_ops_enabled
        or any(w.agent_mode == "disabled" or w.policy.repo_ops_enabled for w in candidate.workdirs)
    ):
        raise ActivationError("managed Shared Core requires only attached Agent workdirs")
    revision = owned_core_revision(candidate, binding.managed_generation)

    def admission():
        owner_gate = require_shared_owner_admission(
            owner_directory,
            owner_revision,
            root,
            revision,
            allow_coordinated=allow_coordinated,
        )
        if not allow_coordinated:
            topology = require_shared_topology(
                owner_directory, identity.instance_id, owner_revision
            )
            if (
                require_shared_owner_commit_admission(
                    owner_directory, owner_directory, owner_revision
                )
                != topology
            ):
                raise ActivationError("Shared owner topology changed")
        return owner_gate

    owner_gate = admission()
    require_shared_policy(candidate, binding, owner)
    info = socket_path.lstat()
    runtime._check_dir(socket_path.parent, private=True)
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != root.stat().st_uid:
        raise ActivationError("managed Shared owner socket differs")
    auth = _read_private_json(root / "http-origin-environment.json", max_bytes=16_384)
    if not auth.get("SERVERFS_HTTP_API_KEY"):
        raise ActivationError("managed Shared Core requires local bearer authentication")
    if (
        _read_private_json(root / "services.json", max_bytes=1_048_576) != manifest
        or _read_private_json(binding_path, max_bytes=16_384) != raw
        or _read_private_json(owner_path, max_bytes=1_048_576) != owner
        or admission() != owner_gate
    ):
        raise ActivationError("managed Shared capture changed")
    return SharedCapture(
        candidate,
        manifest,
        binding,
        owner,
        auth,
        owner_directory,
        owner_gate,
        (info.st_dev, info.st_ino),
        revision,
    )


def capture_installed_shared_core_with_clients(
    identity, *, home=None, allow_coordinated=False
) -> tuple[SharedCapture, object]:
    from .darwin_instance_shared_lifecycle import _signed_shared_core_python
    from .darwin_instance_shared_manifest import resolve_shared_core_manifest
    from .darwin_shared_core_bootstrap import prepare_shared_v2_client

    root = instance_service_home(identity, home=home)
    manifest = _read_private_json(root / "services.json", max_bytes=1_048_576)
    before = capture_managed_shared_core(
        identity, manifest, root, home=home, allow_coordinated=allow_coordinated
    )
    config = root / "serverfs.toml"
    _, socket = resolve_shared_core_manifest(
        identity,
        config,
        manifest["core"]["port"],
        home=home,
        expected_executable=_signed_shared_core_python(identity, home),
    )
    clients = asyncio.run(prepare_shared_v2_client(identity, config, socket, home=home))
    if (
        capture_managed_shared_core(
            identity, manifest, root, home=home, allow_coordinated=allow_coordinated
        )
        != before
    ):
        raise ActivationError("managed Shared attachment changed")
    return before, clients


def capture_installed_shared_core(identity, *, home=None, allow_coordinated=False) -> SharedCapture:
    captured, _ = capture_installed_shared_core_with_clients(
        identity, home=home, allow_coordinated=allow_coordinated
    )
    return captured


def managed_shared_status(identity, *, home=None):
    from . import darwin_managed_readiness as readiness
    from .darwin_instance_shared_lifecycle import shared_core_status

    root = instance_service_home(identity, home=home)
    observed = shared_core_status(identity, home=home)
    pid = observed["core_pid"]
    gate = read_record(root)
    configured = effective = None
    try:
        captured = capture_installed_shared_core(identity, home=home)
        configured = captured.revision
        port = captured.manifest["core"]["port"]
        if (
            pid is not None
            and observed["core_registration"] == "enabled"
            and runtime._core_listener_owned_by(pid, port)
            and runtime._anonymous_core_401(port)
        ):
            effective = readiness.effective_revision(root, pid)
            if shared_core_status(identity, home=home) != observed:
                effective = None
    except Exception:
        pass
    if gate.phase == "failed":
        state = "failed"
    elif configured is None:
        state = "invalid"
    elif effective is None:
        state = "unknown" if pid is not None else "pending"
    elif gate.phase != "applied" or gate.revision != effective:
        state = "unknown"
    else:
        state = "applied" if configured == effective else "pending"
    return {
        "configuration_state": state,
        "configured_revision": configured,
        "effective_revision": effective,
        "component_state": "ready"
        if effective is not None
        else "stopped"
        if pid is None
        else "unknown",
    }


def _require_initial_shared_core(identity, captured, root, *, home=None):
    gate = read_record(root)
    if gate.phase != "blocked" or gate.revision != captured.revision:
        raise ActivationError("fresh staged managed Shared Core required")
    if (
        runtime._manager(identity, "status", "http-origin", home=home)
        not in {
            "not-registered",
            "not-found",
        }
        or runtime.darwin_service._launchd_job_present(identity.macos_label("core")) is not False
    ):
        raise ActivationError("fresh Shared Core is already registered or unverified")


def preflight_managed_shared_core(identity, config_path, port, *, home=None):
    """Read-only initial activation check for an explicitly staged Core."""
    root = instance_service_home(identity, home=home)
    captured = capture_installed_shared_core(identity, home=home)
    if Path(config_path) != root / "serverfs.toml" or port != captured.manifest["core"]["port"]:
        raise ActivationError("managed Shared config or port differs")
    _require_initial_shared_core(identity, captured, root, home=home)
    runtime._assert_available_port(
        root.parents[2], identity.instance_id, port, allow_candidate=True
    )
    return {
        "instance_id": identity.instance_id,
        "bridge_id": identity.bridge_id,
        "state": "ready-to-register",
        "bridge_authenticated": True,
    }


def activate_managed_shared_core(
    identity, *, home=None, initial=False, expected_config=None, expected_port=None
):
    """Start a staged Core or restart the selected Core; never restart owner."""
    from . import darwin_managed_readiness as readiness
    from .darwin_instance_owned_lifecycle import _core_ready
    from .darwin_managed_lifecycle import _stop_verified
    from .managed_http_probe import verify_owned_core

    root = instance_service_home(identity, home=home)
    before = capture_installed_shared_core(identity, home=home)
    port = before.manifest["core"]["port"]
    if (
        expected_config is not None
        and Path(expected_config) != root / "serverfs.toml"
        or expected_port is not None
        and expected_port != port
    ):
        raise ActivationError("managed Shared config or port differs")
    first = True
    published = None
    pid = None

    def capture():
        nonlocal first
        observed = capture_installed_shared_core(identity, home=home)
        if observed != before:
            raise ActivationError("managed Shared candidate changed")
        if first:
            gate = read_record(root)
            if initial:
                _require_initial_shared_core(identity, observed, root, home=home)
            elif gate.phase != "applied":
                raise ActivationError("managed Shared Core is not applied")
            first = False
        return observed

    def publish(value):
        nonlocal published
        published = value

    def start():
        nonlocal pid
        runtime._assert_available_port(
            root.parents[2],
            identity.instance_id,
            port,
            allow_candidate=True,
            reuse_address=not initial,
        )
        if runtime._manager(identity, "register", "http-origin", home=home) != "enabled":
            raise ActivationError("managed Shared registration is not enabled")
        pid = _core_ready(identity, port)

    def verify(revision):
        assert published is not None
        return (
            pid is not None
            and readiness.effective_revision(root, pid) == revision
            and verify_owned_core(
                port,
                published.auth["SERVERFS_HTTP_API_KEY"],
                published.candidate.workdirs,
                probe_token=read_shared_probe_token(root)[1],
            )
            and _core_ready(identity, port) == pid
            and readiness.effective_revision(root, pid) == revision
            and capture() == published
        )

    result = apply_activation(
        root,
        capture=capture,
        revision_of=lambda value: value.revision,
        stop=lambda: _stop_verified(identity, home=home),
        publish=publish,
        start=start,
        verify=verify,
        unchanged_owner_directory=before.owner_directory,
        shared_probe=True,
    )
    return {
        "instance_id": identity.instance_id,
        "component": "core",
        "effective_revision": result.revision,
        "configuration_state": "pending" if result.configuration_changed else "applied",
        "configuration_changed": result.configuration_changed,
    }
