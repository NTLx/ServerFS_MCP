---
title: Configuration
description: Configure a Core, its workdirs and optional capabilities.
---

Each Core has its own configuration. For managed named instances, edit the private administrator TOML and restart the selected instance. Installation identity, HTTP admission and Connector credentials remain separate. Existing v0.29.0 instances use their version-matched management commands; upgrading to v0.30.0 requires an explicit, verified path for the exact topology.

## 1. Choose the configuration format

<div class="sf-table-scroll" role="region" aria-label="Platform / Managed Core policy / Persistent HTTP and components" tabindex="0">

| Platform | Managed Core policy | Persistent HTTP and components |
| --- | --- | --- |
| Linux | Private TOML; up to 16 workdirs | Named Compose project, deployment-only env, exposure and Bridge overlays; optional Connector profiles |
| macOS / Windows | Native TOML; up to 64 workdirs | Private HTTP admission inputs, named service manifests and separate Bridge/Connector configuration |

</div>

Use the v0.30.0 platform-local templates: [Linux TOML](https://github.com/NTLx/ServerFS_MCP/blob/v0.30.0/linux/serverfs.toml.example), [Linux deployment env](https://github.com/NTLx/ServerFS_MCP/blob/v0.30.0/linux/.env.example), [macOS TOML](https://github.com/NTLx/ServerFS_MCP/blob/v0.30.0/macos/serverfs.toml.example) and [Windows TOML](https://github.com/NTLx/ServerFS_MCP/blob/v0.30.0/windows/serverfs.toml.example). Replace active example paths and keep private inputs outside every exposed workdir. Do not combine legacy Linux env-slot policy with managed TOML.

## 2. Define the smallest necessary workdir

Managed TOML (Linux example; substitute an existing absolute path on the owning platform):

```toml title="TOML example"
[[workdirs]]
alias = "docs"
path = "/srv/serverfs-example/docs"
read_only = true
```

Aliases are unique, begin with a letter and contain up to 32 letters, digits, underscores or hyphens. Paths must be existing authorized directories, without redirected components or parent traversal. Do not expose private service roots, credentials or an entire home directory. A writable workdir requires explicit policy and OS write permission. On Linux, read-only also controls the bind mount.

### Four starting templates

Choose one policy shape and replace the example alias/path. These are TOML snippets, not runtime profiles or installation commands.

- **Reader** — `read_only = true`; Agent and Repo Ops disabled; no Bridge required.
- **Editor** — `read_only = false`; Agent and Repo Ops disabled; no Bridge required.
- **Repository** — writable Workdir with `repo_ops_enabled = true`; requires an authorized Bridge but no Agent runtime.
- **Agent Workspace** — writable Workdir with `agent_mode = "workspace-write"` and an explicit runtime allowlist; requires an authorized Bridge and a separately installed/authenticated provider.

**Reader**
```toml title="Reader template"
[[workdirs]]
alias = "docs"
path = "/absolute/existing/path"
read_only = true
```

**Editor**
```toml title="Editor template"
[[workdirs]]
alias = "workspace"
path = "/absolute/existing/path"
read_only = false
```

**Repository**
```toml title="Repository template"
[[workdirs]]
alias = "repo"
path = "/absolute/existing/repository"
read_only = false
repo_ops_enabled = true
```

**Agent Workspace** (Codex example; use only a runtime installed and authenticated on the host)
```toml title="Agent Workspace template"
[agent]
enabled = true

[agent.codex]
enabled = true
codex_bin = "codex"
use_proxy = false

[[workdirs]]
alias = "workspace"
path = "/absolute/existing/workspace"
read_only = false
agent_mode = "workspace-write"
agent_runtimes = ["codex"]
```

Repo Ops inspection can be enabled without an Agent runtime. Named `run_repo_action` actions require an explicit `repo_actions` allowlist; do not add commands merely to make the profile look complete. A read-only Repository workdir can be inspected but cannot commit or push. Agent `workspace-write` requires both `read_only = false` and an exact runtime allowlist.

The snippets express Core policy only. Linux still requires its separate Compose/host-Bridge deployment and attachment configuration; macOS and Windows require their native provisioning path. A TOML edit never installs a Bridge, grants an attachment, creates provider credentials or authorizes a Shared Owner change. Check the platform support matrix before combining Shared, Agent and Repo Ops.

## 3. Understand policy inheritance

<div class="sf-table-scroll" role="region" aria-label="Setting / Linux managed TOML / macOS / Windows TOML" tabindex="0">

| Setting | Linux managed TOML | macOS / Windows TOML |
| --- | --- | --- |
| Hidden files, read/write limits, binary transfer | `[defaults]` and per-workdir overrides | Shared `[defaults]` for all workdirs |
| Extra deny globs / built-in deny override | Supported; extra globs are additive | Built-in deny retained; these override keys are not accepted |
| Read-only, Agent mode/runtimes, Repo Ops | Per `[[workdirs]]` | Per `[[workdirs]]` |

</div>

Omitted Linux overrides inherit defaults. Extra deny rules never replace the global floor. Keep built-in deny enabled, and opt into Agent or Repo Ops only on intended workdirs. Native TOML rejects unknown keys; do not copy Linux-specific fields into it.

Default limits include 512 KiB / 500 lines per text-read page, 1 MiB per text mutation and 8 MiB per whole-file binary transfer. The Linux binary limit is a default; an explicit managed workdir override replaces it for direct transfer. File ingress additionally enforces its global ceiling. See [Binary Transfer](../binary-transfer/).

## 4. Configure HTTP admission separately

For Linux, choose internal-only HTTP or direct publication using the [Linux runbook](https://github.com/NTLx/ServerFS_MCP/blob/v0.30.0/linux/deployment/linux/README.md). The Core listener is independent of the published host port. Empty Linux Host policy derives `serverfs-mcp:<HTTP_PORT>`; admit only the actual authorities needed. Empty Origin policy rejects nonempty Origin. Preserve DNS-rebinding protection and use HTTPS for public access.

Named native HTTP admission requires an exact configured hostname and loopback authority; follow the [macOS](../macos-native/) or [Windows](../windows-native/) runbook rather than the Linux env template.

Choose one caller authentication mode:

- [Static API Key](../api-key/): prefer the Authorization header. Query credentials can leak through URL logs.
- [OAuth](../oauth/): use an independently configured authorization service and private introspection.

Explicit Compose Linux defaults both off; the managed direct-HTTP stage generates a unique private bearer key. Do not publish an unauthenticated Core. Native HTTP requires one mode. Local stdio does not use HTTP authentication. Connector credentials are separate; the named OpenAI HTTP Connector requires static bearer admission.

### Optional Tailscale Serve / Funnel

ServerFS does not manage Tailscale or create Tailscale mappings. You can place an **externally managed** Tailscale Serve reverse proxy in front of an existing direct-HTTP Core, using its loopback listener as the backend. Keep the Core's normal Host/Origin checks, DNS-rebinding protection and caller authentication enabled.

- **Serve** exposes the HTTPS endpoint to devices that can reach the same tailnet. It does not make a private tailnet endpoint reachable from a cloud-hosted MCP client that is not on that tailnet.
- **Funnel** makes the selected endpoint publicly reachable. Treat it as public Internet exposure: use a strong ServerFS API Key or OAuth configuration, admit only the exact public Host and required Origin values, and obtain explicit authorization before enabling it.
- Configure the Host allowlist for the authority that the Core actually receives through the proxy; configure Origin separately for browser-based callers. Verify both with an authenticated request through the real Tailscale endpoint. Do not assume tailnet membership replaces ServerFS authentication or that a running Serve process proves MCP ingress is healthy.
- Tailscale terminates external HTTPS; keep the backend bound to loopback where possible. Do not broaden the Core listener to a LAN/public interface merely to make the proxy work.
- Manage mappings outside ServerFS. Inspect existing Serve/Funnel status before changing them, remove only the mapping owned by this ServerFS endpoint, and avoid global reset operations that could disrupt other applications.

This is deployment guidance only. ServerFS does not install a Tailscale dependency, change firewall rules, provision Serve/Funnel, or claim live endpoint validation. For public Funnel exposure, separately verify authentication, Host/Origin admission and teardown before use.

## 5. Enable capabilities only when needed

<div class="sf-table-scroll" role="region" aria-label="Capability / Policy and prerequisite" tabindex="0">

| Capability | Policy and prerequisite |
| --- | --- |
| [Binary transfer](../binary-transfer/) | Explicit enablement; writable workdir for upload; independent file-ingress configuration if needed |
| [Repo Ops](../repo-ops/) | Per-workdir opt-in, authorized host Bridge; no Agent runtime needed |
| [Agent delegation](../agent-bridge/) / [ACP](../acp/) | Authorized Bridge and configured runtime allowlist; runtime execution requires workspace-write and a writable workdir |
| [Jev](../jev-advisors/) | Optional Bridge-side advice, never authorization |

</div>

Linux supports 1–16 explicitly granted Agent and/or Repo Ops slots. macOS Shared supports 1–16 owner-bound Agent workdirs. macOS Shared Core does not support Repo Ops; new Owned Cores may explicitly select signed v2 for per-alias Agent/Repo Ops grants. Windows initial shared provisioning requires exact policy subsets and individual grants. Use the platform runbooks; a capability switch is not a substitute for a valid binding.

Keep provider executables and credentials on the host. Configure each component's outbound proxy independently. Linux managed Owned policy derives from the Core TOML; independent Shared Owner has its own administrator policy. Generated private Bridge JSON is not an editable policy source; Agent proxy endpoints must be credentialless. Windows named provisioning accepts per-runtime/ACP `use_proxy=true` with a protected credentialless `--agent-proxy-env-file`. Do not assume changing a Core env changes the owner.

## 6. Apply and verify managed policy

<figure class="sf-plate">
  <a href="/ServerFS_MCP/figures/docs/configuration-en.svg"><img src="/ServerFS_MCP/figures/docs/configuration-en.svg" alt="Locate authoritative TOML, edit locally, optionally validate, restart exact instance and inspect effective policy." /></a>
  <figcaption>Ordinary Core policy only. Owner-level changes and installation identity are separate.</figcaption>
</figure>

On the owning host, identify the exact managed Core, then locate the authoritative configuration (replace `blue` with the actual instance ID):

```sh title="Shell example"
serverfs instance config-path --instance blue
```

Edit the private TOML with a local editor. Run the read-only `preview` first to compare configured and effective state, see whether a restart is required, and (on Linux) whether the Core container must be created or recreated. It does not write files or restart services. When the authenticated running Core and its policy are verified, preview compares the live capabilities resource with the proposed policy without storing a second policy snapshot. This is a capability diff, not a complete lifecycle prediction. Owner policy changes receive an observation-only durable task blocker check where supported; writer leases are not acquired and independent Connector health remains unverified. Optional validate performs a deeper read-only preflight without reserving the configuration; restart always validates again.

```sh title="Shell example"
serverfs instance preview --instance blue
serverfs instance validate --instance blue
serverfs instance restart --instance blue
serverfs instance status --instance blue
```

The redacted Core-scoped report can be shared when troubleshooting:

```sh title="Shell example"
serverfs instance support-bundle --instance blue
```

It writes JSON to stdout (redirect it only to an access-restricted local file). It omits raw logs, file contents, credentials, task IDs, prompts and results. The top-level `agent_tasks` object contains aggregate counts from signed, read-only `task.list` calls for Agent-enabled aliases: active, queued, starting, running, approval/question waits and pending interactions. `known`, `truncated`, `not_verified` and `not_applicable` distinguish complete, partial and unavailable observations; these are point-in-time counts, not a quiescence proof. Native observations include bounded local Bridge admission/process state, a bounded signed local `bridge.ping` result for all aliases of the verified applied attachment, and Connector process state when available. `bridge.availability` distinguishes `ready`, `unavailable`, `not_verified`, `not_applicable` and `not_checked`; a successful ping proves local RPC only, not provider/runtime readiness, every method or grant, or public ingress. `connectors.process_inventory` and `connectors.processes` expose bounded local Connector process observations; `connectors.availability` deliberately remains `not_checked` because public MCP ingress is not probed. Connector process state does not establish public ingress health. On all three platforms, `native_observations.guard_presence` reports bounded counts of guard artifacts for the verified attachment only, without reading payloads or acquiring writer leases. A present artifact can belong to a live task; these counts do not establish recovery state or quiescence. Unavailable or unsafe metadata is reported as `not_verified`. The Owner-wide inventory includes every configured workdir, including Agent-disabled aliases. It reports only bounded counts: configured aliases, recognized artifacts, matched artifacts and unmatched artifacts. Legacy slot files and stale alias hashes are unmatched; `configured_alias_count - matched_guard_artifact_count` indicates configured aliases without a matching artifact. The metadata-only scan checks a stable directory snapshot and is capped at 2,048 entries and 512 recognized artifacts; unsafe, oversized or changing evidence is `not_verified`. These counts do not establish a valid guard, active writer, task quiescence or safe recovery. Writer-lease liveness remains `not_checked` because POSIX `flock` and Windows `LockFileEx` have no uniform reliable read-only ownership query. Review aliases and runtime identifiers before sharing.

A successful restart means the captured policy was applied and affected readiness verified. Inspect configured versus effective state; pending, invalid, failed or unknown is not applied. Linux changes to mount sources or flags may recreate only the selected Core using the existing image. Native ordinary policy changes do not reinstall the runtime or re-register the service.

:::caution[Shared Owner boundary]
A Shared Core cannot change its owner's authority. Owner-level policy requires separately authorized coordination of the full attached set with `serverfs owner validate/status/restart --bridge-id <id>` (separate verbs). Do not edit derived grants or bindings or blindly retry pending/failed Shared commits. No general cross-invocation recovery mutation is supported; preserve leases and guards and fail closed. Installation, endpoint, authentication and credential changes remain separate operations.
:::

Linux has two narrowly verified same-version recovery cases: an interrupted Core upgrade after authenticated candidate readiness but before final commit, and a missing independent File-only Core after a completed schema-1/2 legacy migration and forward upgrade. The latter requires unchanged applied policy, exact historical slots, intact generated declarations and retained managed network. Neither permits changing the selected image or reconstructing an unknown topology. Read the [Linux recovery runbook](https://github.com/NTLx/ServerFS_MCP/blob/v0.29.0/linux/deployment/linux/README.md#completed-legacy-file-only-migrations-and-narrow-recovery) before using explicit restart. Other recovery boundaries remain subject to separate acceptance. Forward upgrade is distinct from recovery: completed unchanged schema-1 direct Owned/Shared migrations passed native Owner-then-Core upgrade acceptance, with exact historical evidence and current signed authority required. See the [historical Bridge upgrade scope](https://github.com/NTLx/ServerFS_MCP/blob/v0.29.0/linux/deployment/linux/README.md#completed-direct-legacy-owned-and-shared-migrations).

See [Managed instance operations](https://github.com/NTLx/ServerFS_MCP/blob/v0.30.0/docs/managed-instance-operations.md) for command results and refusal boundaries. Verify authenticated MCP, expected tools, safe reads and denied operations; configuration text or a running task is not proof. See [Security](../security/).
