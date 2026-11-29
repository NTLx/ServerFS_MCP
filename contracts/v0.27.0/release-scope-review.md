# v0.27.0 — remaining release-scope review

Status: **maintainer-approved scope amendment and integration development commit authorization**. 2026-11-29.
The maintainer explicitly approved the proposed disposition and authorized the integration development commit. The [approved development plan](../../docs/plans/dev_plan_v0.27.0.md) and [frozen target contract](acceptance-and-api-deltas.md) remain the baseline except for the specific release-scope amendments below. This approval accepts measured subsets, not unverified outcomes; it is not authorization to push, tag, publish, deploy or mutate production.

## P0-02: scoped retry versus native continuation

The two capabilities are different. Linux and macOS passed a real managed Codex 0.172.0 configuration through public Core tool calls, signed private IPC and a recreated Core/Bridge: one task, one durable execution identity, one observed native turn, identical early/terminal/restart retry task ID, conflicting fingerprint refused, continuation refused. Native reports: `scratchpad/v0270-live-public-keyed-retry-report.json` on each host. The proven scope is the tested managed native POSIX ChatGPT-authenticated Codex configuration, not every provider/account/proxy/topology. Keep runtime capability negotiation and current-grant revalidation; no unconditional positive flag. Historical owner-only tasks are not inferred to have new execution provenance.

Strict continuation needs an atomic provider-enforced session/turn admission fence. The **exact installed Codex version** generated upstream schemas [ThreadResumeParams.ts](https://raw.githubusercontent.com/openai/codex/rust-v0.172.0/codex-rs/app-server-protocol/schema/typescript/v2/ThreadResumeParams.ts) and [TurnStartParams.ts](https://raw.githubusercontent.com/openai/codex/rust-v0.172.0/codex-rs/app-server-protocol/schema/typescript/v2/TurnStartParams.ts), reviewed 2026-11-29, establish that resume can rejoin a running thread and turn/start can add input to an active turn. TurnStartParams has no expected-prior-turn compare-and-set parameter or exclusive lease token. Local durable lineage plus quiescence observation cannot eliminate an external client acting between the observation and start. Do not substitute an opaque session ID, process-local lock, separate read, fork, or an assumption that other same-user clients never act. No positive signed-v2 continuation flag. Preserve supported legacy v1 semantics without falling back to v1 on signed retry.

Windows diagnostic report `scratchpad/v0270-windows-codex-routing-diagnostic.json`: real isolated authenticated App Server connection, matching home, successful config/read, configRequirements/read and modelProvider/list; account/read returned -32603, workspace_routing_timeout at 15s. Parent and child lacked the four observed proxy environment variables. Subsequent native private-manifest inspection (`scratchpad/v0270-windows-codex-authorized-route-report.json`) found zero unambiguously authorized proxy routes in the examined named owner, Codex disabled/use_proxy false, no probe started. This is not a comprehensive diagnosis of host networking or all possible service configurations. Repeating the same request or lengthening the timeout does not establish identity. No positive Windows signed-v2 retry flag until a maintainer-authorized route/account is available, read-only identity observation succeeds, and actual public keyed retry including restart and no duplicate turn passes. Ordinary supported runtime paths remain available.

## P0-04: structured reads rather than implicit provider consent

No accepted provider presently demonstrates per-operation enforceable read-only scope, exact denied-path/root checks, bounded uses and independent revocation. Command classification, a provider session-level allow rule or a prompt are not that enforcement. Keep reserved task-readonly decisions unavailable and non-authorizing. The [measured structured fallback](p0-04-structured-inventory-fallback.md) shows 20 actual policy-checked Core reads on each platform and one actual provider analysis without observed tool events or approval/question requests. Windows fixture observed hook-shaped .remember residue, so no zero-side-effect claim for that provider. Linux native order differed; controller deterministic sorting is a separate operation. This is useful workflow evidence, not positive provider-confined reusable consent.

A real native positive path requires an upstream supported primitive or a separately designed isolated provider topology with actual enforcement, then the full P0-04 negative matrix. Do not add broad shell allowlists, automatic session approval or a new provider sandbox merely to pass the present release gate.

## P0-03: measured checkpoint behavior and residual provider limits

Real Codex on Linux/macOS passed completed-message checkpoint read, cancellation,
normal completion, actual 40-second deadline, and isolated process death after
provider quiescence with identical committed snapshot on recovery. The real
Windows Claude SDK completed and cancelled checkpoint cases, and a process
death after provider ResultMessage and SDK disconnect but before terminal
commit, passed with observed native `.remember` hook residue. The Windows
actual 50-second deadline and same-snapshot restart subgate passed, but the
overall fixture failed the empty-workdir assertion. The diagnostic measured
only the known fixture-local hook shape; exact personal hook configuration was
not inspected. Do not classify the incomplete fixture as a clean pass. The
provider tests use a fixture-only barrier after the production checkpoint
commit and do not prove interruption during model computation. Historical
installed rollback fixtures and current deterministic protocol/ownership
tests passed on all three platforms. See P03-06/07/15 and the diagnostics
ledger. Remaining provider-specific acceptance and the Windows side-effect
disposition must be explicit; no change to existing retention/security gates.

## P1 and P2: actual Host boundary

Current native Apps resource and Elicitation/MRTR acceptance passed eight
stages per platform through authenticated SDK HTTP, independent Core
processes and actual signed Bridge IPC: partial read, foreign denial,
decline/cancel without mutation, tampered token/changed arguments rejected,
restart invalidation and explicit fallback, modern exact resolution/replay
denial, legacy resolution, final restart. Three durable approvals per host,
no command-executing provider. Real macOS installed owned Core also passed
Apps resource/lifecycle. These are SDK and synthetic provider tests, not an
actual desktop/mobile Host rendering/actions or real provider pending
interaction. Keep Apps/Elicitation default-off, and do not claim broader
planned UI actions or real Host support. P101-07 and P102-07 remain pending.
If Host acceptance cannot be provided before release, maintainer must
explicitly defer those planned outcomes; retain existing tool fallback.
P2 Events, Tasks and Subscriptions remain unadvertised, with current
three-platform installed negative acceptance.

## Current integrated engineering evidence

All 236 platform changed paths (Linux 74, macOS 84, Windows 78) match their
current native protocol-tested inventories and canonical Git blob hashes.
The 20 Windows raw-byte differences normalize to identical LF content and
canonical blob; no path or content mismatch. The total worktree has 251
changes, including 15 common contract/validation/evidence paths. Latest
source full-suite observations: Linux Core 1789/Bridge 944, macOS Core
2482/Bridge 821, Windows Core 3667/Bridge 998 passed (total 10701; separate
host observations, not a same-release-SHA CI claim). Current independently
installed artifacts, Docker/SMAppService/Scheduler evidence and historical
Bridge rollback fixtures are recorded in the ledger. Public contract 12
variants/28 tools/MCP2.3.0, distribution 191 tests, metadata v0.26.0 and P2
disabled passed. No release artifact or commit produced. Source parity
does not waive final ingress, provider, Host or release acceptance.

## Approved maintainer disposition

- **P0-02:** accept the measured managed POSIX Codex signed-v2 idempotency subset. Defer strict native continuation and Windows signed retry until upstream admission fencing and an authorized verified Windows provider route exist. Keep negotiation and fail-closed behavior; retain legacy v1 without signed-v2 fallback.
- **P0-03:** accept the measured durable checkpoint scope, including the Windows deadline/restart subgate and known native hook residue; do not promote incomplete fixtures to clean passes or assert interruption during computation. Preserve checkpoint integrity, ownership, retention and negative gates.
- **P0-04:** accept three-platform structured policy-checked reads and measured analysis fallback. Defer provider-native reusable readonly consent; reserved choices remain unavailable/non-authorizing, no shell allowlist or implicit grant.
- **P1:** keep Apps and Elicitation/MRTR default-off engineering prototypes. Defer real desktop/mobile Host rendering/actions, real provider pending interaction and broader UI outcomes; no supported-feature advertisement until verified. Preserve ordinary tool fallback. P1 security and P2 disabled boundary are unchanged.

This is the approved v0.27.0 release scope; evidence classifications remain unchanged. Native managed service/public ingress acceptance for the final candidate, final same-integrated-SHA CI, versioned distribution and release metadata checks remain required. The authorized local integration development commit is not authorization for push, merge, tag, publication, production cutover, routing or credential changes. Record those decisions separately.

## Final publication scope amendment (2026-11-30)

The maintainer subsequently approved source/static website acceptance instead of browser runtime interaction, and deferred final authenticated public ingress to separately authorized per-platform deployment acceptance. Do not claim either deferred test passed. Exact candidate native acceptance and its documented equivalence boundaries, same-SHA CI, versioned distribution and metadata remain required. No further temporary public test infrastructure is required for publication. The release workflow must gate all eight assets before creating the immutable tag and publish the gated bytes. This amendment changes only the publication gate disposition; it does not authorize production cutover or waive any deployment security, rollback or live-connectivity checks.
