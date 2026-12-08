"""Private Windows Shared owner publication for an installed fixed topology.

The Scheduler controller owns native Job drain and the activation transaction.
This worker never controls services and never trusts a Core-supplied inventory.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .config import BridgeConfig
from .core_grants_private import _parse_grants
from .managed_owner_gate import owner_admission
from .managed_owner_state import (
    _read,
    replace_private_record,
    require_blocked_owner,
    require_blocked_record,
)
from .managed_shared_owner_state import (
    SharedOwnerState,
    discover_shared_attachments,
    prepare_shared_owner_state,
    publish_shared_owner_ledger,
    read_shared_owner_state,
)
from .managed_shared_reconciliation import (
    SharedOwnerPlan,
    capture_shared_scope,
    plan_shared_owner_transition,
    verify_shared_grants,
)
from .store import TaskStore
from .windows_managed_attachment import _hold_existing_leases, policy_matches


@dataclass(frozen=True)
class SharedUpdate:
    previous: SharedOwnerState = field(repr=False)
    prepared: SharedOwnerState = field(repr=False)
    plan: SharedOwnerPlan = field(repr=False)
    old_config: dict = field(repr=False)
    old_grants: dict = field(repr=False)
    old_bindings: dict = field(repr=False)
    new_config: dict = field(repr=False)
    new_grants: dict = field(repr=False)
    new_bindings: dict = field(repr=False)


def _core_home(root: Path, core_id: str) -> Path:
    if (
        not root.is_absolute()
        or root.name != "bridge"
        or root.parent.name != "services"
        or root.parents[2].name != "instances"
        or not isinstance(core_id, str)
        or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?", core_id)
        or core_id in {"default", root.parent.parent.name}
    ):
        raise ValueError("Shared installed Core identity differs")
    return root.parents[2] / core_id / "services/core"


def _capture_installed(root: Path, bridge_id: str):
    if root.parent.parent.name != bridge_id or bridge_id == "default":
        raise ValueError("Shared owner identity differs")
    state = read_shared_owner_state(root, bridge_id=bridge_id)
    old = _read(root, "bridge.json")
    config = BridgeConfig.from_document(old)
    if (
        config.bridge_id != bridge_id
        or not config.core_grants_enabled
        or config.lease_key != "alias"
        or config.state_dir != root / "state"
        or config.lock_dir != root / "locks"
        or config.managed_generation != state.prepared_generation
        or state.prepared_scope != capture_shared_scope(tuple(config.policies._by_alias.values()))
        or config.acp_profiles
    ):
        raise ValueError("Shared installed owner differs")
    grants = _read(config.state_dir, "core-grants.json")
    if grants.get("schema_version") != 3 or grants.get("generation") != config.managed_generation:
        raise ValueError("Shared grants generation differs")
    actual = _parse_grants(grants, bridge_id, config.policies)
    verify_shared_grants(state.expected_grants(), actual)
    if any(not a.aliases for a in state.prepared_attachments):
        raise ValueError("dormant Shared attachments require separate lifecycle proof")
    if any(m.startswith("task.") for g in actual for m in g.methods) and (
        config.codex.enabled and not config.codex.use_proxy
    ):
        raise ValueError("Shared provider containment is unverified")
    bindings = {}
    for grant in actual:
        home = _core_home(root, grant.core_id)
        manifest = _read(home, "service.json")
        settings = manifest.get("settings", {})
        binding = _read(home, "bridge-binding.json")
        expected = {
            "schema_version": 2,
            "instance_id": grant.core_id,
            "bridge_mode": "shared",
            "bridge_id": bridge_id,
            "key_id": grant.key_id,
            "secret_hex": grant.secret.hex(),
            "generation": config.managed_generation,
        }
        revisions = [
            {"alias": alias, "policy_sha256": digest} for alias, digest in sorted(grant.workdirs)
        ]
        if (
            manifest.get("instance_id") != grant.core_id
            or manifest.get("component") != "core"
            or settings.get("bridge_id") != bridge_id
            or settings.get("policy_mode") != "managed-shared"
            or {k: v for k, v in binding.items() if k != "workdirs"} != expected
            or sorted(binding["workdirs"], key=lambda row: row["alias"]) != revisions
        ):
            raise ValueError("Shared installed Core binding differs")
        bindings[grant.core_id] = binding
    return state, old, config, grants, bindings


def capture_update(
    root: Path, bridge_id: str, *, owner_request: dict, core_requests: dict, generation: str
) -> SharedUpdate:
    previous, old, config, grants, bindings = _capture_installed(root, bridge_id)
    attachments = discover_shared_attachments(root, bridge_id=bridge_id)
    old_attachments = {a.core_id: a for a in previous.prepared_attachments}
    if set(core_requests) != set(bindings) or any(
        a.aliases != old_attachments[a.core_id].aliases
        or not a.methods <= old_attachments[a.core_id].methods
        for a in attachments
    ):
        raise ValueError("Shared attachment topology or authority widening requires separate proof")
    proposed = {**old, "workdirs": owner_request["workdirs"], "managed_generation": generation}
    if not policy_matches(proposed, owner_request):
        raise ValueError("Shared owner runtime settings differ")
    candidate = BridgeConfig.from_document(proposed)
    old_policies, new_policies = config.policies._by_alias, candidate.policies._by_alias
    if set(old_policies) != set(new_policies):
        raise ValueError("Shared root topology change requires separate proof")
    for alias, policy in new_policies.items():
        prior = old_policies[alias]
        if (
            prior.host_path != policy.host_path
            or (prior.read_only and not policy.read_only)
            or policy.mode != prior.mode
            or not policy.runtimes <= prior.runtimes
            or (policy.repo_ops_enabled and not prior.repo_ops_enabled)
            or policy.repo_actions != prior.repo_actions
        ):
            raise ValueError("Shared policy widening requires separate proof")
    for core_id, request in core_requests.items():
        aliases = set(old_attachments[core_id].aliases)
        projection = {
            **proposed,
            "workdirs": [row for row in proposed["workdirs"] if row["alias"] in aliases],
        }
        if not policy_matches(projection, request):
            raise ValueError("Shared Core projection differs from owner policy")
    plan = plan_shared_owner_transition(
        bridge_id=bridge_id,
        installed_credentials=previous.credentials,
        retained_scope=previous.retained_scope,
        applied_scope=previous.prepared_scope,
        applied_attachments=previous.prepared_attachments,
        applied_grants=previous.expected_grants(),
        candidate_policies=tuple(new_policies.values()),
        candidate_attachments=attachments,
        owner_settings_changed=True,
    )
    prepared = prepare_shared_owner_state(previous, plan=plan, generation=generation)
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
            "workdirs": [{"alias": alias, "policy_sha256": digest} for alias, digest in g.workdirs],
        }
        for g in plan.grants
    }
    return SharedUpdate(
        previous, prepared, plan, old, grants, bindings, proposed, new_grants, new_bindings
    )


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _receipt(update: SharedUpdate) -> dict:
    prior = update.previous
    return {
        "previous_generation": prior.prepared_generation,
        "generation": update.prepared.prepared_generation,
        "cores": {
            g.core_id: sorted(alias for alias, _ in g.workdirs) for g in prior.expected_grants()
        },
        "owner_change_required": (
            update.prepared.prepared_scope != prior.prepared_scope
            or update.prepared.prepared_attachments != prior.prepared_attachments
            or {k: v for k, v in update.old_config.items() if k != "managed_generation"}
            != {k: v for k, v in update.new_config.items() if k != "managed_generation"}
        ),
        "binding_revisions": {
            g.core_id: hmac.new(
                g.secret,
                b"serverfs-windows-owner-binding-v1\0" + _encode(update.old_bindings[g.core_id]),
                hashlib.sha256,
            ).hexdigest()
            for g in prior.expected_grants()
        },
        "revision": hmac.new(
            prior.credentials[0].secret,
            b"serverfs-windows-shared-update-v1\0"
            + _encode(
                [
                    update.old_config,
                    update.old_grants,
                    update.old_bindings,
                    update.new_config,
                    update.new_grants,
                    update.new_bindings,
                    [(e.alias, e.policy_revision, e.root_digest) for e in prior.retained_scope],
                ]
            ),
            hashlib.sha256,
        ).hexdigest(),
    }


def _require_idle(root: Path, update: SharedUpdate) -> None:
    for core_id in update.plan.affected_core_ids:
        if TaskStore.inspect_managed_transition_blockers(
            root / "state", core_id=core_id, rebound_aliases=()
        ):
            raise ValueError("Shared durable task state is unsafe")


def prepare(root: Path, bridge_id: str, request: dict, *, require_idle: bool = True) -> dict:
    expected = capture_update(root, bridge_id, **request)
    active = owner_admission(
        root / "state",
        expected.previous.prepared_generation,
        shared_commit_directory=root / "state",
    )
    if active is None or not active():
        raise ValueError("Shared owner is not admitted")
    if require_idle:
        with _hold_existing_leases(root, expected.previous.prepared_scope):
            _require_idle(root, expected)
            if capture_update(root, bridge_id, **request) != expected or not active():
                raise ValueError("Shared preflight changed")
    elif capture_update(root, bridge_id, **request) != expected or not active():
        raise ValueError("Shared observation changed")
    return _receipt(expected)


def publish(
    root: Path,
    bridge_id: str,
    request: dict,
    *,
    receipt: dict,
    transaction: str,
    core_revisions: dict,
) -> dict:
    """All selected native Cores and the old Job must already be stopped."""
    generation = request["generation"]

    def fenced():
        require_blocked_owner(root / "state", generation=generation, transaction=transaction)
        for core_id, revision in core_revisions.items():
            require_blocked_record(
                _core_home(root, core_id), revision=revision, transaction=transaction
            )

    expected = capture_update(root, bridge_id, **request)
    if set(core_revisions) != set(expected.old_bindings) or _receipt(expected) != receipt:
        raise ValueError("Shared publication receipt differs")
    fenced()
    with _hold_existing_leases(root, expected.previous.prepared_scope):
        _require_idle(root, expected)
        if capture_update(root, bridge_id, **request) != expected:
            raise ValueError("Shared publication input changed")
        fenced()
        observed = publish_shared_owner_ledger(
            root,
            previous=expected.previous,
            plan=expected.plan,
            generation=generation,
            transaction=transaction,
        )
        for directory, name, old, new in (
            (root, "bridge.json", expected.old_config, expected.new_config),
            (root / "state", "core-grants.json", expected.old_grants, expected.new_grants),
            *(
                (
                    _core_home(root, i),
                    "bridge-binding.json",
                    expected.old_bindings[i],
                    expected.new_bindings[i],
                )
                for i in sorted(expected.old_bindings)
            ),
        ):
            fenced()
            replace_private_record(directory, name, previous=old, document=new)
        fenced()
        actual, config, _, grants, bindings = _capture_installed(root, bridge_id)
        if (
            observed != expected.prepared
            or actual != expected.prepared
            or config != expected.new_config
            or grants != expected.new_grants
            or bindings != expected.new_bindings
        ):
            raise ValueError("Shared publication is unverified")
    return {"generation": generation, "cores": sorted(expected.new_bindings)}


def main() -> int:
    try:
        if len(sys.argv) != 4 or sys.argv[3] not in {"inspect", "prepare", "publish"}:
            raise ValueError
        root, bridge_id = Path(sys.argv[1]), sys.argv[2]
        raw = sys.stdin.buffer.read(256 * 1024 + 1)
        if not 0 < len(raw) <= 256 * 1024:
            raise ValueError
        payload = json.loads(raw)
        if sys.argv[3] in {"inspect", "prepare"}:
            result = prepare(root, bridge_id, payload, require_idle=sys.argv[3] == "prepare")
        else:
            result = publish(root, bridge_id, **payload)
        print(json.dumps(result, sort_keys=True))
        return 0
    except Exception:
        print("managed Shared owner update refused", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
