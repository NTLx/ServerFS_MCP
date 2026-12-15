"""Local named Shared owner lifecycle for an existing fixed topology.

The independent owner ledger, not a Core's requested attachment list,
selects the complete inventory. Native installed Core and Bridge proofs
must agree before a lifecycle transaction is allowed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path

from .agent_lifecycle import render_request_from_config
from .instance_identity import valid_id
from .instance_operator import (
    LinuxOperator,
    _deployment,
    _installed_owner_worker,
    _owner_release,
    _private_bytes,
    _publish,
)
from .linux_managed_core import CoreMountPlan
from .managed_activation import (
    ActivationChanged,
    ActivationError,
    ActivationFailed,
    apply_shared_activation,
    hold_activation,
    owner_generation_revision,
    read_record,
    read_shared_probe_token,
)
from .managed_http_probe import _verify_core, verify_owned_core
from .managed_operator import OperatorRefusal
from .managed_policy_input import PolicyCandidate, PolicySnapshot, _directory, capture_policy
from .native_config import parse_managed_config


@dataclass(frozen=True)
class SharedPreflight:
    generation: str
    next_generation: str
    invocation: str
    owner_change_required: bool
    configuration_changed: bool
    cores: tuple[str, ...]
    effective_revisions: dict[str, str]
    plans: dict[str, CoreMountPlan] = field(repr=False)
    candidates: dict[str, PolicyCandidate] = field(repr=False)
    owner_policy: PolicySnapshot = field(repr=False)
    attachment_bytes: bytes = field(repr=False)
    installed: dict[str, bytes] = field(repr=False)
    core_identities: dict[str, tuple[str, str]] = field(repr=False)
    ingress_identities: dict[str, tuple[str, str] | None] = field(repr=False)
    connector_identities: dict[str, tuple | None] = field(repr=False)
    request: dict = field(repr=False)
    receipt: dict = field(repr=False)


class LinuxSharedOwnerOperator:
    """Independently select a named installed owner, never an attached Core."""

    def __init__(self, bridge_id: str, *, base: Path | None = None):
        self.bridge_id = valid_id(bridge_id)
        if self.bridge_id == "default" or os.getuid() == 0:
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        self.root = Path.home() / ".config/serverfs-agent-bridge/instances" / bridge_id
        self.base = base if base is not None else Path.home() / ".config/serverfs/instances"

    def _worker(self, action, payload):
        try:
            return _installed_owner_worker(
                self.bridge_id,
                "serverfs_agent_bridge.linux_managed_shared_update",
                [action],
                payload,
                timeout=120 if action in {"apply", "start", "stop"} else 60,
            )
        except Exception:  # noqa: BLE001 - redact private worker output
            raise OperatorRefusal("OWNER_AUTH_REQUIRED") from None

    def _inventory(self):
        receipt = self._worker("inventory", {})
        if (
            not isinstance(receipt, dict)
            or set(receipt) != {"generation", "invocation", "cores"}
            or any(
                not isinstance(receipt[key], str) or not re.fullmatch(r"[0-9a-f]{32}", receipt[key])
                for key in ("generation", "invocation")
            )
            or not isinstance(receipt["cores"], dict)
            or not 1 <= len(receipt["cores"]) <= 32
        ):
            raise OperatorRefusal("NOT_VERIFIED")
        for core_id, slots in receipt["cores"].items():
            if (
                valid_id(core_id) in {"default", self.bridge_id}
                or not isinstance(slots, dict)
                or not 1 <= len(slots) <= 16
                or any(
                    not isinstance(alias, str)
                    or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", alias)
                    or not isinstance(slot, str)
                    or not re.fullmatch(r"/workdirs/(0[1-9]|1[0-6])", slot)
                    for alias, slot in slots.items()
                )
                or len(set(slots.values())) != len(slots)
            ):
                raise OperatorRefusal("NOT_VERIFIED")
        return receipt

    def guard_inventory(self):
        """Return the full configured Owner alias scope from the installed read-only worker."""
        receipt = self._worker("guard-inventory", {})
        aliases = receipt.get("aliases") if isinstance(receipt, dict) else None
        if (
            not isinstance(receipt, dict)
            or set(receipt) != {"generation", "invocation", "aliases"}
            or any(
                not isinstance(receipt[key], str) or not re.fullmatch(r"[0-9a-f]{32}", receipt[key])
                for key in ("generation", "invocation")
            )
            or not isinstance(aliases, list)
            or len(aliases) > 16
            or any(
                not isinstance(alias, str)
                or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", alias)
                for alias in aliases
            )
            or len(set(aliases)) != len(aliases)
        ):
            raise OperatorRefusal("NOT_VERIFIED")
        return {
            "generation": receipt["generation"],
            "invocation": receipt["invocation"],
            "aliases": tuple(aliases),
        }

    def _installed_cores(self):
        """Match independent owner membership against local installation records."""
        selected = {}
        with _directory(self.base) as parent:
            names = sorted(os.listdir(parent))
            before = os.fstat(parent)
            for name in names:
                valid_id(name)
                raw = _private_bytes(self.base / name, ".env")
                deployment = _deployment(raw)
                if deployment.get("SERVERFS_BRIDGE_ID") != self.bridge_id:
                    continue
                if deployment.get("SERVERFS_BRIDGE_MODE") != "shared":
                    raise OperatorRefusal("OWNER_AUTH_REQUIRED")
                selected[name] = raw
            with _directory(self.base) as current:
                after = os.fstat(current)
                if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino) or sorted(
                    os.listdir(current)
                ) != names:
                    raise OperatorRefusal("CONFIG_CHANGED", 5)
        return selected

    def _capture_core(self, op, generation, slots):
        """Verify the old loaded projection independently of edited TOML."""
        op._image_check()
        op._network_check()
        record = op._container()
        if record is None or record["State"]["Running"] is not True:
            raise OperatorRefusal("NOT_VERIFIED")
        previous = op._previous(record)
        if op._record_mode(record) != "managed-shared":
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        gate = read_record(op.derived)
        raw = _private_bytes(op.derived, "core.json")
        revision = hashlib.sha256(raw).hexdigest()
        document = json.loads(raw)
        if (
            gate.phase != "applied"
            or gate.revision != revision
            or document.get("schema") != 2
            or document.get("owner")
            != {
                "core_id": op.identity.instance_id,
                "bridge_id": self.bridge_id,
                "generation": generation,
            }
            or op._receipt(record) != revision
            or not op._anonymous_401()
        ):
            raise OperatorRefusal("NOT_VERIFIED")
        expected = tuple(
            sorted(
                (
                    item["policy"]["alias"],
                    "read-only" if item["policy"]["read_only"] else "read-write",
                )
                for item in document["slots"]
            )
        )
        scope = {
            item["policy"]["alias"]: (
                item["scope"]["agent_mode"],
                item["scope"]["agent_runtimes"],
                item["scope"]["repo_ops_enabled"],
            )
            for item in document["slots"]
        }
        if (
            expected
            != tuple(
                sorted(
                    (item.alias, "read-only" if item.read_only else "read-write")
                    for item in previous
                )
            )
            or not _verify_core(
                op.port, op.deployment["SERVERFS_HTTP_API_KEY"], expected, owned_scope=scope
            )
            or not op._signed_owner_ready(generation, slots)
        ):
            raise OperatorRefusal("NOT_VERIFIED")
        after = op._container()
        identity = (record["Id"], record["State"]["StartedAt"])
        if (
            after is None
            or after["State"]["Running"] is not True
            or (after["Id"], after["State"]["StartedAt"]) != identity
            or op._receipt(after) != revision
            or read_record(op.derived) != gate
            or _private_bytes(op.derived, "core.json") != raw
        ):
            raise OperatorRefusal("CONFIG_CHANGED", 5)
        return op._capture(), previous, identity, gate

    def _fresh_staged(self):
        return (
            not os.path.lexists(self.root / "legacy-v027-migration")
            and read_record(self.root / "bridge/state").phase == "blocked"
            and not any(
                os.path.lexists(self.root / "bridge/run" / name)
                for name in (
                    "shared-commit.required",
                    "shared-commit.json",
                    "shared-probe.json",
                )
            )
        )

    def validate(self):
        """Read-only preparation of the complete fixed Shared topology."""
        if self._fresh_staged():
            from .linux_fresh_shared import inspect_fresh_shared

            return inspect_fresh_shared(self)
        return self._validate(secrets.token_hex(16))

    def status(self):
        """Observe a staged or live topology without requiring live writer leases."""
        if self._fresh_staged():
            from .linux_fresh_shared import inspect_fresh_shared

            return inspect_fresh_shared(self)
        return self._validate(secrets.token_hex(16), require_idle=False)

    def _validate(self, next_generation: str, *, require_idle: bool = True) -> SharedPreflight:
        owner_policy = capture_policy(self.root)
        attachment_bytes = _private_bytes(self.root, "attachments.json")
        inventory = self._inventory()
        installed = self._installed_cores()
        if set(installed) != set(inventory["cores"]):
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        ops = {i: LinuxOperator(i, base=self.base) for i in sorted(installed)}
        if any(op.raw != installed[i] for i, op in ops.items()):
            raise OperatorRefusal("CONFIG_CHANGED", 5)
        generation = inventory["generation"]

        def capture():
            return {
                i: self._capture_core(op, generation, inventory["cores"][i])
                for i, op in ops.items()
            }

        initial = capture()
        ingress = {i: op._ingress_identity() for i, op in ops.items()}
        connectors = {i: op._connector_identity() for i, op in ops.items()}
        request = {
            "owner_request": render_request_from_config(*parse_managed_config(owner_policy.raw)),
            "core_requests": {
                i: render_request_from_config(value[0].workdirs, value[0].settings)
                for i, value in initial.items()
            },
            "generation": next_generation,
        }
        action = "prepare" if require_idle else "inspect"
        prepared = self._worker(action, request)
        if (
            not isinstance(prepared, dict)
            or set(prepared) != {*inventory, "next_generation", "owner_change_required"}
            or any(prepared[key] != value for key, value in inventory.items())
            or prepared["next_generation"] != next_generation
            or type(prepared["owner_change_required"]) is not bool
        ):
            raise OperatorRefusal("CONFIG_CHANGED", 5)
        plans = {}
        for i, op in ops.items():
            candidate, previous, _, _ = initial[i]
            plans[i] = op._plan_candidate(
                candidate,
                previous,
                {
                    "slots": inventory["cores"][i],
                    "generation": generation,
                    "next_generation": next_generation,
                },
            )
            op._validate_compose(plans[i])
        if (
            capture() != initial
            or any(not op._ingress_ready(ingress[i]) for i, op in ops.items())
            or any(op._connector_identity() != connectors[i] for i, op in ops.items())
            or capture_policy(self.root) != owner_policy
            or _private_bytes(self.root, "attachments.json") != attachment_bytes
            or self._inventory() != inventory
            or self._installed_cores() != installed
            or self._worker(action, request) != prepared
        ):
            raise OperatorRefusal("CONFIG_CHANGED", 5)
        changed = prepared["owner_change_required"]
        effective = {i: value[3].revision for i, value in initial.items()}
        if not changed:
            # Distinguish real pending configuration from the preview generation.
            changed = any(
                op._plan_candidate(
                    initial[i][0],
                    initial[i][1],
                    {"slots": inventory["cores"][i], "generation": generation},
                ).revision
                != effective[i]
                for i, op in ops.items()
            )
        return SharedPreflight(
            generation,
            next_generation,
            inventory["invocation"],
            prepared["owner_change_required"],
            changed,
            tuple(ops),
            effective,
            plans,
            {i: value[0] for i, value in initial.items()},
            owner_policy,
            attachment_bytes,
            installed,
            {i: value[2] for i, value in initial.items()},
            ingress,
            connectors,
            request,
            prepared,
        )

    def restart(self) -> SharedPreflight:
        """Coordinate the independently selected Owner and its complete live Core set."""
        app = Path.home() / ".local/share/serverfs-agent-bridge/instances" / self.bridge_id
        with hold_activation(app, _lock_name=".deployment.lock"):
            if (
                os.path.lexists(self.root / "legacy-v027-migration")
                and read_record(self.root / "bridge/state").phase == "blocked"
            ):
                from .linux_legacy_migration import activate_migrated_shared_owner

                return activate_migrated_shared_owner(self)
            if self._fresh_staged():
                from .linux_fresh_shared import activate_fresh_shared

                return activate_fresh_shared(self)
            initial = self.validate()
            ops = {i: LinuxOperator(i, base=self.base) for i in initial.cores}
            return self._restart(initial, ops)

    def upgrade(self, release: str):
        """Forward-switch a staged Shared Owner using its existing joint transaction."""
        from . import SERVER_VERSION

        if SERVER_VERSION != "0.30.0":
            raise OperatorRefusal("NOT_VERIFIED")
        app = Path.home() / ".local/share/serverfs-agent-bridge/instances" / self.bridge_id
        with hold_activation(app, _lock_name=".deployment.lock"):
            if self._fresh_staged() or read_record(self.root / "bridge/state").phase != "applied":
                raise OperatorRefusal("OWNER_AUTH_REQUIRED")
            previous = _owner_release(self.bridge_id)
            target = _owner_release(self.bridge_id, release)
            if previous == target:
                raise OperatorRefusal("NOT_VERIFIED")
            # The staged worker checks both installed package versions, its own
            # interpreter and the candidate configuration before any fencing.
            receipt = self._forward_worker(previous, target, "inspect-upgrade", {})
            if receipt != {"from_version": "0.29.0", "to_version": "0.30.0"}:
                raise OperatorRefusal("NOT_VERIFIED")
            initial = self.validate()
            if initial.configuration_changed or initial.owner_change_required:
                raise OperatorRefusal("CONFIG_CHANGED", 5)
            ops = {i: LinuxOperator(i, base=self.base) for i in initial.cores}
            from .linux_managed_upgrade import capture_bridge_migration

            migrations = {i: capture_bridge_migration(op) for i, op in ops.items()}
            if any(value is not None for value in migrations.values()) and not all(
                value is not None for value in migrations.values()
            ):
                raise OperatorRefusal("OWNER_AUTH_REQUIRED")
            return self._restart(initial, ops, forward=(previous, target), migrations=migrations)

    def _forward_worker(self, previous, target, action, payload):
        try:
            return _installed_owner_worker(
                self.bridge_id,
                "serverfs_agent_bridge.linux_managed_shared_update",
                [action],
                {**payload, "previous_release": previous.name, "release": target.name},
                timeout=180,
                forward_release=target.name,
            )
        except Exception:  # noqa: BLE001 - private release evidence
            raise OperatorRefusal("OWNER_AUTH_REQUIRED") from None

    def _restart(
        self,
        initial: SharedPreflight,
        ops: dict[str, LinuxOperator],
        *,
        forward=None,
        migrations=None,
    ):
        owner_directory = self.root / "bridge/state"
        commit_directory = self.root / "bridge/run"
        generation = initial.next_generation
        owner_revision = owner_generation_revision(generation)
        first = True
        stopped = set()
        verified_owner = None

        def check_migrations():
            if migrations is not None:
                from .linux_managed_upgrade import capture_bridge_migration

                if {i: capture_bridge_migration(op) for i, op in ops.items()} != migrations:
                    raise ActivationChanged("Shared migration evidence changed")

        def capture():
            nonlocal first
            if first:
                if self._validate(generation) != initial:
                    raise ActivationChanged("Shared preflight changed")
                if forward is not None and _owner_release(self.bridge_id) != forward[0]:
                    raise ActivationChanged("Shared release selection changed")
                first = False
            if (
                capture_policy(self.root) != initial.owner_policy
                or _private_bytes(self.root, "attachments.json") != initial.attachment_bytes
                or self._installed_cores() != initial.installed
                or any(op._capture() != initial.candidates[i] for i, op in ops.items())
                or any(
                    op._connector_identity() != initial.connector_identities[i]
                    for i, op in ops.items()
                )
            ):
                raise ActivationChanged("Shared policy input changed")
            check_migrations()
            return initial

        def stop_core(i):
            op = ops[i]
            record = op._container()
            if record is None:
                raise ActivationError("installed Shared Core missing")
            op._previous(record)
            if i not in stopped:
                if (record["Id"], record["State"]["StartedAt"]) != initial.core_identities[i]:
                    raise ActivationChanged("Shared Core identity changed")
            if record["State"]["Running"]:
                op._docker("stop", "-t", "10", record["Id"])
            after = op._container()
            if after is None or after["Id"] != record["Id"] or after["State"]["Running"]:
                raise ActivationError("Shared Core stop unverified")
            stopped.add(i)

        def stop_owner():
            gate = read_record(owner_directory)
            transaction = gate.transaction
            payload = {"generation": generation, "transaction": transaction}
            if gate.phase == "failed":
                if self._worker("stop", payload) != {"state": "stop"}:
                    raise ActivationError("Shared Owner stop unverified")
                return
            capture()
            request = {**initial.request, "expected": initial.receipt, "transaction": transaction}
            result = (
                self._worker("apply", request)
                if forward is None
                else self._forward_worker(*forward, "apply-upgrade", request)
            )
            if result != {"state": "published"}:
                raise ActivationError("Shared Owner publication unverified")
            if forward is not None and _owner_release(self.bridge_id) != forward[1]:
                raise ActivationError("Shared release selection unverified")

        def publish(candidate, transaction):
            if candidate != initial or read_record(owner_directory).transaction != transaction:
                raise ActivationChanged("Shared activation transaction changed")
            for i, op in ops.items():
                record = op._container()
                if record is None or record["State"]["Running"]:
                    raise ActivationError("Shared Core not stopped")
                plan = initial.plans[i]
                _publish(op.derived, "core.json", plan.payload)
                _publish(op.root, "compose.json", op._validate_compose(plan).encode())

        def payload():
            return {
                "generation": generation,
                "transaction": read_record(owner_directory).transaction,
            }

        def start_owner():
            if forward is not None and _owner_release(self.bridge_id) != forward[1]:
                raise ActivationError("Shared release selection changed")
            if self._worker("start", payload()) != {"state": "start"}:
                raise ActivationError("Shared Owner start unverified")

        def verify_owner(revision):
            nonlocal verified_owner
            if revision != owner_revision or (
                forward is not None and _owner_release(self.bridge_id) != forward[1]
            ):
                return False
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                try:
                    receipt = self._worker("verify", payload())
                    if (
                        set(receipt) != {"generation", "invocation", "cores"}
                        or receipt["generation"] != generation
                        or receipt["cores"] != initial.receipt["cores"]
                        or not re.fullmatch(r"[0-9a-f]{32}", receipt["invocation"])
                        or receipt["invocation"] == initial.invocation
                        or (verified_owner is not None and receipt != verified_owner)
                    ):
                        return False
                    if (
                        all(
                            op._signed_owner_ready(generation, receipt["cores"][i])
                            for i, op in ops.items()
                        )
                        and self._worker("verify", payload()) == receipt
                    ):
                        verified_owner = receipt
                        return True
                except (OperatorRefusal, OSError, ValueError):
                    pass
                time.sleep(0.25)
            return False

        def start_core(i):
            op, plan = ops[i], initial.plans[i]
            op._image_check()
            op._network_check()
            record = op._container()
            if (
                record is None
                or record["Id"] != initial.core_identities[i][0]
                or not op._ingress_ready(initial.ingress_identities[i])
                or op._connector_identity() != initial.connector_identities[i]
            ):
                raise ActivationChanged("Shared Core identity changed")
            document = op._validate_compose(plan)
            if _private_bytes(op.root, "compose.json") != document.encode():
                raise ActivationChanged("Shared Compose declaration changed")
            if plan.recreate_core:
                op._compose(
                    "up",
                    "-d",
                    "--no-deps",
                    "--no-build",
                    "--pull",
                    "never",
                    "--force-recreate",
                    "serverfs-mcp",
                    document=document,
                )
            else:
                op._docker("start", record["Id"])

        def verify_core(i, revision):
            op, plan = ops[i], initial.plans[i]
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                record = op._container()
                if record is not None and record["State"]["Running"] and op._anonymous_401():
                    if (
                        op._previous(record) != plan.bindings
                        or op._receipt(record) != revision
                        or (record["Id"] != initial.core_identities[i][0]) != plan.recreate_core
                        or op._record_mode(record) != "managed-shared"
                    ):
                        return False
                    _, token = read_shared_probe_token(commit_directory)
                    if not verify_owned_core(
                        op.port,
                        op.deployment["SERVERFS_HTTP_API_KEY"],
                        initial.candidates[i].workdirs,
                        probe_token=token,
                    ):
                        return False
                    after = op._container()
                    check_migrations()
                    return (
                        after is not None
                        and after["State"]["Running"] is True
                        and (after["Id"], after["State"]["StartedAt"])
                        == (record["Id"], record["State"]["StartedAt"])
                        and op._receipt(after) == revision
                        and op._ingress_ready(initial.ingress_identities[i])
                        and op._connector_identity() == initial.connector_identities[i]
                    )
                time.sleep(0.25)
            return False

        results = apply_shared_activation(
            {i: op.derived for i, op in ops.items()},
            owner_directory,
            commit_directory=commit_directory,
            capture=capture,
            revisions_of=lambda _: (
                {i: plan.revision for i, plan in initial.plans.items()},
                owner_revision,
            ),
            stop_core=stop_core,
            stop_owner=stop_owner,
            publish=publish,
            start_owner=start_owner,
            verify_owner=verify_owner,
            start_core=start_core,
            verify_core=verify_core,
        )
        if any(result.configuration_changed for result in results.values()):
            raise ActivationChanged("Shared configuration changed after application")
        observed = self.validate()
        if observed.configuration_changed:
            raise ActivationChanged("Shared configuration changed after application")
        if observed.connector_identities != initial.connector_identities:
            raise ActivationFailed("Shared Connector identity changed")
        if observed.generation != generation or observed.effective_revisions != {
            i: plan.revision for i, plan in initial.plans.items()
        }:
            raise ActivationFailed("Shared applied generation unverified")
        return observed


def main(argv: list[str] | None = None, *, base: Path | None = None) -> int:
    """Named Owner validate/restart; recovery remains explicitly gated."""
    import argparse

    from .linux_fresh_shared import FreshSharedPreflight
    from .managed_operator import _error

    parser = argparse.ArgumentParser(prog="serverfs-linux-shared-owner")
    parser.add_argument("operation", choices=("validate", "restart", "status", "upgrade"))
    parser.add_argument("--bridge-id", required=True)
    parser.add_argument("--release")
    parser.add_argument("--json", action="store_true", help="JSON result (default)")
    args = parser.parse_args(argv)
    result = {
        "schema_version": 1,
        "target_kind": "bridge",
        "target_id": args.bridge_id,
        "operation": args.operation,
        "outcome": "refused",
        "configuration_state": "unknown",
        "configured_revision": None,
        "effective_revision": None,
        "affected_components": [],
        "components": [],
        "reason_code": None,
    }
    try:
        operator = LinuxSharedOwnerOperator(args.bridge_id, base=base)
        if (args.operation == "upgrade") != (args.release is not None):
            raise OperatorRefusal("INVALID_CONFIG", 2)
        receipt = (
            operator.upgrade(args.release)
            if args.operation == "upgrade"
            else getattr(operator, args.operation)()
        )
        owner_revision = owner_generation_revision(receipt.generation)
        owner = {"kind": "bridge", "id": args.bridge_id}
        cores = [{"kind": "core", "id": i} for i in receipt.cores]
        if isinstance(receipt, FreshSharedPreflight):
            result.update(
                outcome="ok",
                configuration_state="pending",
                configured_revision=owner_revision,
                affected_components=[owner, *cores] if args.operation != "status" else [],
                components=[
                    {**component, "state": "stopped", "effective_revision": None}
                    for component in (owner, *cores)
                ],
            )
        else:
            result.update(
                outcome="ok",
                configuration_state="pending" if receipt.configuration_changed else "applied",
                configured_revision=None if receipt.configuration_changed else owner_revision,
                effective_revision=owner_revision,
                affected_components=[owner, *cores] if args.operation != "status" else [],
                components=[
                    {**owner, "state": "ready", "effective_revision": owner_revision},
                    *(
                        {
                            **core,
                            "state": "ready",
                            "effective_revision": receipt.effective_revisions[core["id"]],
                        }
                        for core in cores
                    ),
                ],
            )
        code = 0
    except Exception as exc:  # noqa: BLE001 - never emit private policy or worker details
        code, reason = _error(exc)
        result.update(
            outcome="failed" if code == 4 else "refused",
            configuration_state="failed" if code == 4 else "pending" if code == 5 else "unknown",
            reason_code=reason,
        )
    print(json.dumps(result, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
