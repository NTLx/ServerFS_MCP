---
name: serverfs-upgrade
description: Upgrade an existing v0.27.0 component to v0.28.0 through a supported forward migration; preserve identity, private state and fail-closed recovery.
---

# Upgrade ServerFS

## When to use

Authorized version change with known owner, dependency compatibility and recovery plan.

## When NOT to use

Ordinary managed policy edits/restart, unclear owner, automatic migration of legacy installation, credential rotation or owner upgrade through Shared Core.

## Preflight

Record exact platform, IDs, current/target versions, installed artifact identities, active policy, grants, dependent components, tasks/leases and state schema. Verify trusted version-matched artifacts and whether the target is published. Identify the documented forward migration for that exact topology and a verified same-version recovery boundary before stopping anything. Fresh v0.28.0 installation and upgrade from v0.27.0 are supported; other version paths and cross-version downgrade are out of scope.

## Platform branches

Read only the matching packaged reference: [Linux](references/linux.md), [macOS](references/macos.md), [Windows](references/windows.md). Linux Bridge has explicit release selection; macOS and Windows have platform-specific migration paths. Initial provisioning/staging remains create-only, not an upgrade command.

## Authoritative sources

Use the [v0.28.0 tagged source](https://github.com/NTLx/ServerFS_MCP/tree/v0.28.0) and verified matching artifacts, not the evolving default branch. This Skill targets v0.28.0. If the installed version is v0.27.0, follow the documented forward migration. Stop on other versions or an unsupported topology; do not apply v0.28.0 commands to an older instance unless the migration procedure explicitly requires it. Select `linux/`, `macos/` or `windows/` as the platform root. Paths to platform runbooks, examples and `agent_bridge/` below are relative to that platform root; common `docs/` and `site/` paths are repository-relative. Execute platform commands from the selected platform root.

Resolve source paths using the platform-root convention above; packaged reference links are relative to this Skill. Use v0.28.0 release metadata, the selected platform runbook and installed CLI help. Treat the immediate predecessor as migration input, not as current operating instructions. Stop at a migration plan if compatibility, ownership or supported lifecycle is not established.

## Procedure

1. Preserve existing artifact/config/state and authorized recovery plan privately; do not copy active database state as if it were consistent.
2. Stage and verify target artifacts without replacing current releases. Determine documented compatibility; mixed Core/Bridge versions are not assumed.
3. If a supported scoped version switch exists, quiesce dependent operations, honor stop guards, and switch only the requested component. Otherwise use an explicitly documented, authorized migration with verified cutover and preserved supported identity, credentials, policy and durable state; do not force create-only helpers. If the topology has no proven migration path, stop at a plan rather than inventing an in-place update.
4. Establish fresh authenticated MCP and signed IPC/provider readiness as applicable. Verify denied cases and unaffected component identity/state.
5. If activation fails, keep the affected boundary fail-closed, preserve state and evidence, and use only a documented, verified same-version recovery path. Never select an older executable against state already written by v0.28.0.

## Safety / stop conditions

No implicit upgrade of shared owner, unrelated services or default installation. Stop on active unsafe tasks, unproven compatibility, failed stop guard or validation. No secret logs, ACL widening, grant bypass, forced state deletion or unreviewed database downgrade.

## Verification

Record actual source/version, component readiness, effective policy, authenticated operation and relevant negative case. Check external ingress/SSE separately if affected; old session replay is not guaranteed.

## Success criteria

Requested version/capability proven and recovery path retained; unrelated components unaffected. A proposed migration is not a completed upgrade.

## Failure handling

Stop, preserve original and failed artifacts/state, perform only authorized and verified same-version recovery. Otherwise stop and escalate. Report exact gate, current service state, remaining uncertainty and next bounded action.
