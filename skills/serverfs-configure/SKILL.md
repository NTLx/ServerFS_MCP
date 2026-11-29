---
name: serverfs-configure
description: Inspect and change an existing Core's workdir policy, limits, binary transfer, Repo Ops or Agent opt-in; preserve unrelated permissions and verify effective configuration.
---

# Configure ServerFS

## When to use

Change a selected Core's workdir policy.

## When NOT to use

Install/migrate, change HTTP credentials, manage Connectors or provision Bridge grants. Use the corresponding Skill.

## Preflight

Identify platform, installed version, Core ID, active config and requested policy. Confirm authority, current dependencies and active work. Stop if uncertain. Do not overwrite live config with a template.

## Safety / stop conditions

Do not widen permissions without authorization, reveal credentials, expose private state, bypass grants/leases, or operate another component. Stop on unsupported mode, config conflict, active unsafe work or failed validation.

## Procedure

1. Inspect relevant existing entries and inherited defaults; retain the original configuration privately.
2. Make the smallest guarded edit. Preserve unrelated read-only, hidden, deny and runtime policy.
3. Keep Repo Ops and Agent separate. Repo Ops needs authorized Bridge IPC, not Agent execution. A Shared Core cannot modify owner grants.
4. Validate the actual deployment selection before applying. Staged native configurations may be pinned; do not edit private manifests to bypass create-only or integrity guards. Coordinate required grant changes with the owner.
5. Apply only the authorized component change. Verify before expanding scope.

## Platform branches

| Platform | Read only the applicable source | Key constraint |
| --- | --- | --- |
| Linux | `.env.example`, `deployment/linux/README.md` | Slot overrides; supports 1–16 explicitly granted Agent/Repo Ops slots. |
| macOS | `serverfs.toml.example`, `deployment/macos/README.md` | Shared Core: 1–16 owner-bound Agent workdirs; no Shared Repo Ops. New Owned v2 supports per-alias Agent/Repo Ops grants; native staging is create-only. |
| Windows | `serverfs.toml.example`, `deployment/windows/native-operations.md` | Initial helper is create-only; shared grant policy must match owner; supports explicit named runtime/ACP proxy opt-in; use the matching runbook. |

Native TOML uses shared `[defaults]` for file/binary limits; it does not accept Linux slot overrides.

## Authoritative sources

Use the [v0.27.0 tagged source](https://github.com/NTLx/ServerFS_MCP/tree/v0.27.0) and verified matching artifacts, not the evolving default branch. This Skill covers v0.27.0 only. Verify the installed version before mutation; stop on a mismatch. Select `linux/`, `macos/` or `windows/` as the platform root. Paths to platform runbooks, examples and `agent_bridge/` below are relative to that platform root; common `docs/` and `site/` paths are repository-relative. Execute platform commands from the selected platform root.

Resolve source paths using the platform-root convention above, not relative to the Skill archive. Locate matching source and installed CLI/help; open relevant sections only. For unresolved policy semantics, read `site/src/content/docs/docs/configuration.md` and the single applicable capability topic. Avoid historical reports unless investigating a specific regression.

## Verification

Check actual effective policy, authenticated MCP/tools and requested operation; include relevant denied cases and unchanged unrelated components. Report evidence, not inferred acceptance.

## Success criteria

Requested policy verified; unrelated configuration and ownership unchanged.

## Failure handling

Stop at the first failed gate, preserve inputs/state, perform only authorized scoped rollback. Report failure, changes, remaining uncertainty and next bounded action.
