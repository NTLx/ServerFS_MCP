---
title: ServerFS MCP
description: Choose a minimal Core topology with optional ingress and host execution capabilities.
---

ServerFS MCP gives AI clients controlled access to explicitly configured local directories (workdirs). Read-only is the default; writes require explicit policy and revision checks. Optional capabilities add bounded binary transfer, deterministic Repo Ops and host Agent delegation without exposing a general shell.

Linux, macOS and Windows have independent implementations and installation artifacts with a common public MCP contract. Use matching source, verified artifacts and platform runbooks. Since v0.28.0, managed configuration separates installation from ordinary policy edits. Edit private TOML and restart the selected instance. v0.29.0 adds configuration preview, redacted diagnostics and the capability discovery Resource. Use the verified [v0.29.0 release](https://github.com/NTLx/ServerFS_MCP/releases/tag/v0.29.0); existing v0.28.0 instances require a verified forward-upgrade path for the exact topology. Cross-version downgrade is unsupported.

The v0.30.0 candidate adds `preview_edit_text_file` (bounded, revision-checked, no write or writer lease; apply with `edit_text_file` using the same expected revision) and optional `read_image` (validated original PNG via standard MCP ImageContent, subject to existing binary authorization and limits). Image rendering depends on the Host. See the [filesystem contract](https://github.com/NTLx/ServerFS_MCP/blob/integration/v0.30.0/contracts/v0.30.0/filesystem.md). The candidate is not a published release.

## Start here

1. Read [Architecture](./architecture/) to understand the independent Core, optional Connectors and optional Agent Bridge, including supported platform boundaries.
2. Follow [Getting Started](./getting-started/) for the smallest deployment on your host. Linux uses Docker Compose; [macOS](./macos-native/) and [Windows](./windows-native/) use their native deployment procedures.
3. Configure the exact workdirs, access policy and HTTP admission with [Configuration](./configuration/) and [Security](./security/). Choose Owned or Shared at initial provisioning if host execution is needed; verify Core access and each requested attachment.

## Choose only the components you need

<div class="sf-table-scroll" role="region" aria-label="Your requirement / Guide" tabindex="0">

| Your requirement | Guide |
| --- | --- |
| Direct remote or local HTTP, no Tunnel | [Getting Started](./getting-started/) |
| Public Cloudflare ingress | [Cloudflare Connector](./cloudflare-tunnel/) |
| OpenAI ingress | [Getting Started](./getting-started/) and [Tunnel Diagnostics](./tunnel-diagnostics/) |
| HTTP caller authentication | [API Key](./api-key/) or [OAuth](./oauth/) |
| Bounded whole-file transfer | [Binary Transfer](./binary-transfer/) |
| Deterministic Git and named repository actions | [Repo Ops](./repo-ops/) |
| Native or ACP Agent tasks | [Agent Bridge](./agent-bridge/) and [ACP](./acp/) |
| Optional advisory assistance | [Jev Advisors](./jev-advisors/) |

</div>

:::note[Component ownership]
Connectors do not own Core or Bridge lifecycle. Each signed Bridge attachment requires an explicit Core grant; shared Core does not manage the Bridge owner. Agent and Repo Ops are separate per-workdir opt-ins. Policy changes stay within the installed topology; attaching a missing Bridge or changing ingress requires a separate supported operation.
:::

## Capability surfaces (v0.30.0 candidate)

The tool set is determined by the enabled capabilities; ingress does not add filesystem or Agent authority.

<div class="sf-table-scroll" role="region" aria-label="Surface / Tools" tabindex="0">

| Surface | Tools |
| --- | ---: |
| Filesystem | 12 |
| Filesystem + binary | 15 |
| Filesystem + Repo Ops | 16 |
| Filesystem + binary + Repo Ops | 19 |
| Filesystem + Agent | 23 |
| Filesystem + binary + Agent | 26 |
| Filesystem + Agent + Repo Ops | 27 |
| All optional surfaces | 30 |

</div>

The Agent surface includes `list_agent_tasks`; successful discovery requires a supporting signed-v2 attachment and authorized alias. Registered tools do not imply every operation is available on every platform or protocol.

Committed partial results can be read by snapshot. Signed-v2 retry is restricted to the verified managed Codex configuration on Linux/macOS and requires advertised support; Windows signed retry and signed-v2 native continuation are unavailable. Provider-native reusable readonly consent is unavailable. See [Agent Bridge](./agent-bridge/).

## Operate and maintain

Use [Agent Skills](./agent-skills/) to guide version-matched installation, configuration, diagnosis, upgrade and component operations. See [Host Observability](./host-observability/) and [Restricted-network ARM64](./restricted-network-arm64/) for their specific deployment scenarios.  Exact-release and live acceptance are tracked separately in the [v0.29.0 release checklist](https://github.com/NTLx/ServerFS_MCP/blob/v0.29.0/docs/v0.29.0-release-checklist.md).
