# ServerFS Maintainer Guide

`/AGENTS.md` is the repository-wide entry point. This directory carries the detailed maintainer contracts that should not make the root instruction file grow without bound.

## Current product scope

ServerFS MCP v0.27.0 is the sole current documentation target. Read the [release notes](../releases/v0.27.0.md), [release checklist](../v0.27.0-release-checklist.md), [platform independence ADR](../architecture/v0.27.0-platform-independence.md), [approved development plan](../plans/dev_plan_v0.27.0.md) and [approved release scope](../../contracts/v0.27.0/release-scope-review.md). The three platform implementations are independent, with common public contracts and release gates. A plan is not evidence of support; actual acceptance and publication state belong in the release checklist.

## Read order

1. [`AGENTS.md`](../../AGENTS.md) — scope, current baseline and non-negotiable working rules.
2. [`invariants.md`](./invariants.md) — durable filesystem, mutation, protocol, Agent Bridge, platform and security contracts.
3. [`workflow.md`](./workflow.md) — change protocol, validation gates, website rules and release workflow.
4. The ADR, approved scope and versioned plan above.
5. The implementation, tests and release-facing docs for the subsystem being changed.

## Authority and source hierarchy

When sources appear to conflict, investigate the actual implementation and accepted evidence rather than guessing. For current behavior, prefer:

1. implementation + executable tests + current configuration/schema;
2. current `README.md`, release-facing docs and site content;
3. accepted subsystem/phase evidence, bound to its actual source/artifact SHA and scope;
4. historical [versioned plans](../plans/) records for the version they describe.

A later plan may explicitly extend an older invariant. A plan or green historical test cannot establish current artifact acceptance. Do not erase an older historical statement merely because a later release superseded it.

## Deployment and historical records

Use the [Linux](../../linux/deployment/linux/README.md), [macOS](../../macos/deployment/macos/README.md) and [Windows](../../windows/deployment/windows/native-operations.md) runbooks for current operations. For operational guidance load only the matching [Skill](../../skills/README.md) and runbook section. Past release landmarks and acceptance evidence are retained in [release notes](../releases/) and [diagnostics](../diagnostics/), not repeated as current behavior.

## Keep this index small

New long-lived implementation rules belong in `invariants.md`. New recurring operational or release procedures belong in `workflow.md`. Version-specific design narratives belong in `docs/plans/`; acceptance and diagnostics belong in `docs/diagnostics/` or the applicable release ledger. Add material to the root `AGENTS.md` only when an agent must see it before deciding what deeper document to open.
