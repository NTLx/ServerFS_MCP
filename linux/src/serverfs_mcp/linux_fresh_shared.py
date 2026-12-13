"""First admission of an independently provisioned, complete Shared topology.

No Core is allowed to start the owner or change its grant inventory. The
existing Shared global commit transaction is the sole admission mechanism.
"""

from __future__ import annotations

import os
import re
import time
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from .agent_lifecycle import render_request_from_config
from .instance_operator import LinuxOperator, _private_bytes, _publish
from .linux_managed_install import fresh_owned_snapshot, require_empty_project
from .managed_activation import (
    ActivationChanged,
    ActivationError,
    ActivationFailed,
    apply_shared_activation,
    hold_activation,
    read_record,
    read_shared_probe_token,
)
from .managed_http_probe import verify_owned_core
from .managed_operator import OperatorRefusal
from .managed_policy_input import capture_policy
from .native_config import parse_managed_config


@dataclass(frozen=True)
class FreshSharedPreflight:
    generation: str
    cores: tuple[str, ...]


def inspect_fresh_shared(manager):
    """Observe only a complete, blocked topology under existing private locks."""
    app = Path.home() / ".local/share/serverfs-agent-bridge/instances" / manager.bridge_id
    with hold_activation(app, _lock_name=".deployment.lock", _create=False):
        return _fresh_shared_transaction(manager, validate_only=True)


def activate_fresh_shared(manager):
    """Called only by the independent owner manager holding its deployment lock."""
    return _fresh_shared_transaction(manager, validate_only=False)


def _fresh_shared_transaction(manager, *, validate_only):
    root = manager.root
    state, commit = root / "bridge/state", root / "bridge/run"
    if (
        manager.base != Path.home() / ".config/serverfs/instances"
        or os.path.lexists(root / "legacy-v027-migration")
        or any(
            os.path.lexists(commit / name)
            for name in (
                "shared-commit.required",
                "shared-commit.json",
                "shared-probe.json",
            )
        )
    ):
        raise OperatorRefusal("OWNER_AUTH_REQUIRED")
    installed = manager._installed_cores()
    if not 1 <= len(installed) <= 32:
        raise OperatorRefusal("OWNER_AUTH_REQUIRED")
    ops = {i: LinuxOperator(i, base=manager.base) for i in sorted(installed)}
    gate = read_record(state)
    if gate.phase != "blocked":
        raise OperatorRefusal("OWNER_AUTH_REQUIRED")
    generation = gate.transaction
    owner_policy = capture_policy(root)
    attachments = _private_bytes(root, "attachments.json")
    owner_request = render_request_from_config(*parse_managed_config(owner_policy.raw))
    snapshots = {}
    published = set()
    started = set()
    expected_owner = None
    owner_ready = None
    owner_started = False
    request = {}

    def operation():
        return {"generation": generation, "transaction": read_record(state).transaction}

    def staged_owner():
        if manager._worker("inspect-staged", {**request, **operation()}) != expected_owner:
            raise ActivationChanged("staged Shared owner differs")

    def capture():
        nonlocal expected_owner
        if (
            manager._installed_cores() != installed
            or capture_policy(root) != owner_policy
            or _private_bytes(root, "attachments.json") != attachments
        ):
            raise ActivationChanged("fresh Shared inputs changed")
        if not snapshots:
            if read_record(state) != gate or any(
                os.path.lexists(commit / name)
                for name in (
                    "shared-commit.required",
                    "shared-commit.json",
                    "shared-probe.json",
                )
            ):
                raise ActivationChanged("fresh Shared initial fence changed")
            for i, op in ops.items():
                if op.raw != installed[i]:
                    raise ActivationChanged("fresh Shared installation changed")
                snapshots[i] = fresh_owned_snapshot(op, shared=True)
                if snapshots[i][-1] != gate:
                    raise ActivationChanged("fresh Shared generation differs")
            expected_owner = {
                "generation": generation,
                "invocation": None,
                "cores": {i: s[2]["slots"] for i, s in snapshots.items()},
            }
            request.update(
                owner_request=owner_request,
                core_requests={i: s[3]["request"] for i, s in snapshots.items()},
            )
            staged_owner()
        for i, op in ops.items():
            candidate, plan, _, _, document, *_ = snapshots[i]
            op._image_check()
            if (
                op._capture() != candidate
                or _private_bytes(op.derived, "core.json") != plan.payload
                or op._validate_compose(plan) != document
                or (
                    _private_bytes(op.root, "compose.json") != document.encode()
                    if i in published
                    else os.path.lexists(op.root / "compose.json")
                )
            ):
                raise ActivationChanged("fresh Shared Core inputs changed")
            if i not in started:
                require_empty_project(op)
        return generation

    def stop_core(i):
        op = ops[i]
        if i not in started:
            require_empty_project(op)
            return
        record = op._container()
        if record and record["State"]["Running"]:
            op._docker("stop", "-t", "10", record["Id"])
        after = op._container()
        if after and after["State"]["Running"]:
            raise ActivationError("fresh Shared Core stop unverified")

    def stop_owner():
        if read_record(state).phase == "failed":
            if owner_started and manager._worker("stop", operation()) != {"state": "stop"}:
                raise ActivationError("fresh Shared Owner stop unverified")
        else:
            staged_owner()

    def publish(selected, transaction):
        if selected != generation or read_record(state).transaction != transaction:
            raise ActivationChanged("fresh Shared transaction changed")
        for i, op in ops.items():
            require_empty_project(op)
            _publish(op.root, "compose.json", snapshots[i][4].encode())
            published.add(i)

    def start_owner():
        nonlocal owner_started
        owner_started = True
        if manager._worker("start", operation()) != {"state": "start"}:
            raise ActivationError("fresh Shared Owner start unverified")

    def verify_owner(revision):
        nonlocal owner_ready
        if revision != gate.revision:
            return False
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                receipt = manager._worker("verify", operation())
                if (
                    {**receipt, "invocation": None} != expected_owner
                    or not re.fullmatch(r"[0-9a-f]{32}", receipt["invocation"])
                    or (owner_ready is not None and receipt != owner_ready)
                ):
                    return False
                if (
                    all(
                        op._signed_owner_ready(generation, expected_owner["cores"][i])
                        for i, op in ops.items()
                    )
                    and manager._worker("verify", operation()) == receipt
                ):
                    owner_ready = receipt
                    return True
            except (OperatorRefusal, OSError, ValueError):
                pass
            time.sleep(0.25)
        return False

    def start_core(i):
        op = ops[i]
        if i not in published:
            raise ActivationError("fresh Shared Core not published")
        require_empty_project(op)
        started.add(i)
        op._compose(
            "up",
            "-d",
            "--no-deps",
            "--no-build",
            "--pull",
            "never",
            "serverfs-mcp",
            document=snapshots[i][4],
        )

    def verify_core(i, revision):
        op = ops[i]
        candidate, plan, *_ = snapshots[i]
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            record = op._container()
            if record and record["State"]["Running"] and op._anonymous_401():
                _, token = read_shared_probe_token(commit)
                if (
                    op._previous(record) != plan.bindings
                    or op._receipt(record) != revision
                    or op._record_mode(record) != "managed-shared"
                    or not verify_owned_core(
                        op.port,
                        op.deployment["SERVERFS_HTTP_API_KEY"],
                        candidate.workdirs,
                        probe_token=token,
                    )
                ):
                    return False
                op._network_check()
                after = op._container()
                return (
                    after is not None
                    and after["State"]["Running"]
                    and (after["Id"], after["State"]["StartedAt"])
                    == (record["Id"], record["State"]["StartedAt"])
                    and op._receipt(after) == revision
                )
            time.sleep(0.25)
        return False

    if validate_only:
        with ExitStack() as locks:
            for op in ops.values():
                locks.enter_context(hold_activation(op.derived, _create=False))
            locks.enter_context(hold_activation(state, _create=False))
            capture()
            staged_owner()
            capture()
        return FreshSharedPreflight(generation, tuple(ops))

    results = apply_shared_activation(
        {i: op.derived for i, op in ops.items()},
        state,
        commit_directory=commit,
        capture=capture,
        revisions_of=lambda _: ({i: s[1].revision for i, s in snapshots.items()}, gate.revision),
        stop_core=stop_core,
        stop_owner=stop_owner,
        publish=publish,
        start_owner=start_owner,
        verify_owner=verify_owner,
        start_core=start_core,
        verify_core=verify_core,
    )
    if any(result.configuration_changed for result in results.values()):
        raise ActivationChanged("fresh Shared inputs changed")
    observed = manager.validate()
    if (
        observed.generation != generation
        or observed.configuration_changed
        or observed.effective_revisions != {i: s[1].revision for i, s in snapshots.items()}
    ):
        raise ActivationFailed("fresh Shared applied topology unverified")
    return observed
