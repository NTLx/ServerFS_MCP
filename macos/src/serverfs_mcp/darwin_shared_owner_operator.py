"""Native coordinated Shared owner restart, with no Core/Owner reinstall."""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import subprocess
import time
from pathlib import Path

from . import darwin_instance_runtime as runtime
from . import darwin_managed_readiness as readiness
from .agent_lifecycle import render_request_from_config
from .core_bridge_client_v2 import CoreBridgeClientV2
from .darwin_instance_bridge_identity import named_owned_bridge_resources
from .darwin_instance_owned_lifecycle import _core_ready
from .darwin_instances import instance_service_home
from .darwin_managed_lifecycle import _stop_verified
from .darwin_managed_shared_core import capture_installed_shared_core
from .darwin_owned_bridge_supervisor import verified_bridge_command
from .darwin_owned_v2_bootstrap import _read_private_json
from .darwin_shared_binding_private import load_shared_core_binding
from .darwin_shared_bridge_readiness import probe_shared_v2_bridge
from .darwin_shared_core_bootstrap import SharedCoreBootstrapError, prepare_shared_v2_client
from .instance_identity import InstanceIdentity
from .managed_activation import (
    ActivationError,
    apply_shared_activation,
    owner_generation_revision,
    read_record,
    read_shared_probe_token,
)
from .managed_http_probe import verify_owned_core
from .managed_policy_input import _capture_private_file, capture_candidate, owned_core_revision


def restart_shared_owner(bridge_id: str, *, operation: str = "restart") -> dict:
    return _coordinate_shared_owner(bridge_id, operation=operation, migrated=False)


def activate_migrated_shared_owner(bridge_id: str) -> dict:
    """First activation of an exactly sealed, stopped legacy Shared topology.

    Runtime/App selection and native stop proof must precede this operation.
    Never infer a new installation or recover a failed transaction here.
    """
    return _coordinate_shared_owner(bridge_id, operation="restart", migrated=True)


def _capture_migration_seal(owner_home, homes, generation, revisions):
    """Read the original blocked migration artifacts without granting admission."""
    from .managed_activation import ActivationRecord

    stage = owner_home / "legacy-v027-migration"
    prepared = stage / "prepared/owner"
    owner_gate = ActivationRecord("blocked", owner_generation_revision(generation), generation)
    if read_record(prepared / "state") != owner_gate:
        raise ActivationError("sealed Shared owner generation differs")
    result = {}
    for name, mode in (
        ("bridge.json", 0o600),
        ("state/core-grants.json", 0o600),
        ("owner-installation.json", 0o400),
        ("owner-scope.json", 0o600),
        ("attachments.json", 0o600),
    ):
        before = _read_private_json(prepared / name, max_bytes=1_048_576, mode=mode)
        if _read_private_json(owner_home / name, max_bytes=1_048_576, mode=mode) != before:
            raise ActivationError("sealed Shared owner authority differs")
        result[name] = before
    for i, root in homes.items():
        target = stage / "prepared/bindings" / i
        backup = stage / "backup/bindings" / i
        if read_record(target) != ActivationRecord("blocked", revisions[i], generation):
            raise ActivationError("sealed Shared Core generation differs")
        for name in ("serverfs.toml", "services.json", "shared-bridge-binding.json"):
            saved = _capture_private_file(target, name)
            current = _capture_private_file(root, name)
            if saved.raw != current.raw:
                raise ActivationError("sealed Shared Core input differs")
            result[i, name] = (saved, current)
        for old, live in (
            ("services.json", "services.v0270.json"),
            ("http-origin-environment.json", "http-origin-environment.json"),
        ):
            saved = _capture_private_file(backup, old)
            current = _capture_private_file(root, live)
            if saved.raw != current.raw:
                raise ActivationError("sealed Shared Core backup differs")
            result[i, live, "backup"] = (saved, current)
        old = _read_private_json(backup / "shared-bridge-binding.json", max_bytes=16_384)
        current = _read_private_json(root / "shared-bridge-binding.json", max_bytes=16_384)
        if any(
            old.get(key) != current.get(key)
            for key in (
                "key_id",
                "secret_hex",
                "bridge_id",
                "core_id",
                "socket_path",
                "bridge_config_path",
            )
        ):
            raise ActivationError("sealed Shared credential differs")
        result[i, "old-binding"] = old
    return result


def _coordinate_shared_owner(bridge_id: str, *, operation: str, migrated: bool) -> dict:
    if operation not in {"validate", "restart", "status"}:
        raise ValueError("invalid Shared owner operation")
    owner = InstanceIdentity(bridge_id, "owned", bridge_id)
    root = instance_service_home(owner)
    resources = named_owned_bridge_resources(owner)
    owner_home, directory = resources.config_path.parent, resources.state_dir
    base = root.parents[2]
    service = runtime.darwin_service
    manifest = _read_private_json(root / "services.json", max_bytes=1_048_576)
    if manifest.get("owner") != "v0.28-named-shared-owner":
        raise ActivationError("independent managed Shared owner required")
    runtime._manager_path(owner)
    if migrated:
        # The supervisor must remain blocked. Only the private read-only
        # worker is callable before coordinated admission.
        python = Path(manifest["services"]["agent-bridge"]["bridge_python"])
        if not python.is_absolute() or not python.is_file() or not os.access(python, os.X_OK):
            raise ActivationError("Shared candidate Bridge runtime unavailable")
        generation = _read_private_json(resources.config_path, max_bytes=1_048_576).get(
            "managed_generation"
        )
        if not isinstance(generation, str) or not re.fullmatch(r"[0-9a-f]{32}", generation):
            raise ActivationError("Shared migration generation unavailable")
    else:
        python = Path(verified_bridge_command(owner)[0])
        generation = secrets.token_hex(16)

    def worker(action, payload):
        try:
            encoded = json.dumps(payload, separators=(",", ":"), allow_nan=False)
            if len(encoded.encode()) > 262_144:
                raise ValueError
            proc = subprocess.run(
                [
                    str(python),
                    *(("-I",) if migrated else ()),
                    "-B",
                    "-m",
                    "serverfs_agent_bridge.macos_managed_shared_update",
                    str(owner_home),
                    bridge_id,
                    action,
                ],
                input=encoded,
                text=True,
                capture_output=True,
                timeout=60,
                check=False,
            )
            if proc.returncode or not 0 < len(proc.stdout) <= 4096:
                raise ValueError
            result = json.loads(proc.stdout)
            if not isinstance(result, dict):
                raise ValueError
            return result
        except (OSError, ValueError, subprocess.SubprocessError):
            raise ActivationError("Shared owner worker refused") from None

    def inventory():
        if _read_private_json(root / "services.json", max_bytes=1_048_576) != manifest:
            raise ActivationError("Shared owner manifest changed")
        selected = {}
        for core_id, doc in runtime._read_collision_manifests(
            base, bridge_id, allow_candidate=True
        ):
            if doc.get("bridge_mode") != "shared" or doc.get("bridge_id") != bridge_id:
                continue
            if doc.get("core", {}).get("policy_mode") != "managed-shared":
                raise ActivationError("unmanaged Shared attachment cannot be coordinated")
            selected[core_id] = doc
        if not selected:
            raise ActivationError("Shared attachment inventory is empty")
        return selected

    manifests = inventory()
    ids = tuple(sorted(manifests))
    cores = {i: InstanceIdentity(i, "shared", bridge_id) for i in ids}
    homes = {i: instance_service_home(c) for i, c in cores.items()}

    def inputs():
        if inventory() != manifests:
            raise ActivationError("Shared attachment inventory changed")
        owner_candidate = capture_candidate(
            owner_home, protected_directories=runtime._managed_protected(root, bridge_id)
        )
        candidates, auth = {}, {}
        for i in ids:
            candidates[i] = capture_candidate(
                homes[i],
                protected_directories=(
                    *runtime._managed_protected(homes[i], i),
                    Path(manifests[i]["core"]["source_env_parent"]),
                    owner_home,
                ),
            )
            auth[i] = _read_private_json(
                homes[i] / "http-origin-environment.json", max_bytes=16_384
            )
            if not auth[i].get("SERVERFS_HTTP_API_KEY"):
                raise ActivationError("Shared restart requires local bearer authentication")
        attachments = _read_private_json(owner_home / "attachments.json", max_bytes=262_144)
        return owner_candidate, candidates, auth, attachments

    initial = inputs()
    candidate, candidates, auth, _ = initial
    request = {
        "generation": generation,
        "owner_request": render_request_from_config(candidate.workdirs, candidate.settings),
        "core_requests": {
            i: render_request_from_config(c.workdirs, c.settings) for i, c in candidates.items()
        },
    }
    action = "inspect" if operation == "status" else "prepare"
    if migrated:
        receipt = {"generation": generation, "cores": list(ids)}
        old_generation = generation
    else:
        receipt = worker(action, request)
        old_generation = receipt.get("previous_generation")
        if (
            set(receipt)
            != {"previous_generation", "generation", "cores", "revision", "owner_change_required"}
            or type(receipt["owner_change_required"]) is not bool
            or receipt["generation"] != generation
            or receipt["cores"] != list(ids)
            or not isinstance(old_generation, str)
            or not re.fullmatch(r"[0-9a-f]{32}", old_generation)
            or old_generation == generation
            or not re.fullmatch(r"[0-9a-f]{64}", receipt["revision"])
        ):
            raise ActivationError("Shared worker receipt differs")

    def binding(i):
        return load_shared_core_binding(
            identity=cores[i],
            trusted_core_home=homes[i],
            binding_path=homes[i] / "shared-bridge-binding.json",
            expected_socket_path=resources.socket_path,
        )

    previous = {i: binding(i) for i in ids}
    if any(
        b.managed_generation != old_generation or b.bridge_config_path != resources.config_path
        for b in previous.values()
    ):
        raise ActivationError("Shared old binding differs")
    old_gate = read_record(directory)
    gates = {i: read_record(homes[i]) for i in ids}
    owner_revision = owner_generation_revision(generation)
    revisions = {i: owned_core_revision(c, generation) for i, c in candidates.items()}
    port = {i: manifests[i]["core"]["port"] for i in ids}

    def process(identity, component):
        pid = service._launchd_job_pid(identity.macos_label(component))
        birth = readiness.process_birth(pid)
        return (pid, birth) if birth is not None else None

    old_owner = process(owner, "bridge")
    old_cores = {i: process(c, "core") for i, c in cores.items()}

    def assert_live():
        if (
            old_owner is None
            or process(owner, "bridge") != old_owner
            or runtime._manager(owner, "status", "agent-bridge") != "enabled"
            or old_gate.phase != "applied"
            or old_gate.revision != owner_generation_revision(old_generation)
            or read_record(directory) != old_gate
        ):
            raise ActivationError("Shared live owner is unverified")
        for i in ids:
            if (
                old_cores[i] is None
                or process(cores[i], "core") != old_cores[i]
                or runtime._manager(cores[i], "status", "http-origin") != "enabled"
                or _core_ready(cores[i], port[i]) != old_cores[i][0]
                or gates[i].phase != "applied"
                or read_record(homes[i]) != gates[i]
                or readiness.effective_revision(homes[i], old_cores[i][0]) != gates[i].revision
                or binding(i) != previous[i]
            ):
                raise ActivationError("Shared live Core is unverified")

    async def old_ping(b):
        for grant in b.grants or (b.grant,):
            client = CoreBridgeClientV2(
                resources.socket_path,
                bridge_id=bridge_id,
                core_id=grant.core_id,
                key_id=grant.key_id,
                secret=grant.secret,
                workdir_alias=grant.workdir_alias,
                policy_revision=grant.policy_revision,
                managed_generation=old_generation,
            )
            if not await probe_shared_v2_bridge(
                client, resources.socket_path, require_private_parent=True
            ):
                raise ActivationError("Shared previous signed owner is unverified")

    if not migrated:
        assert_live()
    first = True
    seal = None

    def inspect_staged(transaction):
        if (
            worker(
                "inspect-staged",
                {**request, "transaction": transaction, "core_revisions": revisions},
            )
            != receipt
        ):
            raise ActivationError("staged Shared owner receipt differs")

    def assert_staged():
        from .darwin_instance_shared_lifecycle import _signed_shared_core_python
        from .darwin_instance_shared_manifest import resolve_shared_core_manifest
        from .managed_activation import ActivationRecord

        offline()
        if (
            old_owner is not None
            or any(p is not None for p in old_cores.values())
            or old_gate != ActivationRecord("blocked", owner_revision, generation)
            or read_record(directory) != old_gate
            or any(
                gates[i] != ActivationRecord("blocked", revisions[i], generation)
                or read_record(homes[i]) != gates[i]
                for i in ids
            )
            or any(
                os.path.lexists(directory / name)
                for name in ("shared-commit.required", "shared-commit.json", "shared-probe.json")
            )
        ):
            raise ActivationError("legacy Shared initial activation fence differs")
        for i in ids:
            core_python = _signed_shared_core_python(cores[i], None)
            resolve_shared_core_manifest(
                cores[i],
                homes[i] / "serverfs.toml",
                port[i],
                environ={},
                expected_executable=core_python,
            )
        inspect_staged(generation)
        offline()

    next_bindings, new_cores = {}, {}
    new_owner = None

    def capture():
        nonlocal first, seal
        current = inputs()
        if current != initial:
            raise ActivationError("Shared inputs changed")
        if first:
            if migrated:
                assert_staged()
                seal = _capture_migration_seal(owner_home, homes, generation, revisions)
                assert_staged()
            else:
                assert_live()
                if worker(action, request) != receipt:
                    raise ActivationError("Shared worker preflight changed")
                for b in previous.values():
                    asyncio.run(old_ping(b))
                assert_live()
            first = False
        if migrated and (
            _capture_migration_seal(owner_home, homes, generation, revisions) != seal
            or any(binding(i) != previous[i] for i in ids)
        ):
            raise ActivationError("sealed Shared migration inputs changed")
        return current

    if operation != "restart":
        capture()
        if inputs() != initial:
            raise ActivationError("Shared observation changed")
        changed = receipt["owner_change_required"] or any(
            owned_core_revision(candidates[i], old_generation) != gates[i].revision for i in ids
        )
        return {
            "component": "bridge",
            "instance_id": bridge_id,
            "cores": list(ids),
            "configuration_state": "pending" if changed else "applied",
            "configuration_changed": changed,
            "owner_restarted": False,
            "effective_revision": old_gate.revision,
            "core_revisions": {i: gates[i].revision for i in ids},
        }

    def stop_core(i):
        _stop_verified(cores[i], home=None)
        if old_cores[i] is not None:
            service._wait_process_exit(old_cores[i][0], description="previous Shared Core")

    def stop_owner():
        pid = service._launchd_job_pid(owner.macos_label("bridge"))
        if runtime._manager(owner, "status", "agent-bridge") not in {
            "not-registered",
            "not-found",
        }:
            runtime._manager(owner, "unregister", "agent-bridge")
        runtime._wait_component_stopped(owner, "bridge", timeout=20)
        if service._launchd_job_present(owner.macos_label("bridge")):
            raise ActivationError("Shared owner remains registered")
        for previous_pid in {pid, old_owner[0] if old_owner is not None else None} - {None}:
            service._wait_process_exit(previous_pid, description="previous Shared Owner")
        if resources.socket_path.exists() or resources.socket_path.is_symlink():
            raise ActivationError("Shared owner socket remains present")

    def offline():
        if (
            service._launchd_job_present(owner.macos_label("bridge")) is not False
            or any(
                service._launchd_job_present(c.macos_label("core")) is not False
                for c in cores.values()
            )
            or resources.socket_path.exists()
            or resources.socket_path.is_symlink()
        ):
            raise ActivationError("Shared topology remains live")
        if migrated and (
            runtime._manager(owner, "status", "agent-bridge") not in {"not-registered", "not-found"}
            or any(
                runtime._manager(c, "status", "http-origin") not in {"not-registered", "not-found"}
                for c in cores.values()
            )
        ):
            raise ActivationError("Shared native registration remains present")

    def publish(value, transaction):
        offline()
        if inputs() != value:
            raise ActivationError("Shared inputs changed")
        if migrated:
            inspect_staged(transaction)
        else:
            result = worker(
                "publish",
                {
                    "request": request,
                    "expected": receipt,
                    "transaction": transaction,
                    "core_revisions": revisions,
                },
            )
            if result != {"generation": generation, "cores": list(ids)}:
                raise ActivationError("Shared publication differs")
        offline()
        for i in ids:
            b = binding(i)
            if (
                b.managed_generation != generation
                or b.bridge_config_path != resources.config_path
                or b.grant.key_id != previous[i].grant.key_id
                or b.grant.secret != previous[i].grant.secret
                or {g.workdir_alias for g in b.grants}
                != {g.workdir_alias for g in previous[i].grants}
            ):
                raise ActivationError("Shared published binding differs")
            next_bindings[i] = b

    def owner_ready():
        identity = process(owner, "bridge")
        if identity is None or identity == old_owner:
            return None
        try:
            for i in ids:
                if binding(i) != next_bindings[i]:
                    return None
                asyncio.run(
                    prepare_shared_v2_client(
                        cores[i],
                        homes[i] / "serverfs.toml",
                        resources.socket_path,
                        timeout_seconds=1,
                    )
                )
        except (OSError, ValueError, RuntimeError, SharedCoreBootstrapError):
            return None
        return identity if process(owner, "bridge") == identity else None

    def start_owner():
        nonlocal new_owner
        if migrated and Path(verified_bridge_command(owner)[0]) != python:
            raise ActivationError("Shared candidate Bridge runtime changed")
        if runtime._manager(owner, "register", "agent-bridge") != "enabled":
            raise ActivationError("Shared owner registration refused")
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            new_owner = owner_ready()
            if new_owner is not None:
                return
            time.sleep(0.2)
        raise ActivationError("Shared new owner readiness is unverified")

    def verify_owner(revision):
        return revision == owner_revision and new_owner is not None and owner_ready() == new_owner

    def start_core(i):
        runtime._assert_available_port(base, i, port[i], allow_candidate=True, reuse_address=True)
        if runtime._manager(cores[i], "register", "http-origin") != "enabled":
            raise ActivationError("Shared Core registration refused")
        _core_ready(cores[i], port[i])
        new_cores[i] = process(cores[i], "core")

    def verify_core(i, revision):
        observed = capture_installed_shared_core(cores[i], allow_coordinated=True)
        return (
            revision == revisions[i]
            and new_cores[i] is not None
            and new_cores[i] != old_cores[i]
            and process(cores[i], "core") == new_cores[i]
            and readiness.effective_revision(homes[i], new_cores[i][0]) == revision
            and observed.candidate == candidates[i]
            and observed.binding == next_bindings[i]
            and observed.auth == auth[i]
            and observed.revision == revision
            and verify_owned_core(
                port[i],
                auth[i]["SERVERFS_HTTP_API_KEY"],
                candidates[i].workdirs,
                probe_token=read_shared_probe_token(directory)[1],
            )
        )

    apply_shared_activation(
        homes,
        directory,
        capture=capture,
        revisions_of=lambda _: (revisions, owner_revision),
        stop_core=stop_core,
        stop_owner=stop_owner,
        publish=publish,
        start_owner=start_owner,
        verify_owner=verify_owner,
        start_core=start_core,
        verify_core=verify_core,
    )
    changed = inputs() != initial
    for i in ids:
        observed = capture_installed_shared_core(cores[i])
        if observed.revision != revisions[i] or observed.binding != next_bindings[i]:
            changed = True
    return {
        "component": "bridge",
        "instance_id": bridge_id,
        "cores": list(ids),
        "configuration_state": "pending" if changed else "applied",
        "configuration_changed": changed,
        "owner_restarted": True,
        "effective_revision": owner_revision,
        "core_revisions": revisions,
    }
