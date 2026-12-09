"""Private publication of a fixed-topology macOS Shared Owner generation.

The signed native manager owns process exit and activation. This worker
independently validates the installed ledger, complete binding inventory,
policy and durable task state; it does not control SMAppService.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .config import BridgeConfig
from .core_grants_private import _parse_grants
from .macos_owned_config import _hold_existing_leases, _name, _owner_home, named_socket_path
from .managed_owner_gate import owner_admission
from .managed_owner_state import (
    _read,
    replace_private_record,
    require_blocked_owner,
    require_blocked_record,
)
from .managed_shared_owner_state import (
    discover_shared_attachments,
    prepare_shared_owner_state,
    publish_shared_owner_ledger,
    read_shared_owner_state,
)
from .managed_shared_reconciliation import (
    capture_shared_scope,
    plan_shared_owner_transition,
    verify_shared_grants,
)
from .render_config import build_policy_document
from .store import TaskStore
from .sync_config import _policy_matches


@dataclass(frozen=True)
class Update:
    previous: object = field(repr=False)
    prepared: object = field(repr=False)
    plan: object = field(repr=False)
    old: dict = field(repr=False)
    new: dict = field(repr=False)
    old_grants: dict = field(repr=False)
    new_grants: dict = field(repr=False)
    old_bindings: dict = field(repr=False)
    new_bindings: dict = field(repr=False)


def _core_home(root: Path, core_id: str) -> Path:
    _name(core_id)
    if core_id == root.parents[2].name:
        raise ValueError("Shared Core cannot be its owner")
    return root.parents[3] / core_id / "service-manager"


def _capture(root, bridge_id):
    _owner_home(bridge_id, root)
    state = read_shared_owner_state(root, bridge_id=bridge_id)
    old = _read(root, "bridge.json", 0o600)
    config = BridgeConfig.from_document(old)
    if (
        config.bridge_id != bridge_id
        or config.protocol_mode != "v2"
        or config.lease_key != "alias"
        or config.state_dir != root / "state"
        or config.lock_dir != root / "locks"
        or config.socket_path != named_socket_path(bridge_id)
        or config.managed_generation != state.prepared_generation
        or config.enable_fake_runtime
        or config.acp_profiles
        or config.codex.enabled
        or state.prepared_scope != capture_shared_scope(tuple(config.policies._by_alias.values()))
    ):
        raise ValueError("Shared owner identity or native containment differs")
    # This first native slice does not claim exit proof for repository or
    # provider execution outside the supervised Bridge.
    if any(
        not g.methods <= {"bridge.ping", "task.list", "task.get", "runtime.list"}
        for g in state.credentials
    ):
        raise ValueError("Shared execution quiescence requires separate proof")
    raw = _read(config.state_dir, "core-grants.json", 0o600)
    if raw.get("schema_version") != 3 or raw.get("generation") != state.prepared_generation:
        raise ValueError("Shared grant generation differs")
    grants = _parse_grants(raw, bridge_id, config.policies)
    verify_shared_grants(state.expected_grants(), grants)
    bindings = {}
    for grant in grants:
        home = _core_home(root, grant.core_id)
        manifest = _read(home, "services.json", 0o600)
        binding = _read(home, "shared-bridge-binding.json", 0o600)
        expected = {
            "schema_version": 3,
            "generation": state.prepared_generation,
            "bridge_id": bridge_id,
            "core_id": grant.core_id,
            "key_id": grant.key_id,
            "secret_hex": grant.secret.hex(),
            "bridge_config_path": str(root / "bridge.json"),
            "socket_path": str(config.socket_path),
            "workdirs": [
                {
                    "alias": alias,
                    "path": str(config.policies.get(alias).host_path),
                    "policy_revision": revision,
                }
                for alias, revision in sorted(grant.workdirs)
            ],
        }
        if (
            manifest.get("instance_id") != grant.core_id
            or manifest.get("owner") != "v0.25-named-shared-core"
            or manifest.get("bridge_mode") != "shared"
            or manifest.get("bridge_id") != bridge_id
            or manifest.get("core", {}).get("policy_mode") != "managed-shared"
            or set(manifest.get("services", {})) != {"http-origin"}
            or {**binding, "workdirs": sorted(binding["workdirs"], key=lambda r: r["alias"])}
            != expected
        ):
            raise ValueError("Shared Core installation differs")
        bindings[grant.core_id] = binding
    if set(bindings) != {g.core_id for g in state.credentials}:
        raise ValueError("Shared dormant attachment requires separate proof")
    return state, old, config, raw, bindings


def capture(root, bridge_id, *, owner_request, core_requests, generation):
    state, old, config, raw, bindings = _capture(root, bridge_id)
    attachments = discover_shared_attachments(root, bridge_id=bridge_id)
    prior = {a.core_id: a for a in state.prepared_attachments}
    if set(core_requests) != set(bindings) or any(
        a.aliases != prior[a.core_id].aliases or not a.methods <= prior[a.core_id].methods
        for a in attachments
    ):
        raise ValueError("Shared attachment topology or authority differs")
    derived = build_policy_document(owner_request)
    new = {**old, "workdirs": derived["workdirs"], "managed_generation": generation}
    if not _policy_matches(new, owner_request):
        raise ValueError("Shared runtime configuration differs")
    candidate = BridgeConfig.from_document(new)
    before, after = config.policies._by_alias, candidate.policies._by_alias
    if set(before) != set(after):
        raise ValueError("Shared root topology changes require separate proof")
    for alias, p in after.items():
        q = before[alias]
        if (
            p.host_path != q.host_path
            or (q.read_only and not p.read_only)
            or p.mode != q.mode
            or not p.runtimes <= q.runtimes
            or p.repo_ops_enabled
            or q.repo_ops_enabled
        ):
            raise ValueError("Shared workdir policy widening is unsupported")
    for core_id, request in core_requests.items():
        aliases = set(prior[core_id].aliases)
        projection = {**new, "workdirs": [r for r in new["workdirs"] if r["alias"] in aliases]}
        if not _policy_matches(projection, request):
            raise ValueError("Shared Core policy differs")
    plan = plan_shared_owner_transition(
        bridge_id=bridge_id,
        installed_credentials=state.credentials,
        retained_scope=state.retained_scope,
        applied_scope=state.prepared_scope,
        applied_attachments=state.prepared_attachments,
        applied_grants=state.expected_grants(),
        candidate_policies=tuple(after.values()),
        candidate_attachments=attachments,
        owner_settings_changed=True,
    )
    prepared = prepare_shared_owner_state(state, plan=plan, generation=generation)
    if set(plan.affected_core_ids) != set(bindings):
        raise ValueError("Shared affected Core inventory differs")
    new_grants = {
        "schema_version": 3,
        "bridge_id": bridge_id,
        "generation": generation,
        "grants": [
            {
                "core_id": g.core_id,
                "key_id": g.key_id,
                "secret_hex": g.secret.hex(),
                "methods": sorted(g.methods),
                "workdirs": [
                    {
                        "alias": alias,
                        "policy_sha256": digest,
                        "root_sha256": dict(g.root_pins)[alias],
                    }
                    for alias, digest in g.workdirs
                ],
            }
            for g in plan.grants
        ],
    }
    verify_shared_grants(
        prepared.expected_grants(), _parse_grants(new_grants, bridge_id, candidate.policies)
    )
    new_bindings = {
        g.core_id: {
            **bindings[g.core_id],
            "generation": generation,
            "workdirs": [
                {"alias": alias, "path": str(after[alias].host_path), "policy_revision": digest}
                for alias, digest in g.workdirs
            ],
        }
        for g in plan.grants
    }
    return Update(state, prepared, plan, old, new, raw, new_grants, bindings, new_bindings)


def receipt(update):
    material = json.dumps(
        [
            update.old,
            update.new,
            update.old_grants,
            update.new_grants,
            update.old_bindings,
            update.new_bindings,
        ],
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()
    return {
        "previous_generation": update.previous.prepared_generation,
        "generation": update.prepared.prepared_generation,
        "cores": sorted(update.old_bindings),
        "owner_change_required": (
            update.prepared.prepared_scope != update.previous.prepared_scope
            or update.prepared.prepared_attachments != update.previous.prepared_attachments
            or {k: v for k, v in update.old.items() if k != "managed_generation"}
            != {k: v for k, v in update.new.items() if k != "managed_generation"}
        ),
        "revision": hmac.new(
            update.previous.credentials[0].secret,
            b"serverfs-macos-shared-update-v1\0" + material,
            hashlib.sha256,
        ).hexdigest(),
    }


def _idle(root, update):
    for core_id in update.plan.affected_core_ids:
        if TaskStore.inspect_managed_transition_blockers(
            root / "state", core_id=core_id, rebound_aliases=()
        ):
            raise ValueError("Shared task state is unsafe")


def prepare(root, bridge_id, request, *, require_idle=True):
    update = capture(root, bridge_id, **request)
    active = owner_admission(
        root / "state", update.previous.prepared_generation, shared_commit_directory=root / "state"
    )
    if active is None or not active():
        raise ValueError("Shared owner is not admitted")
    if require_idle:
        with _hold_existing_leases(root, update.previous):
            _idle(root, update)
            if capture(root, bridge_id, **request) != update or not active():
                raise ValueError("Shared preflight changed")
    elif capture(root, bridge_id, **request) != update or not active():
        raise ValueError("Shared observation changed")
    return receipt(update)


def inspect_staged(
    root, bridge_id, *, owner_request, core_requests, generation, transaction, core_revisions
):
    """Check a blocked first admission without changing the installed authority.

    The native coordinator must separately prove stopped jobs, signed runtime
    selection and process identity. This worker only proves the private inputs,
    gates, exact projections and retained task/lease state.
    """

    def captured():
        state, document, config, grants, bindings = _capture(root, bridge_id)
        require_blocked_owner(root / "state", generation=generation, transaction=transaction)
        if (
            state.prepared_generation != generation
            or discover_shared_attachments(root, bridge_id=bridge_id) != state.prepared_attachments
            or not _policy_matches(document, owner_request)
            or set(core_requests) != set(bindings)
            or set(core_revisions) != set(bindings)
            or config.socket_path.exists()
            or config.socket_path.is_symlink()
        ):
            raise ValueError("staged Shared owner or independent policy differs")
        for grant in state.expected_grants():
            core_id = grant.core_id
            require_blocked_record(
                _core_home(root, core_id), revision=core_revisions[core_id], transaction=transaction
            )
            aliases = dict(grant.workdirs)
            projection = {
                **document,
                "workdirs": [row for row in document["workdirs"] if row["alias"] in aliases],
            }
            if not _policy_matches(projection, core_requests[core_id]):
                raise ValueError("staged Shared Core policy differs")
            if TaskStore.inspect_managed_transition_blockers(
                root / "state", core_id=core_id, rebound_aliases=()
            ):
                raise ValueError("Shared task state is unsafe")
        return state, document, grants, bindings

    before = captured()
    with _hold_existing_leases(root, before[0]):
        if captured() != before:
            raise ValueError("staged Shared owner changed")
    if captured() != before:
        raise ValueError("staged Shared owner changed")
    return {"generation": generation, "cores": sorted(before[3])}


def publish(root, bridge_id, request, *, expected, transaction, core_revisions):
    generation = request["generation"]

    def fenced():
        require_blocked_owner(root / "state", generation=generation, transaction=transaction)
        for core_id, revision in core_revisions.items():
            require_blocked_record(
                _core_home(root, core_id), revision=revision, transaction=transaction
            )

    update = capture(root, bridge_id, **request)
    if set(core_revisions) != set(update.old_bindings) or expected != receipt(update):
        raise ValueError("Shared publication receipt differs")
    fenced()
    with _hold_existing_leases(root, update.previous):
        _idle(root, update)
        if capture(root, bridge_id, **request) != update:
            raise ValueError("Shared publication input changed")
        fenced()
        publish_shared_owner_ledger(
            root,
            previous=update.previous,
            plan=update.plan,
            generation=generation,
            transaction=transaction,
        )
        for directory, name, old, new in (
            (root, "bridge.json", update.old, update.new),
            (root / "state", "core-grants.json", update.old_grants, update.new_grants),
            *(
                (
                    _core_home(root, i),
                    "shared-bridge-binding.json",
                    update.old_bindings[i],
                    update.new_bindings[i],
                )
                for i in sorted(update.old_bindings)
            ),
        ):
            fenced()
            replace_private_record(directory, name, previous=old, document=new)
        fenced()
        observed, config, _, grants, bindings = _capture(root, bridge_id)
        if (observed, config, grants, bindings) != (
            update.prepared,
            update.new,
            update.new_grants,
            update.new_bindings,
        ):
            raise ValueError("Shared publication is unverified")
    return {"generation": generation, "cores": sorted(update.new_bindings)}


def main():
    try:
        if len(sys.argv) != 4 or sys.argv[3] not in {
            "inspect",
            "prepare",
            "publish",
            "inspect-staged",
        }:
            raise ValueError
        root, bridge_id = Path(sys.argv[1]), sys.argv[2]
        raw = sys.stdin.buffer.read(262_145)
        if not 0 < len(raw) <= 262_144:
            raise ValueError
        request = json.loads(raw)
        action = sys.argv[3]
        if action in {"inspect", "prepare"}:
            result = prepare(root, bridge_id, request, require_idle=action == "prepare")
        elif action == "inspect-staged":
            result = inspect_staged(root, bridge_id, **request)
        else:
            result = publish(root, bridge_id, **request)
        print(json.dumps(result, sort_keys=True))
        return 0
    except Exception:
        print("managed Shared owner update refused", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
