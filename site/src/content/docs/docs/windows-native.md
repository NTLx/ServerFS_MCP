---
title: Windows Native
description: Deploy native stdio or independent named HTTP components on Windows 11.
---

ServerFS supports Windows 11 x64, local NTFS and the matching prebuilt Rust/ABI3 native wheel. Persistent components use current-user Task Scheduler and Job containment with windowless launchers. No WSL, VM, SCM service or elevation is required.

## Choose the right mode

<div class="sf-table-scroll" role="region" aria-label="Mode / Use when" tabindex="0">

| Mode | Use when |
| --- | --- |
| Local stdio | The MCP client is local and needs no persistent HTTP service |
| File-only Core | You need authenticated HTTP file access, without Agent prerequisites |
| Owned Bridge | A Core needs its own Agent or Repo Ops execution boundary |
| Shared Bridge | Multiple Cores explicitly share a Bridge; the initial helper accepts up to 16 Cores with separate grants |

</div>

All named HTTP Cores can use optional Cloudflare and OpenAI Connectors. The Core owns caller authentication. Agent and Repo Ops are separate workdir opt-ins; a Shared Core cannot manage its owner.

## Deploy

Use verified v0.29.0 artifacts and the [native runbook](https://github.com/NTLx/ServerFS_MCP/blob/v0.29.0/windows/deployment/windows/native-operations.md). Upgrade existing v0.28.0 instances only through a verified forward path for the exact topology.

1. From the `windows/` platform root, use an ordinary non-elevated PowerShell session, a trusted installed controller with matching Core/Native Wheels, and a trusted uv offline cache. Include the separate Bridge Wheel only if needed.
2. Install fresh private component runtimes with `install-v25-runtime.py`, then use `configure-v25-private.py` with exactly one of `--managed-file-only`, `--managed-owned`, or `--managed-shared` and the required topology inputs. The initial helper generates independent bearer credentials and applicable signed grants without starting any task.
3. Register and start required tasks with the component CLI (`python -I -B -m serverfs_mcp.windows_v25.cli`). Register all Shared Core tasks disabled before starting their owner. Start the Bridge before dependent Cores, then verify authenticated MCP before adding Connectors.
4. For public ingress, provision a separate Connector ID, trusted executables and private provider credentials. OpenAI requires static Core bearer admission and the matching bundled cloudflared.

:::note[Routine policy changes]
For later managed Core policy edits, follow [Configuration](../configuration/): locate the installed TOML using `serverfs instance config-path --instance <id>`, edit locally, then use `instance restart` and `instance status`. Owner-level changes are separate. Do not reinstall runtimes, repeat the initial helper, re-register tasks or edit derived grants to apply ordinary policy.
:::

The initial helpers support bearer authentication and explicit per-runtime/ACP `use_proxy=true` with an owner-private credentialless `--agent-proxy-env-file`; use the version-matched runbook. OAuth and other specialized configurations retain the advanced manual path. Do not mix the two configuration routes or bypass private ACL/reparse-point checks.

## Verify and operate

Check task registration and actual running state, anonymous denial, authorized MCP initialize, workdir access and any opted-in capabilities. Verify public reachability separately. Use exact component, instance and Connector IDs for start, stop, restart and uninstall.

Stop ingress before its Core; retire the Bridge only when all dependent Cores and active tasks are accounted for. Uninstall removes the verified task, not private data. Failed provisioning attempts retain evidence; do not rerun over partial state. Existing installations require an explicit migration and failure-recovery plan. v0.29.0 targets forward upgrades from v0.28.0 with verified evidence for the exact topology; cross-version downgrade is not supported. Ordinary descendant process trees are contained by native Job Objects without breakaway; deliberate retained-handle escapes and independent external daemons are out of scope.

Managed lifecycle, native provider and public ingress acceptance limits are recorded in the [v0.29.0 checklist](https://github.com/NTLx/ServerFS_MCP/blob/v0.29.0/docs/v0.29.0-release-checklist.md).
