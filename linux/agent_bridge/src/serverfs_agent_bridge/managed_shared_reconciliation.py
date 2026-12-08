"""Pure owner-side planning for independent signed-v2 Shared Bridge Cores.

Inputs must come from the complete verified installed inventory and the owner
administrator's policy, never a Core request. No persistence, grant issuance,
service operation or authorization is performed here.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from .core_grants import CoreGrant, _id
from .managed_reconciliation import ReconciliationError, ScopeEntry, capture_scope
from .policy import WorkdirAgentPolicy


@dataclass(frozen=True)
class SharedAttachment:
    core_id: str
    aliases: tuple[str, ...]
    methods: frozenset[str]


@dataclass(frozen=True)
class SharedOwnerPlan:
    scope: tuple[ScopeEntry, ...] = field(repr=False)
    grants: tuple[CoreGrant, ...] = field(repr=False)
    owner_restart: bool
    affected_core_ids: tuple[str, ...]
    rebound_aliases: tuple[tuple[str, tuple[str, ...]], ...]


def _scope_map(entries: tuple[ScopeEntry, ...]) -> dict[str, ScopeEntry]:
    result = {entry.alias: entry for entry in entries}
    if len(result) != len(entries):
        raise ReconciliationError("NOT_VERIFIED")
    return result


def _attachment_map(
    entries: tuple[SharedAttachment, ...], installed: dict[str, CoreGrant]
) -> dict[str, SharedAttachment]:
    result = {}
    for entry in entries:
        if (
            entry.core_id in result
            or entry.core_id not in installed
            or not isinstance(entry.aliases, tuple)
            or len(entry.aliases) > 16
            or len(set(entry.aliases)) != len(entry.aliases)
            or not isinstance(entry.methods, frozenset)
            or not entry.methods <= installed[entry.core_id].methods
            or bool(entry.aliases) != bool(entry.methods)
            or (entry.methods and "bridge.ping" not in entry.methods)
            or ("task.list" in entry.methods and "task.get" not in entry.methods)
        ):
            raise ReconciliationError("OWNER_AUTH_REQUIRED")
        result[entry.core_id] = entry
    if set(result) != set(installed):
        raise ReconciliationError("OWNER_AUTH_REQUIRED")
    return result


def _grant_for(
    credential: CoreGrant, attachment: SharedAttachment, scope: dict[str, ScopeEntry]
) -> CoreGrant | None:
    if not set(attachment.aliases) <= set(scope):
        raise ReconciliationError("OWNER_AUTH_REQUIRED")
    if not attachment.aliases:
        return None
    selected = tuple(scope[alias] for alias in sorted(attachment.aliases))
    return replace(
        credential,
        workdirs=tuple((entry.alias, entry.policy_revision) for entry in selected),
        root_pins=tuple((entry.alias, entry.root_digest) for entry in selected),
        methods=attachment.methods,
    )


def _compatible(methods: frozenset[str], policies: tuple[WorkdirAgentPolicy, ...]) -> bool:
    agent = any(p.mode.value != "disabled" and p.runtimes for p in policies)
    repo = any(p.repo_ops_enabled for p in policies)
    writable_repo = any(p.repo_ops_enabled and not p.read_only for p in policies)
    return all(
        method == "bridge.ping"
        or (method.startswith(("task.", "runtime.")) and agent)
        or (method == "repo.inspect" and repo)
        or (method in {"repo.action", "repo.commit", "repo.push"} and writable_repo)
        for method in methods
    )


def expected_shared_grants(
    *,
    bridge_id: str,
    installed_credentials: tuple[CoreGrant, ...],
    retained_scope: tuple[ScopeEntry, ...],
    applied_scope: tuple[ScopeEntry, ...],
    applied_attachments: tuple[SharedAttachment, ...],
) -> tuple[CoreGrant, ...]:
    """Reconstruct expected prepared grants solely from retained owner authority."""
    if _id(bridge_id) == "default":
        raise ReconciliationError("INVALID_CONFIG")
    if not 1 <= len(installed_credentials) <= 32:
        raise ReconciliationError("OWNER_AUTH_REQUIRED")
    installed = {grant.core_id: grant for grant in installed_credentials}
    if (
        len(installed) != len(installed_credentials)
        or len({grant.key_id for grant in installed_credentials}) != len(installed)
        or len({grant.secret for grant in installed_credentials}) != len(installed)
        or any(
            grant.core_id in ("default", bridge_id)
            or not grant.root_pins
            or len(grant.secret) != 32
            or "bridge.ping" not in grant.methods
            for grant in installed_credentials
        )
    ):
        raise ReconciliationError("OWNER_AUTH_REQUIRED")

    old = _scope_map(applied_scope)
    retained = _scope_map(retained_scope)
    if any(retained.get(alias) != entry for alias, entry in old.items()):
        raise ReconciliationError("NOT_VERIFIED")
    for credential in installed_credentials:
        for alias, digest in credential.root_pins:
            if alias not in retained or retained[alias].root_digest != digest:
                raise ReconciliationError("ROOT_CONFLICT")

    previous = _attachment_map(applied_attachments, installed)
    if {alias for item in previous.values() for alias in item.aliases} != set(old):
        raise ReconciliationError("NOT_VERIFIED")
    expected = {}
    for core_id, attachment in previous.items():
        grant = _grant_for(installed[core_id], attachment, old)
        if grant is not None:
            expected[core_id] = grant
    return tuple(expected[key] for key in sorted(expected))


def verify_shared_grants(expected: tuple[CoreGrant, ...], actual: tuple[CoreGrant, ...]) -> None:
    """Refuse missing, foreign, changed or duplicate grants, ignoring row order."""
    normalized = {
        grant.core_id: replace(
            grant,
            workdirs=tuple(sorted(grant.workdirs)),
            root_pins=tuple(sorted(grant.root_pins)),
        )
        for grant in actual
    }
    if len(normalized) != len(actual) or normalized != {g.core_id: g for g in expected}:
        raise ReconciliationError("NOT_VERIFIED")


def capture_shared_scope(policies: tuple[WorkdirAgentPolicy, ...]) -> tuple[ScopeEntry, ...]:
    """Measure the complete owner policy with the existing per-Core capture."""
    if len(policies) > 1024:
        raise ReconciliationError("INVALID_CONFIG")
    # The 16-workdir cap is per Core, not per shared owner. Reuse the
    # native capture in bounded batches without losing cross-batch checks.
    if len({p.alias for p in policies}) != len(policies):
        raise ReconciliationError("INVALID_CONFIG")
    return tuple(
        sorted(
            (
                entry
                for start in range(0, len(policies), 16)
                for entry in capture_scope(policies[start : start + 16])
            ),
            key=lambda entry: entry.alias,
        )
    )


def plan_shared_owner_transition(
    *,
    bridge_id: str,
    installed_credentials: tuple[CoreGrant, ...],
    retained_scope: tuple[ScopeEntry, ...],
    applied_scope: tuple[ScopeEntry, ...],
    applied_attachments: tuple[SharedAttachment, ...],
    applied_grants: tuple[CoreGrant, ...],
    candidate_policies: tuple[WorkdirAgentPolicy, ...],
    candidate_attachments: tuple[SharedAttachment, ...],
    owner_settings_changed: bool = False,
) -> SharedOwnerPlan:
    """Require a complete owner-declared inventory, including revoked Cores.

    Old attachments must be independently retained in the owner ledger, not
    reconstructed from the current grants. An empty attachment explicitly
    revokes its Core without removing the installation credential. Methods
    must be explicitly selected within the original installed ceiling and
    current policy; never silently intersect or widen a client's grant.

    All attached Cores need a new binding on an owner generation transition,
    even if their individual policy is unchanged. The caller must still hold
    native owner/instance locks, prove quiescence and perform actual activation.
    """
    if type(owner_settings_changed) is not bool:
        raise ReconciliationError("INVALID_CONFIG")
    expected = expected_shared_grants(
        bridge_id=bridge_id,
        installed_credentials=installed_credentials,
        retained_scope=retained_scope,
        applied_scope=applied_scope,
        applied_attachments=applied_attachments,
    )
    verify_shared_grants(expected, applied_grants)
    actual = {grant.core_id: grant for grant in expected}
    installed = {grant.core_id: grant for grant in installed_credentials}
    previous = {item.core_id: item for item in applied_attachments}
    old = _scope_map(applied_scope)
    retained = _scope_map(retained_scope)

    scope = capture_shared_scope(candidate_policies)
    current = _scope_map(scope)
    if any(
        alias in retained and retained[alias].root_digest != entry.root_digest
        for alias, entry in current.items()
    ):
        raise ReconciliationError("ROOT_CONFLICT")
    candidate = _attachment_map(candidate_attachments, installed)
    policies = {policy.alias: policy for policy in candidate_policies}
    revised = {}
    rebound = []
    for core_id, attachment in sorted(candidate.items()):
        grant = _grant_for(installed[core_id], attachment, current)
        if grant is not None:
            selected = tuple(policies[alias] for alias in attachment.aliases)
            if not _compatible(attachment.methods, selected):
                raise ReconciliationError("OWNER_AUTH_REQUIRED")
            revised[core_id] = grant
        added = tuple(sorted(set(attachment.aliases) - set(previous[core_id].aliases)))
        if added:
            rebound.append((core_id, added))
    if {alias for item in candidate.values() for alias in item.aliases} != set(current):
        raise ReconciliationError("OWNER_AUTH_REQUIRED")
    restart = owner_settings_changed or current != old or revised != actual
    return SharedOwnerPlan(
        scope,
        tuple(revised.values()),
        restart,
        tuple(sorted(set(actual) | set(revised))) if restart else (),
        tuple(rebound),
    )
