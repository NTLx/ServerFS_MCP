"""One-time local conversion of an offline named file-only legacy Core.

Run from the upgraded installed Core interpreter. Preserve its Scheduler
registration, policy bytes, authentication and data; never start it here.
"""

from __future__ import annotations

import json
import os
import secrets
import sys
from pathlib import Path

from serverfs_mcp.managed_activation import (
    ActivationError,
    ActivationRecord,
    _write_through,
    hold_activation,
    read_record,
)
from serverfs_mcp.managed_policy_input import _capture_private_file, file_core_revision
from serverfs_mcp.native_config import load_native_config
from serverfs_mcp.windows_private_artifacts import protect_new_file

from . import storage
from .isolation import assert_connector_isolation, assert_core_isolation
from .managed_lifecycle import _core_offline, _registered_disabled
from .runtime import _connector_command, _core_configuration, _managed_core_candidate
from .spec import Manifest

_BACKUP = "service.v0270.json"


def _create(path, raw, sid):
    with path.open("xb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    protect_new_file(path, sid)


def migrate_file_only(manifest: Manifest, scheduler) -> dict:
    """Publish the managed manifest and a blocked journal, without restaging."""
    if (
        manifest.component != "core"
        or manifest.schema != 2
        or "policy_mode" in manifest.settings
        or manifest.instance_id == "default"
    ):
        raise ActivationError("migration requires a legacy named file-only Core")
    instance, sid = manifest.instance_id, manifest.sid
    root = storage.home("core", instance)
    interpreter = Path(manifest.pythonw).with_name("python.exe")
    if Path(sys.executable) != interpreter or not Path(__file__).resolve().is_relative_to(
        interpreter.parent.parent / "Lib/site-packages"
    ):
        raise ActivationError("migration requires the upgraded installed Core interpreter")
    storage.check_private(interpreter, directory=False, sid=sid)
    if Path(manifest.settings["config"]) != root / "serverfs.toml":
        raise ActivationError("legacy Core policy is not at its pinned private entry")
    for name in ("bridge-binding.json", "owner-installation.json"):
        if os.path.lexists(root / name):
            raise ActivationError("Bridge migration requires coordinated owner proof")
    new = Manifest.parse(
        {
            **manifest.to_dict(),
            "settings": {**manifest.settings, "policy_mode": "managed-file-only"},
        }
    )
    if new.task_name() != manifest.task_name() or new.task_argv() != manifest.task_argv():
        raise ActivationError("migration would change the native registration")

    def capture():
        if storage.load("core", instance) != manifest:
            raise ActivationError("legacy installation changed")
        snapshot = _capture_private_file(root, "service.json", sid=sid)
        if Manifest.parse(json.loads(snapshot.raw)) != manifest:
            raise ActivationError("legacy manifest differs")
        candidate = _managed_core_candidate(new)
        if (list(candidate.workdirs), candidate.settings) != load_native_config(
            root / "serverfs.toml"
        ):
            raise ActivationError("legacy and managed policy semantics differ")
        _, auth = _core_configuration(new, candidate=candidate)
        if not auth.get("SERVERFS_HTTP_API_KEY"):
            raise ActivationError("migration requires local bearer authentication")
        peers = storage.core_inventory()
        if tuple(p for p in peers if p.instance_id == instance) != (manifest,):
            raise ActivationError("legacy Core inventory changed")
        assert_core_isolation(new, tuple(p for p in peers if p.instance_id != instance))
        return snapshot, candidate, auth

    def offline(selected=manifest):
        if not _core_offline(selected, scheduler):
            raise ActivationError("migration requires a disabled and stopped Core")
        peers = tuple(
            peer
            for component in ("cloudflare", "openai")
            for peer in storage.component_inventory(component)
        )
        connectors = []
        roots = [wd.root for wd in _managed_core_candidate(new).workdirs]
        for peer in peers:
            if peer.instance_id != instance:
                continue
            if (
                peer.sid != sid
                or peer.settings["port"] != manifest.settings["port"]
                or peer.settings["hostname"] != manifest.settings["hostname"]
                or not _registered_disabled(peer, scheduler)
            ):
                raise ActivationError("migration requires matching disabled and stopped Connectors")
            assert_connector_isolation(peer, peers)
            _connector_command(peer, roots)
            # Snapshot exact native registrations without starting, stopping or
            # rewriting any Connector. The upgraded interpreter stays pinned.
            connectors.append((peer, scheduler._task_xml(peer)))
        return scheduler._task_xml(selected), tuple(connectors)

    initial = capture()
    task_xml = offline()
    with hold_activation(root, sid=sid) as write:
        if offline() != task_xml or capture() != initial:
            raise ActivationError("legacy installation changed before migration")
        old, candidate, auth = initial
        revision = file_core_revision(candidate)
        backup = root / _BACKUP
        if os.path.lexists(backup):
            if _capture_private_file(root, _BACKUP, sid=sid).raw != old.raw:
                raise ActivationError("legacy migration backup differs")
        else:
            if os.path.lexists(root / "activation.json"):
                raise ActivationError("legacy Core has an unexplained activation record")
            _create(backup, old.raw, sid)
        if _capture_private_file(root, _BACKUP, sid=sid).raw != old.raw:
            raise ActivationError("legacy migration backup is unverified")
        if os.path.lexists(root / "activation.json"):
            gate = read_record(root, sid=sid)
            if gate.phase != "blocked" or gate.revision != revision:
                raise ActivationError("previous migration requires explicit recovery")
        else:
            gate = ActivationRecord("blocked", revision, secrets.token_hex(16))
            write(gate)
        raw = json.dumps(new.to_dict(), sort_keys=True, separators=(",", ":")).encode()
        temp = root / (".migration-" + secrets.token_hex(16))
        try:
            _create(temp, raw, sid)
            if (
                _capture_private_file(root, temp.name, sid=sid).raw != raw
                or capture() != initial
                or offline() != task_xml
                or read_record(root, sid=sid) != gate
            ):
                raise ActivationError("legacy migration input changed")
            _write_through(temp, root / "service.json")
        finally:
            temp.unlink(missing_ok=True)
        if (
            storage.load("core", instance) != new
            or offline(new) != task_xml
            or _managed_core_candidate(new) != candidate
            or _core_configuration(new, candidate=candidate)[1] != auth
            or read_record(root, sid=sid) != gate
        ):
            raise ActivationError("migration publication is unverified")
    return {
        "instance_id": instance,
        "component": "core",
        "migrated": True,
        "configuration_state": "pending",
        "registration": "disabled",
    }


def plan_legacy_bridge_core(entry, bridge: Manifest, *, mode: str, generation: str):
    """Prepare the existing native Core manifest shape, without selecting it.

    Only an independently captured legacy inventory is accepted. The caller
    must retain that inventory and native lifecycle exclusion at publication.
    This is not an Owner activation or release-selection operation.
    """
    from serverfs_mcp.managed_policy_input import owned_core_revision

    from .runtime import _assert_managed_owned_candidate

    old = entry.binding.manifest
    root = storage.home("core", old.instance_id)
    if (
        mode not in {"owned", "shared"}
        or bridge.component != "bridge"
        or old.component != "core"
        or old.schema != 2
        or old.sid != bridge.sid
        or old.instance_id != entry.core_id
        or old.instance_id == "default"
        or (mode == "owned") != (old.instance_id == bridge.instance_id)
        or "policy_mode" in old.settings
        or entry.binding.binding.bridge_id != bridge.instance_id
        or entry.binding.binding.bridge_mode != mode
        or entry.binding.binding.managed_generation is not None
        or storage.load("bridge", bridge.instance_id) != bridge
        or storage.load("core", old.instance_id) != old
        or _capture_private_file(root, "service.json", sid=old.sid) != entry.manifest
        or Manifest.parse(json.loads(entry.manifest.raw)) != old
        or any(os.path.lexists(root / name) for name in (_BACKUP, "activation.json"))
    ):
        raise ActivationError("legacy Bridge Core manifest differs")

    settings = {**old.settings, "policy_mode": "managed-" + mode}
    if mode == "shared":
        settings["bridge_id"] = bridge.instance_id
    new = Manifest.parse({**old.to_dict(), "settings": settings})
    candidate = _managed_core_candidate(new, owned_binding=True)
    _assert_managed_owned_candidate(candidate)
    if (
        new.task_name() != old.task_name()
        or new.task_argv() != old.task_argv()
        or new.pythonw != old.pythonw
        or candidate != entry.policy
        or (list(candidate.workdirs), candidate.settings)
        != load_native_config(root / "serverfs.toml")
        or _core_configuration(new, candidate=candidate)[1] != entry.authentication
    ):
        raise ActivationError("legacy Bridge Core policy is not equivalent")
    return new, ActivationRecord("blocked", owned_core_revision(candidate, generation), generation)


def stage_blocked_legacy_bridge_cores(
    bridge: Manifest, *, mode, expected, generation, scheduler, verify_inhibited
) -> None:
    """Extend the existing blocked owner stage with exact native Core artifacts.

    Trusted local coordinator only, within the same owner-stop transaction.
    The original installation selectors remain untouched. Never resume an
    incomplete Core stage or infer authority from its files.
    """
    import hashlib
    from dataclasses import replace

    from serverfs_mcp.managed_activation import lock_active

    from .core_bridge_binding import load_native_core_bridge_binding
    from .legacy_bridge_inventory import require_legacy_windows_attachments_inhibited

    root = storage.home("bridge", bridge.instance_id)
    state = root / "state"
    stage = root / "legacy-v027-migration"
    sid = bridge.sid
    owner_gate = ActivationRecord(
        "blocked",
        hashlib.sha256(b"serverfs-owner-generation-v1\0" + bytes.fromhex(generation)).hexdigest(),
        generation,
    )
    if not expected:
        raise ActivationError("legacy Core inventory is absent")

    def check():
        verify_inhibited()
        require_legacy_windows_attachments_inhibited(
            bridge, mode=mode, expected=expected, generation=generation, scheduler=scheduler
        )
        if (
            not lock_active(state, sid=sid)
            or read_record(state, sid=sid) != owner_gate
            or read_record(stage / "prepared/bridge/state", sid=sid) != owner_gate
            or _capture_private_file(root, "bridge.json", sid=sid).raw
            != _capture_private_file(stage / "prepared/bridge", "bridge.json", sid=sid).raw
            or _capture_private_file(state, "core-grants.json", sid=sid).raw
            != _capture_private_file(
                stage / "prepared/bridge/state", "core-grants.json", sid=sid
            ).raw
        ):
            raise ActivationError("legacy owner fence differs")
        for entry in expected:
            core = storage.home("core", entry.core_id)
            if not lock_active(core, sid=sid):
                raise ActivationError("legacy Core manager lock is absent")
            old = stage / "backup/bindings" / entry.core_id
            new = stage / "prepared/bindings" / entry.core_id
            if (
                _capture_private_file(old, "bridge-binding.json", sid=sid).raw
                != entry.binding.snapshot.raw
                or _capture_private_file(new, "bridge-binding.json", sid=sid).raw
                != _capture_private_file(core, "bridge-binding.json", sid=sid).raw
                or load_native_core_bridge_binding(
                    entry.binding.manifest, list(entry.policy.workdirs)
                )
                != replace(entry.binding.binding, managed_generation=generation)
            ):
                raise ActivationError("blocked legacy Core binding differs")

    check()
    plans = tuple(
        (entry, *plan_legacy_bridge_core(entry, bridge, mode=mode, generation=generation))
        for entry in expected
    )
    # Refuse any interrupted or foreign artifact before writing any Core.
    for entry, _, _ in plans:
        for directory in ("backup", "prepared"):
            target = stage / directory / "bindings" / entry.core_id
            if {p.name for p in target.iterdir()} != {"bridge-binding.json"}:
                raise ActivationError("legacy Core stage already exists")
    written = {}

    def verify_written():
        check()
        for path, raw in written.items():
            if _capture_private_file(path.parent, path.name, sid=sid).raw != raw:
                raise ActivationError("legacy Core stage changed")

    for entry, manifest, gate in plans:
        backup = stage / "backup/bindings" / entry.core_id
        prepared = stage / "prepared/bindings" / entry.core_id
        for path, raw in (
            (backup / "service.json", entry.manifest.raw),
            (prepared / "serverfs.toml", entry.policy.snapshot.raw),
            (
                prepared / "service.json",
                json.dumps(manifest.to_dict(), sort_keys=True, separators=(",", ":")).encode(),
            ),
        ):
            verify_written()
            _create(path, raw, sid)
            written[path] = raw
            verify_written()
        # A scratch journal never authorizes the real Core installation.
        with hold_activation(prepared, sid=sid) as write:
            verify_written()
            write(gate)
            if read_record(prepared, sid=sid) != gate:
                raise ActivationError("legacy Core stage fence differs")
        journal = prepared / "activation.json"
        written[journal] = _capture_private_file(prepared, journal.name, sid=sid).raw
        verify_written()
    for entry, manifest, gate in plans:
        if plan_legacy_bridge_core(entry, bridge, mode=mode, generation=generation) != (
            manifest,
            gate,
        ):
            raise ActivationError("legacy Core candidate changed")
        if read_record(stage / "prepared/bindings" / entry.core_id, sid=sid) != gate:
            raise ActivationError("legacy Core stage fence differs")
    verify_written()


def publish_blocked_legacy_bridge_cores(
    bridge: Manifest, *, mode, expected, generation, scheduler, writers, verify_owner_stopped
) -> None:
    """Select exact staged Core manifests under the retained native locks.

    The caller holds the original owner stop proof and each Core lock.
    Publish the existing blocked journal before the selector. No rollback,
    automatic recovery, runtime upgrade, task registration or start.
    """
    import hashlib
    from dataclasses import replace

    from serverfs_mcp.managed_activation import lock_active

    from .core_bridge_binding import load_native_core_bridge_binding
    from .legacy_bridge_inventory import require_legacy_windows_attachments_inhibited

    sid = bridge.sid
    root = storage.home("bridge", bridge.instance_id)
    state = root / "state"
    stage = root / "legacy-v027-migration"
    owner_gate = ActivationRecord(
        "blocked",
        hashlib.sha256(b"serverfs-owner-generation-v1\0" + bytes.fromhex(generation)).hexdigest(),
        generation,
    )
    if not expected or set(writers) != {entry.core_id for entry in expected}:
        raise ActivationError("legacy Core publication inventory differs")
    plans = {}
    selected = {}
    installed = set()

    for entry in expected:
        manifest, gate = plan_legacy_bridge_core(entry, bridge, mode=mode, generation=generation)
        plans[entry.core_id] = (manifest, gate)

    def check():
        verify_owner_stopped()
        require_legacy_windows_attachments_inhibited(
            bridge,
            mode=mode,
            expected=expected,
            generation=generation,
            scheduler=scheduler,
            selected=selected,
        )
        if (
            not lock_active(state, sid=sid)
            or read_record(state, sid=sid) != owner_gate
            or read_record(stage / "prepared/bridge/state", sid=sid) != owner_gate
            or _capture_private_file(root, "bridge.json", sid=sid).raw
            != _capture_private_file(stage / "prepared/bridge", "bridge.json", sid=sid).raw
            or _capture_private_file(state, "core-grants.json", sid=sid).raw
            != _capture_private_file(
                stage / "prepared/bridge/state", "core-grants.json", sid=sid
            ).raw
        ):
            raise ActivationError("legacy owner fence differs")
        for entry in expected:
            core_id = entry.core_id
            core = storage.home("core", core_id)
            prepared = stage / "prepared/bindings" / core_id
            backup = stage / "backup/bindings" / core_id
            manifest, gate = plans[core_id]
            raw = json.dumps(manifest.to_dict(), sort_keys=True, separators=(",", ":")).encode()
            if (
                not lock_active(core, sid=sid)
                or _capture_private_file(backup, "service.json", sid=sid).raw != entry.manifest.raw
                or _capture_private_file(backup, "bridge-binding.json", sid=sid).raw
                != entry.binding.snapshot.raw
                or _capture_private_file(prepared, "service.json", sid=sid).raw != raw
                or _capture_private_file(prepared, "serverfs.toml", sid=sid).raw
                != entry.policy.snapshot.raw
                or read_record(prepared, sid=sid) != gate
                or _capture_private_file(prepared, "bridge-binding.json", sid=sid).raw
                != _capture_private_file(core, "bridge-binding.json", sid=sid).raw
                or load_native_core_bridge_binding(manifest, list(entry.policy.workdirs))
                != replace(entry.binding.binding, managed_generation=generation)
            ):
                raise ActivationError("sealed legacy Core candidate differs")
            if core_id in installed:
                if (
                    _capture_private_file(core, _BACKUP, sid=sid).raw != entry.manifest.raw
                    or read_record(core, sid=sid) != gate
                ):
                    raise ActivationError("legacy Core live fence differs")
            elif os.path.lexists(core / "activation.json") or os.path.lexists(core / _BACKUP):
                raise ActivationError("unexplained legacy Core publication")

    check()
    for entry in expected:
        core_id = entry.core_id
        core = storage.home("core", core_id)
        manifest, gate = plans[core_id]
        raw = json.dumps(manifest.to_dict(), sort_keys=True, separators=(",", ":")).encode()
        temp = core / (".migration-" + secrets.token_hex(16))
        try:
            check()
            _create(temp, raw, sid)
            check()
            _create(core / _BACKUP, entry.manifest.raw, sid)
            writers[core_id](gate)
            installed.add(core_id)
            check()
            if _capture_private_file(core, temp.name, sid=sid).raw != raw:
                raise ActivationError("legacy Core selector changed")
            _write_through(temp, core / "service.json")
            selected[core_id] = manifest
            check()
        finally:
            temp.unlink(missing_ok=True)
    check()


def coordinate_legacy_bridge_publication(
    bridge: Manifest,
    *,
    mode,
    scheduler,
    methods_by_core,
    verified_old_scope,
    generation,
    publish_selectors=False,
    owner_policy: Path | None = None,
) -> dict:
    """Internal local migration transaction, with both new packages available.

    Only dependent Cores/Connectors already disabled and stopped are accepted.
    Independent old method/root authority must be supplied by the local
    migration runner, never derived from the grant itself. Seal the Core
    candidates into the same blocked stage and optionally publish their
    existing manifest selectors. No release selection, activation, or
    automatic recovery.
    """
    import asyncio
    from contextlib import ExitStack

    from serverfs_agent_bridge.config import BridgeConfig
    from serverfs_agent_bridge.windows_legacy_binding_capture import (
        LegacyWindowsCore,
        capture_legacy_windows_candidate,
    )
    from serverfs_agent_bridge.windows_legacy_migration_stage import (
        publish_blocked_legacy_windows_migration,
        stage_legacy_windows_migration,
    )
    from serverfs_agent_bridge.windows_managed_attachment import policy_matches

    from serverfs_mcp.agent_lifecycle import render_request_from_config
    from serverfs_mcp.native_config import parse_managed_config
    from serverfs_mcp.windows_cloudflare_security import _no_reparse_components
    from serverfs_mcp.windows_process import process_identity

    from . import readiness
    from .bridge_peer_job import capture_owner_job, require_job_absent
    from .bridge_resources import WindowsBridgeResources
    from .legacy_bridge_inventory import (
        capture_stopped_legacy_windows_attachments,
        require_legacy_windows_attachments_inhibited,
    )

    instance = bridge.instance_id
    root = storage.home("bridge", instance)
    state = root / "state"
    resources = WindowsBridgeResources(bridge.sid, instance)

    if (mode == "shared" and publish_selectors and owner_policy is None) or (
        owner_policy is not None and mode != "shared"
    ):
        raise ActivationError("independent Shared owner policy required for migration")
    policy_raw = None
    policy_request = None
    if owner_policy is not None:
        owner_policy = Path(owner_policy)
        if not owner_policy.is_absolute() or os.path.lexists(root / "serverfs.toml"):
            raise ActivationError("invalid independent Shared owner policy target")
        _no_reparse_components(owner_policy)
        with owner_policy.open("rb") as stream:
            policy_raw = stream.read(262_145)
        if not 0 < len(policy_raw) <= 262_144:
            raise ActivationError("independent Shared owner policy exceeds budget")
        policy_request = render_request_from_config(*parse_managed_config(policy_raw))

    def inventory():
        return capture_stopped_legacy_windows_attachments(bridge, mode=mode, scheduler=scheduler)

    expected = inventory()
    if set(methods_by_core) != {item.core_id for item in expected}:
        raise ActivationError("legacy migration method authority differs")
    args = dict(
        bridge_id=instance,
        mode=mode,
        cores=tuple(
            LegacyWindowsCore(item.core_id, item.roots, methods_by_core[item.core_id])
            for item in expected
        ),
        expected_pipe=resources.pipe_name,
        verified_old_scope=verified_old_scope,
        generation=generation,
    )

    def capture():
        return capture_legacy_windows_candidate(root, **args)

    def verify_owner_stopped():
        require_job_absent(resources.job_name)
        if process_identity(identity.pid) == identity:
            raise ActivationError("old owner supervisor remains alive")

    def verify_inhibited():
        require_legacy_windows_attachments_inhibited(
            bridge, mode=mode, expected=expected, generation=generation, scheduler=scheduler
        )
        verify_owner_stopped()

    with ExitStack() as stack:
        writers = {
            item.core_id: stack.enter_context(
                hold_activation(storage.home("core", item.core_id), sid=bridge.sid)
            )
            for item in expected
        }
        stack.enter_context(hold_activation(state, sid=bridge.sid))
        candidate = capture()
        raw = _capture_private_file(root, "bridge.json", sid=bridge.sid)
        document = json.loads(raw.raw)
        config = BridgeConfig.from_document(document)
        if policy_request is not None and not policy_matches(document, policy_request):
            raise ActivationError("independent Shared owner policy differs from legacy authority")
        if config.acp_profiles or os.path.lexists(root / "legacy-v027-migration"):
            raise ActivationError("legacy owner execution or recovery requires separate proof")
        if inventory() != expected:
            raise ActivationError("legacy attachment inventory changed before stop")
        core_plans = tuple(
            plan_legacy_bridge_core(item, bridge, mode=mode, generation=generation)
            for item in expected
        )
        identity = readiness._current_identity(bridge)
        status = scheduler.status(bridge)
        if (
            identity is None
            or status.get("registered") is not True
            or status.get("running") is not True
            or status.get("readiness") != "owner_alive"
        ):
            raise ActivationError("live legacy owner process is unverified")

        with capture_owner_job(resources.job_name) as job:

            async def authenticate():
                async with asyncio.timeout(30):
                    for item in expected:
                        binding = item.binding.binding
                        _, client = binding.build_wiring(peer_validator=job.contains_pid)
                        for alias, _ in binding.policy_revisions:
                            result = await client.call("bridge.ping", {"workdir": alias})
                            if result != {"status": "ok"}:
                                raise ActivationError("legacy signed owner peer differs")

            asyncio.run(authenticate())
            if (
                inventory() != expected
                or capture() != candidate
                or readiness._current_identity(bridge) != identity
                or _capture_private_file(root, "bridge.json", sid=bridge.sid) != raw
            ):
                raise ActivationError("legacy owner changed before stop")
            scheduler.stop(bridge)
            job.drain()
            if not _registered_disabled(bridge, scheduler):
                raise ActivationError("legacy owner stop is unverified")
        verify_inhibited()
        if capture() != candidate:
            raise ActivationError("legacy owner changed during stop")
        stage_legacy_windows_migration(
            root, **args, verify_inhibited=verify_inhibited, shared_owner_policy=policy_raw
        )
        publish_blocked_legacy_windows_migration(
            root, **args, verify_inhibited=verify_inhibited, shared_owner_policy=policy_raw
        )
        verify_inhibited()
        if (
            tuple(
                plan_legacy_bridge_core(item, bridge, mode=mode, generation=generation)
                for item in expected
            )
            != core_plans
        ):
            raise ActivationError("legacy Core candidate changed during owner publication")
        stage_blocked_legacy_bridge_cores(
            bridge,
            mode=mode,
            expected=expected,
            generation=generation,
            scheduler=scheduler,
            verify_inhibited=verify_inhibited,
        )
        verify_inhibited()
        if publish_selectors:
            publish_blocked_legacy_bridge_cores(
                bridge,
                mode=mode,
                expected=expected,
                generation=generation,
                scheduler=scheduler,
                writers=writers,
                verify_owner_stopped=verify_owner_stopped,
            )
    return {
        "bridge_id": instance,
        "generation": generation,
        "phase": "blocked",
        **(
            {"retired_methods": list(candidate.grants.retired_methods)}
            if candidate.grants.retired_methods
            else {}
        ),
    }


def require_migration_worker() -> None:
    """Require an isolated Core venv and matching staged Bridge migration code.

    The deployment runner verifies the candidate wheel bytes before staging.
    Do not install the Bridge provider dependency closure into the Core venv.
    """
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


def run_legacy_bridge_worker(
    bridge: Manifest,
    *,
    mode: str,
    scheduler,
    core_methods: list[str],
    publish_selectors: bool = False,
    owner_policy: Path | None = None,
) -> dict:
    """Internal deployment entry; only retained complete signed root history is accepted."""
    from serverfs_mcp.instance_identity import valid_id

    require_migration_worker()
    from serverfs_agent_bridge.core_grants import _WORKDIR_METHODS

    if not 1 <= len(core_methods) <= 16 * len(_WORKDIR_METHODS):
        raise ActivationError("independent legacy method authority required")
    ceilings: dict[str, set[str]] = {}
    for entry in core_methods:
        core, separator, method = entry.partition(":")
        if (
            not separator
            or valid_id(core) == "default"
            or method not in _WORKDIR_METHODS
            or method in ceilings.setdefault(core, set())
        ):
            raise ActivationError("invalid legacy method authority")
        ceilings[core].add(method)
    if len(ceilings) > 16:
        raise ActivationError("invalid legacy attachment count")

    return coordinate_legacy_bridge_publication(
        bridge,
        mode=mode,
        scheduler=scheduler,
        methods_by_core={core: frozenset(allowed) for core, allowed in ceilings.items()},
        verified_old_scope=None,
        generation=secrets.token_hex(16),
        publish_selectors=publish_selectors,
        owner_policy=owner_policy,
    )
