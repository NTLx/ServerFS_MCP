# v0.29.0 development plan — Product Experience & Operability

Status: implementation in progress on `integration/v0.29.0`; original maintainer-endorsed direction, 2026-12-11. No release or native acceptance is implied. This plan does not authorize a release, production migration, or changes to operational security policy.

## Goal and baseline

Make ServerFS substantially easier to install, discover, configure, diagnose and operate without weakening its security model or adding a new control plane. The product remains secure filesystem and host Agent infrastructure, not a general computer-control server.

Baseline: released v0.28.0; implementation review at [8d760df](https://github.com/NTLx/ServerFS_MCP/tree/8d760df098abb165ab2bc5443988cc8e13c65a4b). Comparative inspiration: [Gemini PC Agent v1.6.1 source](https://github.com/AmajinXLab/gemini-pc-agent/tree/d9ee115447a0b3c7130b7b09038358aa573da3bb), particularly its capability bootstrap, doctor/support bundle, configuration preview, installation profiles and approval experience. Adopt useful outcomes, not its Shell, watchdog or Admin Server architecture.

Binding references: [maintainer invariants](../maintainers/invariants.md), [workflow](../maintainers/workflow.md), [v0.28.0 lifecycle contract](../../contracts/v0.28.0/configuration-lifecycle.md), [operator guide](../managed-instance-operations.md), [release notes](../releases/v0.28.0.md), [operational Skills](../../skills/README.md). The [v0.30.0 plan](dev_plan_v0.30.0.md) owns filesystem capability changes; do not pull them forward merely to increase tool count.

## Non-negotiable constraints

- One product, three independent implementations; share public contracts and black-box acceptance, not platform runtime code or private IPC.
- Keep Core, Bridge and Connector independently scoped and optional where appropriate. Linux Docker-first with precise mounts and host user-systemd Bridge; macOS signed native SMAppService; Windows native Scheduler, Job Objects, HANDLE containment and Named Pipe. No WSL/VM, central manager or new permanent watchdog.
- Preserve read-only defaults, revision-guarded atomic writes, path/deny/reserved-name enforcement, independent Agent/Repo Ops/binary authorization, Signed-v2 grants, task ownership, leases, and fail-closed recovery.
- Keep private administrator TOML as authoritative policy. No hot reload, remote config mutation, grant management through Core or second policy engine. Shared Core never manages its Owner.
- Maintain existing schemas, tools and refusals unless a separately specified additive contract is approved. No fabricated runtime capabilities, wider network admission or provider policy changes. Existing unsupported combinations remain unsupported.
- Fresh install and forward upgrade from the immediately preceding stable release only; no cross-version downgrade. Treat unknown provider stop as unknown.

## Delivery scope and priority

P0 items form the release's minimum product outcome. P1 items require a narrow feasibility/acceptance gate; defer rather than add a parallel subsystem. P2 is a backlog, not a release blocker.

| ID | Priority | Outcome | Implementation direction |
| --- | --- | --- | --- |
| UX-01 | P0 | Compact capability discovery | Compose existing effective capability sources; prefer standard MCP initialization/resources, add a read-only tool only if target Hosts need it |
| UX-02 | P0 | Unified diagnostics and support bundle | Extend existing doctor/status/Bridge diagnostics, structured output and sanitized bounded export |
| UX-03 | P0 | Simplified onboarding | Minimal File-only path, existing config vocabulary, progressive disclosure and platform-local entry points |
| UX-04 | P0 | Configuration change preview | Extend existing validate/status projections and affected-component explanation |
| UX-05 | P1 | Task monitor and approval interaction | Mature existing experimental Apps/Elicitation paths where measured; no new task or approval engine |
| UX-06 | P1 | Safe stop experience | Document and expose clearer existing local stop/cancel/admission controls; no remote kill or recovery mutation API |
| UX-07 | P1 | Tailscale deployment guidance | Direct HTTP + externally managed Serve/Funnel; no new Connector by default |
| UX-08 | P2 | Admission/resource quotas | Audit current limits first; only address measured gaps with a separate bounded policy proposal |
| UX-09 | P2 | Optional prompts or local native UI | Evaluate after usability evidence; no permanent Admin Server, duplicate Skills or profile runtime |

## UX-01 — Discover effective capability

Audit MCP initialization instructions, resource templates, list_workdirs, list_agent_runtimes, list_agent_models and their per-platform capability projection. Reuse these rather than adding independent discovery truth.

Define a compact, versioned, structured read-only summary of the selected Core: product/protocol version; authorized workdir aliases, access modes and enabled binary/Agent/Repo Ops capabilities; relevant runtime capability flags and explicit limitations; available discovery/follow-up operations. Distinguish configured capability, observed availability, and unknown/unverified status. No provider startup, model enumeration side effects, external calls, private roots, secrets, grants or unrelated Core state by default. File-only must work without Bridge. Capability claims must be derived from the actual admitted instance and attachment.

First test standard protocol delivery on target Hosts. If insufficient, specify a single additive read-only discovery tool (working name serverfs_capabilities), its outputSchema, annotations, registration conditions and contract delta before implementation. Do not register speculative tools or trust instructions read from workspace files as administrator policy. Prefer concise instructions for existing Skills; no embedded memory, Persona or Prompt Library.

Acceptance: one compact discovery exchange on a supporting Host identifies what it may do next; capability combinations and unsupported runtimes are accurately represented; disabled or unavailable Bridge never yields false support. Compare observed calls and serialized size with the current onboarding sequence, record baseline and delta, and keep fallback to existing tools.

## UX-02 — Diagnostics that are safe to share

Inventory current doctor, agent_doctor, inspect_state, observability, OTel and managed status before adding code. Provide one host-local, explicit-instance diagnostic workflow with a versioned machine-readable result and optional shareable support bundle. Choose exact CLI grammar after checking current commands; preserve existing interfaces. Observation must not start/stop services, install runtimes, acquire writer leases or mutate exposed files. Existing active diagnostic probes, if necessary, remain separately explicit.

Minimum evidence: version/build, platform, selected component readiness, configured versus effective policy status, reason codes, relevant local IPC/HTTP checks, provider capability/availability, recovery/lease state as safe summaries, and bounded allowlisted log tails. Distinguish not installed, disabled, denied, unhealthy and not verified. Public ingress probes require appropriate authorization; never infer real ingress from dummy Connectors.

Use an allowlist, bounded file reads, secure output creation and explicit redaction. Exclude credentials, raw private paths, provider auth/config, task prompts/results, file bodies, request URL tokens and private grants; do not archive arbitrary directories or follow links. Prefer one JSON file unless an archive is demonstrably useful. Export only to a local operator-selected path; no automatic upload. Test planted secrets, aliases, malformed logs, symlinks/reparse points, oversized data, unavailable components and partial failures. Never represent partial diagnostics as all healthy.

Acceptance: an operator can share one artifact sufficient to classify common startup, config mismatch, Bridge and Connector failures without revealing sensitive data. Native fault injection verifies accurate classifications and read-only behavior. Keep OTel and existing diagnostic sources; no independent metrics stack.

## UX-03 — Onboarding and configuration templates

Provide four documented templates using the existing TOML schema: Reader (default File-only RO), Editor (explicit RW), Repository (explicit Repo Ops with authorized Bridge), and Agent Workspace (explicit Agent and optional Repo Ops). Templates are examples/generation inputs, not named runtime security profiles. Never silently enable write access, install a missing component, authorize a provider or broaden an existing root. Shared Owner remains a separate advanced workflow.

Lead with the minimal working installation and first successful authenticated MCP read. Explain Owned/Shared and Connector choices only when needed. Reuse current native installation tools; improve start/status/stop documentation or lightweight launch shortcuts only where they reduce steps. No parallel installer. Preserve release artifact verification. Align English/Chinese README, site, runbooks and affected Skills when implementing.

Acceptance: a fresh user can complete documented File-only installation on each supported native platform without Provider credentials; verify authorized read and rejected write. Record actual steps, elapsed setup time and blockers against v0.28.0; do not invent improvement targets or claim parity without measurement. Each template validates against its owning platform and refuses unsupported combinations.

## UX-04 — Configuration change preview

Reuse lifecycle reconciliation's normalized configured/effective projections, not a second parser or raw text diff. Present redacted before/after capability changes, affected components, whether container recreation is necessary, active-task/lease conflicts, owner authorization requirements and stable reason codes. Missing effective evidence means unknown, not unchanged. Show only approved safe fields and aliases; no raw roots, command arguments, credentials or sensitive policy digests.

Extend the existing local validate/status result additively if needed; keep one JSON object on stdout, current exit statuses, and diagnostics on stderr. validate remains read-only and optional; restart always revalidates and coordinates itself. No preview authorizes a subsequent apply or reserves a lease.

Acceptance: metadata-only, root/mount changes, RO/RW transition, Runtime change, invalid policy, Shared Owner-required, concurrent edit and unknown effective state scenarios predict actual affected scope. Prove no stop, write, grant publication or installation during preview. Verify actual unchanged Connector/component identity when applicable.

## UX-05/06/07 — Bounded interaction and operation improvements

- Apps: inspect current task monitor resource and Elicitation/MRTR contracts. Improve task list, status, committed snapshots, pending interaction and cancellation clarity only over existing authorized methods. Show task ownership, actual runtime limitations, redacted impact and single-request approval scope. Never auto-approve, expose broader grants or treat a partial result as success. Keep default-off until measured Host/platform support and an explicit promotion decision; non-supporting Hosts retain existing tools. Use real supported Host acceptance, including stale/duplicate approval, reconnect, denied task and cancellation.
- Stop: improve discoverability of existing native lifecycle and task cancellation/admission operations. Explicitly distinguish closing ingress, stopping Core, stopping an owned Bridge, and stopping provider execution. Shared Core cannot stop its Owner or other Core tasks. Unknown prior execution retains the recovery fence; no forced cleanup or automatic credential rotation. Test effect and non-effect on unrelated components.
- Tailscale: provide a narrow recipe for existing direct HTTP behind externally operated Serve (private tailnet) or explicitly authorized Funnel (public). Preserve exact Host/Origin, TLS, caller authentication and mapping ownership. No assumption that a cloud Host can reach a private tailnet. Validate actual access and teardown without disturbing other mappings before claiming support; no Tailscale daemon dependency or automatic mapping manager.

## Implementation checkpoint — GitHub-only candidate development

- UX-01: additive resource and JSON Schema implemented; wire-level tests now exercise `resources/read` through legacy and modern Streamable HTTP clients, while capability-combination tests cover enabled/disabled states. Host-specific support and comparative onboarding measurements remain open.
- UX-02: Core-scoped support report includes redacted JSON stdout, bounded native process/admission observations, signed local `bridge.ping`, and aggregate active Agent task counts obtained through signed per-workdir `task.list` calls. Counts cover queued, starting, running, approval/question waits and pending interactions; task IDs, prompts, results, aliases and credentials are omitted. Connector process inventory is surfaced separately from public ingress availability; ingress remains explicitly `not_checked`. The snapshot is not a quiescence proof. Linux and macOS verify regular private guard artifacts with no-follow metadata, link-count and 1 MiB size checks. Windows additionally verifies each artifact's current-user DACL, rejects directories and reparse points, and double-samples identity/size/link-count/write metadata. All three fail closed on hardlinks and oversized artifacts. Attachment-scoped Agent task and guard-presence observations remain limited to verified attached aliases. The additive Owner-wide guard inventory independently enumerates every configured workdir lease identity, including Agent-disabled workdirs, and classifies recognized artifacts as matched or unmatched. Linux Shared reads the installed Shared Owner config; Linux Owned derives the complete alias list from the Core candidate only after the installed Owner worker verifies an exact full-policy match; macOS and Windows read their private Owner config. The scan is capped at 2,048 total directory entries and 512 recognized guard artifacts, with a 16-alias scope. It uses stable metadata-only snapshots; it neither reads payloads nor acquires writer leases. Runtime readiness reuses the existing signed `runtime.list` method, reports only allowlisted runtime names and boolean local availability, applies a bounded four-request concurrency/10-second deadline, and fails closed on partial or inconsistent catalogs; it does not claim account authentication or model availability. Writer-lease liveness remains `not_checked` by design: POSIX `flock` and Windows `LockFileEx` do not provide a uniform, reliable read-only ownership query, while a try-lock would itself acquire the lease. Owner-wide guard inventory is implemented as an additive observation. Cross-platform tests cover Agent-disabled aliases, unsafe artifacts and the directory-entry budget; further race/ACL fault injection and live-host acceptance remain open. Connector public ingress and a safe allowlisted log summary also remain open. Raw logs stay omitted because they may contain prompts, credentials and private paths. This remains partial UX-02 acceptance.
- UX-03: four bilingual TOML starting templates now run through each platform's own `parse_managed_config` in CI. The bilingual Getting Started page covers macOS/Windows local stdio and managed HTTP, with links to the exact platform runbook sections; the Linux managed File-only path and existing capability-resource guidance are preserved. Fresh-host onboarding, elapsed-time measurements, version-matched runbooks/Skills and native acceptance remain open.
- UX-04: preview now compares the live Core's authenticated `serverfs://capabilities` projection with the same native-parsed candidate, reporting effective-to-configured workdir/capability changes without persisting a second policy snapshot. The read is resource-only, loopback-only, and does not dispatch tools or contact the Bridge/provider. Diff is explicitly `not_checked` when the Core identity or policy evidence cannot be verified. A capability comparison is not a complete lifecycle prediction; owner-refused candidates may remain unavailable. Observation-only preparation separates preview from writer-lease acquisition on Linux, macOS and Windows, while retaining existing task-state checks on owner transitions. Existing Owned transition preview now distinguishes `ACTIVE_TASK_CONFLICT` from `DURABLE_TASK_STATE_BLOCKED` through fixed installed-worker refusal codes. Staged or unverified refusals remain conservative; neither a successful preview nor aggregate task counts establish provider quiescence. Independent lease/recovery evidence, Connector impact and native validation remain open; original acceptance remains the target.
- UX-05/06: the existing optional Agent Tasks MCP App now exposes per-task cancellation through the existing `cancel_agent_task` tool. The UI requires explicit confirmation, re-reads the selected task immediately before dispatch, sends no cancellation if the task is no longer active or the workdir identity differs, and reports the actual terminal status without claiming provider stop or lease cleanup. The App remains default-off; Host/native acceptance, cancellation races and provider/lease cleanup evidence remain open. No new task/approval engine, remote kill or recovery mutation API is added. The Safe Stop guidance now distinguishes task cancellation, Connector ingress, Core, Owned pair and Shared Owner. It records the platform gap rather than fabricating a common command: managed Linux has no public Core/Owner stop CLI; Linux/macOS have no standalone Shared Owner stop; Windows Owner stop requires its dependent Core to be offline. No raw service-manager bypass or forced recovery is introduced. UX-07: bilingual configuration guidance now documents externally managed Tailscale Serve (private tailnet) and explicitly authorized Funnel (public), preserving ServerFS Host/Origin/authentication and mapping ownership. No live Serve/Funnel endpoint or teardown acceptance is claimed.
- GitHub branch is the sole source of implementation commits. Use path-scoped CI during coding; run complete exact-SHA integration when code, tests and documentation are ready. Native hosts pull the same candidate for acceptance only; no release, merge, tag, deployment, or native acceptance is implied by CI.

## Execution order and release acceptance

1. Baseline inventory and measured v0.28.0 user journeys; define additive contract/diagnostic schema only where necessary. Resolve product decisions before changing public tool schemas or enabling experimental protocol features.
2. Develop UX-01 through UX-04 in a single GitHub candidate branch, reusing independent platform-local mechanisms. Keep logical commits narrow; do not delegate coding to native hosts. Validate the same integrated SHA on each native host only after implementation is complete.
3. Evaluate UX-05/06/07 against real need and measured feasibility. Explicitly record deferred items; do not expand scope to compensate for failed Host support.
4. Integrate at one candidate SHA, review documentation and contract deltas, verify existing public capability combinations and native isolation. Update version-matched Skills and release metadata only in implementation/release work.

Release definition of done:

- [ ] P0 outcomes demonstrated in applicable native fresh and managed deployments, with before/after evidence and negative authorization tests.
- [ ] Existing v0.28.0 public contracts, path/revision/lease/IPC and configured/effective lifecycle guarantees remain intact.
- [ ] P1 outcomes have real acceptance or an explicit documented deferral; P2 remains optional. No experimental feature claimed generally supported without Host-specific evidence.
- [ ] Forward migration from released v0.28.0 preserves identities, credentials, registrations, task state and guards; no unsafe rollback.
- [ ] All affected platform-local tests/lint/build and black-box contract gates, exact-SHA integration/distribution and bilingual docs checks pass per maintainer workflow.
- [ ] Record actual evidence and skips; real-provider/public ingress and production migration are independent authorized gates. No historical CI success substitutes for the candidate.

## Explicit non-goals

No arbitrary Shell/argv/env tool, generic command Job, computer/GUI/browser automation, MCP federation, built-in memory or prompt-management subsystem, generic scheduler, centralized or permanent Web Admin plane, full-control profile, hot reload, new native Agent adapter, or broad runtime refactor. Keep file move, image delivery and file history in the next plan. No release date, production authorization or blanket permission to implement optional items is implied.
