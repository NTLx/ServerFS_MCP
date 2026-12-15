---
name: serverfs-diagnose
description: Locate a ServerFS request, authorization, Connector or Agent failure using bounded read-only evidence; verify any authorized scoped repair.
---

# Diagnose ServerFS

## When to use

Unexpected health, failed MCP request, missing tools or Agent/Repo Ops/task failure.

## When NOT to use

An unverified restart, cleanup, upgrade or permission change. Diagnosis is read-only by default.

## Preflight

Identify affected endpoint, exact component IDs, installed versions, effective deployment selection, expected behavior, timestamp, recent changes and active work. Resolve matching source/help. If identity is uncertain, inspect only non-sensitive inventory; do not mutate.

## Procedure

1. Core: for a managed instance first use `serverfs instance status --instance <id>` on the owning host and distinguish configured from applied state (`docs/managed-instance-operations.md`). Verify actual listener/transport, exact Host and caller admission, then authenticated initialize/tools/list and one safe read. Direct HTTP has no Connector. Registration/TCP health alone is insufficient.
2. Missing/denied tool: read `serverfs://capabilities` when the connected Host supports MCP resource reads; otherwise use `list_workdirs` and existing discovery tools. Inspect effective workdir and capability policy. Binary, Agent and Repo Ops are independent; don't widen policy to make a probe pass. Do not submit an Agent task as a fallback for a missing or denied Repo Ops action.
3. Ingress: after local Core succeeds, check selected Connector, provider route/DNS/TLS, remote authenticated MCP, then response delivery/SSE. Cloudflare origin is Linux service DNS or native loopback; OpenAI control-plane poll is not response delivery.
4. Bridge: verify exact owner, IPC/grant and workdir mapping, runtime discovery, then the specific task/interaction/lease. Use scoped `list_agent_tasks` on supporting signed-v2 attachments to recover authorized task IDs; do not confuse discovery with continuation. File tools can survive Bridge outage. Terminal status is not proof of writer stop; unresolved recovery guard fails closed. No general cross-invocation recovery mutation is supported; preserve pending/failed state. Never blindly retry an uncertain v2 submission. A retained exact expiring key may be retried only when current attachment/runtime negotiation proves `signed_v2_idempotency`; otherwise discover the task without re-execution. Strict signed-v2 native continuation remains unavailable.
5. For managed instances, use `serverfs instance support-bundle --instance <id>` for a redacted JSON report on stdout. Save only to an access-restricted local destination if needed and review before sharing. Raw logs, task bodies and public ingress proof are excluded. `not_verified`, `not_checked`, `partial` and `truncated` are not healthy or quiescent evidence. Use bounded, redacted evidence; stop at the first failing boundary. Compare unaffected components. Repair only the proven cause with authorization, then repeat the original check.

## Platform branches

| Platform | Read the relevant runbook section | Evidence |
| --- | --- | --- |
| Linux | `deployment/linux/README.md` | Exact Compose project/env/overlay array; selected service ps/logs, exact user systemd Bridge unit. |
| macOS | `deployment/macos/README.md` | Mode-specific status/preflight, signed app/SMAppService; exact Connector ID. |
| Windows | `deployment/windows/native-operations.md` | Component CLI status with instance/owner and Connector ID; installed worker, ACL/pipe checks. |

## Authoritative sources

Use the [v0.30.0 tagged source](https://github.com/NTLx/ServerFS_MCP/tree/v0.30.0) and verified matching artifacts, not the evolving default branch. If the target release/tag or verified artifacts are absent, do not treat the candidate as stable or mutate an installed instance. This Skill covers v0.30.0 only. Verify the installed version before mutation; stop on a mismatch. Select `linux/`, `macos/` or `windows/` as the platform root. Paths to platform runbooks, examples and `agent_bridge/` below are relative to that platform root; common `docs/` and `site/` paths are repository-relative. Execute platform commands from the selected platform root.

Resolve source paths using the platform-root convention above, not relative to the Skill archive. Read only the applicable runbook section; for ingress details use `site/src/content/docs/docs/tunnel-diagnostics.md`, for task recovery `site/src/content/docs/docs/agent-bridge.md`, for admission the specific API Key/OAuth guide. Generic `serverfs diagnostics snapshot/task` needs a compatible local endpoint; it is not a signed named attachment proof. Use actual CLI help for available flags/routes.

## Safety / stop conditions

No secrets, entire env dumps, raw provider payloads or broad logs. Shared Core cannot operate owner; never delete recovery guards, bypass security, kill by process name, or interrupt unrelated components. Do not infer old task telemetry from a fresh process.

## Verification

State failing boundary and exact observed result. If fixed, repeat the original safe test and relevant denial case; confirm unrelated identities/state and fresh remote session where applicable. Old SSE replay is not guaranteed.

## Success criteria

Failure isolated with evidence; authorized repair independently verified or precise blocker documented.

## Failure handling

Stop on unsafe work, ambiguity or repeated failure. Preserve evidence, report observed error, changes (or none), missing proof and next discriminating check.
