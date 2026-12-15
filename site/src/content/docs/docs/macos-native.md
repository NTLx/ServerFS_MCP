---
title: macOS Native
description: Choose a native stdio or named HTTP deployment on Apple Silicon.
---

ServerFS runs on Apple Silicon, native arm64, macOS 27.x and local APFS, with the current user's filesystem permissions and macOS privacy controls. Persistent HTTP services use signed SMAppService / LaunchAgents. No Docker, Rosetta or root LaunchDaemon is required.

## Choose the right mode

<div class="sf-table-scroll" role="region" aria-label="Mode / Use when" tabindex="0">

| Mode | Use when |
| --- | --- |
| Local stdio | The MCP client is local and needs no persistent service |
| File-only Core | You need authenticated HTTP file access, without a Bridge |
| Owned Bridge | A Core needs its own Agent or Repo Ops execution boundary |
| Shared Bridge | Multiple Cores need an existing owner-managed v2 Bridge; each Core supports 1–16 owner-bound Agent workdirs, with Repo Ops disabled |

</div>

File-only and owned Cores support optional OpenAI and Cloudflare Connectors. Shared Cores have no Connector staging interface. Owned v1 retains private native socket and policy checks. Managed Owned staging requires an explicit v1 or signed v2 selection; do not switch an existing instance in place. Shared attachment uses individual signed v2 grants.

## Deploy

Use verified v0.30.0 artifacts and the [native runbook](https://github.com/NTLx/ServerFS_MCP/blob/v0.30.0/macos/deployment/macos/README.md). Upgrade existing v0.29.0 instances only through a verified forward path for the exact topology.

1. From the `macos/` platform root, prepare the version-matched Core (and optional Bridge) environments and build a signed template App in a fresh private location.
2. Prepare a private native TOML, a distinct loopback port and private HTTP admission input. The Host allowlist must exactly match the configured hostname followed by the loopback authority.
3. Use the named CLI (`python -m serverfs_mcp.darwin_instance_cli --instance <id>`). For file-only, use `stage --managed-policy`, then `serverfs instance restart --instance <id>`. For Owned, use `owned-stage --managed-owned --agent-protocol v1` or `v2` and the runbook's initial start procedure. For Shared, use the exact owner-issued binding and pinned runtime; managed staging and activation use `--managed-shared`. The fixed managed Shared Owner installer supports a fixed initial discovery/readiness scope, not general Agent submission; follow the runbook's explicit limits.
4. Approve the Login Item in System Settings if required. Verify the Core before starting optional Connectors.

:::note[Routine policy changes]
For later managed Core policy changes, follow [Configuration](../configuration/): locate the installed TOML using `serverfs instance config-path --instance <id>`, edit locally, then use `instance restart` and `instance status`. Owner-level changes are separate. Do not rerun staging, replace/re-sign the installed App or edit generated grants to apply ordinary policy.
:::

For same-provider additional Connector IDs, predeclare them at file-only/owned staging. OpenAI HTTP uses separate control-plane and static Core bearer files; Tunnel credentials never replace caller authentication.

## Verify and operate

Check anonymous denial, authenticated MCP initialization, safe workdir access and any explicitly enabled Agent/Repo Ops tools. A registered job does not prove public reachability. Operate each Connector by its exact identity; check that unrelated components remain running and reinitialize the session after restart.

Stop Connectors before stopping their Core or owned pair. Shared Core operations never manage the owner Bridge. The named staging commands create new instances; use an explicit migration and same-version recovery plan for existing deployments. Cross-version downgrade is not supported. Ordinary launchd process-group cleanup is not a general prior-provider-stop proof; unknown execution retains recovery guards. Release-level acceptance and limitations for the managed lifecycle are tracked in the [v0.30.0 checklist](https://github.com/NTLx/ServerFS_MCP/blob/v0.30.0/docs/v0.30.0-release-checklist.md).
