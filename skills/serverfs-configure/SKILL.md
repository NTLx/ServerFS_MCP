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

1. Verify that the v0.30.0 named Core is managed. Read `docs/managed-instance-operations.md`. For an installation at another version stop and use the version-matched upgrade Skill; do not edit legacy slot policy or silently migrate as part of an ordinary configuration change.
2. On the owning host run `serverfs instance config-path --instance <id>` to locate the authoritative editable policy. Retain the original privately and make the smallest guarded edit. Preserve unrelated read-only, hidden, deny and runtime policy. Do not edit derived grants, bindings, manifests or private deployment metadata.
3. Keep Repo Ops and Agent separate. Repo Ops needs authorized Bridge IPC, not Agent execution. If a Shared Core change affects owner-backed policy, stop for explicit owner authority; use the separate owner-level workflow only when authorized.
4. Optionally run `serverfs instance preview --instance <id>` first. It reports observed capability differences, revision agreement and restart impact; `not_checked` does not prove no change or no conflict. Preview does not acquire a writer lease and does not authorize restart. Apply ordinary managed policy with `serverfs instance restart --instance <id>`; optional `serverfs instance validate --instance <id>` is read-only and restart revalidates. Inspect `serverfs instance status --instance <id>` for actual applied state and relevant component readiness. A pending, invalid or failed change is not applied. Do not force restart after an interrupted Shared transaction.
5. Identity, endpoint/port, caller auth, Connector, installation and credential changes are separate operations. Do not reinstall, re-register, recreate unrelated services or clear task/lease state to apply ordinary policy.

## Platform branches

| Platform | Read only the applicable source | Key constraint |
| --- | --- | --- |
| Linux | `serverfs.toml.example`, `.env.example`, `deployment/linux/README.md` | Managed policy is TOML; `.env` selects deployment. Mount source/flag changes may recreate only the selected Core using the existing image. Existing v0.27.0 env slots are migration input only. |
| macOS | `serverfs.toml.example`, `deployment/macos/README.md` | Shared Core: 1–16 owner-bound Agent workdirs; no Shared Repo Ops. New Owned v2 supports per-alias Agent/Repo Ops grants; native staging is create-only. |
| Windows | `serverfs.toml.example`, `deployment/windows/native-operations.md` | Initial helper is create-only; shared grant policy must match owner; supports explicit named runtime/ACP proxy opt-in; use the matching runbook. |

Native TOML uses shared `[defaults]` for file/binary limits; it does not accept Linux-specific per-workdir slot controls. Use the platform parser and examples for supported fields.

## Authoritative sources

Use the [v0.30.0 tagged source](https://github.com/NTLx/ServerFS_MCP/tree/v0.30.0) and verified matching artifacts, not the evolving default branch. If the target release/tag or verified artifacts are absent, do not treat the candidate as stable or mutate an installed instance. This Skill covers v0.30.0 only. Verify the installed version before mutation; stop on a mismatch. Select `linux/`, `macos/` or `windows/` as the platform root. Paths to platform runbooks, examples and `agent_bridge/` below are relative to that platform root; common `docs/` and `site/` paths are repository-relative. Execute platform commands from the selected platform root.

Resolve source paths using the platform-root convention above, not relative to the Skill archive. Locate matching source and installed CLI/help; open relevant sections only. For unresolved policy semantics, read `site/src/content/docs/docs/configuration.md` and the single applicable capability topic. Avoid historical reports unless investigating a specific regression.

## Verification

When binary transfer is explicitly enabled, `read_image` is an additional PNG-only read surface. It does not enable writes or Agent execution. `preview_edit_text_file` checks writable authority, expected revision and edit eligibility but does not write or acquire a writer lease. It is distinct from local instance configuration preview. Verify actual advertised tools; never infer Host image rendering support.

Check actual effective policy, authenticated MCP/tools and requested operation; include relevant denied cases and unchanged unrelated components. Report evidence, not inferred acceptance.

## Success criteria

Requested policy verified; unrelated configuration and ownership unchanged.

## Failure handling

Stop at the first failed gate, preserve inputs/state, perform only authorized same-version recovery with fresh validated evidence. Do not retry a failed Shared transaction blindly or restore broader authority. Report failure, changes, remaining uncertainty and next bounded action.
