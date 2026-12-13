"""Native Bridge-only app staging for an independently provisioned Shared owner.

No Core identity is invented, and no service is registered by staging.
The Bridge installation ledger and private configuration precede this step.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from . import darwin_instance_runtime as runtime
from .agent_lifecycle import render_request_from_config
from .core_bridge_client_v2 import CoreBridgeClientV2
from .darwin_instance_bridge_identity import (
    named_owned_bridge_resources,
    preflight_named_owned_bridge,
)
from .darwin_instance_runtime import _check_dir, _manager_path, _new_private_file
from .darwin_instances import APP_NAME, instance_service_home, stage_instance_app
from .darwin_managed_readiness import process_birth
from .darwin_owned_v2_bootstrap import _read_private_json
from .darwin_shared_bridge_readiness import probe_shared_v2_bridge
from .instance_identity import InstanceIdentity
from .managed_activation import (
    ActivationError,
    apply_activation,
    owner_generation_revision,
    read_record,
)
from .managed_policy_input import _capture_private_file, capture_candidate


def stage_shared_owner_app(
    bridge_id: str, template_app: Path, supervisor_python: Path, bridge_python: Path
) -> Path:
    """Publish a new owner-only manifest and signed app, never adopt a live job."""
    return _stage_shared_owner_app(bridge_id, template_app, supervisor_python, bridge_python)


def stage_migrated_shared_owner_app(
    bridge_id: str, template_app: Path, supervisor_python: Path, bridge_python: Path
) -> Path:
    """Select only the exact sealed stopped Shared migration; register nothing."""
    from contextlib import ExitStack

    from .darwin_shared_owner_operator import _capture_migration_seal
    from .managed_activation import ActivationRecord, hold_activation
    from .managed_policy_input import owned_core_revision

    owner = InstanceIdentity(bridge_id, "owned", bridge_id)
    root = instance_service_home(owner)
    resources = named_owned_bridge_resources(owner)
    directory = resources.config_path.parent

    def inventory():
        result = {}
        for i, doc in runtime._read_collision_manifests(
            root.parents[2], bridge_id, allow_candidate=True
        ):
            if doc.get("bridge_mode") == "shared" and doc.get("bridge_id") == bridge_id:
                if doc.get("core", {}).get("policy_mode") != "managed-shared":
                    raise ActivationError("unmanaged Shared attachment cannot be staged")
                result[i] = doc
        if not result or len(result) > 32:
            raise ActivationError("invalid migrated Shared inventory")
        return result

    manifests = inventory()
    ids = tuple(sorted(manifests))
    cores = {i: InstanceIdentity(i, "shared", bridge_id) for i in ids}
    homes = {i: instance_service_home(c) for i, c in cores.items()}
    with ExitStack() as stack:
        for i in ids:
            stack.enter_context(hold_activation(homes[i]))
        stack.enter_context(hold_activation(resources.state_dir))
        generation = _read_private_json(resources.config_path, max_bytes=1_048_576).get(
            "managed_generation"
        )
        owner_gate = ActivationRecord("blocked", owner_generation_revision(generation), generation)
        owner_candidate = _capture_private_file(directory, "serverfs.toml")
        revisions = {}
        for i in ids:
            candidate = capture_candidate(
                homes[i],
                protected_directories=(
                    *runtime._managed_protected(homes[i], bridge_id, document=manifests[i]),
                    Path(manifests[i]["core"]["source_env_parent"]),
                    directory,
                ),
            )
            revisions[i] = owned_core_revision(candidate, generation)
        seal = _capture_migration_seal(directory, homes, generation, revisions)

        def check():
            if (
                inventory() != manifests
                or read_record(resources.state_dir) != owner_gate
                or any(
                    read_record(homes[i]) != ActivationRecord("blocked", revisions[i], generation)
                    for i in ids
                )
                or any(
                    os.path.lexists(resources.state_dir / name)
                    for name in (
                        "shared-commit.required",
                        "shared-commit.json",
                        "shared-probe.json",
                    )
                )
                or os.path.lexists(resources.socket_path)
                or runtime.darwin_service._launchd_job_present(owner.macos_label("bridge"))
                is not False
                or any(
                    runtime.darwin_service._launchd_job_present(c.macos_label("core")) is not False
                    or runtime._manager(c, "status", "http-origin")
                    not in {"not-registered", "not-found"}
                    for c in cores.values()
                )
                or _capture_private_file(directory, "serverfs.toml") != owner_candidate
                or _capture_migration_seal(directory, homes, generation, revisions) != seal
            ):
                raise ActivationError("migrated Shared staging fence differs")

        # The v0.27 native launcher strictly accepts only the legacy
        # digest-pinned Core manifest. Changing Python alone cannot admit
        # managed-shared. Preserve the old signed bundles and replace only
        # the exact stopped, sealed Core app identities.
        from .darwin_instance_shared_lifecycle import _signed_shared_core_python
        from .darwin_instances import _read_plist

        stage = directory / "legacy-v027-migration"
        backup = stage / "backup/apps"
        pending = stage / "prepared/apps"
        for target in (backup, pending):
            if os.path.lexists(target):
                raise ActivationError("Shared App migration requires explicit recovery")
        pins = {}
        for i in ids:
            check()
            old_app = homes[i] / APP_NAME
            pins[i] = _signed_shared_core_python(cores[i], None)
            if str(pins[i]) != manifests[i]["services"]["http-origin"]["executable"]:
                raise ActivationError("Shared Core App runtime pin differs")
            _sign_and_verify_existing(old_app)
        backup.mkdir(mode=0o700)
        pending.mkdir(mode=0o700)
        for i in ids:
            destination = pending / i
            destination.mkdir(mode=0o700)
            candidate_app = stage_instance_app(
                cores[i], template_app, destination / APP_NAME, shared_core_python=pins[i]
            )
            old_app = homes[i] / APP_NAME
            old_info = _read_plist(old_app / "Contents/Info.plist")
            new_info = _read_plist(candidate_app / "Contents/Info.plist")
            for key in ("CFBundleIdentifier", "ServerFSInstanceID", "ServerFSSharedCorePythonPath"):
                if old_info.get(key) != new_info.get(key):
                    raise ActivationError("Shared Core App identity or runtime pin changed")
            old_agents = old_app / "Contents/Library/LaunchAgents"
            new_agents = candidate_app / "Contents/Library/LaunchAgents"
            if {p.name: _read_plist(p) for p in old_agents.iterdir()} != {
                p.name: _read_plist(p) for p in new_agents.iterdir()
            }:
                raise ActivationError("Shared Core launchd definitions changed")
        for i in ids:
            check()
            old_app = homes[i] / APP_NAME
            saved = backup / i
            saved.mkdir(mode=0o700)
            _sign_and_verify_existing(old_app)
            # The staging tree and installed Core are in the same private
            # instance base. Preserve old bytes by rename, never overwrite.
            os.rename(old_app, saved / APP_NAME)
            os.rename(pending / i / APP_NAME, old_app)
            _manager_path(cores[i])
            if _signed_shared_core_python(cores[i], None) != pins[i]:
                raise ActivationError("migrated Shared Core App pin differs")
            _sign_and_verify_existing(saved / APP_NAME)
            check()
        staged = _stage_shared_owner_app(
            bridge_id,
            template_app,
            supervisor_python,
            bridge_python,
            migrated_cores=frozenset(ids),
        )
        check()
        return staged


def _sign_and_verify_existing(app: Path) -> None:
    # Do not re-sign an existing or retained app: its original signature
    # is part of the migration evidence.
    from .darwin_instances import _no_symlinks

    _no_symlinks(app)
    if any(p.is_symlink() for p in app.rglob("*")):
        raise ActivationError("Shared Core App contains a symlink")
    result = subprocess.run(
        ["codesign", "--verify", "--deep", "--strict", str(app)],
        capture_output=True,
        check=False,
        timeout=30,
    )
    if result.returncode:
        raise ActivationError("Shared Core App signature differs")


def _stage_shared_owner_app(
    bridge_id, template_app, supervisor_python, bridge_python, *, migrated_cores=None
):
    identity = InstanceIdentity(bridge_id, "owned", bridge_id)
    root = instance_service_home(identity)
    resources = named_owned_bridge_resources(identity)
    owner_home = resources.config_path.parent
    for directory in (
        root,
        root / "data",
        root / "logs",
        owner_home,
        resources.state_dir,
        resources.lock_dir,
    ):
        _check_dir(directory, private=True)
    config = _read_private_json(resources.config_path, max_bytes=1_048_576)
    installation = _read_private_json(
        owner_home / "owner-installation.json", max_bytes=1_048_576, mode=0o400
    )
    generation = config.get("managed_generation")
    gate = read_record(resources.state_dir)
    if (
        config.get("bridge_id") != bridge_id
        or config.get("protocol_mode") != "v2"
        or config.get("socket_path") != str(resources.socket_path)
        or config.get("state_dir") != str(resources.state_dir)
        or config.get("lock_dir") != str(resources.lock_dir)
        or installation.get("bridge_mode") != "shared"
        or installation.get("bridge_id") != bridge_id
        or gate.phase != "blocked"
        or gate.revision != owner_generation_revision(generation)
        or gate.transaction != generation
        or resources.socket_path.exists()
        or resources.socket_path.is_symlink()
        or any(os.path.lexists(root / name) for name in ("services.json", APP_NAME))
        or any(
            not p.is_absolute() or not p.is_file() or not os.access(p, os.X_OK)
            for p in (supervisor_python, bridge_python)
        )
    ):
        raise ValueError("fresh private Shared owner installation required")
    preflight_named_owned_bridge(
        identity, owner_home / "serverfs.toml", _migrated_shared_cores=migrated_cores
    )
    document = {
        "schema_version": 1,
        "owner": "v0.28-named-shared-owner",
        "instance_id": bridge_id,
        "bridge_mode": "shared",
        "bridge_id": bridge_id,
        "services": {
            "agent-bridge": {
                "executable": str(supervisor_python),
                "arguments": [
                    "-B",
                    "-m",
                    "serverfs_mcp.darwin_owned_bridge_supervisor",
                    "--instance",
                    bridge_id,
                ],
                "bridge_python": str(bridge_python),
                "bridge_config": str(resources.config_path),
                "protocol_mode": "v2",
                "environment_file": None,
                "working_directory": str(root / "data"),
                "stdout_log": str(root / "logs/bridge.stdout.log"),
                "stderr_log": str(root / "logs/bridge.stderr.log"),
                "origin_owner": "independent-bridge",
            }
        },
    }
    stage_instance_app(identity, template_app, root / APP_NAME, bridge_only=True)
    _new_private_file(
        root / "services.json",
        json.dumps(document, sort_keys=True, separators=(",", ":")).encode(),
    )
    if (
        _read_private_json(root / "services.json", max_bytes=1_048_576) != document
        or read_record(resources.state_dir) != gate
    ):
        raise ValueError("Shared owner staged identity changed")
    _manager_path(identity)
    return root


def _worker(python, directory, bridge_id, action, request):
    raw = json.dumps(request, separators=(",", ":"), allow_nan=False)
    if len(raw.encode()) > 262_144:
        raise ActivationError("Shared owner request too large")
    try:
        proc = subprocess.run(
            [
                str(python),
                "-I",
                "-B",
                "-m",
                "serverfs_agent_bridge.macos_managed_shared_stage",
                action,
                str(directory),
                bridge_id,
            ],
            input=raw,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            env={k: os.environ[k] for k in ("PATH", "HOME", "USER", "TMPDIR") if k in os.environ},
        )
        if proc.returncode or not 0 < len(proc.stdout) <= 4096:
            raise ValueError
        result = json.loads(proc.stdout)
        if (
            set(result) != {"generation", "cores"}
            or not re.fullmatch(r"[0-9a-f]{32}", result["generation"])
            or not isinstance(result["cores"], list)
            or not 1 <= len(result["cores"]) <= 32
            or result["cores"] != sorted(set(result["cores"]))
            or any(
                InstanceIdentity(i, "shared", bridge_id).instance_id == bridge_id
                for i in result["cores"]
            )
        ):
            raise ValueError
        return result
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        raise ActivationError("Shared owner installation worker refused") from None


def _owner_candidate(identity, directory, *, extra=()):
    root = instance_service_home(identity)
    candidate = capture_candidate(
        directory,
        protected_directories=(*runtime._managed_protected(root, identity.instance_id), *extra),
    )
    if (
        not candidate.settings.bridge_required
        or candidate.settings.repo_ops_enabled
        or any(w.agent_mode == "disabled" or w.policy.repo_ops_enabled for w in candidate.workdirs)
    ):
        raise ActivationError("Shared owner requires attached Agent workdirs")
    preflight_named_owned_bridge(identity, directory / "serverfs.toml")
    return candidate


def stage_managed_shared_owner(
    bridge_id, config_path, attachments_path, template_app, supervisor_python, bridge_python
):
    """Stage a fresh owner and private per-Core bindings; register nothing."""
    identity = InstanceIdentity(bridge_id, "owned", bridge_id)
    root = instance_service_home(identity)
    resources = named_owned_bridge_resources(identity)
    directory = resources.config_path.parent
    base = root.parents[2]
    _check_dir(base)
    instances = root.parents[1]
    if os.path.lexists(instances):
        _check_dir(instances, private=True)
    if os.path.lexists(root.parent) or os.path.lexists(resources.socket_path.parent):
        raise ActivationError("Shared owner identity already exists")
    for path in (config_path, attachments_path):
        if not Path(path).is_absolute():
            raise ActivationError("Shared owner input must be absolute")
    config_path, attachments_path = Path(config_path), Path(attachments_path)
    config = _capture_private_file(config_path.parent, config_path.name)
    attachments = _capture_private_file(attachments_path.parent, attachments_path.name)
    from .darwin_instances import _validate_shared_core_python, _verify_source_app

    _verify_source_app(Path(template_app))
    supervisor_python = _validate_shared_core_python(Path(supervisor_python))
    bridge_python = Path(bridge_python)
    if (
        not bridge_python.is_absolute()
        or not bridge_python.is_file()
        or not os.access(bridge_python, os.X_OK)
    ):
        raise ActivationError("Shared owner Bridge interpreter unavailable")
    from .darwin_owned_v2_bootstrap import _pairs

    document = json.loads(attachments.raw, object_pairs_hook=_pairs)
    if not isinstance(document, dict) or set(document) != {"attachments"}:
        raise ActivationError("invalid Shared attachment input")

    if not os.path.lexists(instances):
        instances.mkdir(mode=0o700)
    _check_dir(instances, private=True)
    root.parent.mkdir(mode=0o700)
    try:
        for path in (
            root,
            root / "data",
            root / "logs",
            directory,
            resources.state_dir,
            resources.lock_dir,
        ):
            path.mkdir(mode=0o700)
        _new_private_file(directory / "serverfs.toml", config.raw)
        candidate = _owner_candidate(
            identity,
            directory,
            extra=(
                config_path.parent,
                attachments_path.parent,
                supervisor_python.resolve().parent,
                bridge_python.resolve().parent,
            ),
        )
        result = _worker(
            bridge_python,
            directory,
            bridge_id,
            "stage",
            {
                "policy": render_request_from_config(candidate.workdirs, candidate.settings),
                "attachments": document["attachments"],
            },
        )
        if (
            _capture_private_file(config_path.parent, config_path.name) != config
            or _capture_private_file(attachments_path.parent, attachments_path.name) != attachments
            or _owner_candidate(
                identity,
                directory,
                extra=(
                    config_path.parent,
                    attachments_path.parent,
                    supervisor_python.resolve().parent,
                    bridge_python.resolve().parent,
                ),
            )
            != candidate
        ):
            raise ActivationError("Shared owner input changed")
        stage_shared_owner_app(bridge_id, template_app, supervisor_python, bridge_python)
    except BaseException:
        # Only this create-only, never registered installation is disposable.
        # Preserve it if the native manifest has already been published.
        if not os.path.lexists(root / "services.json"):
            shutil.rmtree(root.parent)
        raise
    return {
        "bridge_id": bridge_id,
        "state": "staged-not-registered",
        "cores": result["cores"],
        "binding_directory": str(directory / "initial-bindings"),
    }


def start_managed_shared_owner(bridge_id):
    """Start exactly a fresh staged independent owner, with signed readiness."""
    identity = InstanceIdentity(bridge_id, "owned", bridge_id)
    root = instance_service_home(identity)
    resources = named_owned_bridge_resources(identity)
    directory = resources.config_path.parent
    manifest = _read_private_json(root / "services.json", max_bytes=1_048_576)
    if (
        manifest.get("owner") != "v0.28-named-shared-owner"
        or manifest.get("bridge_mode") != "shared"
        or manifest.get("bridge_id") != bridge_id
        or manifest.get("instance_id") != bridge_id
        or set(manifest.get("services", {})) != {"agent-bridge"}
    ):
        raise ActivationError("fresh Shared owner manifest required")
    _manager_path(identity)
    python = Path(manifest["services"]["agent-bridge"]["bridge_python"])
    from .darwin_owned_bridge_supervisor import verified_bridge_command

    if not python.is_absolute() or not python.is_file() or not os.access(python, os.X_OK):
        raise ActivationError("Shared owner Bridge interpreter unavailable")
    first, attempted = True, False
    admitted = None

    def capture():
        nonlocal first
        if _read_private_json(root / "services.json", max_bytes=1_048_576) != manifest:
            raise ActivationError("Shared owner manifest changed")
        candidate = _owner_candidate(
            identity,
            directory,
            extra=(
                python.resolve().parent,
                Path(manifest["services"]["agent-bridge"]["executable"]).resolve().parent,
            ),
        )
        receipt = _worker(
            python,
            directory,
            bridge_id,
            "inspect",
            {"policy": render_request_from_config(candidate.workdirs, candidate.settings)},
        )
        bindings = tuple(
            _read_private_json(directory / "initial-bindings" / (i + ".json"), max_bytes=16_384)
            for i in receipt["cores"]
        )
        if any(os.path.lexists(root.parents[1] / i) for i in receipt["cores"]):
            raise ActivationError("Shared Core is already installed")
        if first:
            gate = read_record(resources.state_dir)
            if (
                gate.phase != "blocked"
                or gate.transaction != receipt["generation"]
                or gate.revision != owner_generation_revision(receipt["generation"])
                or runtime._manager(identity, "status", "agent-bridge")
                not in {
                    "not-registered",
                    "not-found",
                }
                or runtime.darwin_service._launchd_job_present(identity.macos_label("bridge"))
                is not False
                or os.path.lexists(resources.socket_path)
            ):
                raise ActivationError("fresh stopped Shared owner required")
            first = False
        return candidate, receipt, bindings

    before = None

    def publish(value):
        nonlocal before
        before = value

    def stop():
        status = runtime._manager(identity, "status", "agent-bridge")
        if attempted and status in {"enabled", "requires-approval"}:
            runtime._manager(identity, "unregister", "agent-bridge")
        elif status not in {"not-registered", "not-found"}:
            raise ActivationError("Shared owner registration differs")
        runtime._wait_component_stopped(identity, "bridge", timeout=20)
        if (
            runtime._manager(identity, "status", "agent-bridge")
            not in {"not-registered", "not-found"}
            or runtime.darwin_service._launchd_job_present(identity.macos_label("bridge"))
            is not False
            or os.path.lexists(resources.socket_path)
        ):
            raise ActivationError("Shared owner stop is unverified")

    def ready():
        if before is None:
            return None
        pid = runtime.darwin_service._launchd_job_pid(identity.macos_label("bridge"))
        birth = process_birth(pid)
        if birth is None:
            return None
        for binding in before[2]:
            for entry in binding["workdirs"]:
                client = CoreBridgeClientV2(
                    resources.socket_path,
                    bridge_id=bridge_id,
                    core_id=binding["core_id"],
                    key_id=binding["key_id"],
                    secret=bytes.fromhex(binding["secret_hex"]),
                    workdir_alias=entry["alias"],
                    policy_revision=entry["policy_revision"],
                    managed_generation=binding["generation"],
                    timeout_seconds=2,
                )
                if not asyncio.run(
                    probe_shared_v2_bridge(
                        client,
                        resources.socket_path,
                        require_private_parent=True,
                        require_task_list=True,
                    )
                ):
                    return None
        if (
            runtime.darwin_service._launchd_job_pid(identity.macos_label("bridge")) == pid
            and process_birth(pid) == birth
        ):
            return pid, birth
        return None

    def start():
        nonlocal attempted, admitted
        if Path(verified_bridge_command(identity)[0]) != python:
            raise ActivationError("Shared owner runtime differs")
        attempted = True
        if runtime._manager(identity, "register", "agent-bridge") != "enabled":
            raise ActivationError("Shared owner registration refused")
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            admitted = ready()
            if admitted is not None:
                return
            time.sleep(0.2)
        raise ActivationError("Shared owner readiness is unverified")

    result = apply_activation(
        resources.state_dir,
        capture=capture,
        revision_of=lambda v: owner_generation_revision(v[1]["generation"]),
        stop=stop,
        publish=publish,
        start=start,
        verify=lambda revision: (
            admitted is not None and ready() == admitted and capture() == before
        ),
    )
    return {
        "bridge_id": bridge_id,
        "configuration_state": "pending" if result.configuration_changed else "applied",
        "configuration_changed": result.configuration_changed,
        "effective_revision": result.revision,
    }
