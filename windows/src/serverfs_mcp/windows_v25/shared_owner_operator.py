"""Restart one installed independent Shared owner and its complete Core set.

The existing Scheduler and held Windows Job remain the native authorities;
the installed Bridge worker owns grant and binding publication.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
from contextlib import ExitStack
from pathlib import Path

from serverfs_mcp.agent_lifecycle import render_request_from_config
from serverfs_mcp.managed_activation import (
    ActivationError,
    apply_shared_activation,
    owner_generation_revision,
    read_record,
    read_shared_probe_token,
)
from serverfs_mcp.managed_http_probe import verify_owned_core
from serverfs_mcp.managed_policy_input import capture_candidate, owned_core_revision
from serverfs_mcp.windows_process import process_identity

from . import readiness, storage
from .bridge_peer_job import capture_owner_job, require_job_absent
from .bridge_resources import WindowsBridgeResources
from .cli import _assert_instance_isolation
from .core_bridge_binding import load_native_core_bridge_binding, load_verified_previous_binding
from .legacy_bridge_ownership import assert_legacy_writable_roots_disjoint
from .managed_lifecycle import (
    _ConnectorGuard,
    _core_offline,
    _registered_disabled,
    _stop_verified,
)
from .runtime import (
    _ENV,
    _assert_managed_owned_candidate,
    _core_configuration,
    _managed_core_candidate,
    _require_managed_core_peer_ready,
    capture_managed_shared,
)


def restart_shared_owner(bridge, scheduler, *, operation="restart"):
    if operation not in {"validate", "restart", "status"}:
        raise ValueError("invalid Shared owner operation")
    bridge_id, sid = bridge.instance_id, bridge.sid
    root = storage.home("bridge", bridge_id)
    directory = root / "state"
    worker = storage.root(bridge_id) / "envs/agent-bridge/Scripts/python.exe"
    if (
        bridge.component != "bridge"
        or bridge_id == "default"
        or storage.load("bridge", bridge_id) != bridge
        or Path(bridge.settings["bridge_python"]) != worker
    ):
        raise ActivationError("Shared owner installation differs")
    storage.check_private(worker, directory=False, sid=sid)

    def call(action, payload):
        try:
            encoded = json.dumps(payload, separators=(",", ":"), allow_nan=False)
            if len(encoded.encode()) > 262_144:
                raise ValueError
            storage.check_private(worker, directory=False, sid=sid)
            proc = subprocess.run(
                [
                    str(worker),
                    "-I",
                    "-B",
                    "-m",
                    "serverfs_agent_bridge.windows_managed_shared_update",
                    str(root),
                    bridge_id,
                    action,
                ],
                input=encoded,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
                cwd=root,
                env={k: v for k, v in os.environ.items() if k.upper() in _ENV},
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode or not 0 < len(proc.stdout) <= 16_384:
                raise ValueError
            result = json.loads(proc.stdout)
            if not isinstance(result, dict):
                raise ValueError
            return result
        except (OSError, ValueError, subprocess.SubprocessError):
            raise ActivationError("Shared owner worker refused") from None

    def inventory():
        if storage.load("bridge", bridge_id) != bridge:
            raise ActivationError("Shared owner installation changed")
        result = {
            m.instance_id: m
            for m in storage.core_inventory()
            if m.settings.get("policy_mode") == "managed-shared"
            and m.settings.get("bridge_id") == bridge_id
        }
        if not result or any(m.sid != sid for m in result.values()):
            raise ActivationError("Shared Core inventory is unverified")
        return result

    cores = inventory()
    ids = tuple(sorted(cores))
    homes = {i: storage.home("core", i) for i in ids}
    generation = secrets.token_hex(16)
    attachment = root / "attachments.json"

    def inputs():
        if inventory() != cores:
            raise ActivationError("Shared Core inventory changed")
        storage.check_private(attachment, directory=False, sid=sid)
        if not 0 < attachment.stat().st_size <= 262_144:
            raise ActivationError("Shared attachment input exceeds budget")
        owner = capture_candidate(
            root,
            protected_directories=(storage.root(), Path(__file__).resolve().parents[3]),
            sid=sid,
        )
        candidates = {i: _managed_core_candidate(c, owned_binding=True) for i, c in cores.items()}
        for candidate in candidates.values():
            _assert_managed_owned_candidate(candidate)
        auth = {i: _core_configuration(cores[i], candidate=candidates[i])[1] for i in ids}
        if any(not a.get("SERVERFS_HTTP_API_KEY") for a in auth.values()):
            raise ActivationError("Shared restart requires local bearer authentication")
        return owner, candidates, auth, attachment.read_bytes()

    initial = inputs()
    owner, candidates, auth, _ = initial

    connectors = _ConnectorGuard(cores, candidates, scheduler)

    request = {
        "generation": generation,
        "owner_request": render_request_from_config(owner.workdirs, owner.settings),
        "core_requests": {
            i: render_request_from_config(c.workdirs, c.settings) for i, c in candidates.items()
        },
    }
    action = "inspect" if operation == "status" else "prepare"
    receipt = call(action, request)
    old_generation = receipt.get("previous_generation")
    if (
        set(receipt)
        != {
            "previous_generation",
            "generation",
            "cores",
            "binding_revisions",
            "revision",
            "owner_change_required",
        }
        or type(receipt["owner_change_required"]) is not bool
        or receipt["generation"] != generation
        or not isinstance(old_generation, str)
        or not re.fullmatch(r"[0-9a-f]{32}", old_generation)
        or old_generation == generation
        or set(receipt["cores"]) != set(ids)
        or set(receipt["binding_revisions"]) != set(ids)
        or not re.fullmatch(r"[0-9a-f]{64}", receipt["revision"])
    ):
        raise ActivationError("Shared worker inventory differs")
    previous = {
        i: load_verified_previous_binding(
            cores[i],
            bridge,
            {
                "previous_generation": old_generation,
                "binding_revision": receipt["binding_revisions"][i],
            },
            mode="shared",
        )
        for i in ids
    }
    if any(
        [alias for alias, _ in b.policy_revisions] != receipt["cores"][i]
        for i, b in previous.items()
    ):
        raise ActivationError("Shared binding scope differs")
    core_gates = {i: read_record(homes[i], sid=sid) for i in ids}
    owner_gate = read_record(directory, sid=sid)
    old_core_ids = {i: readiness._current_identity(c) for i, c in cores.items()}
    old_owner_id = readiness._current_identity(bridge)
    owner_revision = owner_generation_revision(generation)
    revisions = {i: owned_core_revision(c, generation) for i, c in candidates.items()}
    job_name = WindowsBridgeResources(sid, bridge_id).job_name

    def assert_live():
        if (
            old_owner_id is None
            or readiness._current_identity(bridge) != old_owner_id
            or scheduler.status(bridge).get("readiness") != "owner_alive"
            or owner_gate.phase != "applied"
            or owner_gate.revision != owner_generation_revision(old_generation)
            or read_record(directory, sid=sid) != owner_gate
            or any(
                old_core_ids[i] is None
                or readiness._current_identity(cores[i]) != old_core_ids[i]
                or core_gates[i].phase != "applied"
                or read_record(homes[i], sid=sid) != core_gates[i]
                or readiness.effective_policy_revision(cores[i]) != core_gates[i].revision
                or scheduler.status(cores[i]).get("readiness") != "verified"
                for i in ids
            )
        ):
            raise ActivationError("Shared live topology is unverified")
        _assert_instance_isolation(bridge)
        assert_legacy_writable_roots_disjoint(bridge)
        for core in cores.values():
            _assert_instance_isolation(core)
        connectors.check_live()

    with ExitStack() as native:
        assert_live()
        job = native.enter_context(
            capture_owner_job(job_name, allow_terminate=operation == "restart")
        )
        first, drained = True, False
        new_owner = None
        new_cores = {}
        next_bindings = {}

        def capture():
            nonlocal first
            current = inputs()
            connectors.check_inputs()
            if current != initial:
                raise ActivationError("Shared inputs changed")
            if first:
                assert_live()
                if call(action, request) != receipt:
                    raise ActivationError("Shared worker preflight changed")
                for i, binding in previous.items():
                    _require_managed_core_peer_ready(
                        cores[i],
                        binding,
                        binding.build_wiring(
                            log_level=candidates[i].settings.log_level,
                            peer_validator=job.contains_pid,
                        ),
                    )
                assert_live()
                first = False
            return current

        if operation != "restart":
            capture()
            if inputs() != initial:
                raise ActivationError("Shared observation changed")
            changed = receipt["owner_change_required"] or any(
                owned_core_revision(candidates[i], old_generation) != core_gates[i].revision
                for i in ids
            )
            return {
                "component": "bridge",
                "instance_id": bridge_id,
                "cores": list(ids),
                "configuration_state": "pending" if changed else "applied",
                "configuration_changed": changed,
                "owner_restarted": False,
                "effective_revision": owner_gate.revision,
                "core_revisions": {i: core_gates[i].revision for i in ids},
            }

        def stop_core(i):
            try:
                # All attached Cores have already been fenced. Pause the
                # complete affected ingress set before stopping any of them.
                connectors.pause()
            finally:
                _stop_verified(cores[i], scheduler)
            if not _core_offline(cores[i], scheduler):
                raise ActivationError("Shared Core stop is unverified")
            old = old_core_ids[i]
            if old is not None and process_identity(old.pid) == old:
                raise ActivationError("previous Shared Core remains alive")

        def stop_owner():
            nonlocal drained
            if not drained:
                scheduler.stop(bridge)
                job.drain()
                native.close()
                drained = True
            else:
                scheduler.stop(bridge)
            if not _registered_disabled(bridge, scheduler):
                raise ActivationError("Shared owner stop is unverified")
            require_job_absent(job_name)
            if process_identity(old_owner_id.pid) == old_owner_id:
                raise ActivationError("previous Shared owner remains alive")

        def publish(value, transaction):
            connectors.require_stopped()
            if (
                not drained
                or not _registered_disabled(bridge, scheduler)
                or any(not _core_offline(c, scheduler) for c in cores.values())
                or inputs() != value
            ):
                raise ActivationError("Shared native stop proof differs")
            require_job_absent(job_name)
            result = call(
                "publish",
                {
                    "request": request,
                    "receipt": receipt,
                    "transaction": transaction,
                    "core_revisions": revisions,
                },
            )
            if result != {"generation": generation, "cores": list(ids)}:
                raise ActivationError("Shared publication differs")
            require_job_absent(job_name)
            _assert_instance_isolation(bridge)
            assert_legacy_writable_roots_disjoint(bridge)
            for i in ids:
                b = load_native_core_bridge_binding(cores[i], list(candidates[i].workdirs))
                if (
                    b.managed_generation != generation
                    or b.key_id != previous[i].key_id
                    or b.secret != previous[i].secret
                    or b.job_name != job_name
                    or [a for a, _ in b.policy_revisions] != receipt["cores"][i]
                ):
                    raise ActivationError("Shared published binding differs")
                next_bindings[i] = b

        def start_owner():
            nonlocal new_owner
            scheduler.start(bridge)
            new_owner = readiness._current_identity(bridge)

        def verify_owner(revision):
            if (
                revision != owner_revision
                or new_owner is None
                or new_owner == old_owner_id
                or readiness._current_identity(bridge) != new_owner
                or scheduler.status(bridge).get("readiness") != "owner_alive"
            ):
                return False
            for i, binding in next_bindings.items():
                if (
                    load_native_core_bridge_binding(cores[i], list(candidates[i].workdirs))
                    != binding
                ):
                    return False
                _require_managed_core_peer_ready(
                    cores[i],
                    binding,
                    binding.build_wiring(log_level=candidates[i].settings.log_level),
                )
            return readiness._current_identity(bridge) == new_owner

        def start_core(i):
            scheduler.start(cores[i])
            new_cores[i] = readiness._current_identity(cores[i])

        def verify_core(i, revision):
            core, candidate = cores[i], candidates[i]
            observed = capture_managed_shared(core, allow_coordinated=True)
            return (
                revision == revisions[i]
                and new_cores[i] is not None
                and new_cores[i] != old_core_ids[i]
                and readiness._current_identity(core) == new_cores[i]
                and readiness.effective_policy_revision(core) == revision
                and observed[:3] == (candidate, auth[i], next_bindings[i])
                and observed[3] == bridge
                and verify_owned_core(
                    core.settings["port"],
                    auth[i]["SERVERFS_HTTP_API_KEY"],
                    candidate.workdirs,
                    probe_token=read_shared_probe_token(directory, sid=sid)[1],
                )
            )

        apply_shared_activation(
            homes,
            directory,
            sid=sid,
            capture=capture,
            revisions_of=lambda _: (revisions, owner_revision),
            stop_core=stop_core,
            stop_owner=stop_owner,
            publish=publish,
            start_owner=start_owner,
            verify_owner=verify_owner,
            start_core=start_core,
            verify_core=verify_core,
            after_commit=connectors.resume,
        )

    changed = inputs() != initial
    for i in ids:
        observed = capture_managed_shared(cores[i])
        if observed[:3] != (candidates[i], auth[i], next_bindings[i]):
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
