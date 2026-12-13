"""Private v0.27 signed-v2 grant conversion for an independently verified owner.

The local native migration coordinator must authenticate the complete old Core
binding inventory, the authorized method ceilings and the old native roots.
This function does not establish historical identity from current path text,
adopt a revoked attachment, prove quiescence, write files or admit a generation.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path

from .core_grants import CoreGrant, _id
from .core_grants_private import _parse_grants
from .errors import BridgeError
from .managed_owner_gate import generation_revision
from .managed_reconciliation import ReconciliationError, ScopeEntry
from .managed_shared_reconciliation import _compatible, capture_shared_scope
from .policy import PolicyRegistry


@dataclass(frozen=True)
class LegacyGrantCandidate:
    """Private conversion result; do not serialize it to an operator response."""

    scope: tuple[ScopeEntry, ...] = field(repr=False)
    grants: tuple[CoreGrant, ...] = field(repr=False)
    document: dict = field(repr=False)
    retired_methods: tuple[str, ...] = ()


def _normalized(grant: CoreGrant) -> CoreGrant:
    return replace(grant, workdirs=tuple(sorted(grant.workdirs)))


def prepare_legacy_grant_candidate(
    document: dict,
    *,
    bridge_id: str,
    policies: PolicyRegistry,
    verified_bindings: tuple[CoreGrant, ...],
    verified_old_scope: tuple[ScopeEntry, ...],
    generation: str,
    legacy_owned: bool = False,
) -> LegacyGrantCandidate:
    """Translate only exact, fully bound v0.27 schema-1 authority to schema 3.

    verified_bindings must be derived independently of the owner grant file
    (including the complete attachment set and authorized method sets).
    verified_old_scope must be supplied from trusted old-root evidence, not
    synthesized from current policy by this converter. The caller must repeat
    the native capture under its migration fence before any publication.

    Windows legacy Owned provisioning emitted four surplus methods for some
    policies. Only that exact self-owned topology may retire those methods,
    after authenticating the complete original grant. Retired methods never
    enter the new installation ceiling. Shared and unknown surplus methods
    remain refused.
    """
    try:
        generation_revision(generation)
        if (
            _id(bridge_id) == "default"
            or type(document.get("schema_version")) is not int
            or document["schema_version"] != 1
        ):
            raise ReconciliationError("NOT_VERIFIED")
        old = tuple(_normalized(g) for g in _parse_grants(document, bridge_id, policies))
        if (
            not old
            or len(old) != len(verified_bindings)
            or any(g.root_pins for g in verified_bindings)
            or set(old) != {_normalized(g) for g in verified_bindings}
            or len({g.key_id for g in old}) != len(old)
            or len({g.secret for g in old}) != len(old)
            or any(g.core_id == "default" or "bridge.ping" not in g.methods for g in old)
        ):
            raise ReconciliationError("OWNER_AUTH_REQUIRED")
        scope = capture_shared_scope(tuple(policies._by_alias.values()))
        if not scope or scope != tuple(sorted(verified_old_scope, key=lambda s: s.alias)):
            raise ReconciliationError("ROOT_CONFLICT")
        by_alias = {entry.alias: entry for entry in scope}
        pairs = [(grant.core_id, alias) for grant in old for alias, _ in grant.workdirs]
        if len(set(pairs)) != len(pairs) or {alias for _, alias in pairs} != set(by_alias):
            raise ReconciliationError("OWNER_AUTH_REQUIRED")
        if type(legacy_owned) is not bool or (
            legacy_owned and (len(old) != 1 or old[0].core_id != bridge_id)
        ):
            raise ReconciliationError("OWNER_AUTH_REQUIRED")
        converted = []
        retired = set()
        for grant in sorted(old, key=lambda g: (g.core_id, g.key_id)):
            selected = tuple(policies.get(alias) for alias, _ in grant.workdirs)
            surplus = frozenset(
                method for method in grant.methods if not _compatible(frozenset({method}), selected)
            )
            if surplus and (
                not legacy_owned
                or not surplus <= {"runtime.list", "repo.action", "repo.commit", "repo.push"}
                or (
                    surplus & {"repo.action", "repo.commit", "repo.push"}
                    and not any(policy.repo_ops_enabled for policy in selected)
                )
            ):
                raise ReconciliationError("OWNER_AUTH_REQUIRED")
            methods = grant.methods - surplus
            if "bridge.ping" not in methods or not _compatible(methods, selected):
                raise ReconciliationError("OWNER_AUTH_REQUIRED")
            retired.update(surplus)
            converted.append(
                replace(
                    grant,
                    methods=methods,
                    root_pins=tuple(
                        (alias, by_alias[alias].root_digest) for alias, _ in grant.workdirs
                    ),
                )
            )
        grants = tuple(converted)
        candidate = {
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
                            "policy_sha256": revision,
                            "root_sha256": dict(g.root_pins)[alias],
                        }
                        for alias, revision in g.workdirs
                    ],
                }
                for g in grants
            ],
        }
        if (
            _parse_grants(candidate, bridge_id, policies) != grants
            or capture_shared_scope(tuple(policies._by_alias.values())) != scope
        ):
            raise ReconciliationError("NOT_VERIFIED")
        return LegacyGrantCandidate(scope, grants, candidate, tuple(sorted(retired)))
    except ReconciliationError:
        raise
    except (OSError, ValueError, TypeError, AttributeError, KeyError, RuntimeError, BridgeError):
        raise ReconciliationError("NOT_VERIFIED") from None


def inspect_legacy_migration_blockers(
    state_dir: Path, candidate: LegacyGrantCandidate, *, require_complete_root_history: bool = False
) -> frozenset[str]:
    """Check durable task history without initializing or rewriting the old store.

    A known execution identity must agree with the candidate's exact Core and
    native root. Owner-only v1 history remains owner-only. Unknown or revoked
    signed attachment history requires a separate migration decision. Absence
    of history is not old-root evidence, and a clean database is not proof of
    native process, provider or writer quiescence. Complete history requires
    matching retained execution identity for every exact Core/alias pair.
    """
    from .store import TaskStore

    if not candidate.grants or type(require_complete_root_history) is not bool:
        raise ReconciliationError("NOT_VERIFIED")
    pins = {}
    for grant in candidate.grants:
        if not grant.root_pins:
            raise ReconciliationError("NOT_VERIFIED")
        for alias, digest in grant.root_pins:
            pair = (grant.core_id, alias)
            if pair in pins:
                raise ReconciliationError("NOT_VERIFIED")
            pins[pair] = digest

    def query(con):
        blockers = set(
            TaskStore._query_transition_blockers(
                con,
                core_id=candidate.grants[0].core_id,
                rebound_aliases=(),
            )
        )
        observed = set()
        for core, alias, execution_core, execution_alias, digest in con.execute(
            """
            SELECT DISTINCT owner.core_id, tasks.workdir_alias,
                execution.core_id, execution.workdir_alias, execution.root_digest
            FROM core_task_owners AS owner
            LEFT JOIN tasks ON tasks.task_id = owner.task_id
            LEFT JOIN core_task_execution AS execution ON execution.task_id = owner.task_id
            """
        ):
            if alias is None:
                blockers.add("inconsistent-history")
            elif (core, alias) not in pins:
                blockers.add("foreign-history")
            elif execution_core is None:
                blockers.add("unbound-history")
            elif (execution_core, execution_alias) != (core, alias):
                blockers.add("inconsistent-history")
            elif digest != pins[(core, alias)]:
                blockers.add("root-conflict")
            else:
                observed.add((core, alias))
        if require_complete_root_history and observed != set(pins):
            blockers.add("missing-root-history")
        if con.execute(
            """
            SELECT 1 FROM core_task_execution AS execution
            LEFT JOIN core_task_owners AS owner ON owner.task_id = execution.task_id
            WHERE owner.task_id IS NULL LIMIT 1
            """
        ).fetchone():
            blockers.add("inconsistent-history")
        return frozenset(blockers)

    return TaskStore._inspect_transition_state(state_dir, query)
