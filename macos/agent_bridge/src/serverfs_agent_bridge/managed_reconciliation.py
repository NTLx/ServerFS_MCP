"""Pure local owner reconciliation for installed signed-v2 Bridge scope.

A captured scope is not live authority. The platform owner must retain the
verified old scope from the applied generation, fence admissions, prove
quiescence and remeasure the candidate before publication. No key generation,
RPC, persistence, service restart or provider operation happens here.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal

from .core_grants import CoreGrant, core_workdir_policy_digest
from .policy import WorkdirAgentPolicy
from .submission_identity import measure_root_identity


class ReconciliationError(ValueError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ScopeEntry:
    alias: str
    policy_revision: str
    root_digest: str


def capture_scope(policies: tuple[WorkdirAgentPolicy, ...]) -> tuple[ScopeEntry, ...]:
    """Use the existing signed admission's native root identity, not path text."""
    aliases = set()
    result = []
    if len(policies) > 16:
        raise ReconciliationError("INVALID_CONFIG")
    for policy in policies:
        if policy.alias in aliases:
            raise ReconciliationError("INVALID_CONFIG")
        aliases.add(policy.alias)
        if policy.mode.value == "disabled" and not policy.repo_ops_enabled:
            continue
        result.append(
            ScopeEntry(
                policy.alias,
                core_workdir_policy_digest(policy),
                measure_root_identity(policy.host_path),
            )
        )
    return tuple(sorted(result, key=lambda entry: entry.alias))


@dataclass(frozen=True)
class ReconciliationPlan:
    scope: tuple[ScopeEntry, ...]
    owner_restart: bool
    rebound_aliases: tuple[str, ...]
    grants: tuple[CoreGrant, ...]


def plan_transition(
    *,
    mode: Literal["owned", "shared"],
    installed_credential: CoreGrant,
    applied_scope: tuple[ScopeEntry, ...],
    applied_grants: tuple[CoreGrant, ...],
    retained_scope: tuple[ScopeEntry, ...],
    candidate_policies: tuple[WorkdirAgentPolicy, ...],
    owner_settings_changed: bool = False,
) -> ReconciliationPlan:
    """Plan an exact update with an independently retained installation credential.

    Credential methods are an explicitly installed capability ceiling; disabling
    the owner may empty the applied grants but must not destroy that credential.
    The shared caller has no owner mutation authority, even for narrowing.
    """
    if mode not in ("owned", "shared") or type(owner_settings_changed) is not bool:
        raise ReconciliationError("INVALID_CONFIG")
    # Only the selected Core's previously applied grant belongs here. Foreign
    # grants are not adopted, dropped or edited by a Core-owned transition.
    if len(applied_grants) > 1:
        raise ReconciliationError("OWNER_AUTH_REQUIRED")
    old = {item.alias: item for item in applied_scope}
    retained = {item.alias: item for item in retained_scope}
    if (
        len(old) != len(applied_scope)
        or len(retained) != len(retained_scope)
        or any(retained.get(alias) != entry for alias, entry in old.items())
        or any(alias not in retained for alias, _ in installed_credential.workdirs)
    ):
        raise ReconciliationError("NOT_VERIFIED")
    pinned = bool(installed_credential.root_pins)
    if pinned and any(
        retained[alias].root_digest != digest for alias, digest in installed_credential.root_pins
    ):
        raise ReconciliationError("ROOT_CONFLICT")
    old_binding = tuple(sorted((entry.alias, entry.policy_revision) for entry in applied_scope))
    old_pins = {entry.alias: entry.root_digest for entry in applied_scope} if pinned else {}
    if bool(applied_scope) != bool(applied_grants):
        raise ReconciliationError("NOT_VERIFIED")
    if applied_grants:
        grant = applied_grants[0]
        if (
            grant.core_id != installed_credential.core_id
            or grant.key_id != installed_credential.key_id
            or grant.secret != installed_credential.secret
            or not grant.methods <= installed_credential.methods
            or tuple(sorted(grant.workdirs)) != old_binding
            or dict(grant.root_pins) != old_pins
        ):
            raise ReconciliationError("OWNER_AUTH_REQUIRED")

    scope = capture_scope(candidate_policies)
    current = {entry.alias: entry for entry in scope}
    if mode == "shared":
        if current != old or owner_settings_changed:
            raise ReconciliationError("OWNER_AUTH_REQUIRED")
        return ReconciliationPlan(scope, False, (), applied_grants)

    # A path can be replaced with a different directory while the existing
    # v2 policy digest remains identical. Do not issue an indistinguishable
    # grant for a changed native object. A durable root pin/epoch needs a
    # separate owner-controlled activation step before such rebinding.
    if any(
        alias in retained and entry.root_digest != retained[alias].root_digest
        for alias, entry in current.items()
    ):
        raise ReconciliationError("ROOT_CONFLICT")
    # Even if an alias was absent from the old applied grant, it might have
    # historical owner-only tasks. Check before re-enabling or adding it.
    rebound = tuple(sorted(alias for alias in current if alias not in old))

    if not scope:
        grants = ()
    else:
        selected = [p for p in candidate_policies if p.alias in current]
        agent = any(p.mode.value != "disabled" and p.runtimes for p in selected)
        repo = any(p.repo_ops_enabled for p in selected)
        writable_repo = any(p.repo_ops_enabled and not p.read_only for p in selected)
        # Unchanged workdir scope must retain the applied method set, even
        # when owner runtime settings require a restart.
        ceiling = (
            applied_grants[0].methods
            if current == old and applied_grants
            else installed_credential.methods
        )
        methods = frozenset(
            method
            for method in ceiling
            if (
                method == "bridge.ping"
                or (method.startswith(("task.", "runtime.")) and agent)
                or (method == "repo.inspect" and repo)
                or (method in {"repo.action", "repo.commit", "repo.push"} and writable_repo)
            )
        )
        if "bridge.ping" not in methods:
            raise ReconciliationError("OWNER_AUTH_REQUIRED")
        grants = (
            replace(
                installed_credential,
                workdirs=tuple((entry.alias, entry.policy_revision) for entry in scope),
                methods=methods,
                root_pins=tuple((entry.alias, entry.root_digest) for entry in scope)
                if pinned
                else (),
            ),
        )

    if (
        grants
        and applied_grants
        and (
            grants[0].methods == applied_grants[0].methods
            and dict(grants[0].workdirs) == dict(applied_grants[0].workdirs)
            and dict(grants[0].root_pins) == dict(applied_grants[0].root_pins)
        )
    ):
        grants = applied_grants
    return ReconciliationPlan(
        scope,
        current != old or grants != applied_grants or owner_settings_changed,
        rebound,
        grants,
    )


def plan_owned_alias_transition(
    *,
    owner_id: str,
    installed_credentials: tuple[CoreGrant, ...],
    applied_scope: tuple[ScopeEntry, ...],
    applied_grants: tuple[CoreGrant, ...],
    retained_scope: tuple[ScopeEntry, ...],
    candidate_policies: tuple[WorkdirAgentPolicy, ...],
    owner_settings_changed: bool = False,
) -> ReconciliationPlan:
    """Reconcile Darwin's self-owned per-alias v2 signing identities.

    Existing credentials survive disable/enable. An unfamiliar alias needs
    a separately allocated owner credential and root record; this pure
    planner never generates authority or adopts a shared Core's grants.
    """
    if type(owner_settings_changed) is not bool:
        raise ReconciliationError("INVALID_CONFIG")

    def entries_by_alias(entries):
        result = {entry.alias: entry for entry in entries}
        if len(result) != len(entries):
            raise ReconciliationError("NOT_VERIFIED")
        return result

    def grants_by_alias(grants):
        result = {}
        keys = set()
        secrets = set()
        for grant in grants:
            if (
                grant.core_id != owner_id
                or len(grant.workdirs) != 1
                or len(grant.root_pins) != 1
                or grant.key_id in keys
                or grant.secret in secrets
            ):
                raise ReconciliationError("OWNER_AUTH_REQUIRED")
            alias = grant.workdirs[0][0]
            if alias in result:
                raise ReconciliationError("OWNER_AUTH_REQUIRED")
            result[alias] = grant
            keys.add(grant.key_id)
            secrets.add(grant.secret)
        return result

    installed = grants_by_alias(installed_credentials)
    applied = grants_by_alias(applied_grants)
    old = entries_by_alias(applied_scope)
    retained = entries_by_alias(retained_scope)
    if set(old) != set(applied) or set(installed) != set(retained):
        raise ReconciliationError("NOT_VERIFIED")
    for alias, credential in installed.items():
        if dict(credential.root_pins).get(alias) != retained[alias].root_digest:
            raise ReconciliationError("ROOT_CONFLICT")
    for alias, grant in applied.items():
        credential = installed.get(alias)
        entry = old[alias]
        if (
            credential is None
            or retained.get(alias) != entry
            or grant.key_id != credential.key_id
            or grant.secret != credential.secret
            or not grant.methods <= credential.methods
            or grant.workdirs != ((alias, entry.policy_revision),)
            or grant.root_pins != ((alias, entry.root_digest),)
        ):
            raise ReconciliationError("NOT_VERIFIED")

    scope = capture_scope(candidate_policies)
    current = entries_by_alias(scope)
    if not set(current) <= set(installed):
        raise ReconciliationError("OWNER_AUTH_REQUIRED")
    if any(retained[alias].root_digest != entry.root_digest for alias, entry in current.items()):
        raise ReconciliationError("ROOT_CONFLICT")
    policies = {policy.alias: policy for policy in candidate_policies}
    revised = []
    for entry in scope:
        alias = entry.alias
        policy = policies[alias]
        prior = applied.get(alias)
        credential = installed[alias]
        if prior is not None and old[alias] == entry:
            revised.append(prior)
            continue
        agent = policy.mode.value != "disabled" and bool(policy.runtimes)
        repo = policy.repo_ops_enabled
        methods = frozenset(
            method
            for method in credential.methods
            if (
                method == "bridge.ping"
                or (method.startswith(("task.", "runtime.")) and agent)
                or (method == "repo.inspect" and repo)
                or (
                    method in {"repo.action", "repo.commit", "repo.push"}
                    and repo
                    and not policy.read_only
                )
            )
        )
        if "bridge.ping" not in methods or len(methods) == 1:
            raise ReconciliationError("OWNER_AUTH_REQUIRED")
        revised.append(
            replace(
                credential,
                workdirs=((alias, entry.policy_revision),),
                root_pins=((alias, entry.root_digest),),
                methods=methods,
            )
        )
    grants = tuple(revised)
    return ReconciliationPlan(
        scope,
        current != old
        or {g.workdirs[0][0]: g for g in grants} != applied
        or owner_settings_changed,
        tuple(sorted(set(current) - set(old))),
        grants,
    )
