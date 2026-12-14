"""Stopped-owner publication for the Linux managed policy-only slice.

The host manager must serialize the instance, stop the dependent Core and
verify installed topology/overlapping writers before calling this local
primitive. No service start, Core binding publication or admission occurs.
"""

from __future__ import annotations

import fcntl
import os
import re
import secrets
import stat
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path

from .config import BridgeConfig
from .core_grants_private import _parse_grants
from .errors import ManagedTaskStateBlocked
from .leases import hold_existing_owner_leases
from .linux_managed_owner_process import (
    RunningOwner,
    owner_unit_name,
    require_inactive_owner,
    require_owner_stopped,
)
from .linux_v0250_provision import _canonical_no_links, _overlap
from .managed_owner_gate import _directory
from .managed_owner_state import (
    OwnerState,
    _create_at,
    _read,
    _read_at,
    _require_current_directory,
    prepare_owner_state,
    publish_prepared_ledger,
    read_owner_state,
    require_blocked_owner,
    verify_prepared_grants,
)
from .managed_reconciliation import ReconciliationPlan, plan_transition
from .store import TaskStore


def _hold_existing_leases(config: BridgeConfig, state: OwnerState):
    return hold_existing_owner_leases(
        config.lock_dir, (entry.alias for entry in state.prepared_scope)
    )


@dataclass(frozen=True)
class OwnerUpdateCandidate:
    """Captured private owner inputs; never include their values in diagnostics."""

    old_config: dict = field(repr=False)
    old_grants: dict = field(repr=False)
    config: BridgeConfig = field(repr=False)
    candidate: BridgeConfig = field(repr=False)
    plan: ReconciliationPlan = field(repr=False)
    prepared: OwnerState = field(repr=False)
    grants: dict = field(repr=False)


def preflight_owner_update(
    root: Path,
    *,
    previous: OwnerState,
    candidate_document: dict,
) -> OwnerUpdateCandidate:
    """Read-only candidate validation, before blocking or stopping either service.

    A host manager still validates the dependent Core projection and writer
    inventory and repeats this capture under its activation lock.
    """
    from .render_config import _RUNTIME_KEYS

    bridge_id = previous.bridge_id
    core_id = previous.credential.core_id
    old_document = _read(root, "config.json", 0o600)
    config = BridgeConfig.from_document(old_document)
    candidate = BridgeConfig.from_document(candidate_document)
    generation = candidate.managed_generation
    if (
        root != Path.home() / ".config/serverfs-agent-bridge/instances" / bridge_id
        or config.bridge_id != bridge_id
        or config.managed_generation != previous.prepared_generation
        or config.state_dir != root / "bridge/state"
        or config.lock_dir != root / "bridge/locks"
        or config.socket_path != root / "bridge/run/bridge.sock"
        or generation is None
        or {
            k: v
            for k, v in old_document.items()
            if k not in {"workdirs", "managed_generation", "limits", *_RUNTIME_KEYS}
        }
        != {
            k: v
            for k, v in candidate_document.items()
            if k not in {"workdirs", "managed_generation", "limits", *_RUNTIME_KEYS}
        }
        or any(
            {k: v for k, v in candidate_document[name].items() if k not in keys}
            != {k: v for k, v in old_document.get(name, {}).items() if k not in keys}
            for name, keys in _RUNTIME_KEYS.items()
            if name in candidate_document
        )
    ):
        raise ValueError("owner installation or provider settings differ")
    if read_owner_state(root, bridge_id=bridge_id, core_id=core_id) != previous:
        raise ValueError("installed owner state changed")
    # Do not trust a resolved path produced by the configuration parser alone.
    roots = [
        _canonical_no_links(Path(item["host_path"]), must_exist=True)
        for item in candidate_document["workdirs"]
    ]
    private = (
        root.parent.parent,
        Path.home() / ".local/share/serverfs-agent-bridge",
        Path.home() / ".local/state/serverfs-agent-bridge",
    )
    if any(
        _overlap(path, other)
        for index, path in enumerate(roots)
        for other in (*roots[index + 1 :], *private)
    ):
        raise ValueError("owner candidate root overlap")
    old_grant_doc = _read(config.state_dir, "core-grants.json", 0o600)
    if (
        old_grant_doc.get("schema_version") != 3
        or old_grant_doc.get("generation") != config.managed_generation
    ):
        raise ValueError("installed grant generation differs")
    old_grants = _parse_grants(old_grant_doc, bridge_id, config.policies)
    verify_prepared_grants(previous, generation=config.managed_generation, grants=old_grants)
    # Use the installation ceiling, not just the currently applied methods:
    # narrowing a previous generation must not erase its execution history.
    methods = previous.credential.methods
    # Repo Ops launch local subprocesses. Even a separate POSIX session
    # remains in the systemd service cgroup, which the publisher drains.
    if any(m.startswith(("task.", "runtime.")) for m in methods) and (
        (config.codex.enabled and not config.codex.use_proxy) or config.acp_profiles
    ):
        # Model discovery can connect to the independent Codex daemon;
        # task interactions may also address existing provider sessions.
        # The installed ceiling, not only task.submit, bounds this risk.
        raise ValueError("owner provider execution containment is not verified")
    plan = plan_transition(
        mode="owned",
        installed_credential=previous.credential,
        applied_scope=previous.prepared_scope,
        applied_grants=old_grants,
        retained_scope=previous.retained_scope,
        candidate_policies=tuple(candidate.policies._by_alias.values()),
    )
    prepared = prepare_owner_state(previous, plan=plan, generation=generation)
    document = {
        "schema_version": 3,
        "bridge_id": bridge_id,
        "generation": generation,
        "grants": [
            {
                "core_id": grant.core_id,
                "key_id": grant.key_id,
                "secret_hex": grant.secret.hex(),
                "methods": sorted(grant.methods),
                "workdirs": [
                    {
                        "alias": alias,
                        "policy_sha256": digest,
                        "root_sha256": dict(grant.root_pins)[alias],
                    }
                    for alias, digest in grant.workdirs
                ],
            }
            for grant in plan.grants
        ],
    }
    verify_prepared_grants(
        prepared,
        generation=generation,
        grants=_parse_grants(document, bridge_id, candidate.policies),
    )
    return OwnerUpdateCandidate(
        old_document, old_grant_doc, config, candidate, plan, prepared, document
    )


def publish_stopped_owner_update(
    root: Path,
    *,
    previous: OwnerState,
    candidate_document: dict,
    transaction: str,
    evidence: RunningOwner | None,
) -> OwnerState:
    """Publish exact owner config, ledger and grants under a blocked journal.

    This deliberately does not authorize the next generation. Local provider
    scopes require the captured service cgroup, durable task-state and guard
    proofs together. External daemon/ACP remain unsupported.
    The manager must recapture the administrator input and publish the
    dependent Core projection before any activation.
    """
    captured = preflight_owner_update(
        root, previous=previous, candidate_document=candidate_document
    )
    bridge_id = previous.bridge_id
    core_id = previous.credential.core_id
    old_document, old_grant_doc = captured.old_config, captured.old_grants
    config, candidate = captured.config, captured.candidate
    plan, prepared, document = captured.plan, captured.prepared, captured.grants
    generation = candidate.managed_generation
    if (
        generation is None
        or (evidence is None and previous.prepared_scope)
        or (evidence is not None and evidence.unit != owner_unit_name(bridge_id))
    ):
        raise ValueError("owner stop evidence or state identity differs")

    def stopped():
        if evidence is None:
            require_inactive_owner(bridge_id)
        else:
            require_owner_stopped(evidence)
        if config.socket_path.exists() or config.socket_path.is_symlink():
            raise ValueError("stopped owner socket remains present")

    require_blocked_owner(config.state_dir, generation=generation, transaction=transaction)
    if TaskStore.inspect_managed_transition_blockers(
        config.state_dir, core_id=core_id, rebound_aliases=plan.rebound_aliases
    ):
        raise ValueError("owner durable task state is unsafe")
    stopped()
    with _hold_existing_leases(config, previous):
        stopped()
        require_blocked_owner(config.state_dir, generation=generation, transaction=transaction)
        if (
            _read(root, "config.json", 0o600) != old_document
            or _read(config.state_dir, "core-grants.json", 0o600) != old_grant_doc
            or TaskStore.inspect_managed_transition_blockers(
                config.state_dir, core_id=core_id, rebound_aliases=plan.rebound_aliases
            )
        ):
            raise ValueError("owner state changed before publication")
        # Recapture the complete candidate and native root identity while the
        # old owner is stopped. Do not publish a stale preflight snapshot.
        repeated = preflight_owner_update(
            root, previous=previous, candidate_document=candidate_document
        )
        if (
            repeated.old_config != old_document
            or repeated.old_grants != old_grant_doc
            or repeated.plan != plan
            or repeated.prepared != prepared
            or repeated.grants != document
        ):
            raise ValueError("owner candidate changed before publication")
        # All intermediate disk states remain blocked. No permissive rollback.
        name = ".owner-config-" + secrets.token_hex(16)
        grant_name = ".owner-grants-" + secrets.token_hex(16)
        with _directory(root) as parent, _directory(config.state_dir) as state_fd:
            try:
                _create_at(parent, name, candidate_document, mode=0o600)
                _create_at(state_fd, grant_name, document, mode=0o600)
                _require_current_directory(root, parent)
                _require_current_directory(config.state_dir, state_fd)
                if (
                    _read_at(parent, name, 0o600) != candidate_document
                    or _read_at(state_fd, grant_name, 0o600) != document
                ):
                    raise ValueError("owner publication candidate changed")
                observed = publish_prepared_ledger(
                    root,
                    previous=previous,
                    plan=plan,
                    generation=generation,
                    transaction=transaction,
                )
                # The grants were parsed against the captured candidate.
                # Replace the private artifact directly: opening TaskStore
                # here would initialize/migrate the durable task database.
                require_blocked_owner(
                    config.state_dir, generation=generation, transaction=transaction
                )
                _require_current_directory(root, parent)
                _require_current_directory(config.state_dir, state_fd)
                if (
                    _read_at(state_fd, "core-grants.json", 0o600) != old_grant_doc
                    or _read_at(parent, "config.json", 0o600) != old_document
                ):
                    raise ValueError("owner records changed before publication")
                if (
                    _read_at(parent, name, 0o600) != candidate_document
                    or _read_at(state_fd, grant_name, 0o600) != document
                ):
                    raise ValueError("owner publication candidate changed")
                os.replace(grant_name, "core-grants.json", src_dir_fd=state_fd, dst_dir_fd=state_fd)
                os.fsync(state_fd)
                _require_current_directory(config.state_dir, state_fd)
                _require_current_directory(root, parent)
                if _read_at(parent, name, 0o600) != candidate_document:
                    raise ValueError("owner configuration candidate changed")
                os.replace(name, "config.json", src_dir_fd=parent, dst_dir_fd=parent)
                os.fsync(parent)
                _require_current_directory(root, parent)
            finally:
                for directory, temporary in ((parent, name), (state_fd, grant_name)):
                    try:
                        os.unlink(temporary, dir_fd=directory)
                    except FileNotFoundError:
                        pass
        if (
            observed != prepared
            or _read(root, "config.json", 0o600) != candidate_document
            or _read(config.state_dir, "core-grants.json", 0o600) != document
        ):
            raise ValueError("owner publication is not verified")
        require_blocked_owner(config.state_dir, generation=generation, transaction=transaction)
        stopped()
    return observed


def publish_existing_slot_binding(
    root: Path,
    *,
    previous: OwnerState,
    prepared: OwnerState,
    transaction: str,
    next_slots: dict[str, str] | None = None,
) -> None:
    """Publish the Core-facing binding for the verified candidate slot map.

    Called after stopped owner publication, with both components fenced.
    Retained aliases keep their exact slots. The Core manager supplies the
    candidate slot map for newly admitted aliases; historical root pins
    remain in the owner ledger. An empty map denotes a dormant owner; the
    supervisor must not start a Bridge with empty grants.
    """
    bridge_id, core_id = previous.bridge_id, previous.credential.core_id
    generation = prepared.prepared_generation
    state_dir = root / "bridge/state"
    require_blocked_owner(state_dir, generation=generation, transaction=transaction)
    if (
        prepared.bridge_id != bridge_id
        or prepared.credential != previous.credential
        or read_owner_state(root, bridge_id=bridge_id, core_id=core_id) != prepared
    ):
        raise ValueError("owner binding state differs")
    old_scope = {entry.alias: entry for entry in previous.prepared_scope}
    new_scope = {entry.alias: entry for entry in prepared.prepared_scope}
    if any(
        old_scope[a].root_digest != new_scope[a].root_digest
        for a in new_scope.keys() & old_scope.keys()
    ):
        raise ValueError("owner binding requires a separate mount transition")
    config = BridgeConfig.from_document(_read(root, "config.json", 0o600))
    grants = _read(state_dir, "core-grants.json", 0o600)
    if (
        config.managed_generation != generation
        or config.bridge_id != bridge_id
        or config.state_dir != state_dir
        or grants.get("schema_version") != 3
        or grants.get("generation") != generation
    ):
        raise ValueError("owner binding generation differs")
    verify_prepared_grants(
        prepared,
        generation=generation,
        grants=_parse_grants(grants, bridge_id, config.policies),
    )
    directory = root / "core-bindings" / core_id
    filename = "core-bridge-binding.json"
    old = _read(directory, filename, 0o400)
    if (
        set(old)
        != {
            "schema_version",
            "instance_id",
            "core_id",
            "bridge_id",
            "key_id",
            "secret_hex",
            "socket_path",
            "workdirs",
            "generation",
        }
        or type(old["schema_version"]) is not int
        or old["schema_version"] != 3
        or old["generation"] != previous.prepared_generation
        or old["instance_id"] != core_id
        or old["core_id"] != core_id
        or old["bridge_id"] != bridge_id
        or old["key_id"] != previous.credential.key_id
        or old["secret_hex"] != previous.credential.secret.hex()
        or old["socket_path"] != "/run/serverfs-agent-bridge/bridge.sock"
        or not isinstance(old["workdirs"], list)
        or len(old["workdirs"]) != len(old_scope)
    ):
        raise ValueError("installed Core binding differs")
    slots = set()
    aliases = set()
    for entry in old["workdirs"]:
        if not isinstance(entry, dict) or set(entry) != {
            "alias",
            "workdir_path",
            "policy_revision",
        }:
            raise ValueError("installed Core binding scope differs")
        alias, slot = entry["alias"], entry["workdir_path"]
        if (
            not isinstance(alias, str)
            or alias not in old_scope
            or alias in aliases
            or not isinstance(slot, str)
            or not re.fullmatch(r"/workdirs/(0[1-9]|1[0-6])", slot)
            or slot in slots
            or entry["policy_revision"] != old_scope[alias].policy_revision
        ):
            raise ValueError("installed Core binding scope differs")
        aliases.add(alias)
        slots.add(slot)
    old_slots = {entry["alias"]: entry["workdir_path"] for entry in old["workdirs"]}
    mapping = _next_slot_map(old_slots, set(new_scope), next_slots)
    candidate = {
        **old,
        "generation": generation,
        "workdirs": [
            {
                "alias": alias,
                "workdir_path": target,
                "policy_revision": new_scope[alias].policy_revision,
            }
            for alias, target in sorted(mapping.items())
        ],
    }
    name = ".owner-binding-" + secrets.token_hex(16)
    with _directory(directory) as parent:
        _create_at(parent, name, candidate, mode=0o400)
        try:
            require_blocked_owner(state_dir, generation=generation, transaction=transaction)
            if (
                _read_at(parent, filename, 0o400) != old
                or read_owner_state(root, bridge_id=bridge_id, core_id=core_id) != prepared
            ):
                raise ValueError("owner binding changed before publication")
            _require_current_directory(directory, parent)
            if _read_at(parent, name, 0o400) != candidate:
                raise ValueError("owner binding candidate changed")
            os.replace(name, filename, src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(parent)
            _require_current_directory(directory, parent)
        finally:
            try:
                os.unlink(name, dir_fd=parent)
            except FileNotFoundError:
                pass
    require_blocked_owner(state_dir, generation=generation, transaction=transaction)
    if _read(directory, filename, 0o400) != candidate:
        raise ValueError("owner binding publication not verified")


def _next_slot_map(old: dict, aliases: set[str], proposed: dict | None) -> dict:
    mapping = (
        {alias: old[alias] for alias in aliases if alias in old} if proposed is None else proposed
    )
    if (
        not isinstance(mapping, dict)
        or set(mapping) != aliases
        or any(
            not isinstance(target, str) or not re.fullmatch(r"/workdirs/(0[1-9]|1[0-6])", target)
            for target in mapping.values()
        )
        or len(set(mapping.values())) != len(mapping)
        or any(mapping[alias] != old[alias] for alias in aliases & old.keys())
    ):
        raise ValueError("candidate Core slot mapping differs")
    return dict(sorted(mapping.items()))


def _request_candidate(
    bridge_id: str, core_id: str, request: dict | None, *, next_slots: dict | None = None
):
    """Translate one TOML render request without exposing private inputs."""
    import hashlib
    import json

    from .linux_managed_attachment import _capture_attachment
    from .render_config import build_policy_document
    from .sync_config import _merge_derived_policy, _policy_matches

    root, document, config, previous, _, _, receipt = _capture_attachment(bridge_id, core_id, None)
    if (request is None and not document["workdirs"]) or (
        request is not None and _policy_matches(document, request)
    ):
        if next_slots is not None and next_slots != receipt["slots"]:
            raise ValueError("unchanged owner slot mapping differs")
        return receipt, None
    derived = {"workdirs": []} if request is None else build_policy_document(request)
    # The existing renderer owns non-secret policy; dormant owners retain
    # their runtime settings until a new TOML request is available.
    candidate = (
        {**document, "workdirs": []}
        if request is None
        else _merge_derived_policy(document, derived)
    )
    if request is not None and not _policy_matches(candidate, request):
        raise ValueError("owner policy differs")
    generation = hashlib.sha256(
        b"serverfs-owner-update-v1\0"
        + bytes.fromhex(receipt["generation"])
        + json.dumps(derived, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()[:32]
    candidate["managed_generation"] = generation
    captured = preflight_owner_update(root, previous=previous, candidate_document=candidate)
    old = {e.alias: e.root_digest for e in previous.prepared_scope}
    new = {e.alias: e.root_digest for e in captured.prepared.prepared_scope}
    if any(old[alias] != new[alias] for alias in new.keys() & old.keys()):
        raise ValueError("owner scope changes require a separate root transition")
    for alias in new.keys() - old.keys():
        policy = captured.candidate.policies.get(alias)
        if not policy.read_only or policy.runtimes or policy.repo_ops_enabled:
            raise ValueError("new owner writers require verified cross-instance inventory")
    # The Core plan supplies the mapping; no authority to change retained
    # slots or to bind a historical alias to a different native root.
    next_slots = _next_slot_map(receipt["slots"], set(new), next_slots)
    next_receipt = {**receipt, "next_generation": generation}
    if next_slots != receipt["slots"]:
        next_receipt["next_slots"] = next_slots
    return next_receipt, (root, config, previous, candidate)


def _require_idle(config: BridgeConfig, previous: OwnerState, candidate: dict) -> None:
    """Check existing task state and writer inventory before disrupting services.

    This is advisory before fencing, not a reservation. Publication repeats
    the checks after the captured native process has exited.
    """
    root = config.state_dir.parent.parent
    captured = preflight_owner_update(root, previous=previous, candidate_document=candidate)
    with _hold_existing_leases(config, previous):
        if TaskStore.inspect_managed_transition_blockers(
            config.state_dir,
            core_id=previous.credential.core_id,
            rebound_aliases=captured.plan.rebound_aliases,
        ):
            raise ValueError("owner durable task state is unsafe")


def prepare_request(
    bridge_id: str,
    core_id: str,
    request: dict | None,
    *,
    next_slots: dict | None = None,
    observation_only: bool = False,
) -> dict:
    from .linux_managed_attachment import inspect_attachment

    old = inspect_attachment(bridge_id, core_id, None)
    receipt, update = _request_candidate(bridge_id, core_id, request, next_slots=next_slots)
    if any(receipt[k] != old[k] for k in ("generation", "slots", "revision")):
        raise ValueError("owner changed during preflight")
    if update is not None:
        _, config, previous, candidate = update
        if observation_only:
            root = config.state_dir.parent.parent
            captured = preflight_owner_update(root, previous=previous, candidate_document=candidate)
            blockers = TaskStore.inspect_managed_transition_blockers(
                config.state_dir,
                core_id=previous.credential.core_id,
                rebound_aliases=captured.plan.rebound_aliases,
            )
            if blockers:
                raise ManagedTaskStateBlocked(blockers, "owner durable task state is unsafe")
        else:
            _require_idle(config, previous, candidate)
    if inspect_attachment(bridge_id, core_id, None) != old:
        raise ValueError("owner changed during preflight")
    return {**receipt, "invocation": old["invocation"]}


def apply_request(
    bridge_id: str,
    core_id: str,
    request: dict | None,
    *,
    expected: dict,
    transaction: str,
    stop,
) -> None:
    """Stop and publish while the host manager holds both activation locks."""
    from .linux_managed_owner_process import capture_running_owner

    receipt, update = _request_candidate(
        bridge_id, core_id, request, next_slots=expected.get("next_slots")
    )
    if update is None or receipt != {k: v for k, v in expected.items() if k != "invocation"}:
        raise ValueError("owner update preflight changed")
    root, config, previous, candidate = update
    generation = candidate["managed_generation"]
    require_blocked_owner(config.state_dir, generation=generation, transaction=transaction)
    with ExitStack() as stack:
        if previous.prepared_scope:
            running = stack.enter_context(capture_running_owner(bridge_id))
            if running.invocation != expected["invocation"]:
                raise ValueError("owner invocation changed")
        else:
            running = None
            if expected["invocation"] is not None:
                raise ValueError("dormant owner invocation differs")
            require_inactive_owner(bridge_id)
        _require_idle(config, previous, candidate)
        if running is not None:
            stop(running.unit)
            require_owner_stopped(running)
        prepared = publish_stopped_owner_update(
            root,
            previous=previous,
            candidate_document=candidate,
            transaction=transaction,
            evidence=running,
        )
        publish_existing_slot_binding(
            root,
            previous=previous,
            prepared=prepared,
            transaction=transaction,
            next_slots=receipt.get("next_slots"),
        )


def forward_owned_release(
    bridge_id: str, core_id: str, *, request, expected, previous_release, release, transaction=None
):
    """Candidate worker validates/changes only the dedicated Owner's executable."""
    from .linux_managed_attachment import _capture_attachment, inspect_attachment
    from .linux_managed_owner_process import capture_running_owner
    from .linux_managed_stop_proof import capture_owner_stop_context, issue_owner_stop_proof
    from .linux_v0250_install import prepare_forward_selection, select_forward_stopped

    prepared = prepare_forward_selection(bridge_id, previous_release, release)
    _service_action(bridge_id, None)

    def capture():
        value = _capture_attachment(bridge_id, core_id, request)
        root, document, config, state, _, _, receipt = value
        if (
            not state.prepared_scope
            or set(os.listdir(root / "core-bindings")) != {core_id}
            or receipt != {k: v for k, v in expected.items() if k != "invocation"}
        ):
            raise ValueError("Owned installed authority differs")
        # Reuse the policy-transition planner for root/ceiling/provider checks
        # with a hypothetical new generation, without publishing it.
        generation = "0" * 32 if receipt["generation"] != "0" * 32 else "1" * 32
        _require_idle(config, state, {**document, "managed_generation": generation})
        return value

    def authority(value):
        return value[:2] + value[3:]

    initial = capture()
    _, _, config, state, _, _, receipt = initial
    generation = receipt["generation"]

    def running_matches(running):
        if (
            running.invocation != expected["invocation"]
            or Path(f"/proc/{running.main_pid}/cwd").resolve(strict=True) != prepared[1]
        ):
            raise ValueError("Owned running release differs")

    if transaction is None:
        with capture_running_owner(bridge_id) as running:
            running_matches(running)
            if (
                inspect_attachment(bridge_id, core_id, request) != expected
                or authority(capture()) != authority(initial)
            ):
                raise ValueError("Owned upgrade preflight changed")
        return {"from_version": "0.28.0", "to_version": "0.29.0"}

    require_blocked_owner(config.state_dir, generation=generation, transaction=transaction)
    with capture_owner_stop_context(
        bridge_id, config.state_dir, generation=generation, transaction=transaction
    ) as context:
        running_matches(context.running)
        if authority(capture()) != authority(initial):
            raise ValueError("Owned upgrade preflight changed")
        _service_action(bridge_id, "stop")
        require_owner_stopped(context.running)
        if authority(capture()) != authority(initial):
            raise ValueError("Owned stopped authority changed")
        with _hold_existing_leases(config, state):
            if (
                os.path.lexists(config.socket_path)
                or authority(_capture_attachment(bridge_id, core_id, request)) != authority(initial)
                or TaskStore.inspect_managed_transition_blockers(
                    config.state_dir, core_id=core_id, rebound_aliases=()
                )
            ):
                raise ValueError("Owned stopped state is unsafe")
            issue_owner_stop_proof(context)
            select_forward_stopped(bridge_id, prepared, context)
            if authority(_capture_attachment(bridge_id, core_id, request)) != authority(initial):
                raise ValueError("Owned authority changed during release selection")
    return {"state": "published"}


def _service_action(bridge_id: str, action: str | None, *, require_disabled=False) -> None:
    """Only the installed named user template, never an arbitrary unit."""
    import subprocess

    if action not in {None, "start", "stop"}:
        raise ValueError("invalid owner service operation")
    unit = owner_unit_name(bridge_id)
    home = Path.home()
    template = home / ".config/systemd/user/serverfs-agent-bridge@.service"
    expected_executable = (
        home
        / ".local/share/serverfs-agent-bridge/instances"
        / bridge_id
        / "current/.venv/bin/serverfs-agent-bridge"
    )
    expected_config = home / ".config/serverfs-agent-bridge/instances" / bridge_id / "config.json"
    info = template.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
        or info.st_mode & 0o022
    ):
        raise ValueError("owner service template is unsafe")
    result = subprocess.run(
        [
            "systemctl",
            "--user",
            "show",
            "--all",
            "--no-pager",
            "--property=Id,LoadState,FragmentPath,DropInPaths,NeedDaemonReload,ExecStart",
            *(
                ["--property=UnitFileState,TriggeredBy,WantedBy,RequiredBy,UpheldBy"]
                if require_disabled
                else []
            ),
            unit,
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    prefix = (
        f"{{ path={expected_executable} ; argv[]={expected_executable} --config {expected_config} ;"
    )
    if (
        result.returncode
        or fields.get("Id") != unit
        or fields.get("LoadState") != "loaded"
        or fields.get("FragmentPath") != str(template)
        or fields.get("DropInPaths") != ""
        or fields.get("NeedDaemonReload") != "no"
        or not fields.get("ExecStart", "").startswith(prefix)
        or fields["ExecStart"].count("argv[]=") != 1
    ):
        raise ValueError("owner service registration differs")
    if require_disabled and (
        fields.get("UnitFileState") != "disabled"
        or any(
            fields.get(key) != "" for key in ("TriggeredBy", "WantedBy", "RequiredBy", "UpheldBy")
        )
    ):
        raise ValueError("legacy owner automatic start is not inhibited")
    if action is None:
        return
    result = subprocess.run(
        ["systemctl", "--user", action, unit], capture_output=True, timeout=65, check=False
    )
    if result.returncode:
        raise ValueError("owner service action refused")


def main() -> int:
    import argparse
    import json
    import sys

    from .core_grants import _id
    from .managed_owner_gate import _read as read_gate

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=(
            "prepare",
            "preview",
            "apply",
            "inspect-upgrade",
            "apply-upgrade",
            "start",
            "stop",
            "verify",
            "inspect-shared",
            "inspect-staged",
            "inspect-staged-preview",
            "inspect-staged-shared",
            "start-staged",
        ),
    )
    parser.add_argument("--bridge-id", required=True)
    parser.add_argument("--core-id", required=True)
    args = parser.parse_args()
    try:
        _id(args.bridge_id)
        _id(args.core_id)
        raw = sys.stdin.buffer.read(256 * 1024 + 1)
        if not 0 < len(raw) <= 256 * 1024:
            raise ValueError("invalid request size")
        payload = json.loads(raw)
        if args.action in {"inspect-staged", "inspect-staged-preview", "inspect-staged-shared"}:
            from .linux_managed_attachment import (
                inspect_staged_owned_attachment,
                inspect_staged_shared_attachment,
            )

            if not isinstance(payload, dict) or set(payload) != {"request", "slots"}:
                raise ValueError("invalid staged attachment input")
            inspect = (
                inspect_staged_shared_attachment
                if args.action == "inspect-staged-shared"
                else inspect_staged_owned_attachment
            )
            if args.action == "inspect-staged-preview":
                result = inspect(
                    args.bridge_id, args.core_id, payload["request"], observation_only=True
                )
            else:
                result = inspect(args.bridge_id, args.core_id, payload["request"])
            if result["slots"] != payload["slots"]:
                raise ValueError("staged Core slots differ")
        elif args.action == "inspect-shared":
            from .linux_managed_attachment import inspect_attachment

            if not isinstance(payload, dict) or set(payload) != {"request", "slots"}:
                raise ValueError("invalid Shared attachment input")
            result = inspect_attachment(
                args.bridge_id,
                args.core_id,
                payload["request"],
                shared=True,
            )
            if payload["slots"] != result["slots"]:
                raise ValueError("Shared Core slots require owner authorization")
        elif args.action in {"prepare", "preview"}:
            if not isinstance(payload, dict) or set(payload) != {"request", "slots"}:
                raise ValueError("invalid owner prepare input")
            result = prepare_request(
                args.bridge_id,
                args.core_id,
                payload["request"],
                next_slots=payload["slots"],
                observation_only=args.action == "preview",
            )
            if "next_generation" in result:
                _service_action(args.bridge_id, None)
        elif args.action in {"inspect-upgrade", "apply-upgrade"}:
            fields = {"request", "expected", "previous_release", "release"}
            if args.action == "apply-upgrade":
                fields.add("transaction")
            if set(payload) != fields:
                raise ValueError("invalid Owned upgrade input")
            result = forward_owned_release(args.bridge_id, args.core_id, **payload)
        elif args.action == "apply":
            apply_request(
                args.bridge_id,
                args.core_id,
                payload["request"],
                expected=payload["expected"],
                transaction=payload["transaction"],
                stop=lambda unit: _service_action(args.bridge_id, "stop"),
            )
            result = {"state": "published"}
        elif args.action == "verify":
            from .linux_managed_attachment import inspect_attachment

            result = inspect_attachment(
                args.bridge_id,
                args.core_id,
                payload["request"],
                transaction=payload["transaction"],
            )
        else:
            from .managed_owner_gate import generation_revision, owner_admission

            root = Path.home() / ".config/serverfs-agent-bridge/instances" / args.bridge_id
            state = read_owner_state(root, bridge_id=args.bridge_id, core_id=args.core_id)
            directory = root / "bridge/state"
            with _directory(directory) as parent:
                phase, revision, transaction = read_gate(parent)
                fd = os.open(
                    "activation.lock",
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=parent,
                )
                try:
                    from .managed_owner_gate import _private_file

                    _private_file(fd)
                    try:
                        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    except BlockingIOError:
                        pass
                    else:
                        raise ValueError("owner manager lock is absent")
                    if (
                        revision != generation_revision(payload["generation"])
                        or transaction != payload["transaction"]
                        or phase
                        != ("authorized" if args.action in {"start", "start-staged"} else "failed")
                        or (
                            args.action in {"start", "start-staged"}
                            and state.prepared_generation != payload["generation"]
                        )
                    ):
                        raise ValueError("owner activation differs")
                    if args.action in {"start", "start-staged"}:
                        if args.action == "start-staged":
                            require_inactive_owner(args.bridge_id)
                            if transaction != payload["generation"]:
                                raise ValueError("initial owner transaction differs")
                        if not state.prepared_scope:
                            raise ValueError("empty owner scope cannot start")
                        active = owner_admission(directory, payload["generation"])
                        if active is None or not active():
                            raise ValueError("owner admission differs")
                        if args.action == "start-staged":
                            _service_action(args.bridge_id, "start", require_disabled=True)
                        else:
                            _service_action(args.bridge_id, "start")
                    else:
                        try:
                            require_inactive_owner(args.bridge_id)
                        except ValueError:
                            _service_action(args.bridge_id, "stop")
                        require_inactive_owner(args.bridge_id)
                finally:
                    os.close(fd)
            result = {"state": args.action}
    except ManagedTaskStateBlocked as exc:
        if args.action == "preview":
            return exc.preview_exit_code
        print("managed owner update refused", file=sys.stderr)
        return 2
    except Exception:  # noqa: BLE001 - never disclose private configuration
        print("managed owner update refused", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
