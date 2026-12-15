---
name: serverfs-install
description: Install a fresh ServerFS Core or explicitly new named instance; select the native or Docker path and verify the minimum requested capability.
---

# Install ServerFS

## When to use

New local stdio or persistent HTTP Core; optional separately authorized attachments.

## When NOT to use

Existing owner, migration, upgrade or uncertain installation. Use diagnose or upgrade first.

## Preflight

Identify platform, architecture, storage, actual version, target topology and authorization. Inventory existing IDs, workdir roots, occupied ports, private state and active work. Choose disjoint writable roots and private state. For persistent HTTP choose exact instance ID, Host admission and caller authentication; Connector credentials are not caller auth.

## Procedure

1. Resolve the applicable version-matched source and trusted artifacts. Verify integrity against trusted release evidence; do not install an unpublished candidate as stable.
2. Select local stdio (native, no persistent registration) or persistent HTTP (named Core). Linux uses Docker Compose for Core, native host Bridge if requested.
3. Prepare new private config with explicitly allowed workdirs, read-only by default. Start with file-only *policy* when that is the requested mode; if owned/shared is requested, choose its mode-specific initial procedure before creating installation identity and private state. For every fresh supported named topology, prefer the documented managed initial staging path; ordinary policy is editable after provisioning. Do not initialize a new instance through an older compatibility recipe.
4. Follow only the selected platform runbook. Verify Core independently, then the authorized Bridge attachment and/or Connector where applicable. Native registration and external ingress require explicit approval.
5. Never expand the installation just to demonstrate optional capabilities. For Repo Ops-only, do not start an Agent provider.

## Platform branches

| Platform | Read this runbook only | Gate |
| --- | --- | --- |
| Linux | `deployment/linux/README.md` | Docker, Compose v2.24+, explicit project/env/overlays; managed file-only uses `stage-file-only`; host Bridge is a user systemd service. |
| macOS | `deployment/macos/README.md` | Native arm64 Apple Silicon, macOS 27.x, APFS; signed SMAppService for persistent jobs. Shared: existing owner, 1–16 owner-bound Agent workdirs; no Shared Repo Ops or named Connector staging. Managed file-only uses `stage --managed-policy`; Managed Owned explicitly selects v1/v2 with `--managed-owned`. Managed Shared owner provisioning is limited to the fixed documented initial scope. |
| Windows | `deployment/windows/native-operations.md` | Windows 11 x64, NTFS; verified installed wheels, offline dependency cache, current-user Scheduler. Create-only helpers with explicit `--managed-file-only`, `--managed-owned` or `--managed-shared`; no WSL, VM or administrator ownership. |

## Authoritative sources

Use the [v0.30.0 tagged source](https://github.com/NTLx/ServerFS_MCP/tree/v0.30.0) and verified matching artifacts, not the evolving default branch. If the target release/tag or verified artifacts are absent, do not treat the candidate as stable or mutate an installed instance. This Skill covers v0.30.0 only. Verify the installed version before mutation; stop on a mismatch. Select `linux/`, `macos/` or `windows/` as the platform root. Paths to platform runbooks, examples and `agent_bridge/` below are relative to that platform root; common `docs/` and `site/` paths are repository-relative. Execute platform commands from the selected platform root.

Source paths refer to the matching checkout, not files packaged in this Skill. Use the selected runbook and `serverfs.toml.example` for authoritative policy; Linux `.env.example` supplies deployment selection. Do not substitute a legacy example for managed configuration. Consult installed CLI help when uncertain. Without matching source or verified ownership, give non-mutating guidance only.

## Safety / stop conditions

Stop on conflicting identities, unsupported version/platform, unsafe active work, absent authorization or failed validation. Never overwrite a default owner, expose credentials/private state, bypass grants/ACLs or clear locks. A Shared Core cannot provision or manage its owner; same UID/SID is not authorization.

## Verification

Check exact version, readiness and effective workdir policy. Verify MCP initialize/tools/list and safe read; use the read-only `serverfs://capabilities` resource when supported by the Host, with existing discovery tools as fallback; for HTTP test caller denial, and for read-only test denied mutation in a disposable approved target. Verify optional attachment/remote MCP independently only if requested; registration is not live readiness. Check unrelated components remain unchanged.

## Success criteria

Requested mode and capabilities verified, no unintended exposure or new component, existing owners unaffected.

## Failure handling

Stop at first failing gate. Preserve partial state and inputs; native create-only attempt markers may prohibit retry. Use only documented authorized recovery, not forced deletion/re-ACL. Report failed check, changes, uncertainty and next bounded action.
