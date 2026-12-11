"""Create a new private managed Linux Core installation.

No Docker mutation, image pull/build, Connector or Bridge provisioning occurs.
The ordinary instance restart transaction performs first activation.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import time
from pathlib import Path

from .agent_lifecycle import render_request_from_config
from .instance_identity import InstanceIdentity
from .instance_operator import (
    LinuxOperator,
    _deployment,
    _installed_owner_worker,
    _private_bytes,
    _publish,
)
from .linux_managed_core import OwnedCoreIdentity, plan_file_core, plan_owned_core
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
from .managed_policy_input import _directory, capture_candidate


def stage_file_only(
    instance_id: str,
    config: Path,
    image: str,
    port: int,
    *,
    base: Path | None = None,
) -> dict:
    return _stage_core(instance_id, config, image, port, base=base)


def stage_owned(instance_id: str, config: Path, image: str, port: int, bridge_id: str) -> dict:
    """Stage against a separately installed, exact, blocked single-Core owner."""
    return _stage_attached(instance_id, config, image, port, bridge_id, mode="owned")


def stage_shared(instance_id: str, config: Path, image: str, port: int, bridge_id: str) -> dict:
    """Stage a pre-authorized attachment without starting or changing its Shared owner."""
    return _stage_attached(instance_id, config, image, port, bridge_id, mode="shared")


def _stage_attached(instance_id, config, image, port, bridge_id, *, mode):
    OwnedCoreIdentity(instance_id, bridge_id, "0" * 32)
    app = Path.home() / ".local/share/serverfs-agent-bridge/instances" / bridge_id
    state = Path.home() / ".config/serverfs-agent-bridge/instances" / bridge_id / "bridge/state"
    with hold_activation(app, _lock_name=".deployment.lock"), hold_activation(state):
        return _stage_core(instance_id, config, image, port, bridge_id=bridge_id, mode=mode)


def staged_owned_plan(instance_id, bridge_id, candidate, *, shared=False, observation_only=False):
    """The installed Bridge worker proves exact scope, generation and inactive unit."""
    owner_root = Path.home() / ".config/serverfs-agent-bridge/instances" / bridge_id
    if os.path.lexists(owner_root / "legacy-v027-migration"):
        raise OperatorRefusal("OWNER_AUTH_REQUIRED")
    provisional = plan_owned_core(
        candidate, (), owner=OwnedCoreIdentity(instance_id, bridge_id, "0" * 32)
    )
    slots = LinuxOperator._owner_slots(candidate, provisional)
    chains = {
        w.alias: chain for w, chain in zip(candidate.workdirs, candidate.root_chains, strict=True)
    }
    for w in candidate.workdirs:
        if w.alias not in slots and not w.read_only:
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        if w.alias in slots and any(
            other != w.alias and (chains[w.alias][-1] in chain or chain[-1] in chains[w.alias])
            for other, chain in chains.items()
        ):
            raise OperatorRefusal("ROOT_CONFLICT")
    request = render_request_from_config(candidate.workdirs, candidate.settings)
    payload = {"request": request, "slots": slots}
    try:
        action = (
            "inspect-staged-shared"
            if shared
            else "inspect-staged-preview"
            if observation_only
            else "inspect-staged"
        )
        receipt = _installed_owner_worker(
            bridge_id,
            "serverfs_agent_bridge.linux_managed_owner_update",
            [action, "--core-id", instance_id],
            payload,
        )
        if (
            set(receipt) != {"generation", "slots", "revision", "invocation"}
            or receipt["slots"] != slots
            or not slots
            or receipt["invocation"] is not None
            or not re.fullmatch(r"[0-9a-f]{32}", receipt["generation"])
            or not re.fullmatch(r"[0-9a-f]{64}", receipt["revision"])
        ):
            raise ValueError
    except Exception:  # noqa: BLE001 - redact private owner data
        raise OperatorRefusal("OWNER_AUTH_REQUIRED") from None
    return (
        plan_owned_core(
            candidate, (), owner=OwnedCoreIdentity(instance_id, bridge_id, receipt["generation"])
        ),
        receipt,
        payload,
    )


def _stage_core(instance_id, config, image, port, *, base=None, bridge_id=None, mode="owned"):
    identity = InstanceIdentity(instance_id)
    if (
        os.getuid() == 0
        or instance_id == "default"
        or not config.is_absolute()
        or config.name != "serverfs.toml"
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", image)
        or type(port) is not int
        or not 1 <= port <= 65535
    ):
        raise OperatorRefusal("INVALID_CONFIG", 2)
    base = base if base is not None else Path.home() / ".config/serverfs/instances"
    project = identity.linux_compose_project()
    root = base / instance_id
    if os.path.lexists(root):
        raise OperatorRefusal("OWNER_AUTH_REQUIRED")
    protected = (Path(__file__).resolve().parents[2], Path("/run"))
    # Protect the parent even before the instance directory exists.
    with _directory(base if os.path.lexists(base) else base.parent):
        pass
    protected += (base if os.path.lexists(base) else base.parent,)
    if bridge_id is not None:
        protected += (
            Path.home() / ".config/serverfs-agent-bridge",
            Path.home() / ".local/share/serverfs-agent-bridge",
        )
    candidate = capture_candidate(config.parent, protected_directories=protected)

    def plan_for(value):
        if bridge_id is None:
            return plan_file_core(value), None, None
        return staged_owned_plan(instance_id, bridge_id, value, shared=mode == "shared")

    plan, receipt, payload = plan_for(candidate)

    def verify_fresh_inventory():
        docker = LinuxOperator._docker
        records = json.loads(docker("image", "inspect", image))
        if (
            not isinstance(records, list)
            or len(records) != 1
            or records[0].get("Id") != image
            or records[0]
            .get("Config", {})
            .get("Labels", {})
            .get("io.modelcontextprotocol.server.name")
            != "io.github.NTLx/serverfs-mcp"
        ):
            raise OperatorRefusal("NOT_VERIFIED")
        label = f"label=com.docker.compose.project={project}"
        if (
            docker("ps", "-aq", "--filter", label)
            or docker("network", "ls", "-q", "--filter", label)
            or f"{project}_default" in docker("network", "ls", "--format", "{{.Name}}").splitlines()
        ):
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")

    verify_fresh_inventory()
    if not os.path.lexists(base):
        # The operator prepares this trusted private parent; never chmod or
        # adopt an existing shared configuration directory.
        with _directory(base.parent) as parent:
            try:
                os.mkdir(base.name, 0o700, dir_fd=parent)
            except FileExistsError:
                pass
            os.fsync(parent)
    with _directory(base) as parent:
        # Exclusive directory creation is the installation claim. A partial
        # attempt stays private and cannot be adopted by a second invocation.
        os.mkdir(instance_id, 0o700, dir_fd=parent)
        os.fsync(parent)
    with _directory(root) as parent:
        os.mkdir("derived", 0o700, dir_fd=parent)
        os.fsync(parent)
    _publish(root, "serverfs.toml", candidate.snapshot.raw)
    staged = capture_candidate(root, protected_directories=(base, config.parent, *protected))
    if plan_for(staged) != (plan, receipt, payload):
        raise OperatorRefusal("CONFIG_CHANGED", 5)
    verify_fresh_inventory()
    if capture_candidate(config.parent, protected_directories=protected) != candidate:
        raise OperatorRefusal("CONFIG_CHANGED", 5)
    if capture_candidate(root, protected_directories=(base, config.parent, *protected)) != staged:
        raise OperatorRefusal("CONFIG_CHANGED", 5)
    # Publish the installation selector last. Before this point the ordinary
    # instance operator refuses COMPONENT_NOT_INSTALLED.
    deployment = (
        f"SERVERFS_INSTALLATION_ID={secrets.token_hex(16)}\n"
        f"SERVERFS_IMAGE_ID={image}\n"
        f"SERVERFS_HTTP_PUBLISH_PORT={port}\n"
        f"SERVERFS_HTTP_API_KEY={secrets.token_urlsafe(48)}\n"
    ).encode()
    if receipt is not None:
        deployment += (f"SERVERFS_BRIDGE_ID={bridge_id}\nSERVERFS_BRIDGE_MODE={mode}\n").encode()
        generation = receipt["generation"]
        with hold_activation(root / "derived") as write:
            _publish(root / "derived", "core.json", plan.payload)
            write(ActivationRecord("blocked", plan.revision, generation))
            if capture_candidate(
                root, protected_directories=(base, config.parent, *protected)
            ) != staged or plan_for(staged) != (plan, receipt, payload):
                raise OperatorRefusal("CONFIG_CHANGED", 5)
    _deployment(deployment)
    _publish(root, ".env", deployment)
    return {
        "instance_id": instance_id,
        "component": "core",
        "staged": True,
        "configuration_state": "pending",
    }


def inspect_fresh_owned(operator, *, observation_only=False):
    """Read-only staged observation; preview never reserves writer or manager leases."""
    if observation_only:
        return fresh_owned_snapshot(operator, observation_only=True)
    app = Path.home() / ".local/share/serverfs-agent-bridge/instances" / operator.bridge_id
    state = operator.bridge_root / "bridge/state"
    with (
        hold_activation(app, _lock_name=".deployment.lock", _create=False),
        hold_activation(operator.derived, _create=False),
        hold_activation(state, _create=False),
    ):
        return fresh_owned_snapshot(operator)


def fresh_owned_snapshot(operator, *, shared=False, observation_only=False):
    """Verify a fresh staged attachment under the caller's manager locks."""
    if (
        operator.bridge_id is None
        or operator.bridge_mode != ("shared" if shared else "owned")
        or operator.ingress
        or operator.connectors
        or operator.base != Path.home() / ".config/serverfs/instances"
        or any(
            os.path.lexists(operator.root / name)
            for name in (
                "legacy-v0270.json",
                "compose.json",
            )
        )
    ):
        raise OperatorRefusal("OWNER_AUTH_REQUIRED")
    operator._image_check()
    require_empty_project(operator)
    candidate = operator._capture()
    app_base = Path.home() / ".local/share/serverfs-agent-bridge"
    checked = capture_candidate(
        operator.root,
        protected_directories=(
            operator.base,
            Path(__file__).resolve().parents[2],
            Path("/run"),
            operator.bridge_root.parent.parent,
            app_base,
        ),
    )
    if candidate.snapshot != checked.snapshot or candidate.root_chains != checked.root_chains:
        raise OperatorRefusal("CONFIG_CHANGED", 5)
    plan, receipt, payload = staged_owned_plan(
        operator.identity.instance_id,
        operator.bridge_id,
        candidate,
        shared=shared,
        observation_only=observation_only,
    )
    generation = receipt["generation"]
    core_gate = ActivationRecord("blocked", plan.revision, generation)
    owner_gate = ActivationRecord("blocked", owner_generation_revision(generation), generation)
    if (
        read_record(operator.derived) != core_gate
        or read_record(operator.bridge_root / "bridge/state") != owner_gate
        or _private_bytes(operator.derived, "core.json") != plan.payload
        or operator._capture() != candidate
    ):
        raise OperatorRefusal("OWNER_AUTH_REQUIRED")
    document = operator._validate_compose(plan)
    require_empty_project(operator)
    return candidate, plan, receipt, payload, document, core_gate, owner_gate


def require_empty_project(operator):
    """No pre-existing container or network may be adopted by first activation."""
    label = f"label=com.docker.compose.project={operator.project}"
    if (
        operator._docker("ps", "-aq", "--filter", label)
        or operator._docker("network", "ls", "-q", "--filter", label)
        or f"{operator.project}_default"
        in operator._docker("network", "ls", "--format", "{{.Name}}").splitlines()
    ):
        raise OperatorRefusal("OWNER_AUTH_REQUIRED")


def activate_fresh_owned(operator):
    """Admit the exact staged owner, then Core; failure fences both."""
    app = Path.home() / ".local/share/serverfs-agent-bridge/instances" / operator.bridge_id
    state = operator.bridge_root / "bridge/state"
    with (
        hold_activation(app, _lock_name=".deployment.lock"),
        hold_activation(operator.derived) as write_core,
        hold_activation(state) as write_owner,
    ):
        candidate, plan, receipt, payload, document, core_gate, owner_gate = fresh_owned_snapshot(
            operator
        )
        generation = receipt["generation"]
        operation = {"generation": generation, "transaction": generation}
        started_owner = started_core = False

        def check_inputs():
            operator._image_check()
            if (
                operator._capture() != candidate
                or _private_bytes(operator.derived, "core.json") != plan.payload
                or _private_bytes(operator.root, "compose.json") != document.encode()
                or operator._validate_compose(plan) != document
            ):
                raise ActivationError("fresh installation inputs changed")

        def ready_owner():
            observed = operator._owner_worker(
                "verify", {"request": payload["request"], "transaction": generation}
            )
            if {k: observed[k] for k in ("generation", "slots", "revision")} != {
                k: receipt[k] for k in ("generation", "slots", "revision")
            } or not operator._signed_owner_ready(generation, receipt["slots"]):
                raise ActivationError("fresh owner readiness differs")
            return observed

        try:
            require_empty_project(operator)
            _publish(operator.root, "compose.json", document.encode())
            check_inputs()
            _, repeated, _ = staged_owned_plan(
                operator.identity.instance_id, operator.bridge_id, candidate
            )
            if (
                repeated != receipt
                or read_record(state) != owner_gate
                or read_record(operator.derived) != core_gate
            ):
                raise ActivationError("fresh owner staging changed")
            write_owner(ActivationRecord("authorized", owner_gate.revision, generation))
            started_owner = True
            operator._owner_worker("start-staged", operation)
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                try:
                    live = ready_owner()
                except (OperatorRefusal, ActivationError, OSError):
                    time.sleep(0.25)
                else:
                    break
            else:
                raise ActivationError("fresh owner readiness unverified")
            check_inputs()
            require_empty_project(operator)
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
                document=document,
            )
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                record = operator._container()
                if record and record["State"]["Running"] and operator._anonymous_401():
                    if (
                        operator._previous(record) != plan.bindings
                        or operator._receipt(record) != plan.revision
                        or not verify_owned_core(
                            operator.port,
                            operator.deployment["SERVERFS_HTTP_API_KEY"],
                            candidate.workdirs,
                        )
                        or ready_owner() != live
                    ):
                        raise ActivationError("fresh Core readiness differs")
                    check_inputs()
                    operator._network_check()
                    after = operator._container()
                    if (
                        after is None
                        or not after["State"]["Running"]
                        or (after["Id"], after["State"]["StartedAt"])
                        != (record["Id"], record["State"]["StartedAt"])
                        or operator._receipt(after) != plan.revision
                    ):
                        raise ActivationError("fresh Core identity changed")
                    break
                time.sleep(0.25)
            else:
                raise ActivationError("fresh Core readiness unverified")
            write_owner(ActivationRecord("applied", owner_gate.revision, generation))
            write_core(ActivationRecord("applied", core_gate.revision, generation))
        except Exception:  # noqa: BLE001 - retain failed fences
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
                        operator._docker("stop", "-t", "10", record["Id"])
                    record = operator._container()
                    if record and record["State"]["Running"]:
                        safe = False
                except Exception:  # noqa: BLE001
                    safe = False
            if started_owner:
                try:
                    operator._owner_worker("stop", operation)
                except Exception:  # noqa: BLE001
                    safe = False
            raise ActivationFailed(
                "fresh Owned activation failed; recovery required"
                if safe
                else "fresh Owned activation recovery unverified"
            ) from None
    return {"effective_revision": core_gate.revision, "configuration_changed": False}
