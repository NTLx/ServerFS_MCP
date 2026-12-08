"""Local Scheduler coordination for the experimental managed file-only Core.

The existing Scheduler registration and kernel ownership checks remain the
only native lifecycle authority. The activation journal controls admission
to the exact approved policy, not task identity or external resources.
"""

from __future__ import annotations

import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from serverfs_mcp.managed_activation import (
    ActivationError,
    apply_activation,
    hold_activation,
    read_shared_probe_token,
)
from serverfs_mcp.managed_http_probe import verify_file_core, verify_owned_core
from serverfs_mcp.managed_policy_input import file_core_revision, owned_core_revision
from serverfs_mcp.windows_component_task import NAMESPACE
from serverfs_mcp.windows_process import process_identity

from . import readiness, storage
from .isolation import assert_connector_isolation, assert_core_isolation
from .runtime import (
    RuntimeErrorV25,
    _connector_command,
    _core_configuration,
    _managed_core_candidate,
    _require_managed_core_peer_ready,
    capture_managed_owned,
    capture_managed_owned_update,
    capture_managed_shared,
)
from .spec import Manifest
from .tasks import Scheduler, TaskError


def _directory(manifest: Manifest) -> Path:
    return storage.home("core", manifest.instance_id)


def _stop_verified(manifest: Manifest, scheduler: Scheduler) -> None:
    previous = readiness._current_identity(manifest)
    stopped = scheduler.stop(manifest)
    if stopped.get("enabled") is not False or stopped.get("running") is not False:
        raise ActivationError("managed Core stop is unverified")
    if previous is not None and process_identity(previous.pid) == previous:
        raise ActivationError("old Core process remains alive")
    from serverfs_mcp.windows_core_listener import _windows_ipv4_tcp_listeners

    if any(row.port == manifest.settings["port"] for row in _windows_ipv4_tcp_listeners()):
        raise ActivationError("Core listener has not been released")


def stop_managed_core(manifest: Manifest, scheduler: Scheduler) -> dict:
    with hold_activation(_directory(manifest), sid=manifest.sid):
        if storage.load("core", manifest.instance_id) != manifest:
            raise ActivationError("installed Core identity changed")
        _stop_verified(manifest, scheduler)
        return scheduler.status(manifest)


def _registered_disabled(manifest: Manifest, scheduler: Scheduler) -> bool:
    status = scheduler.status(manifest)
    return (
        status.get("registered") is True
        and status.get("enabled") is False
        and status.get("running") is False
        and readiness._current_identity(manifest) is None
    )


class _ConnectorGuard:
    """Pause only this Core's ingress while its native listener is unavailable."""

    def __init__(self, cores, candidates, scheduler):
        self.cores = cores
        self.candidates = candidates
        self.scheduler = scheduler
        self.connectors = self._inventory()
        self.active = {}
        self.inactive = {}
        self.paused = {}
        for manifest in self.connectors:
            status = scheduler.status(manifest)
            identity = readiness._current_identity(manifest)
            if status.get("registered") is False:
                if status.get("enabled") or status.get("running") or identity is not None:
                    raise ActivationError("unregistered Connector remains live")
                if scheduler._task_xml(manifest, missing_ok=True) is not None:
                    raise ActivationError("Connector registration state differs")
                self.inactive[manifest.task_name()] = (manifest, status, None)
                continue
            if status.get("registered") is not True:
                raise ActivationError("Connector registration is unverified")
            definition = self._task_definition(manifest)
            if status.get("enabled"):
                if (
                    not status.get("running")
                    or status.get("readiness") != "owner_alive"
                    or identity is None
                ):
                    raise ActivationError("enabled Connector is unverified")
                self.active[manifest.task_name()] = (manifest, identity, definition)
            elif status.get("running") or identity is not None:
                raise ActivationError("disabled Connector remains live")
            else:
                self.inactive[manifest.task_name()] = (manifest, status, definition)

    def _task_definition(self, manifest: Manifest) -> bytes:
        """Compare the immutable task definition separately from its Enabled state."""
        try:
            root = ET.fromstring(self.scheduler._task_xml(manifest))
            settings = root.findall(f"{{{NAMESPACE}}}Settings")
            if len(settings) != 1:
                raise ValueError
            enabled = settings[0].findall(f"{{{NAMESPACE}}}Enabled")
            if len(enabled) > 1:
                raise ValueError
            for node in enabled:
                settings[0].remove(node)
            return ET.tostring(root, encoding="utf-8")
        except (ET.ParseError, TypeError, ValueError):
            raise ActivationError("Connector task definition is unverified") from None

    def _inventory(self):
        peers = tuple(
            m
            for component in ("cloudflare", "openai")
            for m in storage.component_inventory(component)
        )
        related = tuple(m for m in peers if m.instance_id in self.cores)
        for manifest in related:
            core = self.cores[manifest.instance_id]
            if (
                manifest.sid != core.sid
                or manifest.settings["port"] != core.settings["port"]
                or manifest.settings["hostname"] != core.settings["hostname"]
            ):
                raise ActivationError("Connector origin differs")
            assert_connector_isolation(manifest, peers)
            _connector_command(
                manifest, [wd.root for wd in self.candidates[manifest.instance_id].workdirs]
            )
        return related

    def _assert_paused(self, manifest: Manifest, definition: bytes) -> None:
        status = self.scheduler.status(manifest)
        if (
            status.get("registered") is not True
            or status.get("enabled") is not False
            or status.get("running") is not False
            or status.get("readiness") != "offline"
            or readiness._current_identity(manifest) is not None
            or self._task_definition(manifest) != definition
        ):
            raise ActivationError("paused Connector is unverified")

    def check_inputs(self):
        if self._inventory() != self.connectors:
            raise ActivationError("Connector inventory changed")
        for manifest, status, definition in self.inactive.values():
            observed = self.scheduler._task_xml(manifest, missing_ok=True)
            if (
                self.scheduler.status(manifest) != status
                or readiness._current_identity(manifest) is not None
                or (definition is None and observed is not None)
                or (definition is not None and self._task_definition(manifest) != definition)
            ):
                raise ActivationError("inactive Connector changed")
        for manifest, _identity, definition in self.paused.values():
            self._assert_paused(manifest, definition)

    def check_live(self):
        self.check_inputs()
        for manifest, identity, definition in self.active.values():
            status = self.scheduler.status(manifest)
            current_identity = readiness._current_identity(manifest)
            definition_matches = self._task_definition(manifest) == definition
            valid = (
                status.get("enabled")
                and status.get("running")
                and status.get("readiness") == "owner_alive"
                and current_identity == identity
                and definition_matches
            )
            if not valid:
                if os.environ.get("SERVERFS_V0280_DIAGNOSTICS") == "1":
                    print(
                        "SERVERFS_CONNECTOR_CHANGED",
                        manifest.component,
                        manifest.instance_id,
                        {
                            "enabled": status.get("enabled"),
                            "running": status.get("running"),
                            "readiness": status.get("readiness"),
                            "identity_same": current_identity == identity,
                            "task_definition_same": definition_matches,
                        },
                        file=sys.stderr,
                        flush=True,
                    )
                raise ActivationError("active Connector changed")

    def pause(self):
        """Stop only active Connector tasks before the Core listener is stopped."""
        self.check_live()
        for name, (manifest, identity, definition) in list(self.active.items()):
            try:
                self.scheduler.stop(manifest)
                self.paused[name] = (manifest, identity, definition)
                del self.active[name]
                self._assert_paused(manifest, definition)
            except Exception:
                status = self.scheduler.status(manifest)
                if (
                    status.get("registered") is True
                    and status.get("enabled") is False
                    and status.get("running") is False
                    and readiness._current_identity(manifest) is None
                ):
                    self.paused[name] = (manifest, identity, definition)
                    self.active.pop(name, None)
                try:
                    self.resume()
                except Exception:
                    raise ActivationError("Connector pause recovery is unverified") from None
                raise ActivationError("Connector pause failed") from None
        self.check_live()

    def require_stopped(self):
        """Prove every originally active Connector is paused before publication."""
        self.check_inputs()
        if self.active:
            raise ActivationError("active Connector remains before publication")

    def resume(self):
        """Restart previously active ingress without replacing its task or credentials."""
        self.check_inputs()
        started = []
        for name, (manifest, previous_identity, definition) in list(self.paused.items()):
            try:
                self.scheduler.start(manifest)
                status = self.scheduler.status(manifest)
                identity = readiness._current_identity(manifest)
                if (
                    status.get("enabled") is not True
                    or status.get("running") is not True
                    or status.get("readiness") != "owner_alive"
                    or identity is None
                    or identity == previous_identity
                    or self._task_definition(manifest) != definition
                ):
                    raise ActivationError("resumed Connector is unverified")
            except Exception:
                try:
                    status = self.scheduler.status(manifest)
                    if (
                        status.get("enabled")
                        or status.get("running")
                        or readiness._current_identity(manifest) is not None
                    ):
                        self.scheduler.stop(manifest)
                    self._assert_paused(manifest, definition)
                    for started_name in reversed(started):
                        started_manifest, old_identity, started_definition = self.active.pop(
                            started_name
                        )
                        self.scheduler.stop(started_manifest)
                        self._assert_paused(started_manifest, started_definition)
                        self.paused[started_name] = (
                            started_manifest,
                            old_identity,
                            started_definition,
                        )
                except Exception:
                    raise ActivationError("Connector resume recovery is unverified") from None
                raise ActivationError("Connector resume failed") from None
            self.active[name] = (manifest, identity, definition)
            del self.paused[name]
            started.append(name)
        self.check_live()


def _core_offline(core: Manifest, scheduler: Scheduler) -> bool:
    from serverfs_mcp.windows_core_listener import _windows_ipv4_tcp_listeners

    return _registered_disabled(core, scheduler) and not any(
        row.port == core.settings["port"] for row in _windows_ipv4_tcp_listeners()
    )


def _capture_owner_stop_attachment(core: Manifest, *, phase: str = "applied"):
    """Authenticate the installed old owner even after administrator TOML edits."""
    from .core_bridge_binding import load_verified_previous_owned_binding

    try:
        candidate, auth, binding, bridge, gate = capture_managed_owned(
            core, phase=phase, nonexecuting=True
        )
        receipt = None
    except RuntimeErrorV25:
        candidate, auth, receipt, bridge, gate = capture_managed_owned_update(core)
        if gate.phase != phase:
            raise ActivationError("owner stop activation phase differs") from None
        binding = load_verified_previous_owned_binding(core, bridge, receipt)
        if (
            capture_managed_owned_update(core) != (candidate, auth, receipt, bridge, gate)
            or load_verified_previous_owned_binding(core, bridge, receipt) != binding
        ):
            raise ActivationError("owner stop preflight changed") from None
    return candidate, auth, binding, bridge, receipt, gate


def stop_managed_owner(bridge: Manifest, scheduler: Scheduler) -> dict:
    """Fence the exact running Owner and prove its held Job has drained.

    This slice supports installations whose method ceiling cannot execute
    tasks or repository operations. Never substitute absence of a Job name
    for proof that a previously running Job exited.
    """
    import secrets

    from serverfs_mcp.managed_activation import ActivationRecord, read_record

    from .bridge_peer_job import capture_owner_job, require_job_absent
    from .bridge_resources import WindowsBridgeResources

    instance = bridge.instance_id
    core = storage.load("core", instance)
    directory = storage.home("bridge", instance) / "state"
    job_name = WindowsBridgeResources(bridge.sid, instance).job_name
    with hold_activation(_directory(core), sid=core.sid):
        with hold_activation(directory, sid=bridge.sid) as write:
            if storage.load("core", instance) != core or storage.load("bridge", instance) != bridge:
                raise ActivationError("installed owner identity changed")
            if not _core_offline(core, scheduler):
                raise ActivationError("stop the dependent Core before stopping its owner")
            record = read_record(directory, sid=bridge.sid)
            if record.phase == "stopped":
                _capture_owner_stop_attachment(core, phase="stopped")
                require_job_absent(job_name)
                if not _registered_disabled(bridge, scheduler):
                    raise ActivationError("verified stopped owner changed")
                return {**scheduler.status(bridge), "activation_phase": "stopped"}
            attachment = _capture_owner_stop_attachment(core)
            policy, _, binding, installed_bridge, _, gate = attachment
            if installed_bridge != bridge or gate != record or binding.job_name != job_name:
                raise ActivationError("installed owner attachment differs")
            status = scheduler.status(bridge)
            identity = readiness._current_identity(bridge)
            if (
                status.get("running") is not True
                or status.get("readiness") != "owner_alive"
                or identity is None
            ):
                raise ActivationError("live owner process is unverified")
            transaction = secrets.token_hex(16)
            if transaction == record.transaction or transaction == binding.managed_generation:
                raise ActivationError("owner stop transaction collision")
            fenced = False
            try:
                with capture_owner_job(job_name) as job:
                    wiring = binding.build_wiring(
                        log_level=policy.settings.log_level, peer_validator=job.contains_pid
                    )
                    _require_managed_core_peer_ready(core, binding, wiring)
                    if (
                        readiness._current_identity(bridge) != identity
                        or _capture_owner_stop_attachment(core) != attachment
                        or not _core_offline(core, scheduler)
                    ):
                        raise ActivationError("owner changed before stop")
                    write(ActivationRecord("blocked", record.revision, transaction))
                    fenced = True
                    # The held handle preserves the original object even if
                    # the supervisor exits; don't reopen by name to drain.
                    scheduler.stop(bridge)
                    job.drain()
                    if (
                        not _registered_disabled(bridge, scheduler)
                        or process_identity(identity.pid) == identity
                    ):
                        raise ActivationError("old owner supervisor remains live")
                require_job_absent(job_name)
                if not _core_offline(core, scheduler):
                    raise ActivationError("dependent Core changed during stop")
                write(ActivationRecord("stopped", record.revision, transaction))
                observed = _capture_owner_stop_attachment(core, phase="stopped")
                if observed[:-1] != attachment[:-1]:
                    raise ActivationError("owner policy changed during stop")
                return {**scheduler.status(bridge), "activation_phase": "stopped"}
            except Exception:
                if not fenced:
                    raise
                try:
                    write(ActivationRecord("failed", record.revision, transaction))
                except Exception:  # noqa: BLE001 - report uncertain fence
                    raise ActivationError("owner stop failed; recovery fence unverified") from None
                raise ActivationError("owner stop failed; recovery required") from None


def activate_staged_owner(bridge: Manifest, scheduler: Scheduler) -> dict:
    """First admission of a newly staged owner; never adopt an old running Job.

    Both native tasks must be registered and disabled. Core activation is
    separate: no Core process is started by this operation. Failures leave
    a durable failed fence and require explicit recovery.
    """
    from serverfs_mcp.managed_activation import ActivationRecord, read_record

    from .bridge_peer_job import require_job_absent
    from .bridge_resources import WindowsBridgeResources
    from .cli import _assert_instance_isolation
    from .legacy_bridge_ownership import assert_legacy_writable_roots_disjoint

    instance = bridge.instance_id
    core = storage.load("core", instance)
    directory = storage.home("bridge", instance) / "state"

    def capture(phase, *, nonexecuting=False):
        if storage.load("core", instance) != core or storage.load("bridge", instance) != bridge:
            raise ActivationError("installed owner identity changed")
        result = (
            capture_managed_owned(core, phase=phase, nonexecuting=True)
            if nonexecuting
            else capture_managed_owned(core, phase=phase)
        )
        if result[3] != bridge:
            raise ActivationError("installed owner attachment differs")
        _assert_instance_isolation(core)
        _assert_instance_isolation(bridge)
        assert_legacy_writable_roots_disjoint(bridge)
        return result

    def offline(manifest):
        return _registered_disabled(manifest, scheduler)

    def core_offline():
        return _core_offline(core, scheduler)

    with hold_activation(_directory(core), sid=core.sid):
        with hold_activation(directory, sid=bridge.sid) as write:
            record = read_record(directory, sid=bridge.sid)
            if record.phase == "applied":
                # Start on a verified live generation is idempotent.
                # An offline previously activated owner needs a different
                # recovery/transition proof, not initial activation.
                candidate, _, binding, _, _ = capture("applied")
                status = scheduler.status(bridge)
                identity = readiness._current_identity(bridge)
                if (
                    status.get("running") is not True
                    or status.get("readiness") != "owner_alive"
                    or identity is None
                ):
                    raise ActivationError("previously activated owner requires recovery")
                _require_managed_core_peer_ready(
                    core, binding, binding.build_wiring(log_level=candidate.settings.log_level)
                )
                if readiness._current_identity(bridge) != identity:
                    raise ActivationError("managed owner process changed")
                return status
            resuming = record.phase == "stopped"
            candidate = capture("stopped", nonexecuting=True) if resuming else capture("blocked")
            if candidate[-1] != record or not core_offline() or not offline(bridge):
                raise ActivationError("managed pair must be registered and disabled")
            generation = candidate[2].managed_generation
            if not resuming and record.transaction != generation:
                raise ActivationError("owner initial activation identity differs")
            job_name = WindowsBridgeResources(bridge.sid, instance).job_name
            require_job_absent(job_name)
            try:
                if resuming:
                    write(ActivationRecord("blocked", record.revision, record.transaction))
                # Initial journal is already durably blocked. Admission holds
                # the native lease until the signed Job-backed ready proof.
                write(ActivationRecord("authorized", record.revision, record.transaction))
                scheduler.start(bridge)
                status = scheduler.status(bridge)
                identity = readiness._current_identity(bridge)
                if (
                    status.get("running") is not True
                    or status.get("readiness") != "owner_alive"
                    or identity is None
                    or not core_offline()
                ):
                    raise ActivationError("initial owner readiness is unverified")
                policy, _, binding, _, _ = candidate
                _require_managed_core_peer_ready(
                    core, binding, binding.build_wiring(log_level=policy.settings.log_level)
                )
                observed = capture("authorized", nonexecuting=resuming)
                if (
                    observed[:-1] != candidate[:-1]
                    or observed[-1]
                    != ActivationRecord("authorized", record.revision, record.transaction)
                    or readiness._current_identity(bridge) != identity
                    or not core_offline()
                ):
                    raise ActivationError("initial owner attachment changed")
                write(ActivationRecord("applied", record.revision, record.transaction))
            except Exception:
                fenced = stopped = False
                try:
                    write(ActivationRecord("failed", record.revision, record.transaction))
                    fenced = True
                except Exception:  # noqa: BLE001 - preserve failure evidence
                    pass
                try:
                    scheduler.stop(bridge)
                    stopped = offline(bridge)
                except Exception:  # noqa: BLE001 - no PID/name based termination
                    pass
                if not fenced or not stopped:
                    raise ActivationError(
                        "initial owner activation recovery is unverified"
                    ) from None
                # Scheduler stop is not external provider or old Job drain
                # evidence. Never retry this transaction automatically.
                raise ActivationError(
                    "initial owner activation failed; recovery required"
                ) from None
            return {
                **status,
                "activation_phase": "applied",
                "core_started": False,
            }


def activate_staged_shared_owner(bridge: Manifest, scheduler: Scheduler) -> dict:
    """Admit one fresh Shared owner and its complete disabled Core inventory.

    Internal create-only admission; not an update, recovery or retirement API.
    All attached Core locks precede the owner lock in stable ID order.
    """
    import json
    import os
    import subprocess
    from contextlib import ExitStack

    from serverfs_mcp.managed_activation import ActivationRecord, read_record

    from .bridge_peer_job import require_job_absent
    from .bridge_resources import WindowsBridgeResources
    from .bridge_v2_owner import load_native_bridge_plan
    from .cli import _assert_instance_isolation
    from .core_bridge_binding import load_native_core_bridge_binding
    from .legacy_bridge_ownership import assert_legacy_writable_roots_disjoint
    from .runtime import _ENV

    instance = bridge.instance_id
    root = storage.home("bridge", instance)
    directory = root / "state"
    worker = storage.root(instance) / "envs/agent-bridge/Scripts/python.exe"
    if (
        bridge.component != "bridge"
        or storage.load("bridge", instance) != bridge
        or Path(bridge.settings["bridge_python"]) != worker
    ):
        raise ActivationError("Shared owner installation differs")
    storage.check_private(worker, directory=False, sid=bridge.sid)
    # The independently installed Bridge interpreter verifies the private
    # installation ledger and reports only the nonsecret topology.
    code = """
import json, sys
from pathlib import Path
from serverfs_agent_bridge.managed_shared_owner_state import read_shared_owner_state
state = read_shared_owner_state(Path(sys.argv[1]), bridge_id=sys.argv[2])
assert all(a.aliases for a in state.prepared_attachments)
print(json.dumps({"generation": state.prepared_generation,
                  "cores": [g.core_id for g in state.credentials]}))
"""

    def inventory():
        try:
            result = subprocess.run(
                [str(worker), "-I", "-B", "-c", code, str(root), instance],
                capture_output=True,
                text=True,
                timeout=25,
                check=False,
                cwd=root,
                env={k: v for k, v in os.environ.items() if k.upper() in _ENV},
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if result.returncode or not 0 < len(result.stdout) <= 4096:
                raise ValueError
            receipt = json.loads(result.stdout)
            if set(receipt) != {"generation", "cores"}:
                raise ValueError
            cores = tuple(
                sorted(
                    (
                        m
                        for m in storage.core_inventory()
                        if m.settings.get("policy_mode") == "managed-shared"
                        and m.settings.get("bridge_id") == instance
                    ),
                    key=lambda m: m.instance_id,
                )
            )
            if (
                [m.instance_id for m in cores] != receipt["cores"]
                or not cores
                or any(m.sid != bridge.sid for m in cores)
            ):
                raise ValueError
            return receipt["generation"], cores
        except Exception:  # noqa: BLE001 - redact private owner inventory
            raise ActivationError("Shared owner inventory is unverified") from None

    generation, cores = inventory()
    plan = load_native_bridge_plan(bridge)
    if plan.managed_generation != generation:
        raise ActivationError("Shared owner generation differs")
    job = WindowsBridgeResources(bridge.sid, instance).job_name

    def require_offline():
        if (
            inventory() != (generation, cores)
            or storage.load("bridge", instance) != bridge
            or any(not _core_offline(core, scheduler) for core in cores)
        ):
            raise ActivationError("Shared Core inventory is not disabled")

    with ExitStack() as stack:
        for core in cores:
            stack.enter_context(hold_activation(_directory(core), sid=core.sid))
        write = stack.enter_context(hold_activation(directory, sid=bridge.sid))
        record = read_record(directory, sid=bridge.sid)
        if (
            record.phase != "blocked"
            or record.transaction != generation
            or not _registered_disabled(bridge, scheduler)
        ):
            raise ActivationError("fresh blocked Shared owner required")
        require_offline()
        require_job_absent(job)
        attachments = tuple(
            capture_managed_shared(core, allow_blocked=True, verify_live=False) for core in cores
        )
        if any(item[3] != bridge or item[4] != record for item in attachments):
            raise ActivationError("Shared attachment inventory differs")
        for core in cores:
            _assert_instance_isolation(core)
        _assert_instance_isolation(bridge)
        assert_legacy_writable_roots_disjoint(bridge)
        try:
            write(ActivationRecord("authorized", record.revision, generation))
            scheduler.start(bridge)
            identity = readiness._current_identity(bridge)
            status = scheduler.status(bridge)
            if (
                identity is None
                or status.get("running") is not True
                or status.get("readiness") != "owner_alive"
            ):
                raise ActivationError("Shared owner readiness is unverified")
            require_offline()
            for core, (candidate, auth, binding, _, _) in zip(cores, attachments, strict=True):
                _require_managed_core_peer_ready(
                    core, binding, binding.build_wiring(log_level=candidate.settings.log_level)
                )
                if (
                    _managed_core_candidate(core, owned_binding=True) != candidate
                    or _core_configuration(core, candidate=candidate)[1] != auth
                    or load_native_core_bridge_binding(core, list(candidate.workdirs)) != binding
                ):
                    raise ActivationError("Shared Core attachment changed")
            if (
                readiness._current_identity(bridge) != identity
                or load_native_bridge_plan(bridge) != plan
                or read_record(directory, sid=bridge.sid)
                != ActivationRecord("authorized", record.revision, generation)
            ):
                raise ActivationError("Shared owner admission changed")
            require_offline()
            write(ActivationRecord("applied", record.revision, generation))
            for core, prior in zip(cores, attachments, strict=True):
                if capture_managed_shared(core)[:-1] != prior[:-1]:
                    raise ActivationError("Shared attachment changed at commit")
        except Exception:
            fenced = stopped = False
            try:
                write(ActivationRecord("failed", record.revision, generation))
                fenced = True
            except Exception:  # noqa: BLE001
                pass
            try:
                scheduler.stop(bridge)
                require_job_absent(job)
                stopped = _registered_disabled(bridge, scheduler)
            except Exception:  # noqa: BLE001
                pass
            if not fenced or not stopped:
                raise ActivationError("Shared initial activation recovery is unverified") from None
            raise ActivationError("Shared initial activation failed; recovery required") from None
        return {**status, "activation_phase": "applied", "core_started": False}


class _OwnerUpdateRequired(Exception):
    """Only the first read-only capture may select coordinated restart."""


def restart_managed_pair(core: Manifest, scheduler: Scheduler) -> dict:
    """Narrow an installed nonexecuting owner and restart both native tasks.

    All authority changes occur under the same pair of lifecycle locks.
    The exact original Job is authenticated before fencing, not recovered
    by a later name lookup. The worker receives only the verified policy
    and receipt; it cannot authorize or start either component.
    """
    import hashlib
    import secrets

    from serverfs_mcp.managed_activation import ActivationRecord, read_record

    from .bridge_peer_job import capture_owner_job, require_job_absent
    from .cli import _assert_instance_isolation
    from .core_bridge_binding import load_verified_previous_owned_binding
    from .legacy_bridge_ownership import assert_legacy_writable_roots_disjoint
    from .runtime import managed_owner_publication_payload, publish_managed_owner_update

    instance = core.instance_id
    bridge = storage.load("bridge", instance)
    directory = _directory(core)
    owner_directory = storage.home("bridge", instance) / "state"

    def capture():
        if storage.load("core", instance) != core or storage.load("bridge", instance) != bridge:
            raise ActivationError("installed managed pair identity changed")
        candidate, auth, receipt, installed_bridge, gate = capture_managed_owned_update(core)
        if installed_bridge != bridge or gate.phase != "applied":
            raise ActivationError("installed owner is not applied")
        if not receipt["aliases"] or not auth.get("SERVERFS_HTTP_API_KEY"):
            raise ActivationError("managed pair requires nonempty scope and local authentication")
        _assert_instance_isolation(core)
        _assert_instance_isolation(bridge)
        assert_legacy_writable_roots_disjoint(bridge)
        binding = load_verified_previous_owned_binding(core, bridge, receipt)
        return candidate, auth, receipt, binding, gate

    with (
        hold_activation(directory, sid=core.sid) as write_core,
        hold_activation(owner_directory, sid=bridge.sid) as write_owner,
    ):
        initial = capture()
        candidate, auth, receipt, previous_binding, previous_gate = initial
        connectors = _ConnectorGuard({instance: core}, {instance: candidate}, scheduler)
        connectors.check_live()
        core_gate = read_record(directory, sid=core.sid)
        core_status, owner_status = scheduler.status(core), scheduler.status(bridge)
        core_identity = readiness._current_identity(core)
        owner_identity = readiness._current_identity(bridge)
        if (
            core_gate.phase != "applied"
            or core_status.get("running") is not True
            or core_status.get("readiness") != "verified"
            or core_identity is None
            or readiness.effective_policy_revision(core) != core_gate.revision
            or owner_status.get("running") is not True
            or owner_status.get("readiness") != "owner_alive"
            or owner_identity is None
        ):
            raise ActivationError("live managed pair identity is unverified")
        generation = receipt["generation"]
        transaction = secrets.token_hex(16)
        if transaction in {core_gate.transaction, previous_gate.transaction, generation}:
            raise ActivationError("managed pair transaction collision")
        core_revision = owned_core_revision(candidate, generation)
        owner_revision = hashlib.sha256(
            b"serverfs-owner-generation-v1\0" + bytes.fromhex(generation)
        ).hexdigest()
        payload = managed_owner_publication_payload(
            candidate, receipt, transaction=transaction, core_revision=core_revision
        )
        job_name = previous_binding.job_name
        fenced = False
        drained = False

        def require_stopped():
            connectors.check_live()
            if not drained or not _core_offline(core, scheduler):
                raise ActivationError("managed pair stop is unverified")
            if (
                not _registered_disabled(bridge, scheduler)
                or process_identity(owner_identity.pid) == owner_identity
                or process_identity(core_identity.pid) == core_identity
            ):
                raise ActivationError("previous managed pair remains live")
            require_job_absent(job_name)

        try:
            with capture_owner_job(job_name) as job:
                _require_managed_core_peer_ready(
                    core,
                    previous_binding,
                    previous_binding.build_wiring(
                        log_level=candidate.settings.log_level, peer_validator=job.contains_pid
                    ),
                )
                if (
                    capture() != initial
                    or read_record(directory, sid=core.sid) != core_gate
                    or readiness._current_identity(core) != core_identity
                    or readiness._current_identity(bridge) != owner_identity
                    or readiness.effective_policy_revision(core) != core_gate.revision
                ):
                    raise ActivationError("managed pair changed before stop")
                connectors.check_live()
                connectors.pause()
                # Mark the attempted fence before the write: write-through
                # replacement can succeed even when subsequent readback fails.
                fenced = True
                write_core(ActivationRecord("blocked", core_revision, transaction))
                _stop_verified(core, scheduler)
                connectors.check_live()
                if (
                    not _core_offline(core, scheduler)
                    or capture() != initial
                    or readiness._current_identity(bridge) != owner_identity
                ):
                    raise ActivationError("managed pair changed during Core stop")
                write_owner(ActivationRecord("blocked", owner_revision, transaction))
                scheduler.stop(bridge)
                job.drain()
            drained = True
            require_stopped()
            publish_managed_owner_update(
                core,
                bridge,
                receipt,
                payload=payload,
                transaction=transaction,
                core_revision=core_revision,
                require_stopped=require_stopped,
            )
            require_stopped()
            write_owner(ActivationRecord("authorized", owner_revision, transaction))
            observed = capture_managed_owned(core, phase="authorized", nonexecuting=True)
            next_binding = observed[2]
            if (
                observed[:2] != (candidate, auth)
                or observed[3] != bridge
                or observed[4] != ActivationRecord("authorized", owner_revision, transaction)
                or next_binding.managed_generation != generation
                or next_binding.key_id != previous_binding.key_id
                or next_binding.secret != previous_binding.secret
                or next_binding.job_name != job_name
                or [alias for alias, _ in next_binding.policy_revisions] != receipt["aliases"]
            ):
                raise ActivationError("published managed pair differs")
            _assert_instance_isolation(bridge)
            assert_legacy_writable_roots_disjoint(bridge)
            require_stopped()
            scheduler.start(bridge)
            new_owner = readiness._current_identity(bridge)
            if (
                scheduler.status(bridge).get("readiness") != "owner_alive"
                or new_owner is None
                or new_owner == owner_identity
                or not _core_offline(core, scheduler)
            ):
                raise ActivationError("new managed owner readiness is unverified")
            _require_managed_core_peer_ready(
                core,
                next_binding,
                next_binding.build_wiring(log_level=candidate.settings.log_level),
            )
            if (
                capture_managed_owned(core, phase="authorized", nonexecuting=True) != observed
                or readiness._current_identity(bridge) != new_owner
            ):
                raise ActivationError("new managed owner changed")
            write_owner(ActivationRecord("applied", owner_revision, transaction))
            applied = capture_managed_owned(core, nonexecuting=True)
            if applied[:-1] != observed[:-1]:
                raise ActivationError("new managed owner changed after admission")
            write_core(ActivationRecord("authorized", core_revision, transaction))
            scheduler.start(core)
            new_core = readiness._current_identity(core)
            if (
                scheduler.status(core).get("readiness") != "verified"
                or new_core is None
                or new_core == core_identity
                or readiness.effective_policy_revision(core) != core_revision
                or not verify_owned_core(
                    core.settings["port"], auth["SERVERFS_HTTP_API_KEY"], candidate.workdirs
                )
                or capture_managed_owned(core, nonexecuting=True) != applied
                or readiness._current_identity(bridge) != new_owner
                or readiness._current_identity(core) != new_core
                or readiness.effective_policy_revision(core) != core_revision
            ):
                raise ActivationError("new managed Core readiness is unverified")
            connectors.check_live()
            write_core(ActivationRecord("applied", core_revision, transaction))
        except Exception:
            if not fenced:
                raise
            # Never restore permissive old grants. Fence Core and Owner on a
            # partial publication; leave unrelated Connector processes untouched.
            safe = True
            for write, revision in ((write_core, core_revision), (write_owner, owner_revision)):
                try:
                    write(ActivationRecord("failed", revision, transaction))
                except Exception:  # noqa: BLE001
                    safe = False
            try:
                connectors.check_live()
            except (OSError, ValueError, RuntimeError, TaskError):
                safe = False
            for component in (core, bridge):
                try:
                    scheduler.stop(component)
                    if not _registered_disabled(component, scheduler):
                        safe = False
                except Exception:  # noqa: BLE001
                    safe = False
            # Even if cleanup succeeds, it is not a new native drain proof.
            if not safe:
                raise ActivationError("managed pair failed; recovery is unverified") from None
            raise ActivationError("managed pair failed; explicit recovery required") from None

        connectors.resume()
        connectors.check_live()
        try:
            changed = capture_managed_owned(core)[:-1] != applied[:-1]
        except Exception:  # noqa: BLE001
            changed = True
        return {
            "component": "core",
            "instance_id": instance,
            "effective_revision": core_revision,
            "configuration_state": "pending" if changed else "applied",
            "configuration_changed": changed,
            "owner_restarted": True,
        }


def activate_managed_core(manifest: Manifest, scheduler: Scheduler, *, start_only: bool) -> dict:
    try:
        return _activate_core_only(manifest, scheduler, start_only=start_only)
    except _OwnerUpdateRequired:
        return restart_managed_pair(manifest, scheduler)


def _activate_core_only(manifest: Manifest, scheduler: Scheduler, *, start_only: bool) -> dict:
    """Preflight, fence, stop, admit and verify a single native Core."""
    first = True
    published = None
    directory = _directory(manifest)
    owned = manifest.settings.get("policy_mode") == "managed-owned"
    shared = manifest.settings.get("policy_mode") == "managed-shared"
    if owned:
        owner_directory = storage.home("bridge", manifest.instance_id) / "state"
    elif shared:
        initial_shared = capture_managed_shared(manifest)
        owner_directory = storage.home("bridge", initial_shared[3].instance_id) / "state"
    else:
        owner_directory = None
    owner_identity = None
    connectors = None

    def capture():
        nonlocal first, owner_identity, connectors
        if storage.load("core", manifest.instance_id) != manifest:
            raise ActivationError("installed Core identity changed")
        if owned:
            try:
                attachment = capture_managed_owned(manifest)
            except RuntimeErrorV25:
                if first and not start_only:
                    raise _OwnerUpdateRequired from None
                raise
            candidate, auth, binding, bridge, gate = attachment
            status = scheduler.status(bridge)
            identity = readiness._current_identity(bridge)
            if (
                status.get("running") is not True
                or status.get("readiness") != "owner_alive"
                or identity is None
                or (owner_identity is not None and identity != owner_identity)
            ):
                raise ActivationError("managed owner process is unverified")
            owner_identity = identity
        elif shared:
            attachment = capture_managed_shared(manifest)
            candidate, auth, binding, bridge, gate = attachment
            status = scheduler.status(bridge)
            identity = readiness._current_identity(bridge)
            if (
                status.get("running") is not True
                or status.get("readiness") != "owner_alive"
                or identity is None
                or (owner_identity is not None and identity != owner_identity)
            ):
                raise ActivationError("managed Shared owner process is unverified")
            owner_identity = identity
        else:
            candidate = _managed_core_candidate(manifest)
            _, auth = _core_configuration(manifest, candidate=candidate)
            attachment = None
        if not auth.get("SERVERFS_HTTP_API_KEY"):
            raise ActivationError(
                "managed activation currently requires local bearer authentication"
            )
        assert_core_isolation(manifest, storage.core_inventory())
        if first:
            current = scheduler.status(manifest)
            if current.get("registered") is not True:
                raise ActivationError("managed Core task is not installed")
            if start_only and current.get("running"):
                raise ActivationError("managed Core already running; use restart")
            connectors = _ConnectorGuard(
                {manifest.instance_id: manifest}, {manifest.instance_id: candidate}, scheduler
            )
            connectors.check_live()
            first = False
        else:
            connectors.check_inputs()
        return candidate, auth, attachment

    def stop():
        connectors.pause()
        _stop_verified(manifest, scheduler)
        connectors.check_live()

    def publish(value):
        nonlocal published
        connectors.check_live()
        published = value

    def check_connectors():
        if connectors is None:
            raise ActivationError("Connector guard was not initialized")
        connectors.resume()
        connectors.check_live()

    def verify(revision: str) -> bool:
        assert published is not None
        candidate, auth, attachment = published
        before = scheduler.status(manifest)
        if before.get("running") is not True or before.get("readiness") != "verified":
            return False
        identity = readiness._current_identity(manifest)
        if identity is None or readiness.effective_policy_revision(manifest) != revision:
            return False
        expected = tuple(sorted((wd.alias, wd.access) for wd in candidate.workdirs))
        port, token = manifest.settings["port"], auth["SERVERFS_HTTP_API_KEY"]
        if owned or shared:
            binding, bridge = attachment[2:4]
            wiring = binding.build_wiring(log_level=candidate.settings.log_level)
            _require_managed_core_peer_ready(manifest, binding, wiring)
            current_attachment = (
                capture_managed_owned(manifest) if owned else capture_managed_shared(manifest)
            )
            if (
                not verify_owned_core(
                    port,
                    token,
                    candidate.workdirs,
                    **(
                        {"probe_token": read_shared_probe_token(directory, sid=manifest.sid)[1]}
                        if shared
                        else {}
                    ),
                )
                or current_attachment != attachment
                or readiness._current_identity(bridge) != owner_identity
                or scheduler.status(bridge).get("running") is not True
            ):
                return False
        elif not verify_file_core(port, token, expected):
            return False
        connectors.check_live()
        return (
            readiness._current_identity(manifest) == identity
            and readiness.effective_policy_revision(manifest) == revision
        )

    result = apply_activation(
        directory,
        sid=manifest.sid,
        capture=capture,
        revision_of=lambda value: (
            owned_core_revision(value[0], value[2][2].managed_generation)
            if owned or shared
            else file_core_revision(value[0])
        ),
        stop=stop,
        publish=publish,
        start=lambda: scheduler.start(manifest),
        verify=verify,
        unchanged_owner_directory=owner_directory,
        shared_probe=shared,
        after_commit=check_connectors,
    )
    return {
        "component": "core",
        "instance_id": manifest.instance_id,
        "effective_revision": result.revision,
        "configuration_state": "pending" if result.configuration_changed else "applied",
        "configuration_changed": result.configuration_changed,
    }
