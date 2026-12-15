---
title: Getting Started
description: Deploy and verify a minimal Core, then attach optional components.
---

## 1. Choose a deployment

<figure class="sf-plate">
  <a href="/ServerFS_MCP/figures/docs/getting-started-en.svg"><img src="/ServerFS_MCP/figures/docs/getting-started-en.svg" alt="Choose topology, prepare prerequisites, stage and activate, and verify MCP." /></a>
  <figcaption>Illustrative sequence; use the selected platform runbook.</figcaption>
</figure>

Read [Architecture](../architecture/) first. For local MCP clients, native stdio on macOS or Windows does not require a persistent HTTP service. For persistent remote MCP, choose the smallest topology that meets your needs. This page demonstrates file-only HTTP. If host execution is needed, choose Owned or Shared during initial provisioning using the platform runbook; a managed file-only instance does not become Bridge-enabled through a policy edit.

<div class="sf-table-scroll" role="region" aria-label="Platform / Start here" tabindex="0">

| Platform | Start here |
| --- | --- |
| Linux amd64 / arm64 | Docker Compose; the direct HTTP example below |
| Apple Silicon macOS 27, APFS | [File-only HTTP runbook](https://github.com/NTLx/ServerFS_MCP/blob/v0.29.0/macos/deployment/macos/README.md#3-stage-and-start-a-file-only-core) · [native overview](../macos-native/) · local stdio |
| Windows 11 x64, NTFS | [File-only HTTP runbook](https://github.com/NTLx/ServerFS_MCP/blob/v0.29.0/windows/deployment/windows/native-operations.md#3-install-and-configure-a-file-only-http-core) · [native overview](../windows-native/) · local stdio |

</div>

The current stable release remains v0.29.0. The unpublished v0.30.0 candidate is not for production installation and targets forward upgrades from v0.29.0. Use verified v0.29.0 artifacts and matching source. For new instances prefer the supported managed path. Upgrade an existing v0.28.0 installation only through a verified forward path for its topology; never reinstall to apply ordinary policy.

## 2. Linux: managed file-only HTTP Core

Install Docker and Compose v2.24+. For a fresh instance, prepare a verified local Core image, a matching host CLI, an unused loopback port, and a private mode-0600 TOML in an owner-private mode-0700 directory. The workdir must exist and must not overlap private service roots. Example policy:

```toml title="TOML example"
[[workdirs]]
alias = "docs"
path = "/srv/serverfs-blue/docs"
read_only = true
```

```bash title="Bash example"
# Use the verified local release image; inspect does not pull it.
IMAGE_REF=ghcr.io/ntlx/serverfs_mcp:0.29.0
IMAGE_ID=$(docker image inspect --format '{{.Id}}' "$IMAGE_REF")
serverfs stage-file-only --instance blue --config /absolute/private/serverfs.toml --image-id "${IMAGE_ID:?Verified local image ID required}" --http-port 18080
serverfs instance restart --instance blue
serverfs instance status --instance blue
serverfs instance config-path --instance blue
```

Staging does not pull/build the image or start services. It creates private installation state and a unique bearer credential in the private `.env`; read it locally for client configuration, never print it in logs. For later policy changes, edit the installed TOML returned by `config-path`, then restart the same instance. This is not a legacy migration command. Follow the [v0.29.0 Linux runbook](https://github.com/NTLx/ServerFS_MCP/blob/v0.29.0/linux/deployment/linux/README.md) for Owned/Shared provisioning and supported ingress.

For specialized overlay-based deployments (internal-only, OAuth, additional ingress or file ingress), follow the explicit Compose procedure in the current Linux runbook. Do not combine non-managed env-slot configuration with managed TOML.

## 3. Connect and verify

Configure your MCP client for Streamable HTTP at `http://127.0.0.1:18080/mcp`, with the configured bearer credential in the client's private authorization-header field. Client and Core must be on the same host for this loopback URL unless you explicitly configure another access path.

:::note[Acceptance criteria]
A running container or TCP healthcheck is not enough. Confirm initialize and tools/list, list_workdirs, a safe read of the selected directory, rejected writes to the read-only workdir, and denied requests with absent/wrong credentials. With all optional capabilities disabled, the stable v0.29.0 surface has 11 tools; the v0.30.0 candidate has 12, adding `preview_edit_text_file`.
:::

Where the MCP host supports resources, read `serverfs://capabilities` for a compact, redacted summary of effective configured workdir and optional capabilities. `availability: not_checked` is deliberately not a health assertion: this resource does not contact the Bridge or providers. Use `list_agent_runtimes` for live runtime discovery when Agent tools are registered; `list_workdirs` remains the canonical workdir inventory.

## 4. macOS and Windows: native stdio or managed HTTP

For a local MCP client, macOS and Windows can run the Core directly over stdio. Start from the [Reader template](../configuration/), replace its example with a native absolute path, and configure the client to launch the matching installed ServerFS Python environment with:

```text
serverfs serve --config <absolute-private-config-path>
```

This path does not register a persistent service and does not need an HTTP endpoint or bearer header. Keep the TOML private and begin with one existing workdir whose `read_only` setting is `true`.

For a persistent HTTP service, use the platform's managed File-only procedure linked in the table. It provisions a named Core and its private authentication input; follow the runbook to supply or retrieve the bearer credential locally. Verify anonymous denial, authenticated `initialize`, `tools/list`, `list_workdirs`, a safe read and rejected writes. Do not translate the Linux Docker commands to macOS or Windows.

## 5. Choose optional capabilities and ingress

- Direct remote HTTP: configure the exact Host/Origin admission and an independently administered HTTPS reverse proxy; public access needs caller authentication. The [API Key](../api-key/) and [OAuth](../oauth/) guides explain the available modes.
- Tunnel-only or internal-only: use the corresponding explicit Compose topology in the Linux runbook. Add [Cloudflare](../cloudflare-tunnel/) or OpenAI using the provider-specific overlay/profile and separate credentials; neither provider is required for direct HTTP.
- Agent delegation or deterministic [Repo Ops](../repo-ops/): choose the platform's supported [host Bridge](../agent-bridge/) installation topology, with the exact Core identity and allowed workdir/method scope. Adding a missing Bridge to an installed file-only instance requires a separate supported installation or migration, not the ordinary policy restart. Do not start a provider runtime just to enable Repo Ops.
- [Binary transfer](../binary-transfer/): enable the capability explicitly; optional file ingress is a separate sidecar path.

For v0.29.0 installation, explicit Compose and forward-upgrade boundaries, see the [Linux runbook](https://github.com/NTLx/ServerFS_MCP/blob/v0.29.0/linux/deployment/linux/README.md). Cross-version downgrade is unsupported; keep failed state and authorization fences intact. If operating another platform, use its native runbook rather than translating these Docker commands.
