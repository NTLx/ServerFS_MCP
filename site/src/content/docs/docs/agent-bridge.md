---
title: Agent Bridge
description: Optional host-side Agent delegation and deterministic Repo Ops.
---

Agent Bridge runs on the host and manages provider execution, task state, writer coordination and Repo Ops independently of MCP Core and Connectors.

## Choose the attachment

<div class="sf-table-scroll" role="region" aria-label="Mode / When to use" tabindex="0">

| Mode | When to use |
| --- | --- |
| `disabled` | File service only; no Bridge needed. |
| `owned` | One Core has a dedicated owner. |
| `shared` | Independently managed owner serves explicitly authorized Cores on the same host. |

</div>

Named Linux uses a host user systemd service and signed Unix-socket attachments. macOS uses native SMAppService and Unix sockets; Owned v1 retains private manifest/policy checks; managed Owned staging explicitly selects v1 or signed v2. Windows uses native scheduled tasks and Named Pipe authorization. Follow the [Linux v0.28.0](https://github.com/NTLx/ServerFS_MCP/blob/v0.28.0/linux/deployment/linux/README.md), [macOS](../macos-native/) or [Windows](../windows-native/) guide.

:::caution[Independent owner authority]
Shared Core grants restrict methods and aliases. A shared Core cannot start, stop or retire its owner. Matching UID/SID is not sufficient authorization; independent owners must not overlap writable roots. Keep owner credentials, state and configuration outside exposed workdirs. For managed instances apply ordinary Core policy through [Configuration](../configuration/); use the separate authorized owner workflow for Shared policy. Initial helper grants are not live-edit inputs. The macOS managed Shared installer has a fixed initial discovery/readiness scope; do not infer general provider execution.
:::

## Enable only the required capabilities

The base Core has 11 filesystem tools. Binary transfer adds two; Agent delegation adds eleven (including scoped task discovery); [Repo Ops](../repo-ops/) adds four independently. Repo Ops-only still needs a Bridge but does not require a provider. It never creates an Agent task.

Agent delegation is not a shell or arbitrary argv interface. Codex, Claude, Qoder and configured [ACP profiles](../acp/) require an authorized writable workdir and `workspace-write` policy. Not every platform attachment supports every capability: for example, named macOS Shared Cores support 1–16 owner-bound Agent workdirs and no Repo Ops. Linux signed attachments support 1–16 explicitly granted Agent and/or Repo Ops slots.

## Submit and follow an Agent task

<figure class="sf-plate">
  <a href="/ServerFS_MCP/figures/docs/agent-bridge-en.svg"><img src="/ServerFS_MCP/figures/docs/agent-bridge-en.svg" alt="Verify scope and runtime, submit, follow state and bounded events, respond to actual provider requests when needed, and verify results and cleanup." /></a>
  <figcaption>A terminal task is not proof of cleanup or lease release.</figcaption>
</figure>

1. Call `list_workdirs` to check the alias, access, Agent policy and runtime allowlist. Use `list_agent_runtimes` for current capabilities; it does not install or start providers.
2. Optionally call `list_agent_models`. Codex uses its runtime catalog, Qoder its current-account catalog; Claude and ACP report unsupported discovery. Discovery does not start inference.
3. Submit one authorized objective via `submit_agent_task`. Include the allowed mutation boundary, stop conditions and required evidence. An optional provider-native `model` applies to this task only; omission preserves native defaults/session behavior. Invalid selections are not silently replaced.
4. On a supporting signed-v2 attachment, call `list_agent_tasks(workdir, status="active", limit=20, cursor=None)` to recover retained task IDs for one explicitly authorized Agent alias. Use `active`, `terminal` or `all`, limit 1–100, and the opaque next cursor. Never assume global visibility or continuation. Poll `get_agent_task` and read bounded cursor-paginated `read_agent_task_events`. Respond to actual provider requests using `respond_agent_approval` or `answer_agent_question`. ServerFS does not auto-approve; recognized outside-workdir write approvals are blocked. Public redacted labels are not private resource identities. Use `send_agent_message` only when live steering is advertised.
5. Retrieve the result, verify the requested outcome independently, or use `cancel_agent_task` when cancellation is authorized.

On Hosts that support MCP Apps and server tool calls, the optional Agent Tasks view can request cancellation after re-reading the selected task and requiring explicit confirmation. The returned terminal status does not prove provider-process exit or lease cleanup; verify cleanup before starting another write task.

A task cancellation is not a service stop. Stopping a Connector stops only that local ingress component; external DNS/Tunnel configuration must be checked separately. Stopping a Core closes its MCP sessions but does not prove a Provider process has exited. A Shared Core cannot stop its Bridge Owner or peer Cores. Use the platform-native managed-instance runbook for scoped operations. The current managed Linux candidate does not expose a public Core/Owner stop command; do not substitute raw Compose or systemd operations.

### Idempotent retry and session continuation

- On v1-compatible attachments, where supported, reuse the same `idempotency_key` and submission to recover the retained task; changed content fails with `AGENT_IDEMPOTENCY_CONFLICT`. Session continuation depends on the runtime and current policy.
- On signed-v2 attachments, use a client-generated `v2.<expires_unix_seconds>.<32 lowercase hex characters>` only for the verified managed Codex configuration on Linux/macOS when `list_agent_runtimes` advertises `signed_v2_idempotency=true` for the actual runtime. A new key must expire within 24 hours and the current retention horizon. After a lost response, retry with the identical key and arguments before expiry; the original task is returned without re-execution. Conflicts and expiry fail closed (`AGENT_IDEMPOTENCY_CONFLICT` / `AGENT_IDEMPOTENCY_EXPIRED`).
- Windows signed-v2 retry and all signed-v2 native continuation are unavailable. Omit unsupported fields; recover tasks by authorized alias, never blindly resubmit or fall back to v1.
- `correlation_id` is for tracing, not deduplication. Tasks retain execution manifests and normalized v1 event envelopes.

On macOS, select a verified Qoder CLI compatible with the pinned SDK using `qoder_bin` when needed. Qoder supports native session continuation, approvals, questions and cancellation, but not live steering or reattachment to a pre-restart in-flight process. Check advertised capabilities instead of inferring them from another provider.

## Limits and recovery

<div class="sf-table-scroll" role="region" aria-label="Setting / Default" tabindex="0">

| Setting | Default |
| --- | --- |
| Task lifetime | 2 hours |
| Approval/question timeout | 30 minutes |
| Active tasks | 4 |
| Terminal retention | 7 days |
| Inline result threshold | 256 KiB |
| Maximum stored result | 8 MiB |

</div>

These Bridge policies are distinct from the Core RPC and provider event-idle timeouts. Named owners use independent platform-local private configuration.

Results are normalized and workdir-path-redacted before storage; they are not raw provider logs. Above the inline threshold, `get_agent_task` provides a bounded preview with byte count and SHA-256. Use `read_agent_task_result` for the exact stored UTF-8 text in bounded chunks (up to 64 KiB). Oversized results fail with `AGENT_RESULT_TOO_LARGE`. Read only the necessary chunks.

`get_agent_task.result.completeness` distinguishes `none`, `partial` and `complete`; `snapshot_id` identifies the current committed snapshot. Partial results contain only safely classified, redacted and persisted user-visible output; they do not establish task success. Read the latest snapshot from offset 0 with `read_agent_task_result`; subsequent partial pages require the same `snapshot_id`. Missing or invalidated snapshots fail with `AGENT_RESULT_SNAPSHOT_REQUIRED` or `AGENT_RESULT_SNAPSHOT_STALE`; restart at offset 0, never splice snapshots. A final result supersedes the partial. Timeout, cancellation or interruption can retain the last committed snapshot until normal collection; uncommitted output and recovery during model computation are not guaranteed. Native Windows Claude hooks may leave `.remember` residue; do not promise zero side effects.

Prefer policy-checked structured file reads for inventory and content access, followed by analysis if needed. Provider-native reusable readonly consent is unavailable. Apps/Elicitation/MRTR are default-off and not supported Host interactions; retain ordinary tool-based approval/question workflows. Events, Tasks and Subscriptions are unadvertised.

Disconnecting or stopping polling does not cancel a healthy task. A task exceeding its configured Bridge execution deadline is interrupted with `AGENT_TASK_TIMED_OUT`. An unanswered interaction becomes stale and interrupts it with `AGENT_INTERACTION_TIMED_OUT`. Cancellation (including `cancel_task` in an approval) is persisted before return; the provider interrupt is best-effort and bounded to 10 seconds. A terminal status is not proof the provider or writer has stopped.

Workspace-write tasks and Repo Ops coordinate with file mutations through writer leases. After abnormal exit, a persistent guard can refuse writes with `WORKDIR_RECOVERY_REQUIRED`. Reconciliation must prove the provider inactive before clearing the guard; retained nonterminal records then become interrupted with `AGENT_PROVIDER_INACTIVE`. Unknown state fails closed. Never remove guards, restart unrelated providers or blindly resubmit interrupted work. Native lifecycle containment covers ordinary descendant trees, not deliberate same-UID/SID escapes or external non-descendant daemons. A general cross-invocation recovery mutation is not supported.

## Egress and optional advisors

Provider authentication remains in the native runtime. Linux Bridge runtime configuration includes private `proxy` and runtime `use_proxy`; use the authoritative managed policy or documented separate owner/runtime operation, never edit derived JSON to apply policy. Agent proxy endpoints must be credentialless. An authenticated upstream requires a credentialless local broker. Proxied Linux Codex uses a Bridge-owned standalone app-server rather than rewriting the user's managed daemon; Claude and Qoder receive controlled proxy settings. Managed Shared refuses non-proxy Codex when its shared daemon is outside owner stop proof. Windows named Bridge owners support explicit per-runtime/ACP proxy opt-in via a protected credentialless `--agent-proxy-env-file`; direct runtimes do not inherit ambient proxy variables. Tunnel and Jev egress are independent.

Optional [Jev advisors](../jev-advisors/) may advise before submission, during native model discovery with explicit task context, or on a real approval request. Advice remains `automatic=false`; it cannot change the runtime, model, policy, writer lease or provider decision. Without a configured key the Agent path does not depend on Jev.

## Verify and diagnose

First verify the exact owner, attachment, workdir authorization, and runtime discovery. Then use a narrowly scoped task only when authorized. Follow the platform runbook for named instance diagnostics; the generic `serverfs diagnostics snapshot --format json` and `serverfs diagnostics task <task-id> --format json` commands require a compatible local endpoint and are not proof of signed named attachment.

Diagnostics are bounded, private RPC projections, not public tools or persistent distributed traces. Task disposition may be `available`, `unknown_task`, `not_retained` or CLI `bridge_unavailable`. Restart does not reconstruct lost in-memory history. Do not expose private logs or credentials.

For a delegated task, state the objective, precise scope, allowed changes, stop conditions and evidence needed. Split tasks only along real capability boundaries. ServerFS forwards the prompt as submitted; do not disguise or fragment instructions to bypass provider safety or weaken authorization and auditing.
