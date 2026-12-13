"""One-time local migration of a quiescent named v0.27 file-only Core.

Run after upgrading the runtime at its existing path. Retain the existing
compatible signed v0.27 service-manager App for file-only migration; do not
replace it merely to change policy. No registration, credentials or task/data
changes.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import secrets

from . import darwin_instance_runtime as runtime
from .instance_identity import InstanceIdentity
from .managed_activation import (
    GATE_NAME,
    ActivationError,
    ActivationRecord,
    hold_activation,
    read_record,
)
from .managed_policy_input import (
    _capture_private_file,
    _directory,
    capture_candidate,
    file_core_revision,
)
from .native_config import load_native_config, parse_managed_config

_BACKUP = "services.v0270.json"


def _json(document):
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode()


def _project_owned_connector_workdirs(old, projected, root):
    """Match the native launcher's exact Core/Connector working-directory rule."""
    services = old["services"]
    previous = services["http-origin"]["working_directory"]
    for key in (*runtime._cloudflare_keys(services), *runtime._openai_keys(services)):
        if services[key].get("working_directory") != previous:
            raise ActivationError("legacy Connector working directory differs from Core")
        projected["services"][key]["working_directory"] = str(root)


def _project_owned_selector(old, root):
    """Project only the permitted mutable policy location and protocol marker."""
    projected = copy.deepcopy(old)
    info = old["core"]
    if set(info) != {"config", "sha256", "port", "hostname"}:
        raise ActivationError("legacy Owned Core policy is not pinned")
    projected["core"] = {
        "config": str(root / "serverfs.toml"),
        "port": info["port"],
        "hostname": info["hostname"],
        "policy_mode": "managed-owned",
        "source_env_parent": str(root),
    }
    bridge = projected["services"]["agent-bridge"]
    if "protocol_mode" not in bridge:
        # Preserve the released v1 signed launcher's manifest ABI.
        projected["core"]["agent_protocol"] = "v1"
    elif bridge["protocol_mode"] != "v2":
        raise ActivationError("legacy Owned protocol marker differs")
    service = projected["services"]["http-origin"]
    args = service["arguments"]
    if args.count("--config") != 1 or args[args.index("--config") + 1] != info["config"]:
        raise ActivationError("legacy Owned Core launch arguments differ")
    args[args.index("--config") + 1] = str(root / "serverfs.toml")
    service["working_directory"] = str(root)
    _project_owned_connector_workdirs(old, projected, root)
    return projected


def _legacy_owned_binding_matches(root, attachment):
    if attachment.binding is None:
        return not any(
            os.path.lexists(root / name)
            for name in (
                "owned-bridge-v2-binding.json",
                "shared-bridge-binding.json",
            )
        )
    return _capture_private_file(root, "owned-bridge-v2-binding.json") == attachment.binding


def stage_legacy_owned_core_candidate(identity, attachment, *, generation: str, home=None):
    from .darwin_instances import instance_service_home

    with hold_activation(instance_service_home(identity, home=home)):
        return _stage_legacy_owned_core_candidate_locked(
            identity, attachment, generation=generation, home=home
        )


def _stage_legacy_owned_core_candidate_locked(identity, attachment, *, generation: str, home=None):
    """Prepare the private Core TOML and managed manifest without selecting it.

    This slice reuses the existing native policy path, revision and activation
    record. The legacy manifest, signed App, bindings and registration are
    not changed. The caller must retain the independent owner/native stop
    proof for subsequent publication; no activation is authorized here.
    """
    import re
    from pathlib import Path

    from .darwin_instances import instance_service_home
    from .darwin_legacy_bridge_inventory import require_legacy_darwin_attachments_inhibited
    from .managed_activation import lock_active
    from .managed_policy_input import _root_chain, owned_core_revision

    if (
        identity.instance_id == "default"
        or identity.bridge_mode != "owned"
        or identity.bridge_id != identity.instance_id
        or attachment.core_id != identity.instance_id
        or not re.fullmatch(r"[0-9a-f]{32}", generation)
    ):
        raise ActivationError("legacy Owned Core identity differs")
    root = instance_service_home(identity, home=home)
    target = root / "serverfs.toml"
    old = json.loads(attachment.manifest.raw)
    info = old["core"]
    config = Path(info["config"])
    if set(info) != {"config", "sha256", "port", "hostname"}:
        raise ActivationError("legacy Owned Core policy is not pinned")

    def unchanged():
        require_legacy_darwin_attachments_inhibited(
            identity.bridge_id, mode="owned", expected=(attachment,), home=home
        )
        if (
            _capture_private_file(root, "services.json") != attachment.manifest
            or _capture_private_file(root, "http-origin-environment.json") != attachment.environment
            or not _legacy_owned_binding_matches(root, attachment)
            or any(os.path.lexists(root / name) for name in (_BACKUP, GATE_NAME))
        ):
            raise ActivationError("legacy Owned Core candidate changed")

    if not lock_active(root):
        raise ActivationError("legacy Core manager lock is absent")
    with _directory(root) as parent:
        unchanged()
        runtime._check_path(config, kind="Core TOML")
        raw = config.read_bytes()
        if hashlib.sha256(raw).hexdigest() != info["sha256"]:
            raise ActivationError("legacy Owned Core policy changed")
        workdirs, settings = parse_managed_config(raw)
        if not settings.bridge_required or (workdirs, settings) != load_native_config(config):
            raise ActivationError("legacy Owned Core policy is not equivalent")
        roots = tuple(
            sorted(
                (item.alias, item.root)
                for item in workdirs
                if item.agent_mode != "disabled" or item.policy.repo_ops_enabled
            )
        )
        if (
            roots != attachment.roots
            or tuple(_root_chain(path) for _, path in roots) != attachment.root_identities
        ):
            raise ActivationError("legacy Owned Core root identity differs")
        new = _project_owned_selector(old, root)
        if (runtime._managed_owned_protocol(new) == "v1") != (attachment.binding is None):
            raise ActivationError("legacy Owned binding protocol differs")
        runtime._verify_cloudflare_spec(root, new, info["port"])
        runtime._verify_openai_spec(root, new, info["port"])
        if not os.path.lexists(target):
            runtime._new_private_file(target, raw)
            os.fsync(parent)
        candidate = runtime._managed_owned_candidate(identity, new, root)
        if (
            candidate.snapshot.raw != raw
            or candidate.workdirs != tuple(workdirs)
            or candidate.settings != settings
        ):
            raise ActivationError("managed Owned Core candidate differs")
        unchanged()
        if (
            config.read_bytes() != raw
            or runtime._managed_owned_candidate(identity, new, root) != candidate
        ):
            raise ActivationError("legacy Owned Core candidate changed")
        return (
            new,
            candidate,
            ActivationRecord("blocked", owned_core_revision(candidate, generation), generation),
        )


def _verify_blocked_owned_migration_owner(root, resources, attachment, generation):
    """Verify live and prepared owner records without changing either protocol."""
    from pathlib import Path

    from serverfs_agent_bridge.macos_legacy_migration_stage import _snapshot

    stage = resources.config_path.parent / "legacy-v027-migration"
    owner = resources.config_path.parent
    prepared = stage / "prepared/owner"
    if attachment.binding is None:
        from serverfs_agent_bridge.macos_managed_v1 import read_v1_records
        from serverfs_agent_bridge.managed_owner_state import INSTALLATION, LEDGER, _read

        document = _read(owner, "bridge.json", 0o600)
        if (
            document.get("managed_generation") != generation
            or _read(prepared, "bridge.json", 0o600) != document
            or read_v1_records(attachment.core_id, owner, document)
            != (
                _read(prepared, INSTALLATION, 0o400),
                _read(prepared, LEDGER, 0o600),
            )
            or not _legacy_owned_binding_matches(root, attachment)
        ):
            raise ActivationError("legacy v1 owner publication differs")
        return
    paths = (Path("bridge.json"), Path("state/core-grants.json"))
    binding = "owned-bridge-v2-binding.json"
    backup = stage / "backup/bindings" / attachment.core_id
    candidate = stage / "prepared/bindings" / attachment.core_id
    live = _capture_private_file(root, binding).raw
    if (
        _snapshot({p: owner / p for p in paths}) != _snapshot({p: prepared / p for p in paths})
        or _capture_private_file(backup, binding).raw != attachment.binding.raw
        or _capture_private_file(candidate, binding).raw != live
        or json.loads(live)
        != {**json.loads(attachment.binding.raw), "schema_version": 3, "generation": generation}
    ):
        raise ActivationError("legacy v2 owner publication differs")


def stage_blocked_legacy_owned_core(
    identity, attachment, plan, *, generation: str, home=None, verify_inhibited
) -> None:
    """Seal the existing Core candidate into the blocked owner migration stage.

    Called only under the retained native owner and Core manager locks,
    after the owner publisher verified all live generation-bound artifacts.
    No installation selector, App, registration or live journal is changed.
    """
    from .darwin_instance_bridge_identity import named_owned_bridge_resources
    from .darwin_instances import instance_service_home
    from .darwin_legacy_bridge_inventory import require_legacy_darwin_attachments_inhibited
    from .managed_activation import lock_active
    from .managed_policy_input import owned_core_revision

    root = instance_service_home(identity, home=home)
    resources = named_owned_bridge_resources(identity, home=home)
    stage = resources.config_path.parent / "legacy-v027-migration"
    backup = stage / "backup/bindings" / identity.instance_id
    prepared = stage / "prepared/bindings" / identity.instance_id
    binding = "owned-bridge-v2-binding.json"
    new, candidate, gate = plan
    old = json.loads(attachment.manifest.raw)
    expected_manifest = _project_owned_selector(old, root)
    owner_gate = ActivationRecord(
        "blocked",
        hashlib.sha256(b"serverfs-owner-generation-v1\0" + bytes.fromhex(generation)).hexdigest(),
        generation,
    )
    if (
        identity.bridge_mode != "owned"
        or identity.bridge_id != identity.instance_id
        or attachment.core_id != identity.instance_id
        or new != expected_manifest
        or gate
        != ActivationRecord("blocked", owned_core_revision(candidate, generation), generation)
    ):
        raise ActivationError("legacy Core migration candidate differs")

    def check():
        verify_inhibited()
        require_legacy_darwin_attachments_inhibited(
            identity.bridge_id, mode="owned", expected=(attachment,), home=home
        )
        if (
            not lock_active(root)
            or not lock_active(resources.state_dir)
            or read_record(resources.state_dir) != owner_gate
            or read_record(stage / "prepared/owner/state") != owner_gate
            or runtime._managed_owned_candidate(identity, new, root) != candidate
            or hashlib.sha256(candidate.snapshot.raw).hexdigest() != old["core"]["sha256"]
        ):
            raise ActivationError("legacy Core migration fence differs")
        _verify_blocked_owned_migration_owner(root, resources, attachment, generation)

    check()
    entries = set() if attachment.binding is None else {binding}
    if any({p.name for p in path.iterdir()} != entries for path in (backup, prepared)):
        raise ActivationError("legacy Core stage already exists")
    written = {}

    def verify_written():
        check()
        for path, raw in written.items():
            if _capture_private_file(path.parent, path.name).raw != raw:
                raise ActivationError("legacy Core stage changed")

    for path, raw in (
        (backup / "services.json", attachment.manifest.raw),
        (backup / "http-origin-environment.json", attachment.environment.raw),
        (prepared / "serverfs.toml", candidate.snapshot.raw),
        (prepared / "services.json", _json(new)),
    ):
        verify_written()
        with _directory(path.parent) as parent:
            runtime._new_private_file(path, raw)
            os.fsync(parent)
        written[path] = raw
        verify_written()
    with hold_activation(prepared) as write:
        verify_written()
        write(gate)
        if read_record(prepared) != gate:
            raise ActivationError("legacy Core stage fence differs")
    verify_written()
    if read_record(prepared) != gate:
        raise ActivationError("legacy Core stage fence differs")


def publish_blocked_legacy_owned_core(
    identity, attachment, plan, *, generation, home, write, verify_owner_stopped
) -> None:
    """Select the sealed native manifest, leaving both services blocked.

    Only the original owner-stop transaction may call this with its retained
    locks and Core journal writer. Never repair an interrupted publication.
    """
    from .darwin_instance_bridge_identity import named_owned_bridge_resources
    from .darwin_instances import instance_service_home
    from .darwin_legacy_bridge_inventory import require_legacy_darwin_attachments_inhibited
    from .darwin_owned_v2_bootstrap import load_owned_v2_clients
    from .managed_activation import lock_active
    from .managed_policy_input import owned_core_revision

    root = instance_service_home(identity, home=home)
    resources = named_owned_bridge_resources(identity, home=home)
    stage = resources.config_path.parent / "legacy-v027-migration"
    backup = stage / "backup/bindings" / identity.instance_id
    prepared = stage / "prepared/bindings" / identity.instance_id
    new, candidate, gate = plan
    old = json.loads(attachment.manifest.raw)
    selected = old
    installed = False
    payload = _json(new)
    owner_gate = ActivationRecord(
        "blocked",
        hashlib.sha256(b"serverfs-owner-generation-v1\0" + bytes.fromhex(generation)).hexdigest(),
        generation,
    )

    def check():
        verify_owner_stopped()
        require_legacy_darwin_attachments_inhibited(
            identity.bridge_id,
            mode="owned",
            expected=(attachment,),
            home=home,
            _publication=selected if installed else None,
        )
        if (
            not lock_active(root)
            or not lock_active(resources.state_dir)
            or read_record(resources.state_dir) != owner_gate
            or read_record(stage / "prepared/owner/state") != owner_gate
            or _capture_private_file(backup, "services.json").raw != attachment.manifest.raw
            or _capture_private_file(backup, "http-origin-environment.json").raw
            != attachment.environment.raw
            or _capture_private_file(prepared, "services.json").raw != payload
            or _capture_private_file(prepared, "serverfs.toml").raw != candidate.snapshot.raw
            or runtime._managed_owned_candidate(identity, new, root) != candidate
            or gate
            != ActivationRecord("blocked", owned_core_revision(candidate, generation), generation)
            or read_record(prepared) != gate
        ):
            raise ActivationError("sealed legacy Core candidate differs")
        _verify_blocked_owned_migration_owner(root, resources, attachment, generation)
        if installed:
            if (
                read_record(root) != gate
                or _capture_private_file(root, _BACKUP).raw != attachment.manifest.raw
            ):
                raise ActivationError("legacy Core live fence differs")
        elif any(os.path.lexists(root / name) for name in (_BACKUP, GATE_NAME)):
            raise ActivationError("unexplained legacy Core publication")

    # Reconstruct the exact permitted selector from the retained old manifest.
    projected = _project_owned_selector(old, root)
    if (
        new != projected
        or hashlib.sha256(candidate.snapshot.raw).hexdigest() != old["core"]["sha256"]
    ):
        raise ActivationError("legacy Core selector is not equivalent")
    check()
    with _directory(root) as parent:
        temp = root / (".migration-" + secrets.token_hex(16))
        try:
            runtime._new_private_file(temp, payload)
            check()
            runtime._new_private_file(root / _BACKUP, attachment.manifest.raw)
            os.fsync(parent)
            write(gate)
            installed = True
            check()
            if _capture_private_file(root, temp.name).raw != payload:
                raise ActivationError("legacy Core selector changed")
            with _directory(root) as current:
                if (os.fstat(current).st_dev, os.fstat(current).st_ino) != (
                    os.fstat(parent).st_dev,
                    os.fstat(parent).st_ino,
                ):
                    raise ActivationError("migration directory changed")
            os.replace(temp.name, "services.json", src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(parent)
            selected = new
            check()
            if runtime._load_connector_owner(identity, home=home) != (root, new):
                raise ActivationError("legacy Core selector is unverified")
            if attachment.binding is None:
                from .darwin_instance_owned_binding import resolve_owned_v1_startup

                socket, _, admission = resolve_owned_v1_startup(
                    identity,
                    root / "serverfs.toml",
                    new["core"]["port"],
                    home=home,
                    staged=True,
                    environ={},
                )
                if socket != str(resources.socket_path) or admission is not None:
                    raise ActivationError("legacy v1 Core staged binding is unverified")
            elif not load_owned_v2_clients(
                identity, root / "serverfs.toml", home=home, staged=True
            ):
                raise ActivationError("legacy Core staged binding is unverified")
            check()
        finally:
            temp.unlink(missing_ok=True)


def publish_blocked_legacy_shared_cores(
    bridge_id, *, expected, generation, home, writers, verify_owner_stopped
) -> None:
    """Seal and select equivalent Shared Core policy under the blocked Owner.

    The trusted local coordinator must retain native stop proof and all
    attachment/owner locks. This does not select a runtime or authorize it.
    A partial publication is not resumable by this create-only operation.
    """
    from pathlib import Path

    from serverfs_agent_bridge.macos_legacy_migration_stage import (
        _publish,
        _read_optional,
        _snapshot,
    )
    from serverfs_agent_bridge.managed_shared_owner_state import read_shared_owner_state

    from .darwin_instance_bridge_identity import named_owned_bridge_resources
    from .darwin_instance_shared_lifecycle import _signed_shared_core_python
    from .darwin_instance_shared_manifest import resolve_shared_core_manifest
    from .darwin_instances import instance_service_home
    from .darwin_legacy_bridge_inventory import require_legacy_darwin_attachments_inhibited
    from .darwin_managed_shared_core import require_shared_policy
    from .darwin_shared_binding_private import load_shared_core_binding
    from .managed_activation import lock_active, owner_generation_revision
    from .managed_policy_input import _root_chain, owned_core_revision

    owner = InstanceIdentity(bridge_id, "owned", bridge_id)
    resources = named_owned_bridge_resources(owner, home=home)
    owner_root = resources.config_path.parent
    stage = owner_root / "legacy-v027-migration"
    owner_gate = ActivationRecord("blocked", owner_generation_revision(generation), generation)
    entries = {entry.core_id: entry for entry in expected}
    if not entries or len(entries) != len(expected) or set(entries) != set(writers):
        raise ActivationError("legacy Shared Core inventory differs")
    old = {key: json.loads(entry.manifest.raw) for key, entry in entries.items()}
    selected = dict(old)
    roots = {
        key: instance_service_home(InstanceIdentity(key, "shared", bridge_id), home=home)
        for key in entries
    }
    owner_paths = tuple(
        Path(name)
        for name in (
            "bridge.json",
            "state/core-grants.json",
            "owner-scope.json",
            "attachments.json",
        )
    )
    owner_bytes = _snapshot({p: stage / "prepared/owner" / p for p in owner_paths})
    owner_doc = json.loads(owner_bytes[Path("bridge.json")])
    marker = _read_optional(stage / "prepared/owner/owner-installation.json", 0o400)
    owner_state = read_shared_owner_state(owner_root, bridge_id=bridge_id)
    if (
        marker is None
        or owner_state.prepared_generation != generation
        or {g.core_id for g in owner_state.credentials} != set(entries)
        or read_shared_owner_state(stage / "prepared/owner", bridge_id=bridge_id) != owner_state
    ):
        raise ActivationError("legacy Shared owner authority differs")
    binding_name = "shared-bridge-binding.json"
    plans = {}
    installed = set()

    def check():
        verify_owner_stopped()
        require_legacy_darwin_attachments_inhibited(
            bridge_id,
            mode="shared",
            expected=expected,
            home=home,
            _shared_publication=selected,
        )
        if (
            not lock_active(resources.state_dir)
            or read_record(resources.state_dir) != owner_gate
            or read_record(stage / "prepared/owner/state") != owner_gate
            or _snapshot({p: owner_root / p for p in owner_paths}) != owner_bytes
            or _snapshot({p: stage / "prepared/owner" / p for p in owner_paths}) != owner_bytes
            or _read_optional(owner_root / "owner-installation.json", 0o400) != marker
            or _read_optional(stage / "prepared/owner/owner-installation.json", 0o400) != marker
            or read_shared_owner_state(owner_root, bridge_id=bridge_id) != owner_state
        ):
            raise ActivationError("legacy Shared owner fence differs")
        for key, entry in entries.items():
            root = roots[key]
            backup = stage / "backup/bindings" / key
            prepared = stage / "prepared/bindings" / key
            if (
                not lock_active(root)
                or _capture_private_file(backup, binding_name).raw != entry.binding.raw
                or _capture_private_file(prepared, binding_name).raw
                != _capture_private_file(root, binding_name).raw
            ):
                raise ActivationError("legacy Shared binding fence differs")
            if key in installed:
                if (
                    read_record(root) != plans[key][2]
                    or _capture_private_file(root, _BACKUP).raw != entry.manifest.raw
                ):
                    raise ActivationError("legacy Shared live fence differs")
            elif any(os.path.lexists(root / name) for name in (_BACKUP, GATE_NAME)):
                raise ActivationError("unexplained legacy Shared Core publication")

    def capture(key, new):
        root = roots[key]
        entry = entries[key]
        identity = InstanceIdentity(key, "shared", bridge_id)
        python = _signed_shared_core_python(identity, home)
        if new["services"]["http-origin"]["executable"] != str(python):
            raise ActivationError("legacy Shared interpreter pin differs")
        binding = load_shared_core_binding(
            identity=identity,
            trusted_core_home=root,
            binding_path=root / binding_name,
            expected_socket_path=resources.socket_path,
        )
        if (
            binding.managed_generation != generation
            or binding.bridge_config_path != resources.config_path
        ):
            raise ActivationError("legacy Shared binding generation differs")
        candidate = capture_candidate(
            root,
            protected_directories=(
                # The verified manual owner has no native services.json yet.
                # Exclude only that exact owner from collision-manifest reads;
                # its private directory is protected explicitly below.
                *runtime._managed_protected(root, bridge_id, document=new),
                Path(new["core"]["source_env_parent"]),
                owner_root,
            ),
        )
        workdirs = candidate.workdirs
        if (
            not candidate.settings.bridge_required
            or candidate.settings.repo_ops_enabled
            or any(w.agent_mode == "disabled" or w.policy.repo_ops_enabled for w in workdirs)
            or tuple(sorted((w.alias, w.root) for w in workdirs)) != entry.roots
            or tuple(_root_chain(path) for _, path in entry.roots) != entry.root_identities
            or hashlib.sha256(candidate.snapshot.raw).hexdigest() != old[key]["core"]["sha256"]
        ):
            raise ActivationError("legacy Shared Core policy differs")
        require_shared_policy(candidate, binding, owner_doc)
        if not json.loads(entry.environment.raw).get("SERVERFS_HTTP_API_KEY"):
            raise ActivationError("legacy Shared Core bearer is absent")
        return candidate.snapshot.raw, owned_core_revision(candidate, generation)

    check()
    # Validate all source selectors and stage directories before any writes.
    for key, root in roots.items():
        entry = entries[key]
        info = old[key]["core"]
        config = Path(info["config"])
        runtime._check_path(config, kind="legacy Shared Core TOML")
        raw = config.read_bytes()
        if hashlib.sha256(raw).hexdigest() != info["sha256"]:
            raise ActivationError("legacy Shared Core source changed")
        identity = InstanceIdentity(key, "shared", bridge_id)
        resolve_shared_core_manifest(
            identity,
            config,
            info["port"],
            home=home,
            environ={},
            expected_executable=_signed_shared_core_python(identity, home),
        )
        if os.path.lexists(root / "serverfs.toml") and (
            _capture_private_file(root, "serverfs.toml").raw != raw
        ):
            raise ActivationError("legacy Shared Core target differs")
        if any(
            {p.name for p in (stage / side / "bindings" / key).iterdir()} != {binding_name}
            for side in ("backup", "prepared")
        ):
            raise ActivationError("legacy Shared Core stage already exists")
        new = copy.deepcopy(old[key])
        new["core"] = {
            "config": str(root / "serverfs.toml"),
            "port": info["port"],
            "hostname": info["hostname"],
            "policy_mode": "managed-shared",
            "source_env_parent": str(root),
        }
        service = new["services"]["http-origin"]
        arguments = service["arguments"]
        arguments[arguments.index("--config") + 1] = str(root / "serverfs.toml")
        service["working_directory"] = str(root)
        plans[key] = (raw, new, None)

    # Reuse the already prepared owner tree and journals, never a new manager.
    for key, (raw, new, _) in tuple(plans.items()):
        root, entry = roots[key], entries[key]
        check()
        if not os.path.lexists(root / "serverfs.toml"):
            _publish(root / "serverfs.toml", raw, 0o600, None)
        observed, revision = capture(key, new)
        if observed != raw:
            raise ActivationError("legacy Shared policy changed")
        gate = ActivationRecord("blocked", revision, generation)
        plans[key] = (raw, new, gate)
        backup = stage / "backup/bindings" / key
        prepared = stage / "prepared/bindings" / key
        for path, content in (
            (backup / "services.json", entry.manifest.raw),
            (backup / "http-origin-environment.json", entry.environment.raw),
            (prepared / "serverfs.toml", raw),
            (prepared / "services.json", _json(new)),
        ):
            check()
            _publish(path, content, 0o600, None)
        with hold_activation(prepared) as write:
            write(gate)

    def sealed():
        check()
        for key, (raw, new, gate) in plans.items():
            backup = stage / "backup/bindings" / key
            prepared = stage / "prepared/bindings" / key
            if (
                capture(key, new) != (raw, gate.revision)
                or read_record(prepared) != gate
                or _capture_private_file(prepared, "serverfs.toml").raw != raw
                or _capture_private_file(prepared, "services.json").raw != _json(new)
                or _capture_private_file(backup, "services.json").raw != entries[key].manifest.raw
                or _capture_private_file(backup, "http-origin-environment.json").raw
                != entries[key].environment.raw
            ):
                raise ActivationError("sealed legacy Shared Core candidate differs")

    sealed()
    for key in sorted(plans):
        raw, new, gate = plans[key]
        root = roots[key]
        sealed()
        _publish(root / _BACKUP, entries[key].manifest.raw, 0o600, None)
        writers[key](gate)
        installed.add(key)
        sealed()
        _publish(root / "services.json", _json(new), 0o600, entries[key].manifest.raw)
        selected[key] = new
        sealed()
        identity = InstanceIdentity(key, "shared", bridge_id)
        resolve_shared_core_manifest(
            identity,
            root / "serverfs.toml",
            new["core"]["port"],
            home=home,
            environ={},
            expected_executable=_signed_shared_core_python(identity, home),
        )
    sealed()


def migrate_file_only(instance_id: str) -> dict:
    """Stage equivalent policy at its managed entry, leaving the Core stopped."""
    identity = InstanceIdentity(instance_id)
    root, old = runtime._load_owned(identity)
    info = old["core"]
    if set(info) != {
        "config",
        "sha256",
        "port",
        "hostname",
    }:
        raise ActivationError("migration requires a legacy independent file-only Core")
    config, port, _, env, managed = runtime._core_launch_details(identity, old, root)
    if managed or not env.get("SERVERFS_HTTP_API_KEY"):
        raise ActivationError("migration requires legacy bearer-authenticated Core")
    runtime._core_details(identity, old, root)
    runtime._verify_cloudflare_spec(root, old, port)
    runtime._verify_openai_spec(root, old, port)
    manifest = _capture_private_file(root, "services.json")
    auth = _capture_private_file(root, "http-origin-environment.json")
    if json.loads(manifest.raw) != old or json.loads(auth.raw) != env:
        raise ActivationError("legacy installation changed")
    target = root / "serverfs.toml"
    old_raw = config.read_bytes()
    if hashlib.sha256(old_raw).hexdigest() != info["sha256"]:
        raise ActivationError("legacy policy digest differs")
    workdirs, settings = parse_managed_config(old_raw)
    if settings.bridge_required or (workdirs, settings) != load_native_config(config):
        raise ActivationError("legacy and managed policy semantics differ")

    def offline():
        for key in old["services"]:
            component, _, connector_id = key.partition(".")
            component = {"http-origin": "core", "tunnel": "openai"}.get(component, component)
            if runtime._manager(identity, "status", key) not in {
                "not-registered",
                "not-found",
            } or runtime.darwin_service._launchd_job_present(
                identity.macos_label(component, connector_id or None)
            ):
                raise ActivationError("migration requires Core and Connectors fully unregistered")
        runtime._assert_available_port(
            root.parents[2],
            identity.instance_id,
            port,
            allow_candidate=True,
            reuse_address=True,
        )

    def unchanged():
        if (
            runtime._load_owned(identity) != (root, old)
            or _capture_private_file(root, "services.json") != manifest
            or _capture_private_file(root, "http-origin-environment.json") != auth
            or config.read_bytes() != old_raw
        ):
            raise ActivationError("legacy installation changed during migration")

    # Validate the old registration and signed manager before any publication.
    offline()
    with hold_activation(root) as write, _directory(root) as parent:
        offline()
        unchanged()
        # The historical source remains untouched. Never overwrite an
        # administrator's already-created candidate or foreign backup.
        try:
            saved = _capture_private_file(root, _BACKUP)
        except FileNotFoundError:
            saved = None
        except ValueError:
            if os.path.lexists(root / _BACKUP):
                raise
            saved = None
        if saved is not None and saved.raw != manifest.raw:
            raise ActivationError("legacy migration backup differs")
        prior_gate = None
        if os.path.lexists(root / GATE_NAME):
            if saved is None:
                raise ActivationError("legacy migration has an unexplained activation record")
            prior_gate = read_record(root)
        if not os.path.lexists(target):
            runtime._new_private_file(target, old_raw)
            os.fsync(parent)
        candidate = capture_candidate(
            root,
            protected_directories=(
                *runtime._managed_protected(root, identity.instance_id, document=old),
                config.parent,
            ),
        )
        if candidate.snapshot.raw != old_raw or (candidate.workdirs, candidate.settings) != (
            tuple(workdirs),
            settings,
        ):
            raise ActivationError("managed migration candidate differs")

        new = copy.deepcopy(old)
        new["core"] = {
            "config": str(target),
            "port": port,
            "hostname": info["hostname"],
            "policy_mode": "managed-file-only",
            # The retained private snapshot, not the old external env file,
            # is the installed source of HTTP authentication.
            "source_env_parent": str(root),
        }
        service = new["services"]["http-origin"]
        service["arguments"] = [
            "-m",
            "serverfs_mcp.cli",
            "serve",
            "--transport",
            "streamable-http",
            "--config",
            str(target),
            "--http-port",
            str(port),
            "--macos-managed-instance",
            instance_id,
        ]
        service["working_directory"] = str(root)
        for key, connector in new["services"].items():
            if key != "http-origin":
                connector["working_directory"] = str(root)
        # Validate the actual post-migration launch contract before changing
        # the manifest. The App/launchd identity is not replaced here.
        runtime._core_details(identity, new, root)
        runtime._verify_cloudflare_spec(root, new, port)
        runtime._verify_openai_spec(root, new, port)
        payload = _json(new)
        revision = file_core_revision(candidate)
        if prior_gate is not None and (
            prior_gate.phase != "blocked" or prior_gate.revision != revision
        ):
            raise ActivationError("legacy migration activation record differs")
        if saved is None:
            runtime._new_private_file(root / _BACKUP, manifest.raw)
            os.fsync(parent)
        gate = prior_gate or ActivationRecord("blocked", revision, secrets.token_hex(16))
        if prior_gate is None:
            write(gate)
        temp = root / (".migration-" + secrets.token_hex(16))
        try:
            runtime._new_private_file(temp, payload)
            if _capture_private_file(root, temp.name).raw != payload:
                raise ActivationError("migration candidate changed")
            unchanged()
            offline()
            if (
                _capture_private_file(root, "serverfs.toml") != candidate.snapshot
                or _capture_private_file(root, _BACKUP).raw != manifest.raw
                or read_record(root) != gate
            ):
                raise ActivationError("migration input changed")
            with _directory(root) as current:
                if (os.fstat(current).st_dev, os.fstat(current).st_ino) != (
                    os.fstat(parent).st_dev,
                    os.fstat(parent).st_ino,
                ):
                    raise ActivationError("migration directory changed")
            os.replace(temp.name, "services.json", src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(parent)
        finally:
            temp.unlink(missing_ok=True)
        if (
            runtime._load_owned(identity) != (root, new)
            or _capture_private_file(root, "http-origin-environment.json") != auth
            or file_core_revision(runtime._managed_file_candidate(identity, new, root)) != revision
        ):
            raise ActivationError("migration publication is unverified")
        offline()
    return {
        "instance_id": instance_id,
        "component": "core",
        "configuration_state": "pending",
        "registration": "not-registered",
        "migrated": True,
    }
