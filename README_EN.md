# ServerFS MCP

**English** · [简体中文](README.md)

[![Release](https://img.shields.io/github/v/release/NTLx/ServerFS_MCP)](https://github.com/NTLx/ServerFS_MCP/releases/latest)

- [Website](https://ntlx.github.io/ServerFS_MCP/)
- [Documentation](https://ntlx.github.io/ServerFS_MCP/docs/)
- [Releases](https://github.com/NTLx/ServerFS_MCP/releases)

**ServerFS MCP v0.30.0 — development candidate**

Linux, macOS and Windows have independent Core, Agent Bridge, build, test and deployment implementations with a common public MCP contract. Scoped task discovery, committed partial-result snapshots and restricted signed-v2 idempotent retry are available within their documented authorization boundaries. See the [release notes](docs/releases/v0.30.0.md) and [release checklist](docs/v0.30.0-release-checklist.md).

ServerFS MCP is a cross-platform, self-hosted MCP filesystem service. It exposes explicitly configured local directories (workdirs) to AI clients, with read-only defaults and revision-guarded writes. Optional binary transfer, deterministic repository operations (Repo Ops) and host Agent delegation extend its capabilities. There is no shell or general command-execution interface.

## Compose only what you need

```text
MCP client ── direct HTTP / optional Tunnel Connector ── MCP Core ── workdirs
                                                           │
                                                    optional Agent Bridge
                                                           │
                                                    host Agents / Repo Ops
```

- **MCP Core** owns MCP sessions, HTTP caller admission, workdir policy and file operations. Local native stdio does not require a persistent HTTP service.
- **Connector** is an optional OpenAI or Cloudflare Tunnel ingress with its own ingress credentials and lifecycle. Direct HTTP is not a Connector.
- **Agent Bridge** is an optional host execution boundary. Agent delegation and Repo Ops require separate per-workdir authorization; installing a Bridge does not enable them automatically.

Persistent deployments can contain multiple named Cores (`instance_id`), their ingress components (distinguished by `connector_id` where supported) and independent Bridge owners (`bridge_id`). Each Core has a Bridge mode:

| Mode | Why choose it |
| --- | --- |
| disabled | File capabilities only, without a Bridge or provider credentials |
| owned | Dedicated Bridge with isolated task state and runtime |
| shared | Explicit attachment to an existing independently managed Bridge on the same host |

A Shared Core does not own the Bridge lifecycle or gain extra authority from a shared user or IPC endpoint. Independent Bridges must not claim overlapping writable roots. Independent component lifecycles still have dependencies: start and retire components according to platform readiness, active-task and stop-safety checks.

## Configure an existing managed instance

Since v0.28.0, installation, administrator policy and runtime state are separate. v0.29.0 adds read-only configuration preview and redacted diagnostics to the existing local management interface. On the owning host, locate the private policy, edit it locally, and apply it without reinstalling the service. Replace the example ID `blue` with the actual managed Core ID:

```sh
serverfs instance config-path --instance <id>
serverfs instance restart --instance <id>
serverfs instance status --instance <id>
```

Optional `serverfs instance preview --instance <id>` reports configuration impact and evidence limits; `validate` is a deeper read-only preflight. Restart always validates. Linux mount changes may recreate only the selected Core container using its existing image. Shared owner changes require separately authorized owner-level coordination. Installation, identity, HTTP admission, credential rotation and legacy migration remain distinct operations. See [Managed instance operations](docs/managed-instance-operations.md).

## Choose a platform

| Platform | Deployment | Guide |
| --- | --- | --- |
| Linux | Docker Compose for named Cores and optional Connectors; direct HTTP or internal networking; optional host user systemd Bridge | [Linux deployment](linux/deployment/linux/README.md) |
| macOS | Apple Silicon, native arm64, macOS 27, APFS; signed SMAppService / LaunchAgents and authenticated Unix IPC | [macOS deployment](macos/deployment/macos/README.md) |
| Windows | Windows 11 x64, local NTFS, matching Native Wheel; current-user Task Scheduler, Job Objects and Named Pipe, without WSL/VM | [Windows deployment](windows/deployment/windows/native-operations.md) |

The public MCP contract and security outcomes are shared, not necessarily the internal implementation. Follow the platform guides for actual component combinations, named Connector support, installation and upgrade limits. No central service manager is introduced.

## Capabilities and security

The v0.30.0 candidate adds `preview_edit_text_file` (bounded, revision-checked, no write or writer lease; apply with `edit_text_file` using the same expected revision) and optional `read_image` (validated original PNG via standard MCP ImageContent, subject to existing binary authorization and limits). Image rendering depends on the Host. See the [filesystem contract](https://github.com/NTLx/ServerFS_MCP/blob/integration/v0.30.0/contracts/v0.30.0/filesystem.md). The candidate is not a published release.

The filesystem surface has 12 tools. Binary transfer adds 3, Agent delegation adds 11, including `list_agent_tasks` (usable on supporting signed-v2 attachments), and Repo Ops adds 4. Capabilities are independently enabled; the full registered surface has 30 tools. Actual operations depend on attachment protocol, grants and runtime support. Repo Ops does not launch an Agent. Agent delegation uses host-native Codex, Claude, Qoder or explicit ACP profiles; Jev is advisory only.

Signed-v2 retry is available only when the current attachment/runtime advertises `signed_v2_idempotency=true` (accepted scope: managed Codex on Linux/macOS; unavailable on Windows). Signed-v2 native continuation is unavailable. Committed partial results can be read by snapshot; a partial is not task success or recovery of uncommitted output. Provider-native reusable readonly consent is unavailable; prefer policy-checked structured reads. Apps/Elicitation are default-off and not supported Host features; Events, Tasks and Subscriptions are unadvertised.

Workdir containment, deny/reserved-path policy, revision checks and write authorization do not expand with ingress choice. Configure exact HTTP Host/Origin admission; public ingress requires caller authentication. Tunnel credentials are separate from HTTP caller credentials. Bridge attachment requires explicit per-Core authorization rather than trusting a shared UID/SID.

Hosts supporting MCP Resources can read `serverfs://capabilities` for a compact summary of the current instance's configured capabilities. It is not live Bridge or provider health evidence; fall back to existing discovery tools on other Hosts. Operators can run `serverfs instance support-bundle --instance <id>` for a redacted JSON diagnostic report. Unknown, unchecked and partial evidence do not establish health.

## Development checkout

The independent source and build/test directory is [Linux](linux/), [macOS](macos/) or
[Windows](windows/). Common public contracts and distribution tooling remain at repository
level. Follow [AGENTS.md](AGENTS.md) and the [maintainer workflow](docs/maintainers/workflow.md)
for development and validation.

## Get started

Choose the intended installation topology first. A minimal file-only Core is sufficient for file access; if you need Agent or Repo Ops, provision an Owned or Shared attachment through the matching runbook. Verify Core access and each selected component in its required dependency order. Later policy edits can change capabilities within the installed, authorized topology; adding a missing Bridge or Connector is a separate management operation.

- [Architecture and deployment choices](https://ntlx.github.io/ServerFS_MCP/docs/architecture/) · [Getting Started](https://ntlx.github.io/ServerFS_MCP/docs/getting-started/)
- [HTTP API Key](docs/api-key.md) · [OAuth](docs/oauth.md) · [Cloudflare Connector](docs/cloudflare-tunnel.md)
- [Agent Bridge](https://ntlx.github.io/ServerFS_MCP/docs/agent-bridge/) · [Agent Skills](skills/README.md) (seven Skills and a skills-only Plugin)
- [Repository documentation index](docs/README.md) · [Maintainer guide](docs/maintainers/README.md)

Use verified v0.30.0 release artifacts; until published, do not treat the candidate as stable. Forward upgrade targets v0.29.0 installations only, and requires a documented, verified path for the exact topology; cross-version downgrade is unsupported. Preserve private state and safety guards on failure, rather than restoring broader authority. Verify actual public ingress separately during each instance migration.
