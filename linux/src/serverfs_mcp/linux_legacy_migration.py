"""Translate actual legacy Docker slot policy without guessing defaults.

The planner converts exact effective legacy slot policy. The local staging
entry preserves the stopped legacy project and publishes a private managed
candidate; retiring the old Compose project remains an explicit operator
action. No container is created, removed or started by migration staging.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from .config import settings_from_env
from .linux_managed_core import MountBinding
from .managed_policy_input import _root_chain
from .native_config import NativeConfigError, parse_managed_config
from .workdirs import (
    ALIAS_RE,
    DISABLED_SENTINEL,
    SLOT_COUNT,
    Workdir,
    WorkdirError,
    _is_sentinel,
    _policy_for_slot,
    _validate_disabled_slot_overrides,
    parse_read_only,
)


class LegacyMigrationError(ValueError):
    """No equivalent managed file-only configuration can be proven."""


@dataclass(frozen=True)
class LegacyFilePolicy:
    toml: bytes = field(repr=False)
    bindings: tuple[MountBinding, ...]
    port: int
    bearer: str = field(repr=False)
    internal_origin: bool = False
    cloudflare_hostname: str | None = None


# These effective values can be carried over verbatim in native TOML.
_WORKDIR_FIELDS = {
    "allow_hidden",
    "disable_default_deny",
    "extra_deny_globs",
    "max_read_bytes",
    "max_read_lines",
    "max_write_bytes",
    "binary_transfer_enabled",
    "max_binary_transfer_bytes",
}


def plan_legacy_file_policy(record: dict, *, cloudflare: bool = False) -> LegacyFilePolicy:
    """Convert one inspected v0.27-style direct-HTTP, file-only container.

    Preserve effective global/per-slot limits and exact host mount identity.
    Reject unrepresentable settings, disabled sentinel mismatches, mount
    access disagreement, non-loopback ingress and any Bridge capability.
    No output contains a rendered credential or host path in repr/errors.
    """
    try:
        return _plan(record, cloudflare=cloudflare)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        NativeConfigError,
        WorkdirError,
    ):
        raise LegacyMigrationError("legacy policy cannot be migrated losslessly") from None


def plan_legacy_bridge_core(attachment, candidate, *, bridge_id: str, generation: str):
    """Prove the exact Core-facing projection before changing any selector.

    The caller supplies the pinned native TOML candidate and independently
    verified legacy attachment/owner authority. Provider configuration and
    grants are not inferred from Docker environment variables.
    """
    from .linux_managed_core import OwnedCoreIdentity, plan_owned_core

    try:
        owner = OwnedCoreIdentity(attachment.core_id, bridge_id, generation)
        record = attachment.record
        env = dict(item.split("=", 1) for item in record["Config"]["Env"])
        if (
            env.get("SERVERFS_LINUX_INSTANCE_ID") != owner.core_id
            or env.get("SERVERFS_LINUX_BRIDGE_ID") != owner.bridge_id
            or env.get("SERVERFS_AGENT_BRIDGE_ENABLED") != "true"
            or tuple(
                _root_chain(Path(mount["Source"]))
                for mount in sorted(record["Mounts"], key=lambda m: m["Destination"])
            )
            != attachment.root_identities
        ):
            raise ValueError
        legacy = _plan(
            record,
            cloudflare=any(
                peer["Config"]["Labels"]["com.docker.compose.service"] == "cloudflared"
                for peer in attachment.connectors
            ),
            bridge_candidate=candidate,
        )
        plan = plan_owned_core(candidate, legacy.bindings, owner=owner)
        enabled = {
            wd.alias
            for wd in candidate.workdirs
            if wd.agent_mode != "disabled" or wd.policy.repo_ops_enabled
        }
        expected = tuple(
            (item.alias, item.source, item.target)
            for item in plan.bindings
            if item.alias in enabled
        )
        if (
            plan.bindings != legacy.bindings
            or plan.recreate_core
            or expected != attachment.mounts
            or any(
                _root_chain(w.root) != chain
                for w, chain in zip(candidate.workdirs, candidate.root_chains, strict=True)
            )
        ):
            raise ValueError
        return legacy, plan
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        NativeConfigError,
        WorkdirError,
    ):
        raise LegacyMigrationError("legacy Bridge Core projection is not equivalent") from None


def require_legacy_owned_policy_match(document, workdirs, settings) -> None:
    """The blocked Owned candidate must meet the unchanged startup policy check."""
    from serverfs_agent_bridge.sync_config import _policy_matches

    from .agent_lifecycle import render_request_from_config

    if not _policy_matches(document, render_request_from_config(workdirs, settings)):
        raise LegacyMigrationError("legacy owner policy differs from Core TOML")


def _capture_legacy_core_policy(directory: Path, root: Path):
    from .managed_policy_input import capture_candidate

    return capture_candidate(
        directory,
        protected_directories=(
            directory.parent,
            Path(__file__).resolve().parents[2],
            Path("/run"),
            root.parent.parent,
        ),
    )


def stage_blocked_legacy_bridge_cores(
    bridge_id,
    *,
    expected,
    policies,
    owner_candidate,
    generation,
    verify_inhibited,
    connector_plans=None,
) -> None:
    """Bind exact native Core candidates to the already blocked owner stage.

    The local coordinator retains the original stop witness and owner lock.
    Candidate directories supply private TOML, not authority. This does not
    select a new image, create a Compose project or publish a live .env.
    """
    import os

    from serverfs_agent_bridge.managed_owner_state import _create_raw_at, generation_revision

    from .instance_operator import _private_bytes
    from .linux_legacy_bridge_inventory import require_legacy_docker_attachments_inhibited
    from .managed_activation import ActivationRecord, hold_activation, lock_active, read_record
    from .managed_policy_input import _directory

    root = Path.home() / ".config/serverfs-agent-bridge/instances" / bridge_id
    state = root / "bridge/state"
    stage = root / "legacy-v027-migration"
    owner_gate = ActivationRecord("blocked", generation_revision(generation), generation)
    bindings = dict(owner_candidate.bindings)
    connector_plans = {} if connector_plans is None else connector_plans
    if (
        not expected
        or set(connector_plans) != {entry.core_id for entry in expected if entry.connectors}
        or set(policies) != {entry.core_id for entry in expected}
        or set(bindings) != set(policies)
        or len(bindings) != len(owner_candidate.bindings)
    ):
        raise LegacyMigrationError("legacy Core candidate inventory differs")

    def check():
        verify_inhibited()
        require_legacy_docker_attachments_inhibited(bridge_id, expected)
        if (
            not lock_active(state)
            or read_record(state) != owner_gate
            or read_record(stage / "prepared/bridge/state") != owner_gate
            or _private_bytes(root, "config.json")
            != _private_bytes(stage / "prepared", "config.json")
            or json.loads(_private_bytes(root, "config.json")).get("managed_generation")
            != generation
            or _private_bytes(state, "core-grants.json")
            != _private_bytes(stage / "prepared/bridge/state", "core-grants.json")
        ):
            raise LegacyMigrationError("legacy owner fence differs")
        for entry in expected:
            core_id = entry.core_id
            directory, candidate = policies[core_id]
            if (
                directory.name != core_id
                or os.path.lexists(directory / ".env")
                or not lock_active(directory)
            ):
                raise LegacyMigrationError("legacy Core candidate is not privately inhibited")
            backup = stage / "backup/core-bindings" / core_id
            prepared = stage / "prepared/core-bindings" / core_id
            name = "core-bridge-binding.json"
            previous = json.loads(_private_bytes(backup, name, mode=0o400))
            live = _private_bytes(root / "core-bindings" / core_id, name, mode=0o400)
            projected = dict(previous)
            if "generation" in projected:
                raise LegacyMigrationError("legacy Core backup binding differs")
            if projected.get("schema_version") == 1:
                projected["workdirs"] = [
                    {
                        "alias": projected.pop("workdir_alias"),
                        "workdir_path": projected.pop("workdir_path"),
                        "policy_revision": projected.pop("policy_revision"),
                    }
                ]
            elif projected.get("schema_version") != 2:
                raise LegacyMigrationError("legacy Core backup binding differs")
            projected.update(schema_version=3, generation=generation)
            projected["workdirs"].sort(key=lambda row: row["alias"])
            if (
                json.loads(live) != bindings[core_id]
                or projected != bindings[core_id]
                or live != _private_bytes(prepared, name, mode=0o400)
                or _capture_legacy_core_policy(directory, root) != candidate
            ):
                raise LegacyMigrationError("legacy Core binding or policy changed")
            if entry.connectors:
                legacy, _ = plan_legacy_bridge_core(
                    entry, candidate, bridge_id=bridge_id, generation=generation
                )
                if (
                    _capture_legacy_bridge_connector_plan(entry, legacy, directory, root)
                    != (connector_plans[core_id])
                ):
                    raise LegacyMigrationError("legacy Connector authority changed")

    check()
    plans = tuple(
        (
            entry,
            *plan_legacy_bridge_core(
                entry, policies[entry.core_id][1], bridge_id=bridge_id, generation=generation
            ),
        )
        for entry in expected
    )
    for entry, _, _ in plans:
        for name in ("backup", "prepared"):
            directory = stage / name / "core-bindings" / entry.core_id
            with _directory(directory) as fd:
                if set(os.listdir(fd)) != {"core-bridge-binding.json"}:
                    raise LegacyMigrationError("legacy Core stage already exists")
    written = {}

    def verify_written():
        check()
        for path, raw in written.items():
            if _private_bytes(path.parent, path.name) != raw:
                raise LegacyMigrationError("legacy Core stage changed")

    for entry, legacy, plan in plans:
        backup = stage / "backup/core-bindings" / entry.core_id
        prepared = stage / "prepared/core-bindings" / entry.core_id
        artifacts = [
            (
                backup / "container.json",
                json.dumps(entry.record, sort_keys=True, separators=(",", ":")).encode(),
            ),
            (prepared / "serverfs.toml", legacy.toml),
            (prepared / "core.json", plan.payload),
        ]
        if entry.connectors:
            artifacts.append(
                (
                    backup / "connector-plan.json",
                    json.dumps(
                        connector_plans[entry.core_id], sort_keys=True, separators=(",", ":")
                    ).encode(),
                )
            )
        for path, raw in artifacts:
            verify_written()
            with _directory(path.parent) as fd:
                _create_raw_at(fd, path.name, raw, mode=0o600)
            written[path] = raw
            verify_written()
        gate = ActivationRecord("blocked", plan.revision, generation)
        with hold_activation(prepared) as write:
            verify_written()
            write(gate)
            if read_record(prepared) != gate:
                raise LegacyMigrationError("legacy Core stage fence differs")
        path = prepared / "activation.json"
        written[path] = _private_bytes(prepared, path.name)
        verify_written()
    verify_written()


def publish_blocked_legacy_bridge_cores(
    bridge_id,
    *,
    mode,
    expected,
    policies,
    owner_candidate,
    generation,
    image,
    verify_inhibited,
    connector_plans=None,
) -> None:
    """Publish the existing Compose selector last, without starting containers.

    Connector credentials and deployment selectors are copied only from the
    exact sealed, inhibited legacy project. No Connector is started here.
    The original native stop proof and all manager locks must remain held.
    A pinned target image is supplied by the local deployment caller.
    """
    import os
    import secrets
    from contextlib import ExitStack

    from serverfs_agent_bridge.linux_legacy_migration_stage import _replace_artifact
    from serverfs_agent_bridge.managed_owner_state import generation_revision

    from .instance_identity import InstanceIdentity
    from .instance_operator import LinuxOperator, _deployment, _private_bytes
    from .linux_legacy_bridge_inventory import require_legacy_docker_attachments_inhibited
    from .managed_activation import ActivationRecord, hold_activation, lock_active, read_record
    from .managed_policy_input import _directory

    root = Path.home() / ".config/serverfs-agent-bridge/instances" / bridge_id
    state = root / "bridge/state"
    stage = root / "legacy-v027-migration"
    gate = ActivationRecord("blocked", generation_revision(generation), generation)
    bindings = dict(owner_candidate.bindings)
    connector_plans = {} if connector_plans is None else connector_plans
    if (
        not expected
        or set(connector_plans) != {entry.core_id for entry in expected if entry.connectors}
        or mode not in {"owned", "shared"}
        or (mode == "owned" and len(expected) != 1)
        or set(policies) != {entry.core_id for entry in expected}
        or set(bindings) != set(policies)
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", image)
    ):
        raise LegacyMigrationError("unsupported legacy Core selector topology")

    def one(*args):
        rows = json.loads(LinuxOperator._docker(*args))
        if not isinstance(rows, list) or len(rows) != 1:
            raise LegacyMigrationError("legacy native inventory differs")
        return rows[0]

    def network(entry):
        project = InstanceIdentity(entry.core_id).linux_compose_project()
        ids = LinuxOperator._docker(
            "network", "ls", "-q", "--filter", f"label=com.docker.compose.project={project}"
        ).splitlines()
        return _legacy_network_inventory(
            entry.record, [one("network", "inspect", identifier) for identifier in ids], project
        )

    plans = {}
    selected = {}
    written = {}
    with ExitStack() as stack:
        for entry in expected:
            directory, candidate = policies[entry.core_id]
            if (
                directory.name != entry.core_id
                or not lock_active(directory)
                or set(os.listdir(directory)) != {"serverfs.toml", "activation.lock"}
            ):
                raise LegacyMigrationError("legacy Core installation target differs")
            legacy, plan = plan_legacy_bridge_core(
                entry, candidate, bridge_id=bridge_id, generation=generation
            )
            private = {}
            connector_seal = connector_plans.get(entry.core_id)
            if connector_seal is not None:
                observed, private = _capture_legacy_bridge_connector_plan(
                    entry, legacy, directory, root, include_private=True
                )
                if observed != connector_seal:
                    raise LegacyMigrationError("legacy Connector authority changed")
                networks = observed["network_ids"]
            else:
                networks = network(entry)
            backup = {
                "schema": 1 if set(networks) == {"default"} else 2,
                "instance_id": entry.core_id,
                "legacy": entry.record,
                "target_image": image,
                **(
                    {"network_id": networks["default"]}
                    if set(networks) == {"default"}
                    else {"network_ids": networks}
                ),
                "slots": [
                    {
                        "slot": b.slot,
                        "alias": b.alias,
                        "source": str(b.source),
                        "root_id": list(b.root_id),
                        "read_only": b.read_only,
                    }
                    for b in legacy.bindings
                ],
            }
            if connector_seal is not None:
                peers = {
                    p["Config"]["Labels"]["com.docker.compose.service"]: p for p in entry.connectors
                }
                if "openai-tunnel" in peers:
                    backup.update(
                        schema=4,
                        connectors=peers,
                        credential_sha256=connector_seal["credential_sha256"],
                    )
                else:
                    backup.update(
                        schema=3,
                        connector=peers["cloudflared"],
                        token_sha256=connector_seal["credential_sha256"]["cloudflare.token"],
                    )
            deployment = (
                f"SERVERFS_INSTALLATION_ID={secrets.token_hex(16)}\n"
                f"SERVERFS_IMAGE_ID={image}\n"
                f"SERVERFS_HTTP_PUBLISH_PORT={legacy.port}\n"
                f"SERVERFS_HTTP_API_KEY={legacy.bearer}\n"
                f"SERVERFS_BRIDGE_ID={bridge_id}\n"
                f"SERVERFS_BRIDGE_MODE={mode}\n"
                + ("SERVERFS_HTTP_INTERNAL_ORIGIN_ENABLED=true\n" if legacy.internal_origin else "")
                + (
                    "".join(f"{k}={v}\n" for k, v in sorted(connector_seal["deployment"].items()))
                    if connector_seal is not None
                    else ""
                )
            ).encode()
            _deployment(deployment)
            plans[entry.core_id] = (legacy, plan, networks, backup, deployment, private)

        def check():
            verify_inhibited()
            require_legacy_docker_attachments_inhibited(bridge_id, expected)
            target = one("image", "inspect", image)
            if (
                target.get("Id") != image
                or target.get("Config", {})
                .get("Labels", {})
                .get("io.modelcontextprotocol.server.name")
                != "io.github.NTLx/serverfs-mcp"
                or not lock_active(state)
                or read_record(state) != gate
                or read_record(stage / "prepared/bridge/state") != gate
                or _private_bytes(root, "config.json")
                != _private_bytes(stage / "prepared", "config.json")
                or json.loads(_private_bytes(root, "config.json")).get("managed_generation")
                != generation
                or _private_bytes(state, "core-grants.json")
                != _private_bytes(stage / "prepared/bridge/state", "core-grants.json")
            ):
                raise LegacyMigrationError("legacy owner or image fence differs")
            for entry in expected:
                core_id = entry.core_id
                directory, candidate = policies[core_id]
                legacy, plan, networks, _, deployment, private = plans[core_id]
                prepared = stage / "prepared/core-bindings" / core_id
                backup = stage / "backup/core-bindings" / core_id
                live = root / "core-bindings" / core_id
                name = "core-bridge-binding.json"
                if entry.connectors:
                    seal, current = _capture_legacy_bridge_connector_plan(
                        entry, legacy, directory, root, include_private=True
                    )
                    if (
                        seal != connector_plans[core_id]
                        or json.loads(_private_bytes(backup, "connector-plan.json")) != seal
                        or current != private
                    ):
                        raise LegacyMigrationError("sealed legacy Connector inputs differ")
                elif network(entry) != networks:
                    raise LegacyMigrationError("sealed legacy network differs")
                if (
                    not lock_active(directory)
                    or _capture_legacy_core_policy(directory, root) != candidate
                    or json.loads(_private_bytes(backup, "container.json")) != entry.record
                    or _private_bytes(prepared, "serverfs.toml") != legacy.toml
                    or _private_bytes(prepared, "core.json") != plan.payload
                    or read_record(prepared)
                    != ActivationRecord("blocked", plan.revision, generation)
                    or json.loads(_private_bytes(live, name, mode=0o400)) != bindings[core_id]
                    or _private_bytes(live, name, mode=0o400)
                    != _private_bytes(prepared, name, mode=0o400)
                ):
                    raise LegacyMigrationError("sealed legacy Core candidate differs")
                if core_id in selected:
                    if _private_bytes(directory, ".env") != deployment:
                        raise LegacyMigrationError("legacy Core selector changed")
                elif os.path.lexists(directory / ".env"):
                    raise LegacyMigrationError("legacy Core is already selected")
            for path, raw in written.items():
                if _private_bytes(path.parent, path.name) != raw:
                    raise LegacyMigrationError("legacy Core publication changed")

        check()
        for entry in expected:
            directory, _ = policies[entry.core_id]
            legacy, plan, _, backup, deployment, private = plans[entry.core_id]
            derived = directory / "derived"
            check()
            with _directory(directory) as fd:
                os.mkdir("derived", 0o700, dir_fd=fd)
                os.fsync(fd)
            write = stack.enter_context(hold_activation(derived))
            for relative, raw in (
                (Path(_BACKUP), json.dumps(backup, sort_keys=True).encode()),
                (Path("derived/core.json"), plan.payload),
                *((Path(name), raw) for name, raw in sorted(private.items())),
            ):
                check()
                _replace_artifact(directory, relative, raw, 0o600, None)
                written[directory / relative] = raw
                check()
            if read_migration_slots(directory) != legacy.bindings:
                raise LegacyMigrationError("legacy slot backup differs")
            write(ActivationRecord("blocked", plan.revision, generation))
            written[derived / "activation.json"] = _private_bytes(derived, "activation.json")
            check()
            _replace_artifact(directory, Path(".env"), deployment, 0o600, None)
            selected[entry.core_id] = deployment
            check()
            operator = LinuxOperator(entry.core_id, base=directory.parent)
            if (
                operator._capture() != policies[entry.core_id][1]
                or operator._previous(None) != legacy.bindings
                or read_record(derived) != ActivationRecord("blocked", plan.revision, generation)
            ):
                raise LegacyMigrationError("legacy Core selector is unverified")
        check()


def _legacy_project_records(entry):
    return {p["Id"]: p for p in (entry.record, *entry.connectors)}


def _legacy_project_networks(operator, entry, identifiers):
    peers = {p["Config"]["Labels"]["com.docker.compose.service"]: p for p in entry.connectors}
    return _legacy_network_inventory(
        entry.record,
        [operator._one("network", "inspect", i) for i in identifiers],
        operator.project,
        connector=peers.get("cloudflared"),
        openai=peers.get("openai-tunnel"),
    )


def _selected_connector_seal(operator, entry, legacy, backup, backup_core):
    """Prove published Connector selectors against original native and sealed authority."""
    from .instance_operator import _private_bytes
    from .linux_managed_connector import DEPLOYMENT_KEYS

    values = {k: v for k, v in operator.deployment.items() if k in DEPLOYMENT_KEYS}
    if not entry.connectors:
        if values or operator.connectors or backup["schema"] not in {1, 2}:
            raise LegacyMigrationError("unexpected migrated Connector selection")
        return None
    seal = json.loads(_private_bytes(backup_core, "connector-plan.json"))
    current = _capture_legacy_bridge_connector_plan(
        entry, legacy, operator.root, operator.bridge_root
    )
    if (
        seal != current
        or values != seal["deployment"]
        or set(operator.connectors) != set(seal["connectors"])
        or backup["network_ids"] != seal["network_ids"]
    ):
        raise LegacyMigrationError("selected legacy Connector authority differs")
    if backup["schema"] == 3:
        saved = {"cloudflared": backup["connector"]}
        hashes = {"cloudflare.token": backup["token_sha256"]}
    elif backup["schema"] == 4:
        saved = backup["connectors"]
        hashes = backup["credential_sha256"]
    else:
        raise LegacyMigrationError("legacy Connector backup schema differs")
    if {k: json.loads(json.dumps(_migration_identity(v))) for k, v in saved.items()} != seal[
        "connectors"
    ] or hashes != seal["credential_sha256"]:
        raise LegacyMigrationError("legacy Connector backup authority differs")
    _check_selected_connector_inputs(operator, seal, backup_core)
    return seal


def _check_selected_connector_inputs(operator, seal, backup_core):
    from .instance_operator import _private_bytes

    if _private_bytes(operator.root, ".env") != operator.raw:
        raise LegacyMigrationError("migrated deployment selector changed")
    if seal is None:
        return
    if json.loads(_private_bytes(backup_core, "connector-plan.json")) != seal:
        raise LegacyMigrationError("sealed legacy Connector plan changed")
    for name, digest in seal["credential_sha256"].items():
        if hashlib.sha256(_private_bytes(operator.root, name)).hexdigest() != digest:
            raise LegacyMigrationError("selected legacy Connector credential changed")
    for connector in operator.connectors.values():
        if operator._one("image", "inspect", connector.image).get("Id") != connector.image:
            raise LegacyMigrationError("selected legacy Connector image differs")


def _retire_inhibited_legacy_project(operator, entry, network, ids):
    """Remove only the proven exact stopped project; never start a Connector."""
    from .managed_activation import ActivationError

    records = _legacy_project_records(entry)
    if (
        set(ids("container")) != set(records)
        or _legacy_project_networks(operator, entry, ids("network")) != network
    ):
        raise ActivationError("legacy project retirement preflight differs")
    remaining = set(records)
    # Retire Connectors before their Core. No force/down or unrelated containers.
    for record in (*entry.connectors, entry.record):
        identifier = record["Id"]
        current = operator._one("container", "inspect", identifier)
        if (
            _migration_identity(current) != _migration_identity(records[identifier])
            or current["State"]["Running"]
            or current["HostConfig"]["RestartPolicy"] != {"Name": "no", "MaximumRetryCount": 0}
            or set(ids("container")) != remaining
        ):
            raise ActivationError("legacy stopped project identity changed")
        operator._docker("rm", identifier)
        remaining.remove(identifier)
    if ids("container") or _legacy_project_networks(operator, entry, ids("network")) != network:
        raise ActivationError("legacy project retirement differs")
    for name, identifier in network.items():
        item = operator._one("network", "inspect", identifier)
        if item.get("Containers") or item["Name"] != f"{operator.project}_{name}":
            raise ActivationError("legacy network is occupied")
        operator._docker("network", "rm", identifier)
    if ids("container") or ids("network"):
        raise ActivationError("legacy project remains present")


def activate_migrated_owned_core(operator) -> dict:
    """First admission of a fully published, stopped Owned pair.

    The existing operator owns the Docker project, and the selected installed
    Bridge worker owns systemd. A partial migration or failed activation must
    not be silently adopted or retried. Connector admission is independent;
    this transaction leaves migrated Connectors stopped.
    """
    import os
    import time

    from .agent_lifecycle import render_request_from_config
    from .instance_operator import _private_bytes, _publish
    from .linux_legacy_bridge_inventory import (
        capture_stopped_legacy_docker_attachments,
        require_legacy_docker_attachments_inhibited,
    )
    from .managed_activation import (
        ActivationError,
        ActivationFailed,
        ActivationRecord,
        hold_activation,
        owner_generation_revision,
        read_record,
    )
    from .managed_http_probe import verify_owned_core
    from .managed_operator import OperatorRefusal

    bridge = operator.bridge_id
    core = operator.identity.instance_id
    if (
        bridge is None
        or operator.bridge_mode != "owned"
        or operator.ingress
        or operator.base != Path.home() / ".config/serverfs/instances"
    ):
        raise LegacyMigrationError("unsupported migrated Owned topology")
    root = operator.bridge_root
    state = root / "bridge/state"
    prepared = root / "legacy-v027-migration/prepared"
    staged_core = prepared / "core-bindings" / core
    backup_core = root / "legacy-v027-migration/backup/core-bindings" / core
    app = Path.home() / ".local/share/serverfs-agent-bridge/instances" / bridge
    project_filter = f"label=com.docker.compose.project={operator.project}"
    docker = operator._docker

    def ids(kind):
        return docker(
            *(
                ("ps", "-aq", "--no-trunc")
                if kind == "container"
                else ("network", "ls", "-q", "--no-trunc")
            ),
            "--filter",
            project_filter,
        ).splitlines()

    with (
        hold_activation(app, _lock_name=".deployment.lock"),
        hold_activation(operator.derived) as write_core,
        hold_activation(state) as write_owner,
    ):
        core_gate = read_record(operator.derived)
        generation = core_gate.transaction
        owner_gate = ActivationRecord("blocked", owner_generation_revision(generation), generation)
        if (
            core_gate.phase != "blocked"
            or read_record(state) != owner_gate
            or read_record(staged_core) != core_gate
            or read_record(prepared / "bridge/state") != owner_gate
            or os.path.lexists(operator.root / "compose.json")
        ):
            raise LegacyMigrationError("legacy initial activation fence differs")
        raw_backup = _private_bytes(operator.root, _BACKUP)
        backup = json.loads(raw_backup)
        old = backup["legacy"]
        saved = json.loads(_private_bytes(backup_core, "container.json"))
        if saved != old:
            raise LegacyMigrationError("legacy Core native backup differs")
        previous = read_migration_slots(operator.root, bridge_id=bridge, image=operator.image)
        attached = capture_stopped_legacy_docker_attachments(bridge)
        if (
            len(attached) != 1
            or attached[0].core_id != core
            or _migration_identity(attached[0].record) != _migration_identity(old)
            or set(ids("container")) != set(_legacy_project_records(attached[0]))
        ):
            raise LegacyMigrationError("legacy stopped project differs")
        network = _legacy_project_networks(operator, attached[0], ids("network"))
        if network != (
            {"default": backup["network_id"]} if backup["schema"] == 1 else backup["network_ids"]
        ):
            raise LegacyMigrationError("legacy network backup differs")
        candidate = operator._capture()
        legacy, plan = plan_legacy_bridge_core(
            attached[0], candidate, bridge_id=bridge, generation=generation
        )
        if (
            legacy.bindings != previous
            or plan.revision != core_gate.revision
            or legacy.port != operator.port
            or legacy.bearer != operator.deployment["SERVERFS_HTTP_API_KEY"]
            or legacy.internal_origin
            != (operator.deployment.get("SERVERFS_HTTP_INTERNAL_ORIGIN_ENABLED") == "true")
        ):
            raise LegacyMigrationError("legacy Core plan differs")
        connector_seal = _selected_connector_seal(
            operator, attached[0], legacy, backup, backup_core
        )
        slots = operator._owner_slots(candidate, plan)
        request = render_request_from_config(candidate.workdirs, candidate.settings)
        payload = {"request": request, "slots": slots}
        compose = operator._validate_compose(plan)
        binding = Path("core-bindings") / core / "core-bridge-binding.json"
        artifact_modes = {
            Path("config.json"): 0o600,
            Path("bridge/state/core-grants.json"): 0o600,
            Path("owner-installation.json"): 0o400,
            Path("owner-scope.json"): 0o600,
            binding: 0o400,
        }

        def check_inputs():
            operator._image_check()
            _check_selected_connector_inputs(operator, connector_seal, backup_core)
            if (
                operator._capture() != candidate
                or _private_bytes(operator.root, _BACKUP) != raw_backup
                or _private_bytes(backup_core, "container.json")
                != json.dumps(saved, sort_keys=True, separators=(",", ":")).encode()
                or _private_bytes(staged_core, "serverfs.toml") != legacy.toml
                or _private_bytes(operator.root, "serverfs.toml") != legacy.toml
                or _private_bytes(staged_core, "core.json") != plan.payload
                or _private_bytes(operator.derived, "core.json") != plan.payload
                or any(
                    _private_bytes(root / path.parent, path.name, mode=mode)
                    != _private_bytes(prepared / path.parent, path.name, mode=mode)
                    for path, mode in artifact_modes.items()
                )
                or operator._validate_compose(plan) != compose
            ):
                raise LegacyMigrationError("sealed legacy activation inputs differ")

        def inspect_owner():
            if read_record(state) != owner_gate or read_record(operator.derived) != core_gate:
                raise LegacyMigrationError("legacy activation fence changed")
            observed = operator._owner_worker("inspect-staged", payload)
            if observed["generation"] != generation or observed["slots"] != slots:
                raise LegacyMigrationError("staged owner receipt differs")
            return observed

        check_inputs()
        owner = inspect_owner()
        require_legacy_docker_attachments_inhibited(bridge, attached)
        if (
            _legacy_project_networks(operator, attached[0], ids("network")) != network
            or _selected_connector_seal(operator, attached[0], legacy, backup, backup_core)
            != connector_seal
            or inspect_owner() != owner
        ):
            raise LegacyMigrationError("legacy native topology changed before retirement")
        started_owner = started_core = False
        try:
            _retire_inhibited_legacy_project(operator, attached[0], network, ids)
            operator._network_check()
            check_inputs()
            if inspect_owner() != owner:
                raise ActivationError("staged owner changed after retirement")
            _publish(operator.root, "compose.json", compose.encode())
            write_owner(ActivationRecord("authorized", owner_gate.revision, generation))
            started_owner = True
            operation = {"generation": generation, "transaction": generation}
            operator._owner_worker("start-staged", operation)

            def ready_owner():
                observed = operator._owner_worker(
                    "verify", {"request": request, "transaction": generation}
                )
                if {key: observed[key] for key in ("generation", "slots", "revision")} != {
                    key: owner[key] for key in ("generation", "slots", "revision")
                } or not operator._signed_owner_ready(generation, slots):
                    raise ActivationError("migrated owner readiness differs")
                return observed

            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                try:
                    live = ready_owner()
                except (OperatorRefusal, ActivationError, OSError):
                    time.sleep(0.25)
                else:
                    break
            else:
                raise ActivationError("migrated owner readiness unverified")
            check_inputs()
            if _private_bytes(operator.root, "compose.json") != compose.encode():
                raise ActivationError("derived Compose declaration changed")
            write_core(ActivationRecord("authorized", core_gate.revision, generation))
            started_core = True
            operator._compose(
                "up",
                "-d",
                "--no-deps",
                "--no-build",
                "--pull",
                "never",
                "serverfs-mcp",
                document=compose,
            )
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                record = operator._container()
                if record and record["State"]["Running"] and operator._anonymous_401():
                    if (
                        record["Id"] == old["Id"]
                        or operator._previous(record) != plan.bindings
                        or operator._receipt(record) != plan.revision
                        or not verify_owned_core(operator.port, legacy.bearer, candidate.workdirs)
                        or ready_owner() != live
                    ):
                        raise ActivationError("migrated Core readiness differs")
                    check_inputs()
                    after = operator._container()
                    if (
                        after is None
                        or not after["State"]["Running"]
                        or (after["Id"], after["State"]["StartedAt"])
                        != (record["Id"], record["State"]["StartedAt"])
                    ):
                        raise ActivationError("migrated Core identity changed")
                    break
                time.sleep(0.25)
            else:
                raise ActivationError("migrated Core readiness unverified")
            if any(identity is not None for identity, _ in operator._connector_identity().values()):
                raise ActivationError("Connector started during migrated Core activation")
            write_owner(ActivationRecord("applied", owner_gate.revision, generation))
            write_core(ActivationRecord("applied", core_gate.revision, generation))
        except Exception:  # noqa: BLE001 - retain failed fence and redact diagnostics
            safe = True
            for write, gate in ((write_core, core_gate), (write_owner, owner_gate)):
                try:
                    write(ActivationRecord("failed", gate.revision, generation))
                except Exception:  # noqa: BLE001
                    safe = False
            if started_core:
                try:
                    record = operator._container()
                    if record and record["State"]["Running"]:
                        docker("stop", "-t", "10", record["Id"])
                    record = operator._container()
                    if record and record["State"]["Running"]:
                        safe = False
                except Exception:  # noqa: BLE001
                    safe = False
            if started_owner:
                try:
                    operator._owner_worker(
                        "stop", {"generation": generation, "transaction": generation}
                    )
                except Exception:  # noqa: BLE001
                    safe = False
            raise ActivationFailed(
                "migrated Owned activation failed; recovery required"
                if safe
                else "migrated Owned activation recovery unverified"
            ) from None
    return {"effective_revision": core_gate.revision, "configuration_changed": False}


def activate_migrated_shared_owner(manager):
    """First admission of the sealed, stopped Shared topology.

    Reuse the normal Shared commit transaction and installed owner worker.
    The independently supplied owner TOML must match the retained authority;
    no old project is retired until the whole topology is preflighted.
    """
    import os
    import time

    from .agent_lifecycle import render_request_from_config
    from .instance_operator import LinuxOperator, _private_bytes, _publish
    from .linux_legacy_bridge_inventory import (
        capture_stopped_legacy_docker_attachments,
        require_legacy_docker_attachments_inhibited,
    )
    from .managed_activation import (
        ActivationError,
        ActivationRecord,
        apply_shared_activation,
        owner_generation_revision,
        read_record,
        read_shared_probe_token,
    )
    from .managed_http_probe import verify_owned_core
    from .managed_operator import OperatorRefusal
    from .managed_policy_input import capture_policy
    from .native_config import parse_managed_config

    bridge, root = manager.bridge_id, manager.root
    if manager.base != Path.home() / ".config/serverfs/instances":
        raise LegacyMigrationError("unsupported migrated Shared topology")
    state, commit = root / "bridge/state", root / "bridge/run"
    prepared = root / "legacy-v027-migration/prepared"
    backup = root / "legacy-v027-migration/backup"
    gate = read_record(state)
    generation = gate.transaction
    if gate != ActivationRecord("blocked", owner_generation_revision(generation), generation):
        raise LegacyMigrationError("legacy Shared owner fence differs")
    installed = manager._installed_cores()
    attached = capture_stopped_legacy_docker_attachments(bridge)
    entries = {e.core_id: e for e in attached}
    if not entries or set(installed) != set(entries):
        raise LegacyMigrationError("legacy Shared attachment inventory differs")
    ops = {i: LinuxOperator(i, base=manager.base) for i in sorted(entries)}
    docker = LinuxOperator._docker
    policy = capture_policy(root)
    owner_request = render_request_from_config(*parse_managed_config(policy.raw))
    plans, candidates, records, networks, documents, slots, backups = {}, {}, {}, {}, {}, {}, {}
    connector_seals, legacy_policies = {}, {}
    for i, op in ops.items():
        if op.raw != installed[i] or op.ingress:
            raise LegacyMigrationError("unsupported migrated Shared Core topology")
        backups[i] = _private_bytes(op.root, _BACKUP)
        saved = json.loads(backups[i])
        records[i] = saved["legacy"]
        if json.loads(_private_bytes(backup / "core-bindings" / i, "container.json")) != records[
            i
        ] or _migration_identity(entries[i].record) != _migration_identity(records[i]):
            raise LegacyMigrationError("legacy Shared Core native backup differs")
        networks[i] = (
            {"default": saved["network_id"]} if saved["schema"] == 1 else saved["network_ids"]
        )
        candidates[i] = op._capture()
        legacy, plans[i] = plan_legacy_bridge_core(
            entries[i], candidates[i], bridge_id=bridge, generation=generation
        )
        if (
            legacy.bindings != read_migration_slots(op.root, bridge_id=bridge, image=op.image)
            or legacy.port != op.port
            or legacy.bearer != op.deployment["SERVERFS_HTTP_API_KEY"]
            or legacy.internal_origin
            != (op.deployment.get("SERVERFS_HTTP_INTERNAL_ORIGIN_ENABLED") == "true")
        ):
            raise LegacyMigrationError("legacy Shared Core plan differs")
        legacy_policies[i] = legacy
        connector_seals[i] = _selected_connector_seal(
            op, entries[i], legacy, saved, backup / "core-bindings" / i
        )
        documents[i] = op._validate_compose(plans[i])
        slots[i] = op._owner_slots(candidates[i], plans[i])
    request = {
        "owner_request": owner_request,
        "core_requests": {
            i: render_request_from_config(c.workdirs, c.settings) for i, c in candidates.items()
        },
        "generation": generation,
    }
    expected_owner = {"generation": generation, "invocation": None, "cores": slots}
    artifact_modes = {
        Path("config.json"): 0o600,
        Path("bridge/state/core-grants.json"): 0o600,
        Path("owner-installation.json"): 0o400,
        Path("owner-scope.json"): 0o600,
        Path("attachments.json"): 0o600,
        **{Path("core-bindings") / i / "core-bridge-binding.json": 0o400 for i in ops},
    }
    artifacts = {
        path: _private_bytes(prepared / path.parent, path.name, mode=mode)
        for path, mode in artifact_modes.items()
    }
    core_gates = {i: ActivationRecord("blocked", p.revision, generation) for i, p in plans.items()}
    published = set()
    first = True
    owner_ready = None

    def ids(i, kind):
        args = (
            ("ps", "-aq", "--no-trunc")
            if kind == "container"
            else ("network", "ls", "-q", "--no-trunc")
        )
        return docker(
            *args, "--filter", f"label=com.docker.compose.project={ops[i].project}"
        ).splitlines()

    def native_networks(i):
        op = ops[i]
        return _legacy_project_networks(op, entries[i], ids(i, "network"))

    def check_native():
        require_legacy_docker_attachments_inhibited(bridge, attached)
        for i in ops:
            if (
                set(ids(i, "container")) != set(_legacy_project_records(entries[i]))
                or native_networks(i) != networks[i]
                or _selected_connector_seal(
                    ops[i],
                    entries[i],
                    legacy_policies[i],
                    json.loads(backups[i]),
                    backup / "core-bindings" / i,
                )
                != connector_seals[i]
            ):
                raise LegacyMigrationError("legacy Shared native project differs")

    def staged_owner(transaction):
        if (
            manager._worker("inspect-staged", {**request, "transaction": transaction})
            != expected_owner
        ):
            raise LegacyMigrationError("staged Shared owner receipt differs")

    def capture():
        nonlocal first
        if (
            manager._installed_cores() != installed
            or capture_policy(root) != policy
            or read_record(prepared / "bridge/state") != gate
            or any(
                _private_bytes(root / p.parent, p.name, mode=mode) != artifacts[p]
                or _private_bytes(prepared / p.parent, p.name, mode=mode) != artifacts[p]
                for p, mode in artifact_modes.items()
            )
        ):
            raise LegacyMigrationError("sealed Shared owner inputs differ")
        for i, op in ops.items():
            staged = prepared / "core-bindings" / i
            op._image_check()
            _check_selected_connector_inputs(op, connector_seals[i], backup / "core-bindings" / i)
            if (
                op._capture() != candidates[i]
                or _private_bytes(op.root, _BACKUP) != backups[i]
                or json.loads(_private_bytes(backup / "core-bindings" / i, "container.json"))
                != records[i]
                or _private_bytes(staged, "serverfs.toml") != candidates[i].snapshot.raw
                or _private_bytes(staged, "core.json") != plans[i].payload
                or _private_bytes(op.derived, "core.json") != plans[i].payload
                or read_record(staged) != core_gates[i]
                or op._validate_compose(plans[i]) != documents[i]
                or (
                    _private_bytes(op.root, "compose.json") != documents[i].encode()
                    if i in published
                    else os.path.lexists(op.root / "compose.json")
                )
            ):
                raise LegacyMigrationError("sealed Shared Core inputs differ")
        if first:
            if read_record(state) != gate or any(
                read_record(op.derived) != core_gates[i] for i, op in ops.items()
            ):
                raise LegacyMigrationError("legacy Shared initial fence differs")
            check_native()
            staged_owner(generation)
            check_native()
            first = False
        return generation

    def stop_core(i):
        op = ops[i]
        if i not in published:
            current = ids(i, "container")
            old = _legacy_project_records(entries[i])
            if set(current) - set(old):
                raise ActivationError("legacy Shared project contains a foreign component")
            for identifier in current:
                record = op._one("container", "inspect", identifier)
                if (
                    _migration_identity(record) != _migration_identity(old[identifier])
                    or record["State"]["Running"]
                    or record["HostConfig"]["RestartPolicy"]
                    != {"Name": "no", "MaximumRetryCount": 0}
                ):
                    raise ActivationError("legacy Shared project stop differs")
            return
        record = op._container()
        if record and record["State"]["Running"]:
            docker("stop", "-t", "10", record["Id"])
        after = op._container()
        if after and after["State"]["Running"]:
            raise ActivationError("migrated Shared Core stop differs")

    def operation():
        return {"generation": generation, "transaction": read_record(state).transaction}

    def stop_owner():
        if read_record(state).phase == "failed":
            if manager._worker("stop", operation()) != {"state": "stop"}:
                raise ActivationError("Shared Owner stop unverified")
        else:
            staged_owner(read_record(state).transaction)

    def publish(selected_generation, transaction):
        if selected_generation != generation or read_record(state).transaction != transaction:
            raise ActivationError("legacy Shared transaction differs")
        check_native()
        for i, op in ops.items():
            _retire_inhibited_legacy_project(
                op, entries[i], networks[i], lambda kind, core_id=i: ids(core_id, kind)
            )
            op._network_check()
            _publish(op.root, "compose.json", documents[i].encode())
            published.add(i)

    def start_owner():
        if manager._worker("start", operation()) != {"state": "start"}:
            raise ActivationError("Shared Owner start unverified")

    def verify_owner(revision):
        nonlocal owner_ready
        if revision != gate.revision:
            return False
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                receipt = manager._worker("verify", operation())
                invocation = receipt["invocation"]
                if (
                    {**receipt, "invocation": None} != expected_owner
                    or not re.fullmatch(r"[0-9a-f]{32}", invocation)
                    or (owner_ready is not None and receipt != owner_ready)
                ):
                    return False
                if all(op._signed_owner_ready(generation, slots[i]) for i, op in ops.items()):
                    if manager._worker("verify", operation()) == receipt:
                        owner_ready = receipt
                        return True
            except (OperatorRefusal, OSError, ValueError):
                pass
            time.sleep(0.25)
        return False

    def start_core(i):
        op = ops[i]
        if i not in published or ids(i, "container"):
            raise ActivationError("migrated Shared Core project is occupied")
        op._network_check()
        op._compose(
            "up",
            "-d",
            "--no-deps",
            "--no-build",
            "--pull",
            "never",
            "serverfs-mcp",
            document=documents[i],
        )

    def verify_core(i, revision):
        op = ops[i]
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            record = op._container()
            if record and record["State"]["Running"] and op._anonymous_401():
                _, token = read_shared_probe_token(commit)
                if (
                    record["Id"] == records[i]["Id"]
                    or op._previous(record) != plans[i].bindings
                    or op._receipt(record) != revision
                    or op._record_mode(record) != "managed-shared"
                    or not verify_owned_core(
                        op.port,
                        op.deployment["SERVERFS_HTTP_API_KEY"],
                        candidates[i].workdirs,
                        probe_token=token,
                    )
                ):
                    return False
                after = op._container()
                return (
                    after is not None
                    and after["State"]["Running"]
                    and (after["Id"], after["State"]["StartedAt"])
                    == (record["Id"], record["State"]["StartedAt"])
                    and op._receipt(after) == revision
                    and all(identity is None for identity, _ in op._connector_identity().values())
                )
            time.sleep(0.25)
        return False

    results = apply_shared_activation(
        {i: op.derived for i, op in ops.items()},
        state,
        commit_directory=commit,
        capture=capture,
        revisions_of=lambda _: ({i: p.revision for i, p in plans.items()}, gate.revision),
        stop_core=stop_core,
        stop_owner=stop_owner,
        publish=publish,
        start_owner=start_owner,
        verify_owner=verify_owner,
        start_core=start_core,
        verify_core=verify_core,
    )
    if any(result.configuration_changed for result in results.values()):
        raise ActivationError("migrated Shared inputs changed")
    observed = manager.validate()
    if observed.generation != generation or observed.configuration_changed:
        raise ActivationError("migrated Shared topology differs")
    return observed


def _plan(record, *, cloudflare, bridge_candidate=None):
    cfg, host = record["Config"], record["HostConfig"]
    pairs = [item.split("=", 1) for item in cfg["Env"]]
    env = dict(pairs)
    if len(env) != len(pairs):
        raise ValueError
    if (
        "SERVERFS_CORE_POLICY_MODE" in env
        or cfg["Labels"].get("com.docker.compose.service") != "serverfs-mcp"
        or cfg["Labels"].get("io.github.ntlx.serverfs.installation") is not None
        or host.get("Privileged")
    ):
        raise ValueError
    ports = host["PortBindings"]
    if set(ports) != {"8000/tcp"} or len(ports["8000/tcp"]) != 1:
        raise ValueError
    published = ports["8000/tcp"][0]
    port = int(published["HostPort"])
    if published["HostIp"] != "127.0.0.1" or not 1 <= port <= 65535:
        raise ValueError

    old = settings_from_env(env)
    loopback = f"127.0.0.1:{port}"
    hosts = old.http_allowed_hosts
    internal_origin = "serverfs-mcp:8000" in hosts
    required = {loopback, "serverfs-mcp:8000"} if internal_origin else {loopback}
    public = set(hosts) - required
    hostname = None
    if cloudflare:
        from .linux_managed_connector import HOST_KEY, IMAGE_KEY, validate_deployment

        if not internal_origin or len(public) != 1:
            raise ValueError
        hostname = next(iter(public))
        validate_deployment({HOST_KEY: hostname, IMAGE_KEY: "sha256:" + "0" * 64})
        required.add(hostname)
    if len(set(hosts)) != len(hosts) or set(hosts) != required:
        raise ValueError
    expected = settings_from_env(
        {
            "SERVERFS_HTTP_API_KEY": old.http_api_key,
            "SERVERFS_HTTP_ALLOWED_HOSTS": ",".join(hosts),
            "SERVERFS_HTTP_HOST": "0.0.0.0",
            "SERVERFS_HTTP_PORT": "8000",
        }
    )
    # Unrepresented server-wide options must be equivalent, not silently
    # reset. File ingress/Bridge, OAuth and non-default search/list limits
    # need their own migration support. Local binary transfers retain their limits.
    projected = replace(
        expected, log_level=old.log_level, **{key: getattr(old, key) for key in _WORKDIR_FIELDS}
    )
    if bridge_candidate is not None:
        projected = replace(
            projected,
            agent_bridge_enabled=True,
            linux_v0250_bridge_binding_file=(
                "/run/serverfs-core-bridge-binding/core-bridge-binding.json"
            ),
            agent_mode=old.agent_mode,
            agent_runtimes=old.agent_runtimes,
        )
    if (
        old != projected
        or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", old.http_api_key)
        or env.get("SERVERFS_OTEL_METRICS_ENABLED", "").lower() not in {"", "false", "0"}
    ):
        raise ValueError

    mounts = {}
    bridge_mounts = set()
    for mount in record["Mounts"]:
        if bridge_candidate is not None and mount["Destination"] in {
            "/run/serverfs-agent-bridge",
            "/run/serverfs-agent-locks",
            "/run/serverfs-core-bridge-binding",
        }:
            if mount["Type"] != "bind" or mount["RW"] is not False:
                raise ValueError
            if mount["Destination"] in bridge_mounts:
                raise ValueError
            bridge_mounts.add(mount["Destination"])
            continue
        match = re.fullmatch(r"/workdirs/(0[1-9]|1[0-6])", mount["Destination"])
        if match is None or mount["Type"] != "bind" or type(mount["RW"]) is not bool:
            raise ValueError
        slot = int(match.group(1))
        if slot in mounts:
            raise ValueError
        source = Path(mount["Source"])
        chain = _root_chain(source)
        mounts[slot] = (source, chain[-1], mount["RW"])
    if set(mounts) != set(range(1, SLOT_COUNT + 1)) or (
        bridge_candidate is not None and len(bridge_mounts) != 3
    ):
        raise ValueError

    lines = ["[server]", "log_level = " + json.dumps(old.log_level)]
    workdirs = []
    bindings = []
    aliases = set()
    for slot, (source, identity, writable) in sorted(mounts.items()):
        prefix = f"WORKDIR_{slot:02d}_"
        alias = env.get(prefix + "ALIAS", "").strip()
        ro = parse_read_only(slot, env.get(prefix + "READ_ONLY", ""))
        sentinel = _is_sentinel(slot, source, source / DISABLED_SENTINEL, alias)
        if writable == ro:
            raise ValueError
        if not alias:
            if not sentinel or not ro:
                raise ValueError
            _validate_disabled_slot_overrides(slot, env)
            continue
        if sentinel or alias in aliases or not ALIAS_RE.fullmatch(alias):
            raise ValueError
        aliases.add(alias)
        policy = _policy_for_slot(slot, env, old)
        if bridge_candidate is None and (
            policy.agent_mode != "disabled" or policy.agent_runtimes or policy.repo_ops_enabled
        ):
            raise ValueError
        description = env.get(prefix + "DESCRIPTION", "").strip() or None
        wd = Workdir(alias, source, description, ro, policy=policy)
        workdirs.append(wd)
        bindings.append(MountBinding(slot, alias, source, identity, ro))
        lines.extend(("", "[[workdirs]]"))
        fields = {"alias": alias, "path": str(source), "read_only": ro}
        if description is not None:
            fields["description"] = description
        fields.update({k: v for k, v in asdict(policy).items() if k in _WORKDIR_FIELDS})
        lines.extend(
            f"{key} = {json.dumps(value, ensure_ascii=False)}" for key, value in fields.items()
        )

    if not bindings:
        raise ValueError
    raw = (
        ("\n".join(lines) + "\n").encode()
        if bridge_candidate is None
        else bridge_candidate.snapshot.raw
    )
    parsed, settings = parse_managed_config(raw)
    if (
        (bridge_candidate is None and parsed != workdirs)
        or {item.alias: item for item in parsed} != {item.alias: item for item in workdirs}
        or settings.log_level != old.log_level
        or settings.bridge_required != (bridge_candidate is not None)
        or (
            bridge_candidate is not None
            and (
                tuple(parsed) != bridge_candidate.workdirs or settings != bridge_candidate.settings
            )
        )
    ):
        raise ValueError
    if any(_root_chain(binding.source)[-1] != binding.root_id for binding in bindings):
        raise ValueError
    return LegacyFilePolicy(raw, tuple(bindings), port, old.http_api_key, internal_origin, hostname)


_BACKUP = "legacy-v0270.json"


def read_migration_slots(
    root: Path, *, bridge_id: str | None = None, image: str | None = None
) -> tuple[MountBinding, ...]:
    """Retain prior slot numbers on first managed Core creation."""
    from .instance_operator import _private_bytes

    try:
        raw = _private_bytes(root, _BACKUP)
    except FileNotFoundError:
        return ()
    try:
        doc = json.loads(raw)
        if image is not None and doc["target_image"] != image:
            raise ValueError
        if bridge_id is not None:
            env = dict(item.split("=", 1) for item in doc["legacy"]["Config"]["Env"])
            if (
                env.get("SERVERFS_LINUX_BRIDGE_ID") != bridge_id
                or env.get("SERVERFS_LINUX_INSTANCE_ID") != root.name
                or env.get("SERVERFS_AGENT_BRIDGE_ENABLED") != "true"
            ):
                raise ValueError
        fields = {"schema", "instance_id", "legacy", "slots", "target_image"}
        old_network = (
            set(doc) == fields | {"network_id"}
            and doc["schema"] == 1
            and re.fullmatch(r"[0-9a-f]{64}", doc["network_id"])
        )
        new_network = (
            set(doc) == fields | {"network_ids"}
            and doc["schema"] == 2
            and isinstance(doc["network_ids"], dict)
            and set(doc["network_ids"])
            in (
                {"serverfs_internal", "serverfs_file_ingress", "serverfs_http_ingress"},
                {
                    "serverfs_internal",
                    "serverfs_file_ingress",
                    "serverfs_http_ingress",
                    "tunnel_egress",
                },
            )
            and all(re.fullmatch(r"[0-9a-f]{64}", value) for value in doc["network_ids"].values())
            and len(set(doc["network_ids"].values())) == len(doc["network_ids"])
        )
        connector_network = (
            set(doc) == fields | {"network_ids", "connector", "token_sha256"}
            and doc["schema"] == 3
            and isinstance(doc["connector"], dict)
            and re.fullmatch(r"[0-9a-f]{64}", doc["token_sha256"])
            and isinstance(doc["network_ids"], dict)
            and set(doc["network_ids"])
            == {
                "serverfs_internal",
                "serverfs_file_ingress",
                "serverfs_http_ingress",
                "tunnel_egress",
            }
            and all(re.fullmatch(r"[0-9a-f]{64}", v) for v in doc["network_ids"].values())
            and len(set(doc["network_ids"].values())) == 4
        )
        openai_network = (
            set(doc) == fields | {"network_ids", "connectors", "credential_sha256"}
            and doc["schema"] == 4
            and isinstance(doc["connectors"], dict)
            and set(doc["connectors"]) in ({"openai-tunnel"}, {"openai-tunnel", "cloudflared"})
            and isinstance(doc["credential_sha256"], dict)
            and set(doc["credential_sha256"])
            == (
                {"openai-control-plane.key", "openai-core-bearer.key"}
                | ({"cloudflare.token"} if "cloudflared" in doc["connectors"] else set())
            )
            and all(re.fullmatch(r"[0-9a-f]{64}", v) for v in doc["credential_sha256"].values())
            and set(doc["network_ids"])
            == {
                "serverfs_internal",
                "serverfs_file_ingress",
                "serverfs_http_ingress",
                "tunnel_egress",
            }
            and all(re.fullmatch(r"[0-9a-f]{64}", v) for v in doc["network_ids"].values())
            and len(set(doc["network_ids"].values())) == 4
        )
        if (
            not (old_network or new_network or connector_network or openai_network)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", doc["target_image"])
            or doc["instance_id"] != root.name
            or not isinstance(doc["slots"], list)
            or not 1 <= len(doc["slots"]) <= SLOT_COUNT
        ):
            raise ValueError
        result = []
        for row in doc["slots"]:
            if set(row) != {"slot", "alias", "source", "root_id", "read_only"}:
                raise ValueError
            slot, alias = row["slot"], row["alias"]
            source = Path(row["source"])
            identity = row["root_id"]
            if (
                type(slot) is not int
                or not 1 <= slot <= SLOT_COUNT
                or not isinstance(alias, str)
                or not ALIAS_RE.fullmatch(alias)
                or not source.is_absolute()
                or ".." in source.parts
                or not isinstance(identity, list)
                or len(identity) != 2
                or any(type(n) is not int or n < 0 for n in identity)
                or type(row["read_only"]) is not bool
            ):
                raise ValueError
            result.append(MountBinding(slot, alias, source, tuple(identity), row["read_only"]))
        if len({b.slot for b in result}) != len(result) or len({b.alias for b in result}) != len(
            result
        ):
            raise ValueError
        return tuple(sorted(result, key=lambda b: b.slot))
    except (ValueError, KeyError, TypeError, AttributeError):
        raise LegacyMigrationError("legacy migration slot backup is invalid") from None


def _migration_identity(record: dict) -> tuple:
    """Compare native identity and policy, not volatile Docker health telemetry."""
    state = record["State"]
    return (
        record["Id"],
        record["Created"],
        record["Name"],
        record["Image"],
        record["Config"],
        record["HostConfig"],
        sorted(record["Mounts"], key=lambda mount: mount["Destination"]),
        tuple(state[k] for k in ("Status", "Running", "Pid", "StartedAt", "FinishedAt")),
        record["NetworkSettings"]["Networks"],
    )


def _legacy_network_inventory(record, rows, project, *, connector=None, openai=None):
    """Recognize the exact file-only v0.27 HTTP overlays or minimal direct layout."""
    attached = record["NetworkSettings"]["Networks"]
    simple = {"default": False}
    published = {
        "serverfs_internal": True,
        "serverfs_file_ingress": True,
        "serverfs_http_ingress": False,
    }
    selected = next(
        (
            layout
            for layout in (simple, published)
            if set(attached) == {f"{project}_{key}" for key in layout}
        ),
        None,
    )
    if selected is None or record["HostConfig"].get("NetworkMode") not in attached:
        raise LegacyMigrationError("legacy network attachment differs")
    allowed = dict(selected)
    if selected == published:
        # Compose may also create the declared, unused Connector egress network.
        allowed["tunnel_egress"] = False
    connector_networks = {}
    for peer in (connector, openai):
        if peer is None:
            continue
        networks = peer["NetworkSettings"]["Networks"]
        if (
            selected != published
            or set(networks)
            != {
                f"{project}_serverfs_internal",
                f"{project}_tunnel_egress",
            }
            or peer["HostConfig"].get("NetworkMode") not in networks
        ):
            raise LegacyMigrationError("legacy Connector network attachment differs")
        connector_networks[peer["Id"]] = networks
    inventory = {}
    for network in rows:
        labels = network.get("Labels") or {}
        key = labels.get("com.docker.compose.network")
        name = f"{project}_{key}"
        identifier = network.get("Id")
        if (
            key not in allowed
            or key in inventory
            or network.get("Name") != name
            or labels.get("com.docker.compose.project") != project
            or labels.get("io.github.ntlx.serverfs.installation") is not None
            or network.get("Driver") != "bridge"
            or network.get("Internal") is not allowed[key]
            or not isinstance(identifier, str)
            or not re.fullmatch(r"[0-9a-f]{64}", identifier)
            or set(network.get("Containers") or {})
            - (
                ({record["Id"]} if key in selected else set())
                | {peer_id for peer_id, networks in connector_networks.items() if name in networks}
            )
            or (key in selected and attached[name].get("NetworkID") != identifier)
            or (
                any(
                    name in networks and networks[name].get("NetworkID") != identifier
                    for networks in connector_networks.values()
                )
            )
        ):
            raise LegacyMigrationError("legacy network has foreign ownership or attachment")
        inventory[key] = identifier
    required = set(selected) | ({"tunnel_egress"} if connector_networks else set())
    if not required <= set(inventory) or len(set(inventory.values())) != len(inventory):
        raise LegacyMigrationError("legacy network inventory differs")
    return inventory


def _legacy_credential(source, legacy, protected):
    from .instance_operator import _private_bytes

    source = Path(source)
    chain = _root_chain(source.parent)
    for path in (*protected, *(b.source for b in legacy.bindings)):
        other = _root_chain(path)
        if chain[-1] in other or other[-1] in chain:
            raise ValueError
    return _private_bytes(source.parent, source.name)


def _legacy_cloudflare_inputs(
    record, image, *, project, user, legacy, protected, restart_inhibited=False
):
    """Validate the fixed v0.27 file-backed Connector and capture its private token."""
    from .linux_managed_connector import COMMAND, ENTRYPOINT, TOKEN_TARGET

    try:
        cfg, host, state = record["Config"], record["HostConfig"], record["State"]
        image_id = record["Image"]
        mounts = record["Mounts"]
        labels = cfg["Labels"]
        if (
            not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id)
            or image["Id"] != image_id
            or labels.get("com.docker.compose.project") != project
            or labels.get("com.docker.compose.service") != "cloudflared"
            or labels.get("io.github.ntlx.serverfs.installation") is not None
            or cfg.get("User") != user
            or cfg.get("Entrypoint") != ENTRYPOINT
            or image["Config"].get("Entrypoint") != ENTRYPOINT
            or cfg.get("Cmd") != COMMAND
            or sorted(cfg.get("Env") or []) != sorted(image["Config"].get("Env") or [])
            or state.get("Status") != "exited"
            or state.get("Running") is not False
            or host.get("Privileged") is not False
            or host.get("ReadonlyRootfs") is not True
            or host.get("CapAdd")
            or "ALL" not in (host.get("CapDrop") or [])
            or not any(v.startswith("no-new-privileges") for v in host.get("SecurityOpt") or [])
            or host.get("PortBindings")
            or host.get("Devices")
            or host.get("DeviceRequests")
            or host.get("PidMode") not in (None, "")
            or host.get("IpcMode") == "host"
            or host.get("RestartPolicy")
            != {
                "Name": "no" if restart_inhibited else "unless-stopped",
                "MaximumRetryCount": 0,
            }
            or len(mounts) != 1
            or mounts[0].get("Type") != "bind"
            or mounts[0].get("Destination") != TOKEN_TARGET
            or mounts[0].get("RW") is not False
        ):
            raise ValueError
        raw = _legacy_credential(mounts[0]["Source"], legacy, protected)
        if not re.fullmatch(rb"[A-Za-z0-9_+/=-]{16,8192}\n?", raw):
            raise ValueError
        return raw
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        raise LegacyMigrationError("legacy Cloudflare Connector is unsafe or not stopped") from None


def _legacy_openai_inputs(record, image, *, project, legacy, protected, restart_inhibited=False):
    """Translate only the exact published non-proxy HTTP launcher and file credentials."""
    from .linux_managed_connector import (
        DEPLOYMENT_KEYS,
        OPENAI_BEARER_NAME,
        OPENAI_CONTROL_NAME,
        OPENAI_ENVIRONMENT,
        OPENAI_ID_KEY,
        OPENAI_IMAGE_KEY,
        OPENAI_SERVICE,
        installed_connectors,
    )

    try:
        cfg, host, state = record["Config"], record["HostConfig"], record["State"]
        image_id = record["Image"]
        image_cfg = image["Config"]
        command = cfg["Cmd"]
        tunnel_id = command[1]
        values = {OPENAI_IMAGE_KEY: image_id, OPENAI_ID_KEY: tunnel_id}
        if not all(re.fullmatch(DEPLOYMENT_KEYS[k], v) for k, v in values.items()):
            raise ValueError
        connector = installed_connectors(values, Path("/unused"))[OPENAI_SERVICE]
        overlay = {
            **OPENAI_ENVIRONMENT,
            "CONTROL_PLANE_API_KEY": "",
            "CONTROL_PLANE_TUNNEL_ID": tunnel_id,
            "MCP_SERVER_URL": "",
            "HEALTH_LISTEN_ADDR": "127.0.0.1:8080",
            "SERVERFS_OPENAI_TUNNEL_USE_PROXY": "__serverfs_unset__",
            **{f"SERVERFS_PROXY_{k}": "" for k in ("HOST", "PORT", "USERNAME", "PASSWORD")},
        }
        image_env = dict(item.split("=", 1) for item in (image_cfg.get("Env") or []))
        # The new direct launcher does not run the old proxy environment shim.
        # Do not silently inherit conflicting image-level routing or credentials.
        if any(
            image_env.get(k)
            for k in (
                "CONTROL_PLANE_HTTP_PROXY",
                "HTTP_PROXY",
                "HTTPS_PROXY",
                "ALL_PROXY",
                "http_proxy",
                "https_proxy",
                "all_proxy",
            )
        ) or any(
            k in image_env and image_env[k] != v
            for k, v in overlay.items()
            if k not in OPENAI_ENVIRONMENT
        ):
            raise ValueError
        env = dict(item.split("=", 1) for item in cfg["Env"])
        if env.get("SERVERFS_OPENAI_TUNNEL_USE_PROXY", "").lower() in {
            "false",
            "0",
            "no",
            "off",
        }:
            overlay["SERVERFS_OPENAI_TUNNEL_USE_PROXY"] = env["SERVERFS_OPENAI_TUNNEL_USE_PROXY"]
        expected_env = {**image_env, **overlay}
        if (
            image["Id"] != image_id
            or not legacy.internal_origin
            or cfg["Labels"].get("com.docker.compose.project") != project
            or cfg["Labels"].get("com.docker.compose.service") != OPENAI_SERVICE
            or cfg["Labels"].get("io.github.ntlx.serverfs.installation") is not None
            or cfg.get("User") != image_cfg.get("User")
            or cfg.get("Entrypoint") != ["/bin/sh", "/opt/serverfs/tunnel-launcher.sh"]
            or command != list(connector.command[1:])
            or sorted(cfg["Env"]) != sorted(f"{k}={v}" for k, v in expected_env.items())
            or state.get("Status") != "exited"
            or state.get("Running") is not False
            or host.get("Privileged") is not False
            or host.get("CapAdd")
            or "ALL" not in (host.get("CapDrop") or [])
            or not any(v.startswith("no-new-privileges") for v in host.get("SecurityOpt") or [])
            or host.get("PortBindings")
            or host.get("Devices")
            or host.get("DeviceRequests")
            or host.get("PidMode") not in (None, "")
            or host.get("IpcMode") == "host"
            or host.get("RestartPolicy")
            != {
                "Name": "no" if restart_inhibited else "unless-stopped",
                "MaximumRetryCount": 0,
            }
        ):
            raise ValueError
        mounts = {m["Destination"]: m for m in record["Mounts"]}
        launcher = "/opt/serverfs/tunnel-launcher.sh"
        if (
            len(mounts) != len(record["Mounts"])
            or set(mounts) != {launcher, *(target for _, target in connector.mounts)}
            or any(m.get("Type") != "bind" or m.get("RW") is not False for m in mounts.values())
        ):
            raise ValueError
        path = Path(mounts[launcher]["Source"])
        _root_chain(path.parent)
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 16384:
            raise ValueError
        raw = path.read_bytes()
        if hashlib.sha1(f"blob {len(raw)}".encode() + bytes([0]) + raw).hexdigest() != (
            "fdda5df6e13ebab2948631b2abe39c7a87812ac3"
        ):
            raise ValueError
        credentials = {
            name: _legacy_credential(mounts[target]["Source"], legacy, protected)
            for name, target in connector.mounts
        }
        if not re.fullmatch(rb"[A-Za-z0-9_+./=-]{16,8192}", credentials[OPENAI_CONTROL_NAME]):
            raise ValueError
        if credentials[OPENAI_BEARER_NAME] != f"Bearer {legacy.bearer}".encode("ascii"):
            raise ValueError
        return values, credentials
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError):
        raise LegacyMigrationError("legacy OpenAI Connector is unsafe or not stopped") from None


def _legacy_project_connector_inputs(
    record, connectors, rows, project, *, legacy, protected, image_of, restart_inhibited=False
):
    """Capture the exact stopped project ingress and private credential bytes.

    File-only migration accepts the published restart policy. A coordinated
    Bridge migration must instead prove that every legacy Connector has been
    explicitly restart-inhibited. Neither case accepts an unknown peer.
    """
    from .linux_managed_connector import HOST_KEY, IMAGE_KEY, TOKEN_NAME

    if set(connectors) - {"cloudflared", "openai-tunnel"}:
        raise LegacyMigrationError("unsupported legacy Connector inventory")
    cf, oa = connectors.get("cloudflared"), connectors.get("openai-tunnel")
    inventory = _legacy_network_inventory(record, rows, project, connector=cf, openai=oa)
    values, credentials = {}, {}
    if cf is not None:
        credentials[TOKEN_NAME] = _legacy_cloudflare_inputs(
            cf,
            image_of(cf["Image"]),
            project=project,
            user=record["Config"]["User"],
            legacy=legacy,
            protected=protected,
            restart_inhibited=restart_inhibited,
        )
        values.update({IMAGE_KEY: cf["Image"], HOST_KEY: legacy.cloudflare_hostname})
    if oa is not None:
        settings, private = _legacy_openai_inputs(
            oa,
            image_of(oa["Image"]),
            project=project,
            legacy=legacy,
            protected=protected,
            restart_inhibited=restart_inhibited,
        )
        values.update(settings)
        credentials.update(private)
    return inventory, values, credentials


def _capture_legacy_bridge_connector_plan(
    entry, legacy, directory, owner_root, *, include_private=False
):
    """Read-only, repeatable Connector proof while every old service is inhibited."""
    from .instance_identity import InstanceIdentity
    from .instance_operator import LinuxOperator

    project = InstanceIdentity(entry.core_id).linux_compose_project()

    def one(*args):
        rows = json.loads(LinuxOperator._docker(*args))
        if not isinstance(rows, list) or len(rows) != 1:
            raise LegacyMigrationError("legacy Connector native inventory differs")
        return rows[0]

    peers = {p["Config"]["Labels"]["com.docker.compose.service"]: p for p in entry.connectors}
    if len(peers) != len(entry.connectors):
        raise LegacyMigrationError("duplicate legacy Connector identity")
    identifiers = LinuxOperator._docker(
        "network", "ls", "-q", "--filter", f"label=com.docker.compose.project={project}"
    ).splitlines()
    networks, values, private = _legacy_project_connector_inputs(
        entry.record,
        peers,
        [one("network", "inspect", i) for i in identifiers],
        project,
        legacy=legacy,
        protected=(
            directory.parent,
            owner_root.parent.parent,
            Path(__file__).resolve().parents[2],
            Path("/run"),
        ),
        image_of=lambda identifier: one("image", "inspect", identifier),
        restart_inhibited=True,
    )
    # Seal provider identity and credential hashes, not extra plaintext copies.
    seal = {
        "schema": 1,
        # Keep the same stable native identity contract used by file-only
        # migration. Docker inspect also contains volatile health telemetry
        # and does not guarantee the enumeration order of mounts.
        "connectors": {
            name: json.loads(json.dumps(_migration_identity(peer))) for name, peer in peers.items()
        },
        "network_ids": networks,
        "deployment": values,
        "credential_sha256": {
            name: hashlib.sha256(raw).hexdigest() for name, raw in private.items()
        },
    }
    return (seal, private) if include_private else seal


def stage_legacy_file_core(instance_id: str, image: str, *, base: Path | None = None) -> dict:
    """Prepare a stopped legacy direct-HTTP Core for one-time Compose handover."""
    import os
    import secrets

    from .instance_identity import InstanceIdentity
    from .instance_operator import LinuxOperator, _private_bytes, _publish
    from .linux_managed_core import plan_file_core
    from .managed_activation import ActivationRecord, hold_activation, read_record
    from .managed_policy_input import _directory, capture_candidate

    identity = InstanceIdentity(instance_id)
    if (
        os.getuid() == 0
        or instance_id == "default"
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", image)
    ):
        raise LegacyMigrationError("named non-root migration and pinned local image required")
    project = identity.linux_compose_project()
    docker = LinuxOperator._docker
    user = f"{os.getuid()}:{os.getgid()}"
    if base is None:
        base = Path.home() / ".config/serverfs/instances"

    def one(*args):
        rows = json.loads(docker(*args))
        if not isinstance(rows, list) or len(rows) != 1:
            raise LegacyMigrationError("legacy native inventory differs")
        return rows[0]

    def verify_image(image_id):
        row = one("image", "inspect", image_id)
        if (
            row.get("Id") != image_id
            or row.get("Config", {}).get("Labels", {}).get("io.modelcontextprotocol.server.name")
            != "io.github.NTLx/serverfs-mcp"
        ):
            raise LegacyMigrationError("pinned ServerFS image is unverified")

    def capture():
        ids = docker("ps", "-aq", "--filter", f"label=com.docker.compose.project={project}")
        ids = ids.splitlines()
        if not 1 <= len(ids) <= 3:
            raise LegacyMigrationError(
                "legacy migration requires one Core and supported Connectors"
            )
        records = {}
        for identifier in ids:
            row = one("inspect", identifier)
            service = row["Config"]["Labels"].get("com.docker.compose.service")
            if (
                service not in {"serverfs-mcp", "cloudflared", "openai-tunnel"}
                or service in records
            ):
                raise LegacyMigrationError("unsupported legacy service inventory")
            records[service] = row
        if "serverfs-mcp" not in records:
            raise LegacyMigrationError("legacy Core is missing")
        record = records["serverfs-mcp"]
        connector = records.get("cloudflared")
        config, host, state = record["Config"], record["HostConfig"], record["State"]
        if (
            config["Labels"].get("com.docker.compose.project") != project
            or config["User"] != user
            or config["Cmd"] != ["python", "-m", "serverfs_mcp"]
            or config.get("Entrypoint") not in (None, [])
            or state.get("Status") != "exited"
            or state.get("Running") is not False
            or host.get("Privileged") is not False
            or host.get("Devices")
            or host.get("DeviceRequests")
        ):
            raise LegacyMigrationError("legacy Core must be stopped and independently installed")
        networks = docker(
            "network", "ls", "-q", "--filter", f"label=com.docker.compose.project={project}"
        ).splitlines()
        if not 1 <= len(networks) <= 4:
            raise LegacyMigrationError("legacy network inventory differs")
        verify_image(record["Image"])
        verify_image(image)
        legacy = plan_legacy_file_policy(record, cloudflare=connector is not None)
        protected = (Path(__file__).resolve().parents[2], Path("/run"))
        if base.exists():
            protected += (base,)
        peers = {k: records[k] for k in ("cloudflared", "openai-tunnel") if k in records}
        inventory, values, credentials = _legacy_project_connector_inputs(
            record,
            peers,
            [one("network", "inspect", identifier) for identifier in networks],
            project,
            legacy=legacy,
            protected=protected,
            image_of=lambda identifier: one("image", "inspect", identifier),
        )
        return record, legacy, inventory, peers, values, credentials

    from .linux_managed_connector import TOKEN_NAME

    record, legacy, network, connectors, values, credentials = capture()
    connector = connectors.get("cloudflared")
    openai = connectors.get("openai-tunnel")
    allowed_files = {"derived", _BACKUP, "serverfs.toml", *credentials}
    # Only create the private configuration root. All native legacy
    # resources and the original Compose files remain untouched.
    if not base.exists():
        if base != Path.home() / ".config/serverfs/instances":
            raise LegacyMigrationError("migration base must exist")
        for directory in (base.parent, base):
            with _directory(directory.parent) as parent:
                try:
                    os.mkdir(directory.name, 0o700, dir_fd=parent)
                except FileExistsError:
                    pass
            with _directory(directory):
                pass
    root = base / instance_id
    with _directory(base) as parent:
        try:
            os.mkdir(instance_id, 0o700, dir_fd=parent)
            os.fsync(parent)
        except FileExistsError:
            pass
    derived = root / "derived"
    with _directory(root) as parent:
        if set(os.listdir(parent)) - allowed_files:
            raise LegacyMigrationError(
                "migration target is installed or contains foreign artifacts"
            )
        try:
            os.mkdir("derived", 0o700, dir_fd=parent)
            os.fsync(parent)
        except FileExistsError:
            pass

    backup = {
        "schema": (
            4
            if openai is not None
            else 3
            if connector is not None
            else 1
            if set(network) == {"default"}
            else 2
        ),
        "instance_id": instance_id,
        "legacy": record,
        "target_image": image,
        **(
            {"network_id": network["default"]}
            if set(network) == {"default"}
            else {"network_ids": network}
        ),
        "slots": [
            {
                "slot": b.slot,
                "alias": b.alias,
                "source": str(b.source),
                "root_id": list(b.root_id),
                "read_only": b.read_only,
            }
            for b in legacy.bindings
        ],
    }

    if openai is not None:
        backup.update(
            connectors=connectors,
            credential_sha256={
                name: hashlib.sha256(raw).hexdigest() for name, raw in credentials.items()
            },
        )
    elif connector is not None:
        backup.update(
            connector=connector, token_sha256=hashlib.sha256(credentials[TOKEN_NAME]).hexdigest()
        )

    def same_or_publish(directory, name, raw):
        try:
            previous = _private_bytes(directory, name)
        except FileNotFoundError:
            _publish(directory, name, raw)
        else:
            if previous != raw:
                raise LegacyMigrationError("staged migration artifact differs")

    with (
        hold_activation(derived) as write,
        _directory(root) as parent,
        _directory(derived) as state,
    ):
        if set(os.listdir(parent)) - allowed_files or (
            set(os.listdir(state)) - {"activation.lock", "activation.json", "core.json"}
        ):
            raise LegacyMigrationError(
                "migration target is installed or contains foreign artifacts"
            )
        try:
            saved = json.loads(_private_bytes(root, _BACKUP))
        except FileNotFoundError:
            if set(os.listdir(parent)) != {"derived"} or set(os.listdir(state)) != {
                "activation.lock"
            }:
                raise LegacyMigrationError("unexplained prior migration artifacts") from None
            _publish(root, _BACKUP, json.dumps(backup, sort_keys=True).encode())
        else:
            if (
                set(saved) != set(backup)
                or any(
                    saved[k] != backup[k]
                    for k in backup
                    if k not in {"legacy", "connector", "connectors"}
                )
                or _migration_identity(saved["legacy"]) != _migration_identity(record)
                or plan_legacy_file_policy(saved["legacy"], cloudflare=connector is not None)
                != legacy
                or (
                    openai is None
                    and connector is not None
                    and _migration_identity(saved["connector"]) != _migration_identity(connector)
                )
                or (
                    openai is not None
                    and (
                        set(saved["connectors"]) != set(connectors)
                        or any(
                            _migration_identity(saved["connectors"][k]) != _migration_identity(v)
                            for k, v in connectors.items()
                        )
                    )
                )
            ):
                raise LegacyMigrationError("legacy migration backup differs")
        same_or_publish(root, "serverfs.toml", legacy.toml)
        for name, raw in credentials.items():
            same_or_publish(root, name, raw)
        candidate = capture_candidate(
            root, protected_directories=(base, Path(__file__).resolve().parents[2], Path("/run"))
        )
        if read_migration_slots(root) != legacy.bindings:
            raise LegacyMigrationError("legacy slot backup differs")
        plan = plan_file_core(candidate, legacy.bindings)
        if plan.bindings != legacy.bindings:
            raise LegacyMigrationError("managed candidate differs from legacy mounts")
        observed, observed_policy, observed_network, peers, settings, private = capture()
        if (
            _migration_identity(observed) != _migration_identity(record)
            or observed_policy != legacy
            or observed_network != network
            or private != credentials
            or settings != values
            or set(peers) != set(connectors)
            or any(
                _migration_identity(peers[k]) != _migration_identity(v)
                for k, v in connectors.items()
            )
        ):
            raise LegacyMigrationError("legacy native installation changed")
        if "activation.json" in os.listdir(state):
            gate = read_record(derived)
            if gate.phase != "blocked" or gate.revision != plan.revision:
                raise LegacyMigrationError("previous migration activation requires recovery")
        else:
            if "core.json" in os.listdir(state):
                raise LegacyMigrationError("unexplained derived migration policy")
            write(ActivationRecord("blocked", plan.revision, secrets.token_hex(16)))
        same_or_publish(derived, "core.json", plan.payload)
        if (
            capture_candidate(
                root,
                protected_directories=(base, Path(__file__).resolve().parents[2], Path("/run")),
            )
            != candidate
        ):
            raise LegacyMigrationError("migration candidate changed")
        # Publish the installation selector last. An incomplete staging
        # directory cannot be interpreted as an installed managed instance.
        deployment = (
            f"SERVERFS_INSTALLATION_ID={secrets.token_hex(16)}\n"
            f"SERVERFS_IMAGE_ID={image}\n"
            f"SERVERFS_HTTP_PUBLISH_PORT={legacy.port}\n"
            f"SERVERFS_HTTP_API_KEY={legacy.bearer}\n"
            + ("SERVERFS_HTTP_INTERNAL_ORIGIN_ENABLED=true\n" if legacy.internal_origin else "")
        )
        if any(_private_bytes(root, name) != raw for name, raw in credentials.items()):
            raise LegacyMigrationError("staged Connector credential changed")
        deployment += "".join(f"{k}={v}\n" for k, v in sorted(values.items()))
        _publish(root, ".env", deployment.encode())
    return {
        "instance_id": instance_id,
        "component": "core",
        "staged": True,
        "configuration_state": "pending",
        "requires_legacy_compose_down": True,
        **({"connectors": sorted(connectors)} if connectors else {}),
    }


def _verify_legacy_core_selector_target(expected, image: str, *, connector_plans=None) -> None:
    """Preflight the pinned Core image and exact legacy Compose networks."""
    from .instance_identity import InstanceIdentity
    from .instance_operator import LinuxOperator

    connector_plans = {} if connector_plans is None else connector_plans
    if set(connector_plans) != {entry.core_id for entry in expected if entry.connectors}:
        raise LegacyMigrationError("legacy Core selector requires exact Connector proof")
    if not isinstance(image, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise LegacyMigrationError("legacy Core target image must be pinned by digest")
    images = json.loads(LinuxOperator._docker("image", "inspect", image))
    if (
        not isinstance(images, list)
        or len(images) != 1
        or images[0].get("Id") != image
        or images[0].get("Config", {}).get("Labels", {}).get("io.modelcontextprotocol.server.name")
        != "io.github.NTLx/serverfs-mcp"
    ):
        raise LegacyMigrationError("legacy Core target image or topology is unsupported")
    for entry in expected:
        project = InstanceIdentity(entry.core_id).linux_compose_project()
        identifiers = LinuxOperator._docker(
            "network", "ls", "-q", "--filter", f"label=com.docker.compose.project={project}"
        ).splitlines()
        networks = []
        for identifier in identifiers:
            rows = json.loads(LinuxOperator._docker("network", "inspect", identifier))
            if not isinstance(rows, list) or len(rows) != 1:
                raise LegacyMigrationError("legacy Core network inventory is unverified")
            networks.append(rows[0])
        peers = {p["Config"]["Labels"]["com.docker.compose.service"]: p for p in entry.connectors}
        observed = _legacy_network_inventory(
            entry.record,
            networks,
            project,
            connector=peers.get("cloudflared"),
            openai=peers.get("openai-tunnel"),
        )
        if entry.connectors and observed != connector_plans[entry.core_id]["network_ids"]:
            raise LegacyMigrationError("legacy Connector network proof differs")


def coordinate_legacy_bridge_publication(
    bridge_id: str,
    *,
    mode,
    methods_by_core,
    verified_old_scope,
    generation,
    core_policy_directories=None,
    target_image=None,
) -> dict:
    """Internal local migration runner; both new packages must be available.

    Dependent legacy containers must already be stopped and restart-inhibited.
    Keep the existing deployment/activation locks and original pidfd/cgroup
    witness across stop, staging and blocked publication. The caller must
    exclude raw out-of-band lifecycle operations and supply independent old
    authority. An explicit private Core policy directory enables blocked
    selector publication; no Core is started or activated.
    """
    import asyncio
    import os
    from contextlib import ExitStack

    from serverfs_agent_bridge.config import BridgeConfig
    from serverfs_agent_bridge.linux_legacy_binding_capture import (
        LegacyLinuxCore,
        capture_legacy_linux_candidate,
    )
    from serverfs_agent_bridge.linux_legacy_migration_stage import (
        publish_blocked_legacy_linux_migration,
        stage_legacy_linux_migration,
    )
    from serverfs_agent_bridge.linux_managed_owner_process import (
        capture_running_owner,
        require_owner_stopped,
    )
    from serverfs_agent_bridge.linux_managed_owner_update import _service_action
    from serverfs_agent_bridge.managed_owner_state import _read

    from .core_bridge_client_v2 import CoreBridgeClientV2
    from .instance_identity import valid_id
    from .linux_legacy_bridge_inventory import (
        capture_stopped_legacy_docker_attachments,
        require_legacy_docker_attachments_inhibited,
    )
    from .managed_activation import hold_activation

    if valid_id(bridge_id) == "default" or mode not in {"owned", "shared"}:
        raise LegacyMigrationError("named legacy owner required")
    if target_image is not None and core_policy_directories is None:
        raise LegacyMigrationError("legacy Core candidate directories are required")
    root = Path.home() / ".config/serverfs-agent-bridge/instances" / bridge_id
    app = Path.home() / ".local/share/serverfs-agent-bridge/instances" / bridge_id
    state = root / "bridge/state"

    with ExitStack() as stack:
        stack.enter_context(hold_activation(app, _lock_name=".deployment.lock"))
        stack.enter_context(hold_activation(state))
        expected = capture_stopped_legacy_docker_attachments(bridge_id)
        require_legacy_docker_attachments_inhibited(bridge_id, expected)
        if set(methods_by_core) != {item.core_id for item in expected} or (
            mode == "owned" and len(expected) != 1
        ):
            raise LegacyMigrationError("legacy migration method authority differs")
        policies, connector_plans = {}, {}
        if core_policy_directories is not None:
            if set(core_policy_directories) != {entry.core_id for entry in expected}:
                raise LegacyMigrationError("legacy Core candidate inventory differs")
            for entry in expected:
                directory = core_policy_directories[entry.core_id]
                if directory.name != entry.core_id or os.path.lexists(directory / ".env"):
                    raise LegacyMigrationError("legacy Core candidate is already selected")
                stack.enter_context(hold_activation(directory))
                if target_image is not None and set(os.listdir(directory)) != {
                    "serverfs.toml",
                    "activation.lock",
                }:
                    raise LegacyMigrationError("legacy Core installation target differs")
                policy = _capture_legacy_core_policy(directory, root)
                legacy, _ = plan_legacy_bridge_core(
                    entry, policy, bridge_id=bridge_id, generation=generation
                )
                policies[entry.core_id] = (directory, policy)
                if entry.connectors:
                    connector_plans[entry.core_id] = _capture_legacy_bridge_connector_plan(
                        entry, legacy, directory, root
                    )
        if target_image is not None:
            _verify_legacy_core_selector_target(
                expected, target_image, connector_plans=connector_plans
            )
        args = dict(
            bridge_id=bridge_id,
            cores=tuple(
                LegacyLinuxCore(item.core_id, item.mounts, methods_by_core[item.core_id])
                for item in expected
            ),
            verified_old_scope=verified_old_scope,
            generation=generation,
        )

        def capture():
            return capture_legacy_linux_candidate(root, **args)

        candidate = capture()
        raw = _read(root, "config.json", 0o600)
        config = BridgeConfig.from_document(raw)
        if target_image is not None and mode == "owned":
            _, policy = next(iter(policies.values()))
            require_legacy_owned_policy_match(raw, policy.workdirs, policy.settings)
        methods = {method for grant in candidate.grants.grants for method in grant.methods}
        if os.path.lexists(root / "legacy-v027-migration") or (
            any(method.startswith(("task.", "runtime.")) for method in methods)
            and ((config.codex.enabled and not config.codex.use_proxy) or config.acp_profiles)
        ):
            raise LegacyMigrationError("legacy owner execution or recovery requires separate proof")
        _service_action(bridge_id, None, require_disabled=True)
        with capture_running_owner(bridge_id) as evidence:

            async def authenticate():
                async with asyncio.timeout(30):
                    for grant in candidate.grants.grants:
                        for alias, digest in grant.workdirs:
                            client = CoreBridgeClientV2(
                                config.socket_path,
                                bridge_id=bridge_id,
                                core_id=grant.core_id,
                                key_id=grant.key_id,
                                secret=grant.secret,
                                workdir_alias=alias,
                                policy_revision=digest,
                            )
                            if await client.call("bridge.ping", {}) != {"status": "ok"}:
                                raise LegacyMigrationError("legacy signed owner peer differs")

            asyncio.run(authenticate())
            require_legacy_docker_attachments_inhibited(bridge_id, expected)
            if capture() != candidate or _read(root, "config.json", 0o600) != raw:
                raise LegacyMigrationError("legacy owner changed before stop")
            _service_action(bridge_id, "stop", require_disabled=True)

            def verify_inhibited():
                require_owner_stopped(evidence)
                require_legacy_docker_attachments_inhibited(bridge_id, expected)
                _service_action(bridge_id, None, require_disabled=True)

            verify_inhibited()
            if capture() != candidate:
                raise LegacyMigrationError("legacy owner changed during stop")
            stage_legacy_linux_migration(root, mode=mode, **args)
            publish_blocked_legacy_linux_migration(
                root, mode=mode, **args, evidence=evidence, verify_inhibited=verify_inhibited
            )
            verify_inhibited()
            if core_policy_directories is not None:
                stage_blocked_legacy_bridge_cores(
                    bridge_id,
                    expected=expected,
                    policies=policies,
                    owner_candidate=candidate,
                    generation=generation,
                    verify_inhibited=verify_inhibited,
                    connector_plans=connector_plans,
                )
                verify_inhibited()
                if target_image is not None:
                    publish_blocked_legacy_bridge_cores(
                        bridge_id,
                        mode=mode,
                        expected=expected,
                        policies=policies,
                        owner_candidate=candidate,
                        generation=generation,
                        image=target_image,
                        verify_inhibited=verify_inhibited,
                        connector_plans=connector_plans,
                    )
                    verify_inhibited()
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
        raise LegacyMigrationError("migration requires an isolated staged Core/Bridge pair")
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
        raise LegacyMigrationError("migration candidate package identities differ")


def run_legacy_bridge_worker(
    bridge_id: str,
    *,
    mode: str,
    core_methods: list[str],
    target_image: str | None = None,
    publish_core_selectors: bool = False,
) -> dict:
    """Internal deployment entry; only retained complete signed root history is accepted."""
    import secrets

    from .instance_identity import valid_id

    require_migration_worker()
    from serverfs_agent_bridge.core_grants import _WORKDIR_METHODS

    if not 1 <= len(core_methods) <= 32 * len(_WORKDIR_METHODS):
        raise LegacyMigrationError("independent legacy method authority required")
    ceilings: dict[str, set[str]] = {}
    for entry in core_methods:
        core, separator, method = entry.partition(":")
        if (
            not separator
            or valid_id(core) == "default"
            or method not in _WORKDIR_METHODS
            or method in ceilings.setdefault(core, set())
        ):
            raise LegacyMigrationError("invalid legacy method authority")
        ceilings[core].add(method)
    if len(ceilings) > 32:
        raise LegacyMigrationError("invalid legacy attachment count")
    if publish_core_selectors:
        if target_image is None:
            raise LegacyMigrationError("Core selector publication requires a pinned target image")
        core_policy_directories = {
            core: Path.home() / ".config/serverfs/instances" / core for core in ceilings
        }
    else:
        if target_image is not None:
            raise LegacyMigrationError("target image requires Core selector publication")
        core_policy_directories = None

    return coordinate_legacy_bridge_publication(
        bridge_id,
        mode=mode,
        methods_by_core={core: frozenset(allowed) for core, allowed in ceilings.items()},
        verified_old_scope=None,
        generation=secrets.token_hex(16),
        core_policy_directories=core_policy_directories,
        target_image=target_image,
    )
