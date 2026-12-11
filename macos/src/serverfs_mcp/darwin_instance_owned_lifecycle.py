"""macOS v0.25 named-owned ServiceManagement lifecycle (no implicit deployment).

A Core owns exactly one supervised Bridge. Explicit start: Bridge -> Core.
Explicit stop: Core -> Bridge. Registration is scoped to signed named labels,
and rollback touches only components newly registered by this invocation.
Default and shared Bridge service modes are never addressed.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import stat
import time
from pathlib import Path

from .agent_client import (
    AgentBridgeClient,
    AgentBridgeRemoteError,
    AgentBridgeUnavailable,
)
from .darwin_instance_bridge_identity import named_owned_bridge_resources
from .darwin_instance_owned_binding import resolve_owned_core_binding
from .darwin_instance_runtime import (
    DarwinInstanceRuntimeError,
    _anonymous_core_401,
    _assert_available_port,
    _core_listener_owned_by,
    _load_connector_owner,
    _manager,
    _wait_component_stopped,
    darwin_service,
)
from .darwin_instances import instance_service_home
from .instance_identity import InstanceIdentity


class DarwinOwnedLifecycleError(ValueError):
    """A named owned component cannot be safely started or stopped."""


def _owned(identity: InstanceIdentity) -> None:
    if (
        identity.instance_id == "default"
        or identity.bridge_mode != "owned"
        or identity.bridge_id != identity.instance_id
    ):
        raise DarwinOwnedLifecycleError("only independently named owned instances are supported")


def _verify(
    identity: InstanceIdentity,
    config: Path,
    port: int,
    *,
    home: Path | None = None,
    default_bridge_config: Path | None = None,
) -> Path:
    _owned(identity)
    from .darwin_owned_v2_bootstrap import (
        DarwinOwnedV2BootstrapError,
        load_owned_v2_clients,
        owned_protocol_marker,
    )

    try:
        protocol, manifest = owned_protocol_marker(identity, home=home)
        if protocol == "v2":
            if not isinstance(manifest.get("core"), dict) or manifest["core"].get("port") != port:
                raise DarwinOwnedV2BootstrapError("owned Core port differs from its manifest")
            load_owned_v2_clients(identity, config, home=home)
        else:
            resolve_owned_core_binding(
                identity,
                config,
                port,
                home=home,
                default_bridge_config=default_bridge_config,
            )
    except (DarwinOwnedV2BootstrapError, OSError, ValueError) as exc:
        raise DarwinOwnedLifecycleError("named owned Core/Bridge binding is invalid") from exc
    return named_owned_bridge_resources(identity, home=home).socket_path


def _v2_clients(identity: InstanceIdentity, config: Path, home: Path | None):
    from .darwin_owned_v2_bootstrap import load_owned_v2_clients, owned_protocol_marker

    protocol, _manifest = owned_protocol_marker(identity, home=home)
    return load_owned_v2_clients(identity, config, home=home) if protocol == "v2" else None


async def _probe_bridge_ipc(path: Path, clients: dict | None = None) -> bool:
    if clients is not None:
        from .darwin_shared_bridge_readiness import probe_shared_v2_bridge

        return bool(clients) and all(
            [
                await probe_shared_v2_bridge(
                    client,
                    path,
                    require_private_parent=True,
                    require_task_list=client.agent_enabled,
                    require_repo_ops=client.repo_ops_enabled,
                )
                for client in clients.values()
            ]
        )
    client = AgentBridgeClient(path, timeout_seconds=1.0)
    try:
        await client.call("task.get", {"task_id": "agt_" + secrets.token_hex(12)})
    except AgentBridgeRemoteError as exc:
        return exc.code == "AGENT_TASK_NOT_FOUND"
    except (AgentBridgeUnavailable, OSError, ValueError):
        return False
    return False


def _bridge_ready(
    identity: InstanceIdentity,
    path: Path,
    *,
    timeout: float = 12.0,
    clients: dict | None = None,
) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pid = darwin_service._launchd_job_pid(identity.macos_label("bridge"))
        try:
            info = path.stat(follow_symlinks=False)
            valid = (
                pid is not None
                and stat.S_ISSOCK(info.st_mode)
                and info.st_uid == os.getuid()
                and stat.S_IMODE(info.st_mode) == 0o600
                and asyncio.run(
                    _probe_bridge_ipc(path) if clients is None else _probe_bridge_ipc(path, clients)
                )
            )
            if valid:
                return pid
        except (OSError, RuntimeError):
            pass
        time.sleep(0.2)
    raise DarwinOwnedLifecycleError("named owned Bridge not ready with verified IPC")


def _core_ready(identity: InstanceIdentity, port: int, *, timeout: float = 15.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pid = darwin_service._launchd_job_pid(identity.macos_label("core"))
        if pid is not None and _core_listener_owned_by(pid, port) and _anonymous_core_401(port):
            return pid
        time.sleep(0.2)
    raise DarwinOwnedLifecycleError("named Core did not own authenticated loopback listener")


def _status(identity: InstanceIdentity, component: str, home: Path | None) -> str:
    return _manager(
        identity,
        "status",
        "agent-bridge" if component == "bridge" else "http-origin",
        home=home,
    )


def _load_owned_manifest(
    identity: InstanceIdentity, home: Path | None, *, status_only: bool = False
) -> dict:
    from .darwin_owned_v2_bootstrap import load_owned_v2_clients, owned_protocol_marker

    try:
        protocol, document = owned_protocol_marker(identity, home=home)
        if protocol == "v2":
            core = document.get("core")
            if not isinstance(core, dict) or not isinstance(core.get("config"), str):
                raise ValueError("owned v2 Core manifest is invalid")
            if status_only and core.get("policy_mode") == "managed-owned":
                _, installed = _load_connector_owner(identity, home=home)
                if installed != document or type(core.get("port")) is not int:
                    raise ValueError("managed owned installation identity differs")
            else:
                load_owned_v2_clients(identity, Path(core["config"]), home=home)
            return document
    except (OSError, ValueError) as exc:
        raise DarwinOwnedLifecycleError("named owned manifest is untrusted") from exc
    try:
        _, document = _load_connector_owner(identity, home=home)
    except (DarwinInstanceRuntimeError, OSError, ValueError) as exc:
        raise DarwinOwnedLifecycleError("named owned manifest is untrusted") from exc
    core = document.get("core")
    if not isinstance(core, dict) or type(core.get("port")) is not int:
        raise DarwinOwnedLifecycleError("named owned manifest identity mismatch")
    return document


def _refuse_registered_connectors(identity: InstanceIdentity, home: Path | None) -> None:
    document = _load_owned_manifest(identity, home)
    keys = [key for key in ("cloudflare", "tunnel") if key in document["services"]]
    keys.extend(key for key in document["services"] if key.startswith(("cloudflare.", "tunnel.")))
    for key in keys:
        if key == "cloudflare":
            provider, connector_id = "cloudflare", None
        elif key == "tunnel":
            provider, connector_id = "openai", None
        else:
            provider, connector_id = key.split(".", 1)
            if provider == "tunnel":
                provider = "openai"
        status = _manager(identity, "status", key, home=home)
        pid = darwin_service._launchd_job_pid(identity.macos_label(provider, connector_id))
        if status not in {"not-registered", "not-found"} or pid is not None:
            raise DarwinOwnedLifecycleError("stop Connector before its owned Core or Bridge")


def _rollback_one(identity: InstanceIdentity, component: str, *, home: Path | None) -> None:
    name = "agent-bridge" if component == "bridge" else "http-origin"
    _manager(identity, "unregister", name, home=home)
    _wait_component_stopped(identity, component, timeout=12.0)


def owned_instance_status(
    identity: InstanceIdentity,
    *,
    home: Path | None = None,
    default_bridge_config: Path | None = None,
    observation_only: bool = False,
) -> dict[str, object]:
    """Read-only owned Core/Bridge lifecycle snapshot, without any repair."""
    _owned(identity)
    doc = _load_owned_manifest(identity, home, status_only=True)
    statuses = {component: _status(identity, component, home) for component in ("bridge", "core")}
    pids = {
        component: darwin_service._launchd_job_pid(identity.macos_label(component))
        for component in ("bridge", "core")
    }
    for provider, service in (("cloudflare", "cloudflare"), ("openai", "tunnel")):
        if service in doc["services"]:
            statuses[provider] = _manager(identity, "status", service, home=home)
            pids[provider] = darwin_service._launchd_job_pid(identity.macos_label(provider))
    for service in doc["services"]:
        if service.startswith("cloudflare."):
            provider, connector_id = "cloudflare", service.removeprefix("cloudflare.")
        elif service.startswith("tunnel."):
            provider, connector_id = "openai", service.removeprefix("tunnel.")
        else:
            continue
        statuses[service] = _manager(identity, "status", service, home=home)
        pids[service] = darwin_service._launchd_job_pid(
            identity.macos_label(provider, connector_id)
        )
    path = named_owned_bridge_resources(identity, home=home).socket_path
    try:
        info = path.stat(follow_symlinks=False)
        private_socket = (
            stat.S_ISSOCK(info.st_mode)
            and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) == 0o600
        )
    except OSError:
        private_socket = False
    result = {
        "instance_id": identity.instance_id,
        "bridge_mode": "owned",
        "core_port": doc["core"]["port"],
        "registrations": statuses,
        "pids": pids,
        "bridge_socket_private": private_socket,
    }
    if doc["core"].get("policy_mode") == "managed-owned":
        from .darwin_managed_lifecycle import managed_owned_configuration_status

        result.update(
            managed_owned_configuration_status(
                identity,
                doc,
                result,
                home=home,
                default_bridge_config=default_bridge_config,
                observation_only=observation_only,
            )
        )
    return result


def start_owned_bridge(
    identity: InstanceIdentity,
    config: Path,
    port: int,
    *,
    home: Path | None = None,
    default_bridge_config: Path | None = None,
    _restart_port: bool = False,
) -> dict[str, str | int]:
    path = _verify(
        identity,
        config,
        port,
        home=home,
        default_bridge_config=default_bridge_config,
    )
    clients = _v2_clients(identity, config, home)
    if _status(identity, "bridge", home) not in {"not-registered", "not-found"}:
        raise DarwinOwnedLifecycleError("named Bridge already registered; no replacement")
    if path.exists() or path.is_symlink():
        raise DarwinOwnedLifecycleError("named Bridge IPC namespace is occupied")
    root = instance_service_home(identity, home=home)
    _assert_available_port(
        root.parents[2],
        identity.instance_id,
        port,
        allow_candidate=True,
        reuse_address=_restart_port,
    )
    state = _manager(identity, "register", "agent-bridge", home=home)
    try:
        if state != "enabled":
            raise DarwinOwnedLifecycleError("named Bridge needs explicit macOS approval")
        pid = _bridge_ready(identity, path, clients=clients)
    except Exception as exc:
        try:
            _rollback_one(identity, "bridge", home=home)
        except Exception as rollback:
            raise DarwinOwnedLifecycleError(
                "named Bridge start failed and scoped rollback failed"
            ) from rollback
        raise DarwinOwnedLifecycleError("named Bridge start readiness failed") from exc
    return {
        "instance_id": identity.instance_id,
        "component": "bridge",
        "registration": "enabled",
        "pid": pid,
    }


def start_owned_core(
    identity: InstanceIdentity,
    config: Path,
    port: int,
    *,
    home: Path | None = None,
    default_bridge_config: Path | None = None,
    _restart_port: bool = False,
) -> dict[str, str | int]:
    path = _verify(
        identity,
        config,
        port,
        home=home,
        default_bridge_config=default_bridge_config,
    )
    clients = _v2_clients(identity, config, home)
    if _status(identity, "core", home) not in {"not-registered", "not-found"}:
        raise DarwinOwnedLifecycleError("named Core already registered; no replacement")
    if _status(identity, "bridge", home) != "enabled":
        raise DarwinOwnedLifecycleError("named Core requires enabled owned Bridge")
    _bridge_ready(identity, path, timeout=3.0, clients=clients)
    root = instance_service_home(identity, home=home)
    _assert_available_port(
        root.parents[2],
        identity.instance_id,
        port,
        allow_candidate=True,
        reuse_address=_restart_port,
    )
    state = _manager(identity, "register", "http-origin", home=home)
    try:
        if state != "enabled":
            raise DarwinOwnedLifecycleError("named Core needs explicit macOS approval")
        pid = _core_ready(identity, port)
    except Exception as exc:
        try:
            _rollback_one(identity, "core", home=home)
        except Exception as rollback:
            raise DarwinOwnedLifecycleError(
                "named Core start failed and scoped rollback failed"
            ) from rollback
        raise DarwinOwnedLifecycleError("named Core start readiness failed") from exc
    return {
        "instance_id": identity.instance_id,
        "component": "core",
        "registration": "enabled",
        "pid": pid,
    }


def start_owned_pair(
    identity: InstanceIdentity,
    config: Path,
    port: int,
    *,
    home: Path | None = None,
    default_bridge_config: Path | None = None,
) -> dict[str, str | int]:
    from .darwin_owned_v2_bootstrap import owned_protocol_marker

    _owned(identity)
    _, manifest = owned_protocol_marker(identity, home=home)
    if manifest.get("core", {}).get("policy_mode") == "managed-owned":
        return _activate_initial_managed_pair(
            identity,
            config,
            port,
            manifest,
            home=home,
            default_bridge_config=default_bridge_config,
        )
    return _start_admitted_pair(
        identity, config, port, home=home, default_bridge_config=default_bridge_config
    )


def _activate_initial_managed_pair(
    identity, config, port, manifest, *, home, default_bridge_config
) -> dict:
    """First admission only; never treat an interrupted transition as staging."""
    import hashlib

    from .darwin_instance_owned_binding import managed_owned_binding_snapshot
    from .darwin_instance_owned_staging import check_owned_bridge_policy
    from .darwin_instance_runtime import _managed_owned_candidate
    from .darwin_managed_readiness import effective_revision
    from .darwin_owned_v2_bootstrap import _read_private_json, load_owned_v2_clients
    from .managed_activation import ActivationRecord, hold_activation, read_record
    from .managed_http_probe import verify_owned_core
    from .managed_policy_input import owned_core_revision

    root = instance_service_home(identity, home=home)
    resources = named_owned_bridge_resources(identity, home=home)
    state = resources.state_dir
    if config != root / "serverfs.toml" or port != manifest["core"].get("port"):
        raise DarwinOwnedLifecycleError("managed owned launch differs from installation")
    from .darwin_instance_runtime import _managed_owned_protocol

    protocol = _managed_owned_protocol(manifest)
    environment_path = root / "http-origin-environment.json"
    bridge_python = Path(manifest["services"]["agent-bridge"]["bridge_python"])

    def capture(*, staged):
        if _read_private_json(root / "services.json", max_bytes=1_048_576) != manifest:
            raise DarwinOwnedLifecycleError("installed managed owned identity changed")
        candidate = _managed_owned_candidate(identity, manifest, root)
        binding = managed_owned_binding_snapshot(root, manifest, resources)
        bridge = _read_private_json(resources.config_path, max_bytes=1_048_576)
        auth = _read_private_json(environment_path, max_bytes=16_384)
        generation = binding.get("generation")
        revision = owned_core_revision(candidate, generation)
        owner_revision = hashlib.sha256(
            b"serverfs-owner-generation-v1\0" + bytes.fromhex(generation)
        ).hexdigest()
        if (
            not isinstance(auth.get("SERVERFS_HTTP_API_KEY"), str)
            or not auth["SERVERFS_HTTP_API_KEY"]
        ):
            raise DarwinOwnedLifecycleError(
                "managed activation requires local bearer authentication"
            )
        core_gate = read_record(root)
        owner_gate = read_record(state)
        phase = "blocked" if staged else "authorized"
        if core_gate != ActivationRecord(
            phase, revision, generation
        ) or owner_gate != ActivationRecord(phase, owner_revision, generation):
            raise DarwinOwnedLifecycleError("initial managed owned activation differs")
        if protocol == "v2":
            load_owned_v2_clients(
                identity,
                config,
                home=home,
                staged=staged,
                expected_policy=(candidate.workdirs, candidate.settings),
            )
        else:
            resolve_owned_core_binding(
                identity,
                config,
                port,
                home=home,
                default_bridge_config=default_bridge_config,
                staged=staged,
                expected_policy=(candidate.workdirs, candidate.settings),
            )
        check_owned_bridge_policy(
            identity,
            config,
            bridge_python,
            home=home,
            default_bridge_config=default_bridge_config,
            staged_generation=generation if staged else None,
            attached_generation=None if staged else generation,
        )
        if (
            _managed_owned_candidate(identity, manifest, root) != candidate
            or read_record(root) != core_gate
            or read_record(state) != owner_gate
            or managed_owned_binding_snapshot(root, manifest, resources) != binding
            or _read_private_json(resources.config_path, max_bytes=1_048_576) != bridge
            or _read_private_json(environment_path, max_bytes=16_384) != auth
            or _read_private_json(root / "services.json", max_bytes=1_048_576) != manifest
        ):
            raise DarwinOwnedLifecycleError("managed owned activation inputs changed")
        return candidate, binding, bridge, auth, core_gate, owner_gate

    def require_offline():
        for component in ("core", "bridge"):
            if _status(identity, component, home) not in {
                "not-registered",
                "not-found",
            } or darwin_service._launchd_job_present(identity.macos_label(component)):
                raise DarwinOwnedLifecycleError("initial managed pair must be unregistered")
        if resources.socket_path.parent.exists() or resources.socket_path.parent.is_symlink():
            raise DarwinOwnedLifecycleError("initial owner socket namespace is occupied")
        _assert_available_port(root.parents[2], identity.instance_id, port, allow_candidate=True)

    with hold_activation(root) as write_core, hold_activation(state) as write_owner:
        initial = capture(staged=True)
        require_offline()
        if capture(staged=True) != initial:
            raise DarwinOwnedLifecycleError("initial managed pair changed during preflight")
        candidate, _, _, auth, core_gate, owner_gate = initial
        generation = core_gate.transaction
        # Only the original blocked transaction is admitted. Any interruption
        # after authorization starts becomes a failed fence, not an initial retry.
        phase = "authorization"
        try:
            write_owner(ActivationRecord("authorized", owner_gate.revision, generation))
            write_core(ActivationRecord("authorized", core_gate.revision, generation))
            if capture(staged=False)[:4] != initial[:4]:
                raise DarwinOwnedLifecycleError("managed owned policy changed before registration")
            phase = "pair-start"
            result = _start_admitted_pair(
                identity, config, port, home=home, default_bridge_config=default_bridge_config
            )
            phase = "readiness"
            if (
                not verify_owned_core(port, auth["SERVERFS_HTTP_API_KEY"], candidate.workdirs)
                or effective_revision(root, result["core_pid"]) != core_gate.revision
                or _core_ready(identity, port) != result["core_pid"]
                or _bridge_ready(
                    identity,
                    resources.socket_path,
                    clients=_v2_clients(identity, config, home),
                )
                != result["bridge_pid"]
                or capture(staged=False)[:4] != initial[:4]
            ):
                raise DarwinOwnedLifecycleError("managed owned pair readiness is unverified")
            phase = "commit"
            write_owner(ActivationRecord("applied", owner_gate.revision, generation))
            write_core(ActivationRecord("applied", core_gate.revision, generation))
        except Exception as exc:
            # Report only stable categories, never child logs or paths.
            known = {
                "named Bridge start readiness failed": "bridge-readiness",
                "owned pair Core start failed; Bridge rolled back": "core-start",
                "owned pair Core start failed and Bridge rollback failed": "core-rollback",
                "named Bridge already registered; no replacement": "bridge-registration",
                "named Bridge IPC namespace is occupied": "bridge-socket",
                "named owned Core/Bridge binding is invalid": "binding",
            }
            if phase == "pair-start" and isinstance(exc, DarwinOwnedLifecycleError):
                phase = known.get(str(exc), phase)
            fenced = True
            for write, record in ((write_core, core_gate), (write_owner, owner_gate)):
                try:
                    write(ActivationRecord("failed", record.revision, generation))
                except Exception:
                    fenced = False
            stopped = True
            for component in ("core", "bridge"):
                try:
                    if _status(identity, component, home) not in {"not-registered", "not-found"}:
                        _rollback_one(identity, component, home=home)
                    if darwin_service._launchd_job_present(identity.macos_label(component)):
                        stopped = False
                except Exception:
                    stopped = False
            if not fenced or not stopped:
                raise DarwinOwnedLifecycleError(
                    f"managed initial activation recovery is unverified at {phase}"
                ) from None
            raise DarwinOwnedLifecycleError(
                f"managed initial activation failed at {phase}; explicit recovery required"
            ) from None
    return {**result, "activation_phase": "applied", "effective_revision": core_gate.revision}


def _start_admitted_pair(
    identity: InstanceIdentity,
    config: Path,
    port: int,
    *,
    home: Path | None = None,
    default_bridge_config: Path | None = None,
) -> dict[str, str | int]:
    _verify(identity, config, port, home=home, default_bridge_config=default_bridge_config)
    if _status(identity, "bridge", home) not in {"not-registered", "not-found"}:
        raise DarwinOwnedLifecycleError("owned pair requires an unregistered Bridge")
    if _status(identity, "core", home) not in {"not-registered", "not-found"}:
        raise DarwinOwnedLifecycleError("owned pair requires an unregistered Core")
    bridge = start_owned_bridge(
        identity,
        config,
        port,
        home=home,
        default_bridge_config=default_bridge_config,
    )
    try:
        core = start_owned_core(
            identity,
            config,
            port,
            home=home,
            default_bridge_config=default_bridge_config,
        )
    except Exception as exc:
        try:
            _rollback_one(identity, "bridge", home=home)
        except Exception as rollback:
            raise DarwinOwnedLifecycleError(
                "owned pair Core start failed and Bridge rollback failed"
            ) from rollback
        raise DarwinOwnedLifecycleError("owned pair Core start failed; Bridge rolled back") from exc
    return {
        "instance_id": identity.instance_id,
        "bridge_pid": bridge["pid"],
        "core_pid": core["pid"],
        "state": "enabled",
    }


def stop_owned_core(
    identity: InstanceIdentity,
    *,
    home: Path | None = None,
) -> dict[str, str]:
    _owned(identity)
    _refuse_registered_connectors(identity, home)
    status = _status(identity, "core", home)
    if status in {"not-registered", "not-found"}:
        raise DarwinOwnedLifecycleError("named Core is already unregistered")
    state = _manager(identity, "unregister", "http-origin", home=home)
    if state not in {"not-registered", "not-found"}:
        raise DarwinOwnedLifecycleError("named Core did not unregister")
    _wait_component_stopped(identity, "core")
    return {"instance_id": identity.instance_id, "component": "core", "state": state}


def stop_owned_bridge(
    identity: InstanceIdentity,
    *,
    home: Path | None = None,
) -> dict[str, str]:
    _owned(identity)
    if _status(identity, "core", home) not in {"not-registered", "not-found"}:
        raise DarwinOwnedLifecycleError("stop Core before its owned Bridge")
    _refuse_registered_connectors(identity, home)
    if _status(identity, "bridge", home) in {"not-registered", "not-found"}:
        raise DarwinOwnedLifecycleError("named Bridge is already unregistered")
    state = _manager(identity, "unregister", "agent-bridge", home=home)
    if state not in {"not-registered", "not-found"}:
        raise DarwinOwnedLifecycleError("named Bridge did not unregister")
    _wait_component_stopped(identity, "bridge")
    return {"instance_id": identity.instance_id, "component": "bridge", "state": state}


def stop_owned_pair(
    identity: InstanceIdentity,
    *,
    home: Path | None = None,
) -> dict[str, str]:
    _owned(identity)
    _refuse_registered_connectors(identity, home)
    if _status(identity, "core", home) not in {"not-registered", "not-found"}:
        stop_owned_core(identity, home=home)
    if _status(identity, "bridge", home) not in {"not-registered", "not-found"}:
        stop_owned_bridge(identity, home=home)
    return {"instance_id": identity.instance_id, "state": "not-registered"}
