"""Explicit forward image upgrade of an existing Linux managed Core.

Ordinary restart keeps its installed image identity immutable. This operation
reuses the existing activation journal and exact native mount/Compose checks;
it does not provision, pull, build, change policy, or operate an Owner.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import SERVER_VERSION
from .instance_operator import (
    _INGRESS,
    _PROJECT,
    _SERVICE,
    LinuxOperator,
    _deployment,
    _private_bytes,
    _publish,
)
from .linux_managed_core import MountBinding
from .managed_activation import (
    ActivationChanged,
    ActivationError,
    apply_activation,
    owner_generation_revision,
    read_record,
    read_shared_probe_token,
)
from .managed_http_probe import verify_file_core, verify_owned_core
from .managed_operator import OperatorRefusal

_PREDECESSOR = "0.29.0"
_TARGET = "0.30.0"


def _image_version(operator: LinuxOperator) -> str:
    """Inspect a locally verified image, with no network, secrets or host mounts."""
    operator._image_check()
    return operator._docker(
        "run",
        "--rm",
        "--pull=never",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user=10001:10001",
        "--entrypoint=python",
        operator.image,
        "-I",
        "-B",
        "-c",
        'from importlib.metadata import version; print(version("serverfs-mcp"))',
    )


def _network_identity(operator: LinuxOperator, container_id: str) -> tuple:
    """Pin project networks and all endpoints outside the upgraded component set."""
    operator._network_check()
    expected = {"default": False}
    if operator.ingress:
        expected.update({"file_ingress": True, "ingress_egress": False})
    for connector in operator.connectors.values():
        expected.update({connector.origin: True, connector.egress: False})
    records = operator._project_records()
    core = records.get(_SERVICE)
    if core is None or core["Id"] != container_id:
        raise OperatorRefusal("NOT_VERIFIED")
    changing = {container_id}
    if operator.ingress and _INGRESS in records:
        changing.add(records[_INGRESS]["Id"])
    ids = operator._docker(
        "network", "ls", "-q", "--filter", f"label={_PROJECT}={operator.project}"
    ).splitlines()
    rows = {}
    for network_id in ids:
        network = operator._one("network", "inspect", network_id)
        name = network.get("Labels", {}).get("com.docker.compose.network")
        members = set(network.get("Containers") or {})
        peers = {
            records[service]["Id"]
            for service, connector in operator.connectors.items()
            if service in records and name in {connector.origin, connector.egress}
        }
        if (
            name not in expected
            or name in rows
            or network.get("Driver") != "bridge"
            or network.get("Internal") is not expected[name]
            or network.get("Name") != f"{operator.project}_{name}"
            or (container_id in members and name not in operator._core_networks())
            or members - changing - peers
        ):
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        rows[name] = (network["Id"], tuple(sorted(members - changing)))
    if not operator._core_networks() <= rows.keys():
        raise OperatorRefusal("NOT_VERIFIED")
    return tuple(sorted(rows.items()))


def _migration_peers(saved: dict) -> dict:
    if saved["schema"] == 3:
        return {"cloudflared": saved["connector"]}
    if saved["schema"] == 4:
        return saved["connectors"]
    return {}


def _migration_receipt(operator: LinuxOperator) -> bytes | None:
    """Only explicitly supported completed migrations are eligible.

    The original migration receipt is historical evidence, not an editable
    image selector. Never use its slots to recreate a missing Core here.
    """
    try:
        raw = _private_bytes(operator.root, "legacy-v0270.json")
    except FileNotFoundError:
        return None
    from .linux_legacy_migration import read_migration_slots

    try:
        saved = json.loads(raw)
        legacy = saved["legacy"]
        if (
            operator.ingress
            or (operator.bridge_id is not None and saved["schema"] != 1)
            or type(saved["schema"]) is not int
            or saved["schema"] not in {1, 2, 3, 4}
            or legacy["Config"]["Labels"][_PROJECT] != operator.project
            or legacy["Config"]["Labels"].get("io.github.ntlx.serverfs.installation") is not None
            or legacy["State"]["Status"] != "exited"
            or legacy["State"]["Running"] is not False
            or not re.fullmatch(r"[0-9a-f]{64}", legacy["Id"])
            or not read_migration_slots(
                operator.root, bridge_id=operator.bridge_id, image=operator.image
            )
            or _private_bytes(operator.root, "legacy-v0270.json") != raw
        ):
            raise ValueError
        peers = _migration_peers(saved)
        if set(peers) != set(operator.connectors):
            raise ValueError
        ids = {legacy["Id"]}
        for service, peer in peers.items():
            labels = peer["Config"]["Labels"]
            if (
                labels[_PROJECT] != operator.project
                or labels.get("com.docker.compose.service") != service
                or labels.get("io.github.ntlx.serverfs.installation") is not None
                or peer["State"]["Status"] != "exited"
                or peer["State"]["Running"] is not False
                or not re.fullmatch(r"[0-9a-f]{64}", peer["Id"])
                or peer["Id"] in ids
            ):
                raise ValueError
            ids.add(peer["Id"])
    except (ValueError, KeyError, TypeError, AttributeError):
        raise OperatorRefusal("OWNER_AUTH_REQUIRED") from None
    return raw


def capture_bridge_migration(
    operator: LinuxOperator, *, historical_image: str | None = None, record: dict | None = None
) -> tuple | None:
    """Pin the original completed direct Bridge migration, not its old authority.

    Current applied policy, live grants, signed readiness and lifecycle locks
    are independently required by the existing forward transactions. This
    narrow path does not adopt incomplete migrations or changed scope.
    """
    if operator.bridge_root is None:
        raise OperatorRefusal("OWNER_AUTH_REQUIRED")
    stage = operator.bridge_root / "legacy-v027-migration"
    if not os.path.lexists(stage):
        if os.path.lexists(operator.root / "legacy-v0270.json"):
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        return None
    from .linux_legacy_migration import read_migration_slots

    try:
        historical = copy.copy(operator)
        historical.image = historical_image or operator.image
        raw = _migration_receipt(historical)
        if raw is None or operator.connectors or operator.ingress:
            raise ValueError
        saved = json.loads(raw)
        core = operator.identity.instance_id
        prepared = stage / "prepared"
        staged = prepared / "core-bindings" / core
        backup = stage / "backup/core-bindings" / core
        name = "core-bridge-binding.json"
        old_record = _private_bytes(backup, "container.json")
        old_binding = _private_bytes(backup, name, mode=0o400)
        staged_binding = _private_bytes(staged, name, mode=0o400)
        current_binding = json.loads(
            _private_bytes(operator.bridge_root / "core-bindings" / core, name, mode=0o400)
        )
        projected = json.loads(old_binding)
        if projected["schema_version"] == 1:
            projected["workdirs"] = [
                {
                    "alias": projected.pop("workdir_alias"),
                    "workdir_path": projected.pop("workdir_path"),
                    "policy_revision": projected.pop("policy_revision"),
                }
            ]
        elif projected["schema_version"] != 2:
            raise ValueError
        owner_gate = read_record(prepared / "bridge/state")
        core_gate = read_record(staged)
        generation = owner_gate.transaction
        projected.update(schema_version=3, generation=generation)
        projected["workdirs"].sort(key=lambda item: item["alias"])
        policy = _private_bytes(staged, "serverfs.toml")
        projection = _private_bytes(staged, "core.json")
        installation = _private_bytes(prepared, "owner-installation.json", mode=0o400)
        if record is None:
            record = operator._container()
        if record is None:
            raise ValueError
        network = _network_identity(operator, record["Id"])
        if (
            json.loads(old_record) != saved["legacy"]
            or saved["legacy"]["NetworkSettings"]["Networks"][f"{operator.project}_default"][
                "NetworkID"
            ]
            != saved["network_id"]
            or saved["legacy"]["HostConfig"]["RestartPolicy"]
            != {"Name": "no", "MaximumRetryCount": 0}
            or saved["legacy"]["Id"] == record["Id"]
            or any(row[0] == saved["network_id"] for _, row in network)
            or owner_gate.phase != "blocked"
            or owner_gate.revision != owner_generation_revision(generation)
            or core_gate.phase != "blocked"
            or core_gate.transaction != generation
            or core_gate.revision != hashlib.sha256(projection).hexdigest()
            or projected != json.loads(staged_binding)
            or projected != {**current_binding, "generation": generation}
            or current_binding["schema_version"] != 3
            or projected["bridge_id"] != operator.bridge_id
            or projected["core_id"] != core
            or _private_bytes(operator.root, "serverfs.toml") != policy
            or _private_bytes(operator.bridge_root, "owner-installation.json", mode=0o400)
            != installation
            or operator._previous(record)
            != read_migration_slots(
                operator.root, bridge_id=operator.bridge_id, image=historical.image
            )
        ):
            raise ValueError
        # Only the historical artifacts and retained network are pinned here.
        # A Shared Owner legitimately changes the *live* generation.
        return (
            raw,
            old_record,
            old_binding,
            staged_binding,
            owner_gate,
            core_gate,
            policy,
            projection,
            installation,
            network,
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ActivationError):
        raise OperatorRefusal("OWNER_AUTH_REQUIRED") from None


def _recovery_network(operator: LinuxOperator) -> str:
    operator._network_check()
    ids = operator._docker(
        "network", "ls", "-q", "--filter", f"label={_PROJECT}={operator.project}"
    ).splitlines()
    if len(ids) != 1:
        raise OperatorRefusal("NOT_VERIFIED")
    record = operator._container()
    row = operator._one("network", "inspect", ids[0])
    if (
        row.get("Driver") != "bridge"
        or row.get("Internal") is not False
        or set(row.get("Containers") or {}) - ({record["Id"]} if record else set())
    ):
        raise OperatorRefusal("OWNER_AUTH_REQUIRED")
    return row["Id"]


@dataclass(frozen=True)
class MigratedFileRecovery:
    bindings: tuple[MountBinding, ...]
    network: str
    historical: bytes = field(repr=False)
    projection: bytes = field(repr=False)
    compose: bytes = field(repr=False)

    def check(self, operator: LinuxOperator) -> None:
        if (
            _private_bytes(operator.root, "legacy-v0270.json") != self.historical
            or _private_bytes(operator.derived, "core.json") != self.projection
            or _private_bytes(operator.root, "compose.json") != self.compose
            or _recovery_network(operator) != self.network
        ):
            raise ActivationChanged("migrated Core recovery inputs changed")


def recover_migrated_file_slots(operator: LinuxOperator) -> MigratedFileRecovery:
    """Recover only the unchanged, applied direct File-only mount generation.

    The historical receipt is not sufficient authority. Require the retained
    managed network, exact current policy/projection/Compose and applied gate.
    Never recover an attached Core, Connector topology or a pending edit.
    """
    from .linux_legacy_migration import LegacyMigrationError, read_migration_slots

    try:
        raw = _private_bytes(operator.root, "legacy-v0270.json")
        saved = json.loads(raw)
        if (
            SERVER_VERSION != _TARGET
            or operator.bridge_id is not None
            or operator.ingress
            or operator.connectors
            or saved["schema"] not in {1, 2}
            or saved["target_image"] == operator.image
        ):
            raise ValueError
        operator._image_check()
        historical = copy.copy(operator)
        historical.image = saved["target_image"]
        if _migration_receipt(historical) != raw:
            raise ValueError
        bindings = read_migration_slots(operator.root, image=historical.image)
        gate = read_record(operator.derived)
        candidate = operator._capture()
        plan = operator._plan_candidate(candidate, bindings, None)
        projection = _private_bytes(operator.derived, "core.json")
        compose = _private_bytes(operator.root, "compose.json")
        if (
            gate.phase != "applied"
            or plan.recreate_core
            or plan.bindings != bindings
            or plan.revision != gate.revision
            or plan.payload != projection
            or operator._validate_compose(plan).encode() != compose
        ):
            raise ValueError
        legacy_networks = (
            {saved["network_id"]} if saved["schema"] == 1 else set(saved["network_ids"].values())
        )

        retained = _recovery_network(operator)
        if retained in legacy_networks or operator._container() is not None:
            raise ValueError
        recovery = MigratedFileRecovery(bindings, retained, raw, projection, compose)
        recovery.check(operator)
        if (
            operator._capture() != candidate
            or read_record(operator.derived) != gate
            or operator._container() is not None
        ):
            raise ValueError
        return recovery
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ActivationError):
        raise LegacyMigrationError("migrated Core recovery is not verified") from None


def upgrade_core(instance_id: str, image_id: str, *, base: Path | None = None) -> dict:
    """Switch one applied Core, retaining independent Connectors and Owner.

    The isolated file-ingress sidecar shares the Core image selector. An
    attached Owner must already be running with compatible installed worker
    capabilities, unchanged authority and signed readiness. Completed direct
    File-only migrations retain their historical receipt unchanged.
    No automatic downgrade or missing-container recovery.
    """
    if (
        SERVER_VERSION != _TARGET
        or instance_id == "default"
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id)
    ):
        raise OperatorRefusal("INVALID_CONFIG", 2)
    old = LinuxOperator(instance_id, base=base)
    if old.image == image_id:
        raise OperatorRefusal("OWNER_AUTH_REQUIRED")
    migration = _migration_receipt(old)
    bridge_migration = capture_bridge_migration(old) if old.bridge_id else None

    target = copy.copy(old)
    target.raw, count = re.subn(
        rb"(?m)^SERVERFS_IMAGE_ID=" + old.image.encode() + rb"(?=\r?$)",
        b"SERVERFS_IMAGE_ID=" + image_id.encode(),
        old.raw,
    )
    target.deployment = _deployment(target.raw)
    target.image = image_id
    if count != 1 or target.deployment != {**old.deployment, "SERVERFS_IMAGE_ID": image_id}:
        raise OperatorRefusal("PRIVATE_INPUT_UNSAFE")
    if _image_version(old) != _PREDECESSOR or _image_version(target) != _TARGET:
        raise OperatorRefusal("NOT_VERIFIED")

    initial = plan = previous = old_id = network = None
    old_document = new_document = None
    connector_identity = None
    published = False
    starting = set()
    original_ids = {}
    replacement_ids = {}
    ingress_ready = None
    owner_directory = old.bridge_root / "bridge/state" if old.bridge_root else None
    owner_identity = None

    def observe_owner(operator, candidate, bindings):
        if owner_directory is None:
            return None
        gate = read_record(owner_directory)
        if gate.phase != "applied":
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        attachment = operator._attachment(candidate, observation_only=True, previous=bindings)
        if (
            not attachment
            or "next_generation" in attachment
            or not attachment["slots"]
            or not attachment["invocation"]
            or owner_generation_revision(attachment["generation"]) != gate.revision
            or not operator._signed_owner_ready(attachment["generation"], attachment["slots"])
        ):
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        inventory = None
        if operator.bridge_mode == "shared":
            # This read-only worker is a v0.29 capability. Never infer
            # compatible Shared authority merely from a successful old ping.
            from .linux_shared_owner_operator import LinuxSharedOwnerOperator

            inventory = LinuxSharedOwnerOperator(operator.bridge_id).guard_inventory()
            if any(inventory[key] != attachment[key] for key in ("generation", "invocation")):
                raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        if read_record(owner_directory) != gate:
            raise ActivationChanged("Owner activation changed")
        return attachment, gate, inventory

    def probe(operator, candidate, *, authorized=False):
        token = operator.deployment["SERVERFS_HTTP_API_KEY"]
        if owner_directory is None:
            expected = tuple(sorted((wd.alias, wd.access) for wd in candidate.workdirs))
            return verify_file_core(operator.port, token, expected)
        probe_token = (
            read_shared_probe_token(operator.derived)[1]
            if authorized and operator.bridge_mode == "shared"
            else None
        )
        return verify_owned_core(operator.port, token, candidate.workdirs, probe_token=probe_token)

    def selected(service=_SERVICE):
        records = old._project_records()
        record = records.get(service)
        if record is None:
            return None
        if record["Image"] == old.image:
            operator, known_ids = old, original_ids
        elif record["Image"] == target.image and service in starting:
            operator, known_ids = target, replacement_ids
        else:
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        verified = (
            operator._core_record(records)
            if service == _SERVICE
            else operator._ingress_record(records)
        )
        if verified is None or verified["Id"] != record["Id"]:
            raise ActivationChanged("component inventory changed")
        if known_ids.setdefault(service, verified["Id"]) != verified["Id"]:
            raise ActivationChanged("component identity changed")
        if (
            service == _SERVICE
            and previous is not None
            and operator._previous(verified) != previous
        ):
            raise ActivationChanged("Core mounts changed")
        return verified

    def capture():
        nonlocal initial, plan, previous, old_id, network, old_document, new_document
        nonlocal connector_identity, owner_identity
        old._image_check()
        target._image_check()
        operator = target if published else old
        candidate = operator._capture()
        # Compare the original receipt even after publishing the new image
        # selector. Do not retarget historical migration evidence.
        if _migration_receipt(old) != migration:
            raise ActivationChanged("migration receipt changed")
        record = selected()
        if record is None:
            raise OperatorRefusal("NOT_VERIFIED")
        if (
            operator.bridge_id
            and capture_bridge_migration(operator, historical_image=old.image, record=record)
            != bridge_migration
        ):
            raise ActivationChanged("Bridge migration evidence changed")
        current_network = _network_identity(operator, record["Id"])
        current_connectors = operator._connector_identity()
        sidecar = selected(_INGRESS) if old.ingress else None
        if old.ingress and sidecar is None:
            raise OperatorRefusal("NOT_VERIFIED")
        if initial is None:
            if migration is not None:
                historical = json.loads(migration)
                legacy_networks = (
                    {historical["network_id"]}
                    if historical["schema"] == 1
                    else set(historical["network_ids"].values())
                )
                legacy_ids = {
                    historical["legacy"]["Id"],
                    *(peer["Id"] for peer in _migration_peers(historical).values()),
                }
                if any(
                    row["Id"] in legacy_ids for row in operator._project_records().values()
                ) or any(row[0] in legacy_networks for _, row in current_network):
                    raise OperatorRefusal("OWNER_AUTH_REQUIRED")
            previous = old._previous(record)
            owner_identity = observe_owner(old, candidate, previous)
            attachment = owner_identity[0] if owner_identity is not None else None
            plan = old._plan_candidate(candidate, previous, attachment)
            if owner_identity is not None and old._record_mode(record) != old._plan_mode(plan):
                raise OperatorRefusal("OWNER_AUTH_REQUIRED")
            gate = read_record(old.derived)
            observed = old.status(observation_only=True)
            if (
                plan.recreate_core
                or gate.phase != "applied"
                or gate.revision != plan.revision
                or observed.get("configuration_state") != "applied"
                or observed.get("component_state") != "ready"
                or observed.get("effective_revision") != plan.revision
                or record["State"]["Running"] is not True
                or (
                    old.ingress
                    and (
                        sidecar["State"]["Running"] is not True
                        or sidecar["State"].get("Health", {}).get("Status") != "healthy"
                    )
                )
                or _private_bytes(old.derived, "core.json") != plan.payload
            ):
                raise OperatorRefusal("NOT_VERIFIED")
            old_document = old._validate_compose(plan).encode()
            new_document = target._validate_compose(plan).encode()
            if _private_bytes(old.root, "compose.json") != old_document:
                raise OperatorRefusal("NOT_VERIFIED")
            if not probe(old, candidate):
                raise OperatorRefusal("NOT_VERIFIED")
            old_id, network, initial = record["Id"], current_network, candidate
            connector_identity = current_connectors
        if (
            candidate != initial
            or current_network != network
            or current_connectors != connector_identity
            or observe_owner(operator, candidate, previous) != owner_identity
            or _private_bytes(old.derived, "core.json") != plan.payload
            or _private_bytes(old.root, "compose.json")
            != (new_document if published else old_document)
        ):
            raise ActivationChanged("upgrade inputs changed")
        return candidate

    def stop():
        # The Core is fenced first. Independently verify each selected
        # component so a drifting Connector cannot prevent a safe stop.
        verified = True
        for service in (_SERVICE, _INGRESS) if old.ingress else (_SERVICE,):
            try:
                record = selected(service)
                if record is not None and record["State"]["Running"]:
                    old._docker("stop", "-t", "10", record["Id"])
                record = selected(service)
                if record is not None and record["State"]["Running"]:
                    verified = False
            except Exception:  # noqa: BLE001 - attempt both scoped safeguards
                verified = False
        if not verified:
            raise ActivationError("component stop unverified")

    def publish(candidate):
        nonlocal published
        if (
            capture() != candidate
            or selected()["State"]["Running"]
            or (old.ingress and selected(_INGRESS)["State"]["Running"])
        ):
            raise ActivationChanged("upgrade inputs changed before image selection")
        # Publish the new declaration before its selector, while admission is
        # blocked. Do not create a second editable policy or duplicate secrets.
        _publish(old.root, "compose.json", new_document)
        if _private_bytes(old.root, ".env") != old.raw:
            raise ActivationChanged("deployment selector changed")
        _publish(old.root, ".env", target.raw)
        published = True

    def recreate(service):
        starting.add(service)
        target._compose(
            "up",
            "-d",
            "--no-deps",
            "--no-build",
            "--pull",
            "never",
            "--force-recreate",
            service,
            document=new_document.decode(),
        )

    def start():
        nonlocal ingress_ready
        record = selected()
        if capture() != initial or record["State"]["Running"]:
            raise ActivationChanged("old Core must remain stopped")
        if old.ingress:
            if selected(_INGRESS)["State"]["Running"]:
                raise ActivationChanged("old File Ingress must remain stopped")
            recreate(_INGRESS)
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                sidecar = selected(_INGRESS)
                if (
                    sidecar is not None
                    and sidecar["Image"] == target.image
                    and sidecar["Id"] != original_ids[_INGRESS]
                    and sidecar["State"]["Running"]
                    and sidecar["State"].get("Health", {}).get("Status") == "healthy"
                ):
                    ingress_ready = (sidecar["Id"], sidecar["State"]["StartedAt"])
                    break
                time.sleep(0.25)
            else:
                raise ActivationError("new File Ingress readiness unverified")
            if (
                capture() != initial
                or selected()["State"]["Running"]
                or target._ingress_identity() != ingress_ready
            ):
                raise ActivationChanged("Core inputs changed during File Ingress startup")
        recreate(_SERVICE)

    def verify(revision):
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            record = selected()
            if (
                record is not None
                and record["Image"] == target.image
                and record["Id"] != old_id
                and record["State"]["Running"]
                and target._anonymous_401()
                and target._receipt(record) == revision
            ):
                if (
                    not probe(target, initial, authorized=True)
                    or capture() != initial
                    or (old.ingress and target._ingress_identity() != ingress_ready)
                ):
                    return False
                after = selected()
                return (
                    after is not None
                    and after["State"]["Running"] is True
                    and (after["Id"], after["State"]["StartedAt"])
                    == (record["Id"], record["State"]["StartedAt"])
                    and target._receipt(after) == revision
                )
            time.sleep(0.25)
        return False

    result = apply_activation(
        old.derived,
        capture=capture,
        revision_of=lambda _: plan.revision,
        stop=stop,
        publish=publish,
        start=start,
        verify=verify,
        unchanged_owner_directory=owner_directory,
        shared_probe=owner_directory is not None and old.bridge_mode == "shared",
    )
    if result.configuration_changed:
        raise OperatorRefusal("CONFIG_CHANGED", 5)
    return {
        "instance_id": instance_id,
        "component": "core",
        "from_version": _PREDECESSOR,
        "to_version": _TARGET,
        "configuration_state": "applied",
    }
