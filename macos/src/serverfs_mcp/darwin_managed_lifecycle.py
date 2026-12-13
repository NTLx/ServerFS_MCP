"""Scoped macOS activation of the experimental managed file-only Core.

No App restaging or foreign service operations. SMAppService and launchd
remain the lifecycle authorities; the private journal authorizes policy only.
"""

from __future__ import annotations

from pathlib import Path

from . import darwin_instance_runtime as runtime
from . import darwin_managed_readiness as readiness
from .darwin_instance_owned_binding import managed_owned_binding_snapshot
from .instance_identity import InstanceIdentity
from .managed_activation import ActivationError, apply_activation, hold_activation
from .managed_http_probe import verify_file_core
from .managed_policy_input import file_core_revision


def _stop_verified(identity: InstanceIdentity, *, home: Path | None) -> None:
    label = identity.macos_label("core")
    pid = runtime.darwin_service._launchd_job_pid(label)
    state = runtime._manager(identity, "status", "http-origin", home=home)
    if state not in {"not-registered", "not-found"}:
        state = runtime._manager(identity, "unregister", "http-origin", home=home)
    if state not in {"not-registered", "not-found"}:
        raise ActivationError("managed Core unregister is unverified")
    runtime._wait_component_stopped(identity, "core")
    if runtime.darwin_service._launchd_job_present(label):
        raise ActivationError("managed Core launchd job remains present")
    if pid is not None:
        # Reuse the existing native exit proof. Missing birth evidence alone
        # is not proof of process exit.
        runtime.darwin_service._wait_process_exit(pid, description="managed Core")


def stop_managed_core(identity: InstanceIdentity, *, home: Path | None) -> dict:
    root, doc = runtime._load_owned(identity, home=home)
    with hold_activation(root):
        _, current = runtime._load_owned(identity, home=home)
        if current != doc:
            raise ActivationError("installed managed Core identity changed")
        for key in doc["services"]:
            if key == "http-origin":
                continue
            if runtime._manager(identity, "status", key, home=home) not in {
                "not-registered",
                "not-found",
            }:
                raise ActivationError("stop the named Connector before explicitly stopping Core")
            component, _, connector_id = key.partition(".")
            component = "openai" if component == "tunnel" else component
            if runtime.darwin_service._launchd_job_present(
                identity.macos_label(component, connector_id or None)
            ):
                raise ActivationError("Connector process is still registered")
        _stop_verified(identity, home=home)
    return {
        "instance_id": identity.instance_id,
        "component": "core",
        "registration": "not-registered",
    }


def _owner_update_worker(python, identity, bridge_home, flag, payload):
    import json
    import subprocess

    from .managed_operator import OperatorRefusal, preview_task_state_refusal

    encoded = json.dumps(payload, separators=(",", ":"), allow_nan=False)
    if len(encoded.encode()) > 262_144:
        raise ActivationError("owner update request exceeds size budget")
    try:
        result = subprocess.run(
            [
                str(python),
                "-B",
                "-m",
                "serverfs_agent_bridge.macos_owned_config",
                "--instance",
                identity.instance_id,
                "--bridge-home",
                str(bridge_home),
                flag,
            ],
            input=encoded,
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
        )
        if flag == "--preview-update":
            refusal = preview_task_state_refusal(result.returncode, result.stdout)
            if refusal is not None:
                raise refusal
        if result.returncode or not 0 < len(result.stdout) <= 4096:
            raise ValueError
        response = json.loads(result.stdout)
        if not isinstance(response, dict):
            raise ValueError
        return response
    except OperatorRefusal:
        raise
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ActivationError("managed owner update refused") from None


def managed_owned_configuration_status(
    identity: InstanceIdentity,
    manifest: dict,
    observed: dict,
    *,
    home: Path | None,
    default_bridge_config: Path | None = None,
    observation_only: bool = False,
) -> dict:
    """Observe configured policy independently of the running Core generation."""
    import hashlib

    from .agent_lifecycle import render_request_from_config
    from .darwin_instance_bridge_identity import named_owned_bridge_resources
    from .darwin_instance_owned_staging import DarwinOwnedPolicyError, check_owned_bridge_policy
    from .darwin_instances import instance_service_home
    from .darwin_owned_v2_bootstrap import _read_private_json
    from .managed_activation import lock_active, read_record
    from .managed_operator import OperatorRefusal
    from .managed_policy_input import owned_core_revision

    root = instance_service_home(identity, home=home)
    resources = named_owned_bridge_resources(identity, home=home)
    configured = effective = None
    core_gate = owner_gate = None
    invalid = False
    staged = False
    preview_reason = None
    pid = observed["pids"].get("core")
    port = observed["core_port"]
    if (
        observed["registrations"].get("core") == "enabled"
        and pid is not None
        and runtime._core_listener_owned_by(pid, port)
        and runtime._anonymous_core_401(port)
    ):
        effective = readiness.effective_revision(root, pid)
        if runtime.darwin_service._launchd_job_pid(identity.macos_label("core")) != pid:
            effective = None
    try:
        core_gate = read_record(root)
        owner_gate = read_record(resources.state_dir)
        if _read_private_json(root / "services.json", max_bytes=1_048_576) != manifest or manifest[
            "core"
        ]["config"] != str(root / "serverfs.toml"):
            raise ActivationError("managed owned installation changed")
        binding = managed_owned_binding_snapshot(root, manifest, resources)
        generation = binding["generation"]
        candidate = runtime._managed_owned_candidate(identity, manifest, root)
        revision = owned_core_revision(candidate, generation)
        owner_revision = hashlib.sha256(
            b"serverfs-owner-generation-v1\0" + bytes.fromhex(generation)
        ).hexdigest()
        staged = (
            core_gate.phase == owner_gate.phase == "blocked"
            and core_gate.revision == revision
            and owner_gate.revision == owner_revision
            and core_gate.transaction == owner_gate.transaction == generation
            and all(observed["pids"].get(key) is None for key in ("core", "bridge"))
            and all(
                observed["registrations"].get(key) in {"not-found", "not-registered"}
                for key in ("core", "bridge")
            )
        )
        if not staged and (
            owner_gate.phase not in {"applied", "authorized"}
            or owner_gate.revision != owner_revision
        ):
            raise ActivationError("managed owner is not admitted")
        python = Path(manifest["services"]["agent-bridge"]["bridge_python"])
        try:
            check_owned_bridge_policy(
                identity,
                root / "serverfs.toml",
                python,
                home=home,
                default_bridge_config=default_bridge_config,
                staged_generation=generation if staged else None,
                attached_generation=None if staged else generation,
            )
        except DarwinOwnedPolicyError:
            if staged or core_gate.phase != "applied" or owner_gate.phase != "applied":
                raise
            receipt = _owner_update_worker(
                python,
                identity,
                resources.config_path.parent,
                "--preview-update" if observation_only else "--prepare-update",
                render_request_from_config(candidate.workdirs, candidate.settings),
            )
            if receipt["previous_generation"] != generation or not receipt["aliases"]:
                raise ActivationError("managed owner update differs") from None
            revision = owned_core_revision(candidate, receipt["generation"])
        if (
            _read_private_json(root / "services.json", max_bytes=1_048_576) != manifest
            or runtime._managed_owned_candidate(identity, manifest, root) != candidate
            or managed_owned_binding_snapshot(root, manifest, resources) != binding
            or read_record(root) != core_gate
            or read_record(resources.state_dir) != owner_gate
        ):
            raise ActivationError("managed owned observation changed")
        configured = revision
    except OperatorRefusal as exc:
        invalid = True
        if observation_only and exc.reason in {
            "ACTIVE_TASK_CONFLICT",
            "DURABLE_TASK_STATE_BLOCKED",
        }:
            preview_reason = exc.reason
    except Exception:  # noqa: BLE001 - no private policy diagnostics
        invalid = True
    gates = ((root, core_gate), (resources.state_dir, owner_gate))
    if any(gate is not None and gate.phase == "failed" for _, gate in gates):
        state = "failed"
    elif any(
        gate is not None
        and gate.phase in {"blocked", "authorized"}
        and lock_active(directory, admission=gate.phase == "authorized")
        for directory, gate in gates
    ):
        state = "applying"
    elif invalid:
        state = "invalid"
    elif staged:
        state = "pending"
    elif any(gate is not None and gate.phase in {"blocked", "authorized"} for _, gate in gates):
        state = "failed"
    elif effective is None:
        state = "unknown" if pid is not None else "pending"
    elif core_gate is None or core_gate.revision != effective:
        state = "unknown"
    else:
        state = "applied" if configured == effective else "pending"
    return {
        "activation_phase": core_gate.phase if core_gate is not None else None,
        "owner_activation_phase": owner_gate.phase if owner_gate is not None else None,
        "configuration_state": state,
        "configured_revision": configured,
        "effective_revision": effective,
        **({"preview_reason": preview_reason} if preview_reason is not None else {}),
    }


class _OwnerUpdateRequired(Exception):
    """Only the initial read-only capture can select a joint restart."""


def restart_managed_owned_core(
    identity: InstanceIdentity,
    *,
    home: Path | None = None,
    default_bridge_config: Path | None = None,
) -> dict:
    try:
        return _restart_owned_core_only(
            identity,
            home=home,
            default_bridge_config=default_bridge_config,
        )
    except _OwnerUpdateRequired:
        return restart_managed_pair(
            identity,
            home=home,
            default_bridge_config=default_bridge_config,
        )


def _restart_owned_core_only(
    identity: InstanceIdentity,
    *,
    home: Path | None = None,
    default_bridge_config: Path | None = None,
) -> dict:
    """Restart only Core after exact unchanged Bridge verification."""
    from . import darwin_instance_owned_lifecycle as owned
    from .darwin_instance_bridge_identity import named_owned_bridge_resources
    from .darwin_instance_owned_staging import check_owned_bridge_policy
    from .darwin_owned_v2_bootstrap import _read_private_json, load_owned_v2_clients
    from .managed_activation import read_record
    from .managed_http_probe import verify_owned_core
    from .managed_policy_input import owned_core_revision

    root, manifest = runtime._load_connector_owner(identity, home=home)
    if manifest.get("core", {}).get("policy_mode") != "managed-owned":
        raise ActivationError("installed managed owned pair required")
    config = root / "serverfs.toml"
    port = manifest["core"]["port"]
    resources = named_owned_bridge_resources(identity, home=home)
    owner_directory = resources.state_dir
    protocol = runtime._managed_owned_protocol(manifest)
    auth_path = root / "http-origin-environment.json"
    bridge_python = Path(manifest["services"]["agent-bridge"]["bridge_python"])
    first = True
    published = None
    pid = None

    def capture():
        nonlocal first
        current_root, current = runtime._load_connector_owner(identity, home=home)
        if current_root != root or current != manifest:
            raise ActivationError("installed managed owned identity changed")
        candidate = runtime._managed_owned_candidate(identity, manifest, root)
        binding = managed_owned_binding_snapshot(root, manifest, resources)
        bridge = _read_private_json(resources.config_path, max_bytes=1_048_576)
        auth = _read_private_json(auth_path, max_bytes=16_384)
        owner_gate = read_record(owner_directory)
        generation = binding["generation"]
        revision = owned_core_revision(candidate, generation)
        if not auth.get("SERVERFS_HTTP_API_KEY"):
            raise ActivationError("managed activation requires local bearer authentication")
        core_gate = read_record(root)
        if first and core_gate.phase != "applied":
            raise ActivationError("managed Core is not in applied state")
        try:
            clients = (
                load_owned_v2_clients(
                    identity,
                    config,
                    home=home,
                    _core_update=True,
                    expected_policy=(candidate.workdirs, candidate.settings),
                )
                if protocol == "v2"
                else None
            )
            if protocol == "v1":
                from .managed_activation import owner_generation_revision

                if (
                    owner_gate.phase != "applied"
                    or owner_gate.revision != owner_generation_revision(generation)
                ):
                    raise ActivationError("managed v1 owner is not applied")
            check_owned_bridge_policy(
                identity,
                config,
                bridge_python,
                home=home,
                default_bridge_config=default_bridge_config,
                attached_generation=generation,
            )
        except ValueError:
            if first:
                raise _OwnerUpdateRequired from None
            raise
        if owned._status(identity, "bridge", home) != "enabled":
            raise ActivationError("managed Owner is not enabled")
        bridge_pid = owned._bridge_ready(identity, resources.socket_path, clients=clients)
        birth = readiness.process_birth(bridge_pid)
        if birth is None:
            raise ActivationError("managed Owner process identity is unverified")
        if (
            runtime._managed_owned_candidate(identity, manifest, root) != candidate
            or read_record(owner_directory) != owner_gate
            or read_record(root) != core_gate
            or managed_owned_binding_snapshot(root, manifest, resources) != binding
            or _read_private_json(resources.config_path, max_bytes=1_048_576) != bridge
            or _read_private_json(auth_path, max_bytes=16_384) != auth
            or runtime.darwin_service._launchd_job_pid(identity.macos_label("bridge")) != bridge_pid
            or readiness.process_birth(bridge_pid) != birth
        ):
            raise ActivationError("managed owned Core preflight changed")
        first = False
        return candidate, binding, bridge, auth, owner_gate, bridge_pid, birth, revision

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
            reuse_address=True,
        )
        if owned._manager(identity, "register", "http-origin", home=home) != "enabled":
            raise ActivationError("managed Core registration is not enabled")
        pid = owned._core_ready(identity, port)

    def verify(revision):
        assert published is not None
        candidate, _, _, auth, _, _, _, _ = published
        if pid is None or readiness.effective_revision(root, pid) != revision:
            return False
        if not verify_owned_core(port, auth["SERVERFS_HTTP_API_KEY"], candidate.workdirs):
            return False
        return (
            owned._core_ready(identity, port) == pid
            and readiness.effective_revision(root, pid) == revision
            and capture() == published
        )

    result = apply_activation(
        root,
        capture=capture,
        revision_of=lambda value: value[-1],
        stop=lambda: _stop_verified(identity, home=home),
        publish=publish,
        start=start,
        verify=verify,
        unchanged_owner_directory=owner_directory,
    )
    return {
        "instance_id": identity.instance_id,
        "component": "core",
        "effective_revision": result.revision,
        "configuration_state": "pending" if result.configuration_changed else "applied",
        "configuration_changed": result.configuration_changed,
        "owner_restarted": False,
    }


def restart_managed_pair(
    identity: InstanceIdentity,
    *,
    home: Path | None = None,
    default_bridge_config: Path | None = None,
) -> dict:
    """Use the existing launchd registration and private policy publisher."""
    import hashlib
    import secrets

    from . import darwin_instance_owned_lifecycle as owned
    from .agent_lifecycle import render_request_from_config
    from .darwin_instance_bridge_identity import (
        named_owned_bridge_resources,
        preflight_named_owned_bridge,
    )
    from .darwin_owned_v2_bootstrap import OwnedV2ScopedClient, _read_private_json
    from .managed_activation import ActivationFailed, ActivationRecord, read_record
    from .managed_http_probe import verify_owned_core
    from .managed_policy_input import owned_core_revision

    root, manifest = runtime._load_connector_owner(identity, home=home)
    resources = named_owned_bridge_resources(identity, home=home)
    state = resources.state_dir
    config = root / "serverfs.toml"
    port = manifest["core"]["port"]
    python = Path(manifest["services"]["agent-bridge"]["bridge_python"])
    protocol = runtime._managed_owned_protocol(manifest)
    auth_path = root / "http-origin-environment.json"

    def worker(flag, payload):
        return _owner_update_worker(python, identity, resources.config_path.parent, flag, payload)

    def capture():
        if runtime._load_connector_owner(identity, home=home) != (root, manifest):
            raise ActivationError("installed managed pair changed")
        candidate = runtime._managed_owned_candidate(identity, manifest, root)
        preflight_named_owned_bridge(
            identity,
            config,
            home=home,
            default_bridge_config=default_bridge_config,
        )
        binding = managed_owned_binding_snapshot(root, manifest, resources)
        auth = _read_private_json(auth_path, max_bytes=16_384)
        gate = read_record(state)
        request = render_request_from_config(candidate.workdirs, candidate.settings)
        receipt = worker("--prepare-update", request)
        if (
            set(receipt) != {"previous_generation", "generation", "revision", "aliases"}
            or receipt["previous_generation"] != binding["generation"]
            or not receipt["aliases"]
            or not auth.get("SERVERFS_HTTP_API_KEY")
            or gate.phase != "applied"
            or gate.revision
            != hashlib.sha256(
                b"serverfs-owner-generation-v1\0" + bytes.fromhex(binding["generation"])
            ).hexdigest()
            or managed_owned_binding_snapshot(root, manifest, resources) != binding
            or read_record(state) != gate
        ):
            raise ActivationError("managed owner update preflight differs")
        return candidate, request, binding, auth, gate, receipt

    with hold_activation(root) as write_core, hold_activation(state) as write_owner:
        initial = capture()
        candidate, request, binding, auth, old_owner, receipt = initial
        old_core = read_record(root)
        if old_core.phase != "applied":
            raise ActivationError("managed Core is not applied")
        core_pid = owned._core_ready(identity, port)
        if readiness.effective_revision(root, core_pid) != old_core.revision:
            raise ActivationError("managed Core loaded revision differs")
        # The publisher authenticated these old binding rows against its
        # retained grants, independently of the edited TOML.
        clients = (
            {
                row["alias"]: OwnedV2ScopedClient(
                    resources.socket_path,
                    bridge_id=identity.instance_id,
                    core_id=identity.instance_id,
                    key_id=row["key_id"],
                    secret=bytes.fromhex(row["secret_hex"]),
                    workdir_alias=row["alias"],
                    policy_revision=row["policy_revision"],
                    managed_generation=binding["generation"],
                    agent_enabled=False,
                    repo_ops_enabled=False,
                )
                for row in binding["workdirs"]
            }
            if protocol == "v2"
            else None
        )
        owner_pid = owned._bridge_ready(identity, resources.socket_path, clients=clients)
        if capture() != initial or read_record(root) != old_core:
            raise ActivationError("managed pair changed before stop")
        generation = receipt["generation"]
        transaction = secrets.token_hex(16)
        core_revision = owned_core_revision(candidate, generation)
        owner_revision = hashlib.sha256(
            b"serverfs-owner-generation-v1\0" + bytes.fromhex(generation)
        ).hexdigest()

        def stop_owner():
            name = identity.macos_label("bridge")
            pid = runtime.darwin_service._launchd_job_pid(name)
            if owned._status(identity, "bridge", home) not in {"not-found", "not-registered"}:
                owned._rollback_one(identity, "bridge", home=home)
            if runtime.darwin_service._launchd_job_present(name):
                raise ActivationError("managed owner launchd job remains present")
            if pid is not None:
                runtime.darwin_service._wait_process_exit(pid, description="managed Owner")

        def offline():
            if any(
                runtime.darwin_service._launchd_job_present(identity.macos_label(key))
                for key in ("core", "bridge")
            ):
                raise ActivationError("managed pair remains registered")
            if resources.socket_path.exists() or resources.socket_path.is_symlink():
                raise ActivationError("managed owner socket remains present")

        phase = "core-stop"
        try:
            write_core(ActivationRecord("blocked", core_revision, transaction))
            _stop_verified(identity, home=home)
            runtime.darwin_service._wait_process_exit(core_pid, description="previous Core")
            if capture() != initial:
                raise ActivationError("managed pair changed during Core stop")
            phase = "owner-stop"
            write_owner(ActivationRecord("blocked", owner_revision, transaction))
            stop_owner()
            runtime.darwin_service._wait_process_exit(owner_pid, description="previous Owner")
            offline()
            phase = "publication"
            result = worker(
                "--publish-update",
                {
                    "request": request,
                    "receipt": receipt,
                    "transaction": transaction,
                    "core_revision": core_revision,
                },
            )
            if result != {"generation": generation, "aliases": receipt["aliases"]}:
                raise ActivationError("managed owner publication differs")
            offline()
            if runtime._managed_owned_candidate(identity, manifest, root) != candidate:
                raise ActivationError("managed policy changed during publication")
            phase = "pair-authorization"
            write_owner(ActivationRecord("authorized", owner_revision, transaction))
            write_core(ActivationRecord("authorized", core_revision, transaction))
            # Keep the existing native start primitives; report the component
            # that refused without exposing its private command or logs.
            phase = "pair-registration-preflight"
            if any(
                owned._status(identity, component, home) not in {"not-registered", "not-found"}
                for component in ("core", "bridge")
            ):
                raise ActivationError("managed pair registration remains present")
            # Both old jobs have been verified stopped. Match the managed
            # Core-only restart's native TCP TIME_WAIT handling.
            phase = "owner-start"
            owned.start_owned_bridge(
                identity,
                config,
                port,
                home=home,
                default_bridge_config=default_bridge_config,
                _restart_port=True,
            )
            phase = "core-start"
            started = owned.start_owned_core(
                identity,
                config,
                port,
                home=home,
                default_bridge_config=default_bridge_config,
                _restart_port=True,
            )
            phase = "readiness"
            if (
                not verify_owned_core(port, auth["SERVERFS_HTTP_API_KEY"], candidate.workdirs)
                or readiness.effective_revision(root, started["pid"]) != core_revision
                or runtime._managed_owned_candidate(identity, manifest, root) != candidate
            ):
                raise ActivationError("managed pair readiness differs")
            phase = "commit"
            write_owner(ActivationRecord("applied", owner_revision, transaction))
            write_core(ActivationRecord("applied", core_revision, transaction))
        except Exception:
            safe = True
            for write, revision in ((write_core, core_revision), (write_owner, owner_revision)):
                try:
                    write(ActivationRecord("failed", revision, transaction))
                except Exception:  # noqa: BLE001
                    safe = False
            for stop in (lambda: _stop_verified(identity, home=home), stop_owner):
                try:
                    stop()
                except Exception:  # noqa: BLE001
                    safe = False
            if not safe:
                raise ActivationFailed(
                    f"managed pair failed at {phase}; recovery is unverified"
                ) from None
            raise ActivationFailed(
                f"managed pair failed at {phase}; explicit recovery required"
            ) from None
        try:
            changed = runtime._managed_owned_candidate(identity, manifest, root) != candidate
        except Exception:  # noqa: BLE001
            changed = True
        return {
            "instance_id": identity.instance_id,
            "component": "core",
            "effective_revision": core_revision,
            "owner_restarted": True,
            "configuration_state": "pending" if changed else "applied",
            "configuration_changed": changed,
        }


def _legacy_socket_namespace(path: Path) -> tuple[int, int]:
    """Pin the live signed owner's private, native socket directory."""
    import os
    import stat

    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise ActivationError("legacy owner socket namespace differs")
    return info.st_dev, info.st_ino


def _retire_legacy_socket_namespace(path: Path, expected: tuple[int, int]) -> None:
    """Retire only an empty directory captured from the stopped native owner.

    Caller holds the lifecycle locks and has independently proved original
    process exit and native registration absence. Never unlink a socket or
    accept an unverified replacement namespace.
    """
    import os

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    parent = os.open(path.parent, flags)
    try:
        try:
            directory = os.open(path.name, flags, dir_fd=parent)
        except FileNotFoundError:
            return
        try:
            info = os.fstat(directory)
            if (
                (info.st_dev, info.st_ino) != expected
                or _legacy_socket_namespace(path) != expected
                or os.listdir(directory)
            ):
                raise ActivationError("legacy owner socket namespace is not empty or differs")
            os.rmdir(path.name, dir_fd=parent)
        finally:
            os.close(directory)
    finally:
        os.close(parent)
    if os.path.lexists(path):
        raise ActivationError("legacy owner socket namespace reappeared")


def _require_managed_owned_v1_app(identity, *, home):
    """Verify the signed native App identity; preserve the released v1 launcher ABI."""
    import json
    import subprocess

    from .darwin_instances import instance_bundle_id

    try:
        manager = runtime._manager_path(identity, home)
        result = subprocess.run(
            [str(manager), "info"],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        info = json.loads(result.stdout)
        if (
            info.get("ok") is not True
            or info.get("instance_id") != identity.instance_id
            or info.get("bundle_identifier") != instance_bundle_id(identity)
            or ("managed_owned_v1" in info and info["managed_owned_v1"] is not True)
        ):
            raise ValueError
    except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
        raise ActivationError("verify the signed native App before v1 migration") from None


def coordinate_legacy_owned_publication(
    identity: InstanceIdentity,
    *,
    home: Path | None,
    verified_old_scope,
    generation,
    publish_selector=False,
) -> dict:
    """Internal local migration runner with both new packages available.

    Requires stopped dependent Core/Connectors and a live signed Owned
    owner. Manual Shared owners and unsupported external execution require
    independent native proof. No release selection or activation.
    """
    import os
    from dataclasses import replace

    from serverfs_agent_bridge.config import BridgeConfig
    from serverfs_agent_bridge.macos_legacy_binding_capture import (
        LegacyDarwinCore,
        capture_legacy_darwin_candidate,
    )
    from serverfs_agent_bridge.macos_legacy_migration_stage import (
        publish_blocked_legacy_darwin_migration,
        stage_legacy_darwin_migration,
    )
    from serverfs_agent_bridge.macos_managed_v1 import (
        capture_legacy_v1_candidate,
        publish_blocked_legacy_v1,
    )
    from serverfs_agent_bridge.managed_owner_state import _read

    from . import darwin_instance_owned_lifecycle as owned
    from .agent_lifecycle import render_request_from_config
    from .darwin_file_core_migration import (
        _stage_legacy_owned_core_candidate_locked,
        publish_blocked_legacy_owned_core,
        stage_blocked_legacy_owned_core,
    )
    from .darwin_instance_bridge_identity import named_owned_bridge_resources
    from .darwin_instances import instance_service_home
    from .darwin_legacy_bridge_inventory import (
        _capture_legacy_darwin_attachments,
        capture_stopped_legacy_darwin_attachments,
        require_legacy_darwin_attachments_inhibited,
    )

    bridge_id = identity.instance_id
    if bridge_id == "default" or identity.bridge_mode != "owned" or identity.bridge_id != bridge_id:
        raise ActivationError("named legacy Owned owner required")
    root = instance_service_home(identity, home=home)
    resources = named_owned_bridge_resources(identity, home=home)
    bridge_home = resources.config_path.parent
    label = identity.macos_label("bridge")

    def inventory():
        return _capture_legacy_darwin_attachments(
            bridge_id, mode="owned", home=home, owner_running=True
        )

    with hold_activation(root) as write, hold_activation(resources.state_dir):
        before = inventory()
        v1 = before[0].binding is None
        if v1:
            _require_managed_owned_v1_app(identity, home=home)
        manifest = owned._load_owned_manifest(identity, home)
        from .native_config import load_native_config

        request = (
            render_request_from_config(*load_native_config(Path(manifest["core"]["config"])))
            if v1
            else None
        )
        args = dict(
            bridge_id=bridge_id,
            mode="owned",
            cores=tuple(LegacyDarwinCore(item.core_id, item.roots) for item in before),
            verified_old_scope=verified_old_scope,
            generation=generation,
        )

        def capture():
            if v1:
                return capture_legacy_v1_candidate(
                    bridge_id, bridge_home, request, generation=generation
                )
            return capture_legacy_darwin_candidate(bridge_home, **args)

        candidate = capture()
        raw = _read(bridge_home, "bridge.json", 0o600)
        config = BridgeConfig.from_document(raw)
        methods = (
            set()
            if v1
            else {method for grant in candidate.grants.grants for method in grant.methods}
        )
        if (
            os.path.lexists(bridge_home / "legacy-v027-migration")
            or any(method.startswith("repo.") for method in methods)
            or (
                any(method.startswith(("task.", "runtime.")) for method in methods)
                and (config.codex.enabled or config.acp_profiles or config.enable_fake_runtime)
            )
        ):
            raise ActivationError("legacy owner execution or recovery requires separate proof")
        clients = owned._v2_clients(identity, Path(manifest["core"]["config"]), home)
        if (not v1 and not clients) or owned._status(identity, "bridge", home) != "enabled":
            raise ActivationError("live legacy owner identity differs")
        pid = owned._bridge_ready(identity, resources.socket_path, clients=clients)
        birth = readiness.process_birth(pid)
        namespace = _legacy_socket_namespace(resources.socket_path.parent)
        if (
            birth is None
            or runtime.darwin_service._launchd_job_pid(label) != pid
            or inventory() != before
            or capture() != candidate
            or _read(bridge_home, "bridge.json", 0o600) != raw
            or readiness.process_birth(pid) != birth
            or _legacy_socket_namespace(resources.socket_path.parent) != namespace
        ):
            raise ActivationError("legacy owner changed before stop")

        owned.stop_owned_bridge(identity, home=home)
        runtime.darwin_service._wait_process_exit(pid, description="previous legacy Owner")
        expected = capture_stopped_legacy_darwin_attachments(bridge_id, mode="owned", home=home)
        if (
            tuple(
                replace(
                    item,
                    registrations=tuple(
                        row for row in item.registrations if row[0] != "agent-bridge"
                    ),
                )
                for item in expected
            )
            != before
            or capture() != candidate
        ):
            raise ActivationError("legacy attachment changed during stop")

        def verify_owner_stopped():
            if readiness.process_birth(pid) == birth:
                raise ActivationError("previous legacy owner remains alive")

        def verify_inhibited():
            verify_owner_stopped()
            if v1:
                _require_managed_owned_v1_app(identity, home=home)
            require_legacy_darwin_attachments_inhibited(
                bridge_id, mode="owned", expected=expected, home=home
            )

        verify_inhibited()
        _retire_legacy_socket_namespace(resources.socket_path.parent, namespace)
        verify_inhibited()
        if os.path.lexists(resources.socket_path.parent):
            raise ActivationError("legacy owner socket namespace remains occupied")
        core_plan = _stage_legacy_owned_core_candidate_locked(
            identity, expected[0], generation=generation, home=home
        )
        verify_inhibited()
        if v1:
            publish_blocked_legacy_v1(
                bridge_id,
                bridge_home,
                request,
                generation=generation,
                expected=candidate,
                verify_inhibited=verify_inhibited,
            )
        else:
            stage_legacy_darwin_migration(bridge_home, **args)
            publish_blocked_legacy_darwin_migration(
                bridge_home, **args, verify_inhibited=verify_inhibited
            )
        verify_inhibited()
        stage_blocked_legacy_owned_core(
            identity,
            expected[0],
            core_plan,
            generation=generation,
            home=home,
            verify_inhibited=verify_inhibited,
        )
        verify_inhibited()
        if publish_selector:
            publish_blocked_legacy_owned_core(
                identity,
                expected[0],
                core_plan,
                generation=generation,
                home=home,
                write=write,
                verify_owner_stopped=verify_owner_stopped,
            )
    return {"bridge_id": bridge_id, "generation": generation, "phase": "blocked"}


def require_migration_worker() -> None:
    """Require an isolated Core venv and matching staged Bridge migration code.

    The deployment runner verifies the candidate wheel bytes before staging.
    Do not install the Bridge provider dependency closure into the Core venv.
    """
    import sys
    import sysconfig
    from importlib.metadata import distribution

    import serverfs_mcp

    prefix = Path(sys.prefix).resolve(strict=True)
    site = Path(sysconfig.get_path("purelib")).resolve(strict=True)
    staged = prefix / "migration-bridge"
    if (
        not sys.flags.isolated
        or sys.prefix == sys.base_prefix
        or not site.is_relative_to(prefix)
        or not Path(serverfs_mcp.__file__).resolve(strict=True).is_relative_to(site)
        or not staged.is_dir()
        or staged.resolve(strict=True) != staged
    ):
        raise ActivationError("migration requires an isolated staged Core/Bridge pair")
    if str(staged) not in sys.path:
        sys.path.append(str(staged))
    import serverfs_agent_bridge

    core = distribution("serverfs-mcp")
    bridge = distribution("serverfs-agent-bridge")
    if (
        Path(core.locate_file("")).resolve(strict=True) != site
        or Path(bridge.locate_file("")).resolve(strict=True) != staged
        or not Path(serverfs_agent_bridge.__file__).resolve(strict=True).is_relative_to(staged)
        or core.version != bridge.version
    ):
        raise ActivationError("migration candidate package identities differ")


def run_legacy_owned_worker(instance_id: str, *, publish_selector: bool = False) -> dict:
    """Internal deployment entry; preserve the installed Owned protocol."""
    import secrets

    require_migration_worker()
    return coordinate_legacy_owned_publication(
        InstanceIdentity(instance_id, "owned", instance_id),
        home=None,
        verified_old_scope=None,
        generation=secrets.token_hex(16),
        publish_selector=publish_selector,
    )


def activate_managed_core(
    identity: InstanceIdentity, *, home: Path | None = None, start_only: bool = False
) -> dict:
    if identity.bridge_mode == "owned":
        if start_only:
            raise ActivationError("use owned-start for initial activation")
        return restart_managed_owned_core(identity, home=home)
    root, document = runtime._load_owned(identity, home=home)
    first = True
    published = None
    pid = None
    connectors = None

    def connector_snapshot():
        result = {}
        for key in document["services"]:
            if key == "http-origin":
                continue
            component, _, connector_id = key.partition(".")
            component = "openai" if component == "tunnel" else component
            label = identity.macos_label(component, connector_id or None)
            state = runtime._manager(identity, "status", key, home=home)
            observed = runtime.darwin_service._launchd_job_pid(label)
            birth = readiness.process_birth(observed) if observed is not None else None
            if state == "enabled" and (observed is None or birth is None):
                raise ActivationError("enabled Connector has no verified process")
            result[key] = (state, observed, birth)
        return result

    def capture():
        nonlocal first, connectors
        current_root, current = runtime._load_owned(identity, home=home)
        if current_root != root or current != document:
            raise ActivationError("installed managed Core identity changed")
        candidate = runtime._managed_file_candidate(identity, current, root)
        _, port, _ = runtime._core_details(identity, current, root, managed_candidate=candidate)
        runtime._verify_cloudflare_spec(root, current, port)
        runtime._verify_openai_spec(root, current, port)
        _, _, _, env, managed = runtime._core_launch_details(identity, current, root)
        if not managed or not env.get("SERVERFS_HTTP_API_KEY"):
            raise ActivationError(
                "managed activation currently requires local bearer authentication"
            )
        if first:
            state = runtime._manager(identity, "status", "http-origin", home=home)
            if start_only and state not in {"not-registered", "not-found"}:
                raise ActivationError("managed Core already registered; use restart")
            connectors = connector_snapshot()
            first = False
        elif connector_snapshot() != connectors:
            raise ActivationError("Connector lifecycle changed during Core activation")
        return candidate, env, port

    def publish(value):
        nonlocal published
        published = value

    def start():
        nonlocal pid
        assert published is not None
        _, _, port = published
        runtime._assert_available_port(
            root.parents[2],
            identity.instance_id,
            port,
            allow_candidate=True,
            reuse_address=True,
        )
        state = runtime._manager(identity, "register", "http-origin", home=home)
        if state != "enabled":
            raise ActivationError("managed Core registration is not enabled")
        pid = runtime._wait_component_ready(identity, "core", port)

    def verify(revision: str) -> bool:
        assert published is not None
        candidate, env, port = published
        label = identity.macos_label("core")
        if (
            pid is None
            or runtime.darwin_service._launchd_job_pid(label) != pid
            or not runtime._core_listener_owned_by(pid, port)
            or not runtime._anonymous_core_401(port)
            or readiness.effective_revision(root, pid) != revision
        ):
            return False
        expected = tuple(sorted((wd.alias, wd.access) for wd in candidate.workdirs))
        if not verify_file_core(port, env["SERVERFS_HTTP_API_KEY"], expected):
            return False
        return (
            runtime.darwin_service._launchd_job_pid(label) == pid
            and runtime._core_listener_owned_by(pid, port)
            and readiness.effective_revision(root, pid) == revision
            and connector_snapshot() == connectors
        )

    result = apply_activation(
        root,
        capture=capture,
        revision_of=lambda value: file_core_revision(value[0]),
        stop=lambda: _stop_verified(identity, home=home),
        publish=publish,
        start=start,
        verify=verify,
    )
    return {
        "instance_id": identity.instance_id,
        "component": "core",
        "effective_revision": result.revision,
        "configuration_state": "pending" if result.configuration_changed else "applied",
        "configuration_changed": result.configuration_changed,
    }
