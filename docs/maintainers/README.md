# ServerFS Maintainer Guide

`/AGENTS.md` is the repository-wide entry point. This directory carries the detailed maintainer contracts that should not make the root instruction file grow without bound.

## Current product scope

ServerFS MCP v0.28.0 is the current documentation target. Read the [release notes](../releases/v0.28.0.md), [release checklist](../v0.28.0-release-checklist.md), [configuration/deployment ADR](../architecture/v0.28.0-configuration-deployment-decoupling.md) and [lifecycle contract](../../contracts/v0.28.0/configuration-lifecycle.md). The three independent implementations share public contracts and release gates. Acceptance and publication are evidence-based and separately authorized.

## Read order

1. [`AGENTS.md`](../../AGENTS.md) — scope, current baseline and non-negotiable working rules.
2. [`invariants.md`](./invariants.md) — durable filesystem, mutation, protocol, Agent Bridge, platform and security contracts.
3. [`workflow.md`](./workflow.md) — change protocol, validation gates, website rules and release workflow.
4. The current ADR and lifecycle contract above.
5. The implementation, tests and release-facing docs for the subsystem being changed.

## Authority and source hierarchy

When sources appear to conflict, investigate the actual implementation and accepted evidence rather than guessing. For current behavior, prefer:

1. implementation + executable tests + current configuration/schema;
2. current `README.md`, release-facing docs and site content;
3. accepted subsystem/phase evidence, bound to its actual source/artifact SHA and scope;
4. targeted historical Git objects for the exact version and investigation.

The current accepted contract governs. A plan or green historical test cannot establish current artifact acceptance. Historical originals remain in Git, not duplicated in the active document tree.

## Deployment and historical records

Use the [Linux](../../linux/deployment/linux/README.md), [macOS](../../macos/deployment/macos/README.md) and [Windows](../../windows/deployment/windows/native-operations.md) runbooks for current operations. For operational guidance load only the matching [Skill](../../skills/README.md) and runbook section. Use the current release checklist for open gates. For past release landmarks use version tags or the [historical documentation snapshot](https://github.com/NTLx/ServerFS_MCP/tree/704a98722f66f7e1aa32be13d3cf632646534b27/docs).

## Keep this index small

New long-lived implementation rules belong in `invariants.md`. New recurring operational or release procedures belong in `workflow.md`. Maintain one concise active development plan and current release checklist/ledger. Extract durable decisions into the current architecture or invariants; archive completed plans, incident reports and intermediate inventories via Git. Avoid adding historical archives inside the checkout. Add material to the root `AGENTS.md` only when an agent must see it before deciding what deeper document to open.
