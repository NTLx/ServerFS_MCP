"""Explicit forward image upgrade of an existing Linux managed File-only Core.

Ordinary restart keeps its installed image identity immutable. This operation
reuses the existing activation journal and exact native mount/Compose checks;
it does not provision, pull, build, change policy, or operate an Owner.
"""

from __future__ import annotations

import copy
import os
import re
import time
from pathlib import Path

from . import SERVER_VERSION
from .instance_operator import (
    _PROJECT,
    _SERVICE,
    LinuxOperator,
    _deployment,
    _private_bytes,
    _publish,
)
from .managed_activation import ActivationChanged, ActivationError, apply_activation, read_record
from .managed_http_probe import verify_file_core
from .managed_operator import OperatorRefusal

_PREDECESSOR = "0.28.0"
_TARGET = "0.29.0"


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
    """Pin project network identities and all non-Core endpoint memberships."""
    operator._network_check()
    expected = {"default": False}
    for connector in operator.connectors.values():
        expected.update({connector.origin: True, connector.egress: False})
    records = operator._project_records()
    core = records.get(_SERVICE)
    if core is None or core["Id"] != container_id:
        raise OperatorRefusal("NOT_VERIFIED")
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
            or members - {container_id} - peers
        ):
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        rows[name] = (network["Id"], tuple(sorted(members - {container_id})))
    if not operator._core_networks() <= rows.keys():
        raise OperatorRefusal("NOT_VERIFIED")
    return tuple(sorted(rows.items()))


def upgrade_file_only(instance_id: str, image_id: str, *, base: Path | None = None) -> dict:
    """Switch one applied File-only Core, retaining independent Connectors.

    Bridge, sidecar and legacy-migrated installations remain outside this path.
    There is no automatic reverse selection on failure.
    """
    if (
        SERVER_VERSION != _TARGET
        or instance_id == "default"
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id)
    ):
        raise OperatorRefusal("INVALID_CONFIG", 2)
    old = LinuxOperator(instance_id, base=base)
    if (
        old.bridge_id is not None
        or old.ingress
        or os.path.lexists(old.root / "legacy-v0270.json")
        or old.image == image_id
    ):
        raise OperatorRefusal("OWNER_AUTH_REQUIRED")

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
    starting = False

    def selected():
        record = old._project_records().get(_SERVICE)
        if record is None:
            return None
        if record["Image"] == old.image:
            operator = old
        elif record["Image"] == target.image and starting:
            operator = target
        else:
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        verified = operator._container()
        if verified is None or verified["Id"] != record["Id"]:
            raise ActivationChanged("Core inventory changed")
        if operator is old and old_id is not None and verified["Id"] != old_id:
            raise ActivationChanged("old Core identity changed")
        if previous is not None and operator._previous(verified) != previous:
            raise ActivationChanged("Core mounts changed")
        return verified

    def capture():
        nonlocal initial, plan, previous, old_id, network, old_document, new_document
        nonlocal connector_identity
        old._image_check()
        target._image_check()
        operator = target if published else old
        candidate = operator._capture()
        record = selected()
        if record is None:
            raise OperatorRefusal("NOT_VERIFIED")
        current_network = _network_identity(operator, record["Id"])
        current_connectors = operator._connector_identity()
        if initial is None:
            previous = old._previous(record)
            plan = old._plan_candidate(candidate, previous, None)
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
                or _private_bytes(old.derived, "core.json") != plan.payload
            ):
                raise OperatorRefusal("NOT_VERIFIED")
            old_document = old._validate_compose(plan).encode()
            new_document = target._validate_compose(plan).encode()
            if _private_bytes(old.root, "compose.json") != old_document:
                raise OperatorRefusal("NOT_VERIFIED")
            if not verify_file_core(
                old.port,
                old.deployment["SERVERFS_HTTP_API_KEY"],
                tuple(sorted((wd.alias, wd.access) for wd in candidate.workdirs)),
            ):
                raise OperatorRefusal("NOT_VERIFIED")
            old_id, network, initial = record["Id"], current_network, candidate
            connector_identity = current_connectors
        if (
            candidate != initial
            or current_network != network
            or current_connectors != connector_identity
            or _private_bytes(old.derived, "core.json") != plan.payload
            or _private_bytes(old.root, "compose.json")
            != (new_document if published else old_document)
        ):
            raise ActivationChanged("upgrade inputs changed")
        return candidate

    def stop():
        record = selected()
        if record is not None and record["State"]["Running"]:
            old._docker("stop", "-t", "10", record["Id"])
        record = selected()
        if record is not None and record["State"]["Running"]:
            raise ActivationError("Core stop unverified")

    def publish(candidate):
        nonlocal published
        if capture() != candidate or selected()["State"]["Running"]:
            raise ActivationChanged("upgrade inputs changed before image selection")
        # Publish the new declaration before its selector, while admission is
        # blocked. Do not create a second editable policy or duplicate secrets.
        _publish(old.root, "compose.json", new_document)
        if _private_bytes(old.root, ".env") != old.raw:
            raise ActivationChanged("deployment selector changed")
        _publish(old.root, ".env", target.raw)
        published = True

    def start():
        nonlocal starting
        record = selected()
        if capture() != initial or record["State"]["Running"]:
            raise ActivationChanged("old Core must remain stopped")
        starting = True
        target._compose(
            "up",
            "-d",
            "--no-deps",
            "--no-build",
            "--pull",
            "never",
            "--force-recreate",
            _SERVICE,
            document=new_document.decode(),
        )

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
                expected = tuple(sorted((wd.alias, wd.access) for wd in initial.workdirs))
                return (
                    verify_file_core(
                        target.port, target.deployment["SERVERFS_HTTP_API_KEY"], expected
                    )
                    and capture() == initial
                    and selected()["Id"] == record["Id"]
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
