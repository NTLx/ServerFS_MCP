"""Linux Shared owner publication for an existing fixed attachment topology.

A trusted local owner coordinator supplies independent administrator policy and
the complete Core projections. No Core can call this as an attachment update.
The installed private worker can stop and publish the selected owner only
under the existing host coordinator's blocked transaction. No new writer or
root/attachment adoption occurs.
"""

from __future__ import annotations

import os
import re
import secrets
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .config import BridgeConfig
from .core_grants import _id
from .core_grants_private import _parse_grants
from .linux_managed_owner_process import (
    RunningOwner,
    owner_unit_name,
    require_owner_stopped,
)
from .linux_managed_owner_update import _hold_existing_leases
from .linux_managed_stop_proof import (
    capture_owner_stop_context,
    issue_owner_stop_proof,
    verify_owner_stop_proof,
)
from .linux_v0250_provision import _canonical_no_links, _overlap
from .managed_owner_gate import _directory
from .managed_owner_state import (
    _create_at,
    _read,
    _read_at,
    _require_current_directory,
    require_blocked_owner,
    require_owner_transaction,
)
from .managed_shared_owner_state import (
    SharedOwnerState,
    prepare_shared_owner_state,
    publish_shared_owner_ledger,
    read_shared_owner_state,
)
from .managed_shared_reconciliation import (
    SharedAttachment,
    SharedOwnerPlan,
    capture_shared_scope,
    plan_shared_owner_transition,
    verify_shared_grants,
)
from .render_config import build_policy_document
from .store import TaskStore
from .sync_config import _merge_derived_policy, _policy_matches


@dataclass(frozen=True)
class SharedUpdate:
    previous: SharedOwnerState = field(repr=False)
    prepared: SharedOwnerState = field(repr=False)
    plan: SharedOwnerPlan = field(repr=False)
    old_config: dict = field(repr=False)
    old_grants: dict = field(repr=False)
    new_config: dict = field(repr=False)
    new_grants: dict = field(repr=False)
    old_bindings: dict = field(repr=False)
    new_bindings: dict = field(repr=False)


def discover_shared_attachments(root: Path, *, bridge_id: str) -> tuple[SharedAttachment, ...]:
    """Read the owner-only request and match the complete installed inventory.

    The immutable Core inventory cannot be adopted or removed. Attachments may
    only narrow from the last applied generation; an empty row revokes one Core
    while retaining its credential. A revoked alias cannot be revived.
    """
    if root != Path.home() / ".config/serverfs-agent-bridge/instances" / _id(bridge_id):
        raise ValueError("Shared owner installation differs")
    previous = read_shared_owner_state(root, bridge_id=bridge_id)
    with _directory(root) as parent:
        # Reuse the private reader's bounded, no-follow, stable-file checks.
        document = _read_at(parent, "attachments.json", 0o600)
        _require_current_directory(root, parent)
    if set(document) != {"attachments"} or not isinstance(document["attachments"], list):
        raise ValueError("invalid Shared attachment request")
    installed = {g.core_id: g for g in previous.credentials}
    prior = {a.core_id: a.aliases for a in previous.prepared_attachments}
    selected = {}
    for row in document["attachments"]:
        if not isinstance(row, dict) or set(row) != {"core_id", "aliases", "methods"}:
            raise ValueError("invalid Shared attachment request")
        core_id = row["core_id"]
        aliases, methods = row["aliases"], row["methods"]
        if (
            not isinstance(core_id, str)
            or core_id not in installed
            or core_id in selected
            or not isinstance(aliases, list)
            or len(aliases) > 16
            or any(not isinstance(a, str) for a in aliases)
            or len(set(aliases)) != len(aliases)
            or not set(aliases) <= set(prior[core_id])
            or not isinstance(methods, list)
            or len(methods) > 16
            or any(not isinstance(m, str) for m in methods)
            or len(set(methods)) != len(methods)
            or (bool(aliases) != ("bridge.ping" in methods))
            or (not aliases and methods)
            or not set(methods) <= installed[core_id].methods
            or ("task.list" in methods and "task.get" not in methods)
        ):
            raise ValueError("Shared attachment request exceeds installed authority")
        selected[core_id] = SharedAttachment(core_id, tuple(sorted(aliases)), frozenset(methods))
    if set(selected) != set(installed):
        raise ValueError("Shared attachment inventory incomplete")
    with _directory(root / "core-bindings") as parent:
        if set(os.listdir(parent)) != set(installed):
            raise ValueError("Shared binding directory inventory differs")
        _require_current_directory(root / "core-bindings", parent)
    if read_shared_owner_state(root, bridge_id=bridge_id) != previous:
        raise ValueError("Shared owner inventory changed")
    if _read(root, "attachments.json", 0o600) != document:
        raise ValueError("Shared attachment request changed")
    return tuple(selected[key] for key in sorted(selected))


def _require_shared_provider_containment(config: BridgeConfig, credentials) -> None:
    """Require task/runtime execution to remain a descendant of the Shared Bridge.

    Claude and Qoder launch their native SDK/CLI processes from the Bridge;
    Codex proxy mode owns its app-server child; ACP profiles launch their
    configured process from the Bridge as well. All inherit the Owner systemd
    cgroup, including ACP children that start a new POSIX session. The Owner
    unit uses KillMode=control-group, so session changes do not escape normal
    descendant cleanup.

    Codex without the Agent proxy connects to the user's already-running shared
    Codex daemon. That daemon is not a Bridge descendant and must not be treated
    as part of this Owner's stop proof, so Shared task/runtime grants fail closed
    for that mode.

    This is ordinary process-tree lifecycle containment, not adversarial
    same-UID isolation. A same-UID process may deliberately request a sibling
    user-systemd unit outside this cgroup; that behavior is outside the v0.28.0
    threat model.
    """
    has_provider_authority = any(
        method.startswith(("task.", "runtime."))
        for credential in credentials
        for method in credential.methods
    )
    if not has_provider_authority:
        return
    if config.codex.enabled and not config.codex.use_proxy:
        raise ValueError("Shared owner provider containment is unverified")


def _capture_installed_shared(root: Path, *, bridge_id: str):
    """Authenticate the old owner ledger, grants and every private Core binding.

    Administrator edits are not evidence of the previously applied authority.
    This reader has no publication or native service-control capability.
    """
    if root != Path.home() / ".config/serverfs-agent-bridge/instances" / _id(bridge_id):
        raise ValueError("Shared owner installation differs")
    previous = read_shared_owner_state(root, bridge_id=bridge_id)
    old = _read(root, "config.json", 0o600)
    config = BridgeConfig.from_document(old)
    if (
        config.bridge_id != bridge_id
        or config.protocol_mode != "v2"
        or config.lease_key != "alias"
        or config.allowed_peer_uid != os.getuid()
        or config.allowed_peer_gid != os.getgid()
        or config.state_dir != root / "bridge/state"
        or config.lock_dir != root / "bridge/locks"
        or config.socket_path != root / "bridge/run/bridge.sock"
        or config.managed_generation != previous.prepared_generation
        or previous.prepared_scope
        != capture_shared_scope(tuple(config.policies._by_alias.values()))
    ):
        raise ValueError("Shared installed owner policy differs")
    _require_shared_provider_containment(config, previous.credentials)
    old_grants = _read(config.state_dir, "core-grants.json", 0o600)
    if (
        old_grants.get("schema_version") != 3
        or old_grants.get("generation") != config.managed_generation
    ):
        raise ValueError("Shared owner grant generation differs")
    verify_shared_grants(
        previous.expected_grants(), _parse_grants(old_grants, bridge_id, config.policies)
    )
    before = {item.core_id: item.aliases for item in previous.prepared_attachments}
    if any(not aliases for aliases in before.values()):
        raise ValueError("Shared dormant attachment requires separate proof")
    old_bindings = {}
    with _directory(root / "core-bindings") as directory:
        if set(os.listdir(directory)) != set(before):
            raise ValueError("Shared binding directory inventory differs")
    for grant in previous.expected_grants():
        core_id = grant.core_id
        revisions = dict(grant.workdirs)
        binding = _read(root / "core-bindings" / core_id, "core-bridge-binding.json", 0o400)
        if (
            set(binding)
            != {
                "schema_version",
                "generation",
                "instance_id",
                "core_id",
                "bridge_id",
                "key_id",
                "secret_hex",
                "socket_path",
                "workdirs",
            }
            or type(binding["schema_version"]) is not int
            or binding["schema_version"] != 3
            or binding["generation"] != previous.prepared_generation
            or binding["instance_id"] != core_id
            or binding["core_id"] != core_id
            or binding["bridge_id"] != bridge_id
            or binding["key_id"] != grant.key_id
            or binding["secret_hex"] != grant.secret.hex()
            or binding["socket_path"] != "/run/serverfs-agent-bridge/bridge.sock"
            or not isinstance(binding["workdirs"], list)
        ):
            raise ValueError("Shared installed binding differs")
        slots = {}
        for row in binding["workdirs"]:
            if (
                set(row) != {"alias", "workdir_path", "policy_revision"}
                or row["alias"] not in revisions
                or row["alias"] in slots
                or row["policy_revision"] != revisions[row["alias"]]
                or not isinstance(row["workdir_path"], str)
                or not re.fullmatch(r"/workdirs/(0[1-9]|1[0-6])", row["workdir_path"])
                or row["workdir_path"] in slots.values()
            ):
                raise ValueError("Shared installed binding scope differs")
            slots[row["alias"]] = row["workdir_path"]
        if set(slots) != set(revisions):
            raise ValueError("Shared installed binding incomplete")
        old_bindings[core_id] = binding
    return previous, old, config, old_grants, old_bindings


def capture_shared_update(
    root: Path,
    *,
    bridge_id: str,
    owner_request: dict,
    attachments: tuple[SharedAttachment, ...],
    core_requests: dict[str, dict],
    generation: str,
    recovery: bool = False,
    force_restart: bool = False,
) -> SharedUpdate:
    """Validate the independent owner input and every installed Core projection."""
    if (
        root != Path.home() / ".config/serverfs-agent-bridge/instances" / bridge_id
        or type(recovery) is not bool
        or type(force_restart) is not bool
        or not re.fullmatch(r"[0-9a-f]{32}", generation)
    ):
        raise ValueError("Shared owner installation differs")
    previous, old, config, old_grants, old_bindings = _capture_installed_shared(
        root, bridge_id=bridge_id
    )
    proposed = _merge_derived_policy(old, build_policy_document(owner_request))
    proposed["managed_generation"] = generation
    candidate = BridgeConfig.from_document(proposed)
    # First coordinated slice is fixed installed roots and provider wiring.
    # Writer widening and attach/detach need separate cross-instance proof.
    if {k: v for k, v in old.items() if k not in {"workdirs", "managed_generation"}} != {
        k: v for k, v in proposed.items() if k not in {"workdirs", "managed_generation"}
    } or not _policy_matches(proposed, owner_request):
        raise ValueError("Shared owner runtime settings differ")
    old_policies = config.policies._by_alias
    new_policies = candidate.policies._by_alias
    if set(old_policies) != set(new_policies):
        raise ValueError("Shared owner root topology change requires separate proof")
    roots = []
    for row in proposed["workdirs"]:
        alias = row["alias"]
        path = _canonical_no_links(Path(row["host_path"]), must_exist=True)
        prior, selected = old_policies[alias], new_policies[alias]
        if (
            path != prior.host_path
            or (prior.read_only and not selected.read_only)
            or not selected.runtimes <= prior.runtimes
            or (selected.repo_ops_enabled and not prior.repo_ops_enabled)
            or selected.repo_actions != prior.repo_actions
        ):
            raise ValueError("Shared owner scope widening requires separate proof")
        roots.append(path)
    protected = (
        root.parent.parent,
        Path.home() / ".local/share/serverfs-agent-bridge",
        Path.home() / ".local/state/serverfs-agent-bridge",
    )
    if any(
        _overlap(path, peer)
        for i, path in enumerate(roots)
        for peer in (*roots[i + 1 :], *protected)
    ):
        raise ValueError("Shared owner roots overlap")
    before = {item.core_id: item.aliases for item in previous.prepared_attachments}
    after = {item.core_id: item.aliases for item in attachments}
    if before != after or any(not aliases for aliases in before.values()):
        raise ValueError("Shared attachment topology change requires separate proof")
    if set(core_requests) != set(before):
        raise ValueError("Shared Core request inventory differs")
    plan = plan_shared_owner_transition(
        bridge_id=bridge_id,
        installed_credentials=previous.credentials,
        retained_scope=previous.retained_scope,
        applied_scope=previous.prepared_scope,
        applied_attachments=previous.prepared_attachments,
        applied_grants=previous.expected_grants(),
        candidate_policies=tuple(new_policies.values()),
        candidate_attachments=attachments,
        owner_settings_changed=recovery or force_restart,
    )
    prepared = prepare_shared_owner_state(previous, plan=plan, generation=generation)
    if set(plan.affected_core_ids) != set(before):
        raise ValueError("Shared affected Core inventory differs")
    new_grants = {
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
                        "policy_sha256": revision,
                        "root_sha256": dict(grant.root_pins)[alias],
                    }
                    for alias, revision in grant.workdirs
                ],
            }
            for grant in plan.grants
        ],
    }
    verify_shared_grants(
        prepared.expected_grants(), _parse_grants(new_grants, bridge_id, candidate.policies)
    )
    new_bindings = {}
    next_grants = {g.core_id: g for g in prepared.expected_grants()}
    for grant in previous.expected_grants():
        core_id = grant.core_id
        revisions = dict(grant.workdirs)
        projection = {
            **proposed,
            "workdirs": [row for row in proposed["workdirs"] if row["alias"] in revisions],
        }
        if not _policy_matches(projection, core_requests[core_id]):
            raise ValueError("Shared Core candidate differs from owner policy")
        binding = old_bindings[core_id]
        slots = {row["alias"]: row["workdir_path"] for row in binding["workdirs"]}
        new_bindings[core_id] = {
            **binding,
            "generation": generation,
            "workdirs": [
                {"alias": alias, "workdir_path": slots[alias], "policy_revision": digest}
                for alias, digest in next_grants[core_id].workdirs
            ],
        }
    return SharedUpdate(
        previous, prepared, plan, old, old_grants, proposed, new_grants, old_bindings, new_bindings
    )


def _require_shared_task_idle(config: BridgeConfig, core_ids) -> None:
    for core_id in core_ids:
        if TaskStore.inspect_managed_transition_blockers(
            config.state_dir, core_id=core_id, rebound_aliases=()
        ):
            raise ValueError("Shared owner durable task state is unsafe")


def require_shared_idle(config: BridgeConfig, update: SharedUpdate) -> None:
    _require_shared_task_idle(config, update.plan.affected_core_ids)


@contextmanager
def _hold_stopped_shared_scope(root: Path, *, bridge_id: str, generation: str):
    """Revalidate the installed scope and idle guards around native stop evidence."""
    state, document, config, grants, bindings = _capture_installed_shared(root, bridge_id=bridge_id)
    expected = (state, document, grants, bindings)
    if state.prepared_generation != generation:
        raise ValueError("Shared prepared generation differs")

    def require_idle():
        if os.path.lexists(config.socket_path):
            raise ValueError("Shared owner socket remains present")
        _require_shared_task_idle(config, sorted(bindings))
        current, raw, _, current_grants, current_bindings = _capture_installed_shared(
            root, bridge_id=bridge_id
        )
        if (current, raw, current_grants, current_bindings) != expected:
            raise ValueError("Shared stopped owner scope changed")

    with _hold_existing_leases(config, state):
        require_idle()
        yield
        require_idle()


def publish_stopped_shared_update(
    root: Path,
    *,
    expected: SharedUpdate,
    owner_request: dict,
    attachments: tuple[SharedAttachment, ...],
    core_requests: dict[str, dict],
    transaction: str,
    evidence: RunningOwner,
    recovery: bool = False,
    force_restart: bool = False,
) -> SharedOwnerState:
    """Publish every bound generation under one blocked owner and stopped process proof.

    Caller must hold every affected Core journal and prove all native Cores
    stopped. Every partial publication remains fenced; never revive old authority.
    """
    bridge_id = expected.previous.bridge_id
    generation = expected.prepared.prepared_generation
    config = BridgeConfig.from_document(expected.old_config)
    if evidence.unit != owner_unit_name(bridge_id):
        raise ValueError("Shared owner stop evidence differs")

    def stopped():
        require_owner_stopped(evidence)
        if config.socket_path.exists() or config.socket_path.is_symlink():
            raise ValueError("Shared owner socket remains present")

    def repeat():
        return capture_shared_update(
            root,
            bridge_id=bridge_id,
            owner_request=owner_request,
            attachments=attachments,
            core_requests=core_requests,
            generation=generation,
            recovery=recovery,
            force_restart=force_restart,
        )

    def blocked():
        require_blocked_owner(config.state_dir, generation=generation, transaction=transaction)

    blocked()
    stopped()
    with _hold_existing_leases(config, expected.previous), ExitStack() as stack:
        require_shared_idle(config, expected)
        if repeat() != expected:
            raise ValueError("Shared owner candidate changed")
        records = [
            (root, "config.json", 0o600, expected.old_config, expected.new_config),
            (config.state_dir, "core-grants.json", 0o600, expected.old_grants, expected.new_grants),
            *(
                (
                    root / "core-bindings" / core_id,
                    "core-bridge-binding.json",
                    0o400,
                    expected.old_bindings[core_id],
                    expected.new_bindings[core_id],
                )
                for core_id in expected.plan.affected_core_ids
            ),
        ]
        staged = []
        try:
            for path, name, mode, old, new in records:
                fd = stack.enter_context(_directory(path))
                temporary = ".shared-owner-" + secrets.token_hex(16)
                _create_at(fd, temporary, new, mode=mode)
                staged.append((path, fd, name, temporary, mode, old, new))
            for path, fd, name, temporary, mode, old, new in staged:
                _require_current_directory(path, fd)
                if _read_at(fd, name, mode) != old or _read_at(fd, temporary, mode) != new:
                    raise ValueError("Shared owner publication candidate changed")
            stopped()
            blocked()
            require_shared_idle(config, expected)
            observed = publish_shared_owner_ledger(
                root,
                previous=expected.previous,
                plan=expected.plan,
                generation=generation,
                transaction=transaction,
            )
            for path, fd, name, temporary, mode, old, new in staged:
                stopped()
                blocked()
                _require_current_directory(path, fd)
                if _read_at(fd, name, mode) != old or _read_at(fd, temporary, mode) != new:
                    raise ValueError("Shared owner publication input changed")
                os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
                os.fsync(fd)
                _require_current_directory(path, fd)
                if _read_at(fd, name, mode) != new:
                    raise ValueError("Shared owner publication not verified")
        finally:
            for _, fd, _, temporary, _, _, _ in staged:
                try:
                    os.unlink(temporary, dir_fd=fd)
                except FileNotFoundError:
                    pass
        if observed != expected.prepared:
            raise ValueError("Shared owner ledger differs")
        for path, name, mode, _, new in records:
            if _read(path, name, mode) != new:
                raise ValueError("Shared owner records differ")
        blocked()
        stopped()
    return observed


def _receipt(previous, bindings, invocation, update=None):
    result = {
        "generation": previous.prepared_generation,
        "invocation": invocation,
        "cores": {
            core_id: {row["alias"]: row["workdir_path"] for row in binding["workdirs"]}
            for core_id, binding in sorted(bindings.items())
        },
    }
    if update is not None:
        result["next_generation"] = update.prepared.prepared_generation
        result["owner_change_required"] = (
            update.prepared.prepared_scope != previous.prepared_scope
            or update.prepared.prepared_attachments != previous.prepared_attachments
            or {k: v for k, v in update.new_config.items() if k != "managed_generation"}
            != {k: v for k, v in update.old_config.items() if k != "managed_generation"}
        )
    return result


def inspect_shared_owner(
    bridge_id: str,
    *,
    owner_request: dict | None = None,
    core_requests: dict[str, dict] | None = None,
    generation: str | None = None,
    require_idle: bool = True,
) -> dict:
    """Read-only named Owner manager preflight, independent of any Core request.

    The installed ledger and private bindings are the authoritative inventory.
    The administrator's attachments.json selects policy within that inventory.
    The local controller supplies the separately captured TOML projections.
    Only nonsecret IDs, slots and native generation evidence leave this worker.
    """
    from .linux_managed_owner_process import capture_running_owner
    from .linux_managed_owner_update import _service_action
    from .managed_owner_gate import _read as read_gate
    from .managed_owner_gate import generation_revision, owner_admission

    _id(bridge_id)
    if bridge_id == "default" or (
        (owner_request is None, core_requests is None, generation is None)
        not in {(True, True, True), (False, False, False)}
    ):
        raise ValueError("invalid Shared owner preflight input")
    root = Path.home() / ".config/serverfs-agent-bridge/instances" / bridge_id
    _service_action(bridge_id, None)

    def capture():
        state, document, config, grants, bindings = _capture_installed_shared(
            root, bridge_id=bridge_id
        )
        attachments = discover_shared_attachments(root, bridge_id=bridge_id)
        with _directory(config.state_dir) as parent:
            gate = read_gate(parent)
        if gate[:2] != ("applied", generation_revision(state.prepared_generation)):
            raise ValueError("Shared owner is not applied")
        return (state, document, grants, bindings, attachments, gate), config

    initial, config = capture()
    previous, _, _, bindings, attachments, _ = initial
    admitted = owner_admission(
        config.state_dir,
        previous.prepared_generation,
        shared_commit_directory=config.socket_path.parent,
    )
    with capture_running_owner(bridge_id) as running:
        if admitted is None or not admitted():
            raise ValueError("Shared owner admission differs")
        if generation is not None:
            if not isinstance(owner_request, dict) or not isinstance(core_requests, dict):
                raise ValueError("invalid Shared owner policy input")

            def prepare():
                return capture_shared_update(
                    root,
                    bridge_id=bridge_id,
                    owner_request=owner_request,
                    attachments=attachments,
                    core_requests=core_requests,
                    generation=generation,
                    force_restart=True,
                )

            update = prepare()
            if require_idle:
                require_shared_idle(config, update)
                with _hold_existing_leases(config, previous):
                    if prepare() != update or capture()[0] != initial:
                        raise ValueError("Shared owner preflight changed")
                    require_shared_idle(config, update)
            elif prepare() != update or capture()[0] != initial:
                raise ValueError("Shared owner observation changed")
        _service_action(bridge_id, None)
        with capture_running_owner(bridge_id) as current:
            if (
                current.invocation != running.invocation
                or current.main_pid != running.main_pid
                or current.cgroup_identity != running.cgroup_identity
                or capture()[0] != initial
                or not admitted()
            ):
                raise ValueError("Shared owner changed during preflight")
        return _receipt(
            previous, bindings, running.invocation, update if generation is not None else None
        )


def inspect_shared_guard_inventory(bridge_id: str) -> dict:
    """Read-only full Owner alias inventory bound to one live installed generation."""
    from .linux_managed_owner_process import capture_running_owner
    from .linux_managed_owner_update import _service_action
    from .managed_owner_gate import _read as read_gate
    from .managed_owner_gate import generation_revision, owner_admission

    _id(bridge_id)
    if bridge_id == "default":
        raise ValueError("named Shared owner required")
    root = Path.home() / ".config/serverfs-agent-bridge/instances" / bridge_id
    _service_action(bridge_id, None)

    def capture():
        state, document, config, grants, bindings = _capture_installed_shared(
            root, bridge_id=bridge_id
        )
        attachments = discover_shared_attachments(root, bridge_id=bridge_id)
        with _directory(config.state_dir) as parent:
            gate = read_gate(parent)
        if gate[:2] != ("applied", generation_revision(state.prepared_generation)):
            raise ValueError("Shared owner is not applied")
        # BridgeConfig owns the complete lease inventory; disabled Agent workdirs
        # still participate in ServerFS mutation leases and therefore in guard inventory.
        aliases = tuple(sorted(config.policies._by_alias))
        if len(aliases) > 16 or len(set(aliases)) != len(aliases):
            raise ValueError("Shared Owner alias inventory differs")
        return (state, document, grants, bindings, attachments, gate, aliases), config

    initial, config = capture()
    state, _, _, _, _, _, aliases = initial
    admitted = owner_admission(
        config.state_dir,
        state.prepared_generation,
        shared_commit_directory=config.socket_path.parent,
    )
    with capture_running_owner(bridge_id) as running:
        if admitted is None or not admitted():
            raise ValueError("Shared owner admission differs")
        _service_action(bridge_id, None)
        with capture_running_owner(bridge_id) as current:
            if (
                current.invocation != running.invocation
                or current.main_pid != running.main_pid
                or current.cgroup_identity != running.cgroup_identity
                or capture()[0] != initial
                or not admitted()
            ):
                raise ValueError("Shared owner changed during guard inventory")
        return {
            "generation": state.prepared_generation,
            "invocation": running.invocation,
            "aliases": list(aliases),
        }


def inspect_staged_shared_owner(
    bridge_id: str,
    *,
    owner_request: dict,
    core_requests: dict,
    generation: str,
    transaction: str,
) -> dict:
    """Read-only first-admission proof; no live Owner, no authority changes."""
    from .linux_managed_owner_process import require_inactive_owner
    from .linux_managed_owner_update import _service_action

    root = Path.home() / ".config/serverfs-agent-bridge/instances" / _id(bridge_id)
    if bridge_id == "default":
        raise ValueError("named Shared owner required")

    def capture():
        state, document, config, grants, bindings = _capture_installed_shared(
            root, bridge_id=bridge_id
        )
        require_blocked_owner(config.state_dir, generation=generation, transaction=transaction)
        require_inactive_owner(bridge_id)
        _service_action(bridge_id, None, require_disabled=True)
        if (
            state.prepared_generation != generation
            or discover_shared_attachments(root, bridge_id=bridge_id) != state.prepared_attachments
            or not _policy_matches(document, owner_request)
            or set(core_requests) != set(bindings)
            or config.socket_path.exists()
            or config.socket_path.is_symlink()
        ):
            raise ValueError("staged Shared owner or independent policy differs")
        for grant in state.expected_grants():
            aliases = dict(grant.workdirs)
            projection = {
                **document,
                "workdirs": [w for w in document["workdirs"] if w["alias"] in aliases],
            }
            if not _policy_matches(
                projection, core_requests[grant.core_id]
            ) or TaskStore.inspect_managed_transition_blockers(
                config.state_dir, core_id=grant.core_id, rebound_aliases=()
            ):
                raise ValueError("staged Shared Core policy or task state differs")
        return (state, document, grants, bindings), config

    initial, config = capture()
    state, _, _, bindings = initial
    with _hold_existing_leases(config, state):
        if capture()[0] != initial:
            raise ValueError("staged Shared owner changed")
    if capture()[0] != initial:
        raise ValueError("staged Shared owner changed")
    return _receipt(state, bindings, None)


def apply_shared_request(
    bridge_id: str,
    *,
    owner_request: dict,
    core_requests: dict,
    generation: str,
    expected: dict,
    transaction: str,
    previous_release: str | None = None,
    release: str | None = None,
) -> None:
    """Stop and publish in one worker, retaining the old native process proof."""
    from .linux_managed_owner_update import _service_action

    root = Path.home() / ".config/serverfs-agent-bridge/instances" / _id(bridge_id)
    state_dir = root / "bridge/state"
    require_blocked_owner(state_dir, generation=generation, transaction=transaction)
    _service_action(bridge_id, None)
    forward = None
    if previous_release is not None or release is not None:
        from .linux_v0250_install import prepare_forward_selection

        if previous_release is None or release is None or expected["owner_change_required"]:
            raise ValueError("forward upgrade cannot change policy")
        forward = prepare_forward_selection(bridge_id, previous_release, release)
    attachments = discover_shared_attachments(root, bridge_id=bridge_id)

    def capture():
        return capture_shared_update(
            root,
            bridge_id=bridge_id,
            owner_request=owner_request,
            attachments=attachments,
            core_requests=core_requests,
            generation=generation,
            force_restart=True,
        )

    prepared = capture()
    config = BridgeConfig.from_document(prepared.old_config)
    with capture_owner_stop_context(
        bridge_id,
        state_dir,
        generation=generation,
        transaction=transaction,
    ) as context:
        running = context.running
        if forward is not None and (
            Path(f"/proc/{running.main_pid}/cwd").resolve(strict=True) != forward[1]
        ):
            raise ValueError("running Owner release differs")
        if (
            _receipt(prepared.previous, prepared.old_bindings, running.invocation, prepared)
            != expected
        ):
            raise ValueError("Shared owner preflight changed")
        with _hold_existing_leases(config, prepared.previous):
            require_shared_idle(config, prepared)
            if (
                capture() != prepared
                or discover_shared_attachments(root, bridge_id=bridge_id) != attachments
            ):
                raise ValueError("Shared owner candidate changed")
        require_blocked_owner(state_dir, generation=generation, transaction=transaction)
        _service_action(bridge_id, "stop")
        require_owner_stopped(running)
        if discover_shared_attachments(root, bridge_id=bridge_id) != attachments:
            raise ValueError("Shared attachment request changed")
        publish_stopped_shared_update(
            root,
            expected=prepared,
            owner_request=owner_request,
            attachments=attachments,
            core_requests=core_requests,
            transaction=transaction,
            evidence=running,
            force_restart=True,
        )
        with _hold_stopped_shared_scope(root, bridge_id=bridge_id, generation=generation):
            issue_owner_stop_proof(context)
            if forward is not None:
                from .linux_v0250_install import select_forward_stopped

                select_forward_stopped(bridge_id, forward, context)


def shared_service_action(
    bridge_id: str, action: str, *, generation: str, transaction: str
) -> dict:
    """Use only the selected installed service under the current manager lock."""
    from .linux_managed_owner_process import capture_running_owner, require_inactive_owner
    from .linux_managed_owner_update import _service_action
    from .managed_owner_gate import owner_admission

    if action not in {"start", "verify", "stop"}:
        raise ValueError("invalid Shared service operation")
    root = Path.home() / ".config/serverfs-agent-bridge/instances" / _id(bridge_id)
    state_dir = root / "bridge/state"
    phase = "failed" if action == "stop" else "authorized"
    require_owner_transaction(
        state_dir, generation=generation, transaction=transaction, phase=phase
    )
    _service_action(bridge_id, None)
    if action == "stop":
        try:
            require_inactive_owner(bridge_id)
        except ValueError:
            with capture_owner_stop_context(
                bridge_id,
                state_dir,
                generation=generation,
                transaction=transaction,
            ) as context:
                _service_action(bridge_id, "stop")
                require_owner_stopped(context.running)
                with _hold_stopped_shared_scope(root, bridge_id=bridge_id, generation=generation):
                    issue_owner_stop_proof(context)
        else:
            with _hold_stopped_shared_scope(root, bridge_id=bridge_id, generation=generation):
                verify_owner_stop_proof(
                    state_dir,
                    bridge_id,
                    generation=generation,
                    transaction=transaction,
                )
        return {"state": "stop"}

    state, _, config, _, bindings = _capture_installed_shared(root, bridge_id=bridge_id)
    if state.prepared_generation != generation:
        raise ValueError("Shared prepared generation differs")
    admission = owner_admission(
        config.state_dir, generation, shared_commit_directory=config.socket_path.parent
    )
    if admission is None or not admission(allow_pending=True):
        raise ValueError("Shared owner admission differs")
    if action == "start":
        require_inactive_owner(bridge_id)
        _service_action(bridge_id, "start")
        return {"state": "start"}
    with capture_running_owner(bridge_id) as running:
        receipt = _receipt(state, bindings, running.invocation)
        observed, _, _, _, current_bindings = _capture_installed_shared(root, bridge_id=bridge_id)
        if observed != state or current_bindings != bindings or not admission(allow_pending=True):
            raise ValueError("Shared owner readiness changed")
        return receipt


def main() -> int:
    """Internal installed Bridge worker; not a public management interface."""
    import argparse
    import json
    import sys

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=(
            "inventory",
            "guard-inventory",
            "inspect",
            "prepare",
            "inspect-staged",
            "apply",
            "inspect-upgrade",
            "apply-upgrade",
            "start",
            "verify",
            "stop",
        ),
    )
    parser.add_argument("--bridge-id", required=True)
    args = parser.parse_args()
    try:
        raw = sys.stdin.buffer.read(256 * 1024 + 1)
        if not 0 < len(raw) <= 256 * 1024:
            raise ValueError("invalid Shared owner input size")
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("invalid Shared owner input")
        request_fields = {"owner_request", "core_requests", "generation"}
        if args.action == "inventory" and not payload:
            result = inspect_shared_owner(args.bridge_id)
        elif args.action == "guard-inventory" and not payload:
            result = inspect_shared_guard_inventory(args.bridge_id)
        elif args.action in {"inspect", "prepare"} and set(payload) == request_fields:
            result = inspect_shared_owner(
                args.bridge_id, require_idle=args.action == "prepare", **payload
            )
        elif args.action == "inspect-staged" and set(payload) == request_fields | {"transaction"}:
            result = inspect_staged_shared_owner(args.bridge_id, **payload)
        elif args.action == "inspect-upgrade" and set(payload) == {
            "previous_release",
            "release",
        }:
            from .linux_managed_owner_process import capture_running_owner
            from .linux_managed_owner_update import _service_action
            from .linux_v0250_install import prepare_forward_selection

            _, previous, _ = prepare_forward_selection(
                args.bridge_id, payload["previous_release"], payload["release"]
            )
            _service_action(args.bridge_id, None)
            with capture_running_owner(args.bridge_id) as running:
                if Path(f"/proc/{running.main_pid}/cwd").resolve(strict=True) != previous:
                    raise ValueError("running Owner release differs")
            result = {"from_version": "0.28.0", "to_version": "0.29.0"}
        elif args.action in {"apply", "apply-upgrade"} and set(payload) == request_fields | {
            "expected",
            "transaction",
        } | ({"previous_release", "release"} if args.action == "apply-upgrade" else set()):
            apply_shared_request(args.bridge_id, **payload)
            result = {"state": "published"}
        elif args.action in {"start", "verify", "stop"} and set(payload) == {
            "generation",
            "transaction",
        }:
            result = shared_service_action(args.bridge_id, args.action, **payload)
        else:
            raise ValueError("invalid Shared owner operation input")
    except Exception:  # noqa: BLE001 - no private state or credential diagnostics
        print("managed Shared owner operation refused", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
