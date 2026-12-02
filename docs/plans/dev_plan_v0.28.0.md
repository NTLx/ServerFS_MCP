# ServerFS MCP v0.28.0 — Configuration & Deployment Decoupling

> Status: **APPROVED DESIGN / DEVELOPMENT PLAN — IMPLEMENTATION NOT STARTED / NOT RELEASE-AUTHORIZED** (2026-12-02). The maintainer approved the configuration/deployment decoupling design and requested this plan, Linux-led repository-wide work, direct ChatGPT authorship and parallel native platform development. Detailed interfaces below are development targets, not existing capabilities or acceptance evidence.
>
> Release baseline: GitHub `main` and `v0.27.0` tag both resolve to `666cc04e015ae2cca908cfbf1a6008fbda046d17` (verified when drafting). VPS checkout was clean `integration/v0.27.0` at `28ddfb47fa96f55a10bdde6180730f0dac651bff`, not the release baseline. The plan was initially written there as an untracked file, then preserved during the verified switch to local `feat/v0.28.0-contract` at the release commit. Do not develop on the old integration branch. Recheck all host checkouts and remote state first. No installed version, test result or native acceptance is implied by source inspection.
>
> Binding constraints: [AGENTS.md](../../AGENTS.md), [invariants](../maintainers/invariants.md), [workflow](../maintainers/workflow.md), [platform independence ADR](../architecture/v0.27.0-platform-independence.md), [v0.27.0 release notes](../releases/v0.27.0.md), [release checklist](../v0.27.0-release-checklist.md), [approved scope](../../contracts/v0.27.0/release-scope-review.md). These links target the release baseline, not necessarily the older VPS checkout. Preserve historical release evidence.

## 1. Product outcome and scope

**Install once. Configure freely within authorized boundaries. Restart to apply.**

A local trusted administrator edits the instance's authoritative policy file and invokes one supported instance restart. ServerFS validates, derives internal policies, reconciles only affected components, and verifies actual readiness and effective revision. No manual grant/digest synchronization, repeated initial provisioning, runtime installation, credential regeneration or whole-project redeployment for ordinary policy changes.

This is a third independent architectural axis: v0.25.0 separated component lifecycles; v0.27.0 separated platform implementations; v0.28.0 separates installation, administrator configuration and runtime state. One product and release, three independently implemented native projects. No new shared runtime implementation.

| ID | Mandatory P0 deliverable | Owner/workspace |
| --- | --- | --- |
| P0-01 | Versioned configuration lifecycle contract, threat model, change classification and black-box acceptance vectors | Linux / repository-wide |
| P0-02 | Authoritative mutable TOML policy, validated startup and minimal restart/reconciliation | Each platform independently |
| P0-03 | Owned and Shared Bridge configuration lifecycle, safe exact signed-v2 policy/grant updates; preserve macOS owned v1 support | Each platform independently |
| P0-04 | Safe application transaction, task/root identity, recovery/lease protection, effective revision and status | Each platform independently |
| P0-05 | v0.27.0 migration with preserved identity, credentials, task data and component registrations where applicable | Each platform independently; Linux coordinates |
| P0-06 | Native and public-ingress acceptance, independent CI/builds, release docs, Skills and same-SHA release gate | Linux coordinates; each platform proves its own behavior |

All P0 outcomes block release for supported topologies. Unsupported upstream or platform behavior requires explicit evidence, an accurate refusal and maintainer-approved scope disposition; never silently drop a supported feature or weaken a gate. No claim of complete parity from another platform's tests.

Out of scope: hot reload/watchers, central configuration service/database, remote MCP configuration or arbitrary service-management tools, new resident supervisor, new filesystem broker, broad host mounts, Docker socket in Core, new agent providers, protocol feature expansion, rewriting Signed-v2, shared runtime code, NFS-specific work, unrelated refactors. Do not re-open v0.27.0 deferred capabilities (signed-v2 continuation, Windows signed retry, experimental MCP features) as part of this change. Preserve their actual negotiated/refusal semantics.

## 2. Baseline evidence and design boundaries

Observed at the release commit:

- Linux: `linux/compose.yml` lines 54–64, 231–255 inject workdir policy into container environment and bind exact host roots with per-slot read-only mount intent. A Docker restart does not change container environment or mount definitions. `linux/deployment/linux/compose.bridge-v2.yml` and `linux/src/serverfs_mcp/linux_v0250_core_binding.py` establish signed attachments. Host `linux/agent_bridge/src/serverfs_agent_bridge/linux_v0250_provision.py` is create-only.
- macOS: `macos/src/serverfs_mcp/darwin_instance_runtime.py`, especially `_core_details` (350–395), pins Core TOML content by SHA-256; owned/shared staging derives private policy and bindings. App identity/registration and policy content are coupled. `darwin_instance_owned_staging.py`, `darwin_instance_owned_runtime.py`, `darwin_instance_shared_*` and `darwin_bridge_policy.py` are initial investigation points.
- Windows: `windows/src/serverfs_mcp/windows_v25/runtime.py` (131–187) loads policy at startup; `core_bridge_binding.py` (202–269) verifies exact canonical root/access/mode/runtime/Repo Ops equality. `windows/deployment/windows/configure-v25-private.py` publishes initial private state only; `windows_v25/storage.py` protects create-only manifests. Keep Scheduler, Job Objects, SID/DACL and windowless lifecycle.
- Signed v2: `core_workdir_policy_digest` in Linux Bridge `core_grants.py` (84–110) covers alias, host root, slot, lease ID, access, Agent mode/runtimes, Repo Ops and actions; `core_grants_private.py` (75–115) rejects a grant whose digest differs from actual owner policy. Inspect the equivalent platform-local code rather than assume private wire parity.

These are source observations, not deployed-state measurements. Inspect complete affected functions, callers, tests and current runbooks on the verified development base before editing.

## 3. P0-01 — freeze the public configuration lifecycle contract (Gate A)

Create a versioned ADR under `docs/architecture/` and normative contract/test vectors under `contracts/v0.28.0/` on the new base. The common artifacts specify observable behavior, not shared Python modules, a private IPC format or common platform file layouts. This plan is the approved design basis; freeze exact field names, CLI grammar, status/error semantics and fixtures before parallel production changes.

### 3.1 State separation and single source of truth

| Class | Content | Lifecycle |
| --- | --- | --- |
| Installation | Executables/dependencies, service identity/registration, owner UID/SID, IPC endpoint, deployment topology and trusted config entry | Install/upgrade/explicit migration |
| Administrator policy | Core/workdir TOML, access, deny, limits, Agent/Repo Ops/runtime selection, supported local settings | Edit and restart |
| Owner policy | Independently authorized Shared Bridge roots/actions/Core grants; Owned derives from one authoritative admin input | Owner edit and coordinated restart |
| Secrets | HTTP auth, signing identity, connector/provider credentials | Separate private storage; explicit rotation only |
| Derived state | Effective policy, generated mount specification, grant/binding documents, revision markers | Managed by trusted local control logic; no manual edits |
| Durable state | Tasks, result spools, events, idempotency, approvals, ownership, leases/recovery guards | Preserve across restart, migration and failures |

Reuse existing native private directories. Do not force physical layout parity. Linux retains .env for deployment inputs (image, UID/GID, ports, overlays) and TOML for policy. Native TOML is retained on macOS/Windows. For Owned, one administrator policy source drives both sides; independently managed Shared owners retain independent authority. Reject ambiguous duplicate configuration sources. Keep secrets out of TOML examples, workdirs, logs and public revisions. If existing JSON owner parser remains internal, derive JSON from the authoritative administrator input rather than mandate a rewrite. Do not assume exact sample TOML fields before schema review.

### 3.2 Observable operator interface

Proposed local commands (final spelling must be confirmed against existing entrypoints):
- `serverfs instance config-path --instance ID`: identify actual editable policy, not a stale source template or derived file.
- `serverfs instance validate --instance ID`: read-only, no lifecycle changes, no grant publication; report scoped errors and expected affected components.
- `serverfs instance restart --instance ID`: apply validated policy, coordinate minimal stop/start or Linux Core recreation, prove outcome.
- `serverfs instance status --instance ID`: sanitized configured/effective revision, pending/invalid state, selected components and readiness; no secret, host path or sensitive policy leakage.

The supported path is edit + restart. Validate is optional; restart runs mandatory checks itself. Existing native component restart should reload safe component-local settings where topology/authorization remains compatible; never bypass coordination for changes requiring it. Explicitly document raw native restart limitations. CLI may adapt to existing platform grammar but must preserve these operations and equivalent outcomes.

### 3.3 Change classification (normative behavior; derive exact diff from effective policy)

| Change | Required scope |
| --- | --- |
| Description, file limits, file-only alias, binary setting, file-only hidden/deny | Core; dependent binary ingress only when genuinely required |
| File-only workdir add/remove/repath/RO-RW | Core; Linux exact mount recreation for mount diff |
| Bridge-backed alias, root, access, Agent mode/runtimes, Repo Ops/actions, applicable deny policy | Coordinated Core/owner policy/grant update; affected processes only; Linux mount diff may require Core recreation |
| Provider proxy/logging within supported policy | Bridge only when safe; verify affected runtime and dependent Core compatibility |
| Disable/enable an installed Owned Bridge or its last capability | Coordinate installed components; no reinstall; no implicit authority to attach a new owner |
| Shared policy change | Owner-authorized operation plus affected attached Core(s); no Core-side owner lifecycle authority |
| Missing Bridge/runtime/component, service account, instance identity, IPC topology, Connector type, port/host/auth/credential changes | Explicit component installation, migration or separate management operation; not promised by ordinary policy restart |

Validate against the effective diff, not raw text: metadata-only changes must not unnecessarily restart Bridge. Native permissions/TCC grants and installed provider availability remain prerequisites. No-op restart may use a normal scoped restart; never rebuild or rotate identities merely because text changed. Preserve existing workdir/owner/grant limits; increasing them needs separate justification. Rename/rebind is identity-sensitive; old task authority never follows alias alone.

**Gate A:** ADR, contract, representative valid/invalid policy fixtures and acceptance matrix reviewed by ChatGPT; exact base and platform ownership recorded. No production implementation before contract freeze. No new shared runtime source.

## 4. P0-02/P0-03 — independent platform tracks after Gate A

Start all available tracks from one frozen contract baseline. Implement, test, and review in small vertical slices (file-only -> owned -> shared -> migration/real acceptance); platform tracks do not wait for Linux runtime implementation. Only public behavior changes require central coordination.

### L — Linux (VPS, Docker-first)

- L1: inventory env/Compose inputs, native config parser, all slot consumers (including binary ingress), binding and lease mapping; migrate policy to private TOML while retaining stable deployment .env. Read only a minimal Core-facing configuration directory (directory bind, not single mutable inode); never expose owner grants/private secrets to Core. Generate sanitized Core config and exact per-slot host bind specs outside Core. Preserve stable slot/lease semantics; verify alias removal/reuse and root identity.
- L2: local, short-lived host management command compares validated mount/deployment spec against actual inspected selected Compose project/container. No mount/env/container-definition change: restart selected Core; mount source/target/RO changes: recreate only Core from already installed pinned image with no build/pull, no unrelated service changes. Keep exact RO mounts, non-root UID/GID, no host-root or broad parent mount, no Docker socket/privilege in Core; maintain optional connector/network/sidecar isolation. Account for actual Compose DNS/reconnection after recreation. Prove container mounts and image identity after action, not merely command success.
- L3: retain host user systemd Bridge and native providers. Derive Owned host policy, grants and Core binding using existing IDs/secrets; owner-only Shared coordination for authorized changes. Validate actual canonical host root to container slot binding, peer credentials, signed method scope and writer leases. Do not stop another project or Shared owner via Core operation. Use existing state directory.
- L4: migrate selected legacy env slots and private owner config/bindings without guessed defaults; preserve direct HTTP, internal, OpenAI and Cloudflare overlays. Native Linux proof on disposable named fixtures, then separately authorized real deployment. Verify project ID, mount diff, existing image digest, unrelated container/Bridge identity, task state and connector route behavior.

### M — macOS (MacBook, native Apple Silicon)

- M1: separate signed App/manifest executable, arguments, identity and trusted fixed policy entry from mutable TOML content. Inspect all hash consumers (including native manager/launcher, collision inventory, owned/shared manifest and connector guards). Keep code-signing checks, fixed trusted path, strict private ownership and non-link traversal. Replace permanent content pin only for administrator policy; retain per-application integrity/revision checks. No unsigned app, arbitrary arguments or bypass of Login Items/TCC.
- M2: implement safe mutable policy startup and named instance restart for file-only, Owned v1/v2 and supported Shared v2. Owned v1 retains private policy/peer validation; never silently upgrade/downgrade wire protocol. Owned v2 uses exact scoped grants. Shared owner must explicitly authorize changes; Shared Repo Ops/named Connector staging remain unsupported unless separately approved (not a parity requirement).
- M3: preserve SMAppService job registration, bundle/signature identity, socket/data home and TCC. Address current stop guard by narrowly scoped restart coordination; keep Connector unchanged where proven safe, otherwise pause/restart only necessary ingress without re-registering or reissuing credentials. No old-session SSE replay promise. Validate actual App/launchd job identity, authenticated MCP, native path controls and external route.
- M4: test safe migration of pinned v0.27.0 manifests and protected config, including editor atomic-save, parent permission changes, symlink/overlap rejection, APFS directory identity and explicit TCC denials. No production service replacement without approval.

### W — Windows (WorkPC, native Windows)

- W1: keep Task Scheduler task definitions, pythonw launcher, SID/DACL private storage, manifest fixed configuration entry, Job Objects and Named Pipe identities. Refine startup verification of mutable TOML, protected parent/path, atomic replacement and exact selected instance. Do not add SCM, elevation, WSL or VM.
- W2: extend initial-only configuration with narrowly scoped update of Owned/Shared policy and signed grant/binding artifacts, preserving runtime environments and identity. Reuse existing canonical root/reparse checking and per-Core method scope. No overwrite of immutable launch manifests, auto-ACL repair of untrusted input, generic process-name kills or blind rerun of create-only helpers.
- W3: implement windowless native restart and readiness with selected tasks only; prove Job Object/provider stop and named-pipe peer identity. Test current-user scheduler, task definitions unchanged, no terminal popup, correct DACL after atomic editor save, case/alias/reparse handling, direct vs proxy runtime policy, independent connectors.
- W4: migration and live Windows 11 x64/NTFS acceptance; retain private task/worker environment and provider credentials. Inspect actual host first; if disconnected, continue other tracks and mark Windows native gates pending, never substitute Linux emulation or fake evidence.

## 5. P0-03 — authorization lifecycle (applies independently to all platforms)

Separate stable Core ID/key ID/signing secret from mutable authorization revision. Continue existing signed-v2 authentication, freshness/nonce, identity, per-workdir/method grants, task ownership and exact effective policy digest. Reuse stable signing credentials unless explicit rotation is separately authorized. Key reuse must not enable old-policy replay: validate current scope/revision on every request, preserve replay protection across restarts as required by contract, test stale signed envelopes and revoked aliases. Never authorize from self-reported Core scope alone.

Owned: trusted local administrator-side control flow validates one authoritative input and derives Core policy, Bridge policy, least-privilege grants/bindings, reusing existing identity. Include Repo Ops action integrity pins and runtime restrictions. Do not grant task methods for Repo-only aliases. Core process cannot write owner policy, grants, management entrypoint, executable/runtime or other Core credentials.

Shared: independent owner policy remains authoritative. An attached Core can request only owner-approved scope and cannot edit owner policy, sign grants or stop/restart owner. Retain exact matching in this release, including narrowing/removing aliases where current binding requires owner synchronization; no new general subset authorization algebra. Core-only non-Bridge changes do not require owner restart. Owner-managed coordination validates the full affected attachment set, preserves unrelated grants and denies unapproved widening. Owner operation may pause affected attachments; if restarting one shared Bridge affects other Cores, state this and require their safe coordination, never silently restart them. Explicit revocation must invalidate stale bindings and fail closed even after restart.

Agent sandboxes are not automatically security boundaries against the same OS account. Define actual control-plane threat model per platform and runtime, test attempted reads/writes/execution of config, grants, signing keys, management programs and service definitions from MCP and supported Agent modes. POSIX mode 0600 or Windows same-SID DACL alone does not isolate a same-user arbitrary process. Reuse verified provider restrictions or native isolation; do not claim protection from an unrestricted same-user shell. If supported Agent mode cannot uphold a required boundary, refuse unsafe configuration/operation or obtain explicit revised scope from maintainer before release. No remote Agent control-plane management tool or broadening of sandbox.

## 6. P0-04 — safe application and revision contract

Use an instance/owner-scoped local coordination lock with host-wide serialization where ownership overlap checks require it. Lock ordering must be deterministic; no deadlocks with writer leases. Capture a stable candidate snapshot from a securely opened file, validate schema/unknown fields/duplicate keys, real canonical roots/identity, private ownership, overlaps (including other independent owners), secrets isolation, runtime availability, exact mounts, policy compatibility and affected task state. Avoid check/use races: revalidate identity at activation and use the exact validated snapshot. Concurrent edit remains pending or causes refusal, never mixed application.

Transaction semantics:
1. Preflight before stopping anything; report configured/effective distinction. Invalid candidate leaves prior service running only if untouched; report NOT APPLIED, including that requested revocation is not yet effective. Operator must explicitly stop affected access if immediate revocation is needed.
2. Block affected admissions and drain/stop applicable operations; prove quiescence and writer/provider termination where required. Recheck authoritative ownership/roots and active tasks under appropriate coordination. Refuse if safe stop cannot be proven. Do not clear recovery guard.
3. Publish private generation-specific derived artifacts atomically (temporary files/directory, durable marker as appropriate); select one complete validated generation. Separate runtime state from durable tasks/leases. Prevent mixed revision, partial artifacts and stale configuration from auto-starting after crash. Use existing mechanisms where sufficient; no database or daemon.
4. Start Bridge before dependent Core where required. Verify actual signed scopes/current revisions, native readiness and authenticated MCP initialize/tools/list plus representative allowed/denied operations. For Linux verify actual mounts; native platforms verify job registration and trusted launch identity. Check ingress independently. Do not stop/restart unrelated components.
5. Record applied revision only after all affected readiness checks pass. Status reports configured revision and actual effective per-component state, pending/invalid/applying/failed as appropriate. Derive revision from canonical nonsecret effective policy; retain separate internal policy digests. No secrets or private path details in public logs/status.

Failure: preflight failure is non-disruptive; after mutation/stop, partial or failed activation must deny affected access until repaired, including automatic service start after reboot. Do not silently roll back to broader access or legacy protocol; a previous private snapshot may support explicit administrator recovery with fresh validation. Do not report success merely because service manager returns success. Test crash at each durable publication/stop/start boundary, repeated invocation, concurrent invocations and edit during restart; prove idempotent recovery or explicit safe refusal.

Task semantics:
- A metadata-only Core change should preserve running Bridge tasks and process identity; unrelated work should remain untouched when possible. If a necessary owner restart cannot preserve unrelated tasks, refuse until safe or obtain explicit scoped operator action; do not silently kill them.
- Root remove/rebind/alias reuse or access narrowing/runtime disable invalidates affected task authority; drain or require safe cancel and prove process exit before applying. Keep task/store/approval/result/idempotency ownership bound to original native root identity and prior authorized context, never alias alone. Old approvals, retry keys and native session handles cannot authorize new roots. Historical records remain protected; access requires current authorization, otherwise deny, not purge or relabel.
- Reuse stable lease namespace and existing recovery semantics; do not infer quiescence from terminal status, restart, or missing PID. Preserve unresolved guards and partial results. Provider-native credentials/defaults/models/sandbox remain provider-owned. No invented continuation or retry support.

## 7. P0-05 — upgrade and compatibility

Provide version-matched one-time v0.27.0 -> v0.28.0 migration for every supported named topology (file-only, owned and shared, with applicable Connectors). Inventory actual input files/versions, owner/attachments, state, pending tasks and private layout; validate offline candidate and migrate only selected instances, quiesced when required. Retain instance/bridge/core/key/connector IDs and credential bytes, provider configuration, task/event/result ownership, approvals, leases/recovery, idempotency and service registrations when compatible. Never regenerate credentials or reset tasks to make migration pass. Preserve permission restrictions and unsupported-feature refusals. If installation version upgrade requires replacing binaries or signed app, perform only the necessary version upgrade; subsequent policy restart must not redo it.

Use private backup and guarded, repeatable publication; refuse ambiguous legacy state/unknown versions or root identity. Document exact migration, failure recovery and supported rollback constraints. No automatic rollback to more permissive policy or incompatible state. After successful migration use one policy source (legacy policy inputs rejected or explicitly treated as historical; no silent precedence). Keep released tags/assets/notes immutable. Test fresh install as well as migrated install and repeated policy edits. Production deployment separately authorized.

## 8. P0-06 — acceptance matrix (Gate B per platform; Gate C integration)

All tests below run on applicable platform/topology. Record PASS/FAIL/BLOCKED/NOT APPLICABLE with reason, exact Git SHA, OS/runtime/image versions, command, result, redacted evidence and actual before/after identities. Unit tests and fakes supplement, never replace real native/service/provider acceptance. No release claim from code movement or CI green alone.

| Vector | Positive and negative evidence |
| --- | --- |
| C01 | Edit description/limits/hidden/deny/binary and file-only alias; one restart applies; Bridge/Connector untouched where unaffected |
| C02 | Add/remove/repath workdir; rejected old/foreign root, correct new root; alias reuse cannot transfer task ownership |
| C03 | RO -> RW -> RO, real file mutation success/denial; Linux actual bind RO proof; preserve default deny, no scope bypass |
| C04 | Agent enable/disable on installed owner and runtime add/remove; exact tool advertisement, authenticated allowed/denied calls |
| C05 | Repo Ops enable/disable/action changes; no task methods on Repo-only aliases; integrity pins and writer lease preserved |
| C06 | Owned single-input update preserves IDs and credential identity; macOS v1/v2 measured independently |
| C07 | Shared owner grant update, explicit unauthorized Core expansion denied; unrelated peer grants unchanged; stale/revoked signed request denied |
| C08 | Active task on removed/rebound/downgraded root; safe refusal or proven termination; preserve guards/ownership/checkpoints; no automatic resume on new root |
| C09 | Invalid TOML/unknown keys, missing root, duplicate alias, overlap, links/reparse/unsafe private ACL, exposed control plane, unsupported runtime; old service unchanged on preflight refusal |
| C10 | Concurrent edits/restarts, partial publication/crash/reboot and readiness failure; no mixed generation, unsafe fallback or false applied revision |
| C11 | Attempt to access/alter control plane from MCP and Agent; verify actual enforced trust boundary per supported runtime |
| C12 | Persist credentials, jobs, task store, events/results, approvals and lease/idempotency state across repeated restarts |
| C13 | Linux container unchanged for policy-only edit and only Core recreated for mount diff; no build/pull, exact mounts, unchanged unrelated container IDs and host Bridge |
| C14 | macOS signed bundle/registration preserved, TCC/IPC and connector guard; Windows scheduled task definitions/windowless Job Objects/pipe identity preserved |
| C15 | Real authenticated MCP + wrong credential/Host denial, appropriate public Cloudflare/OpenAI/direct HTTP and supported binary/Repo Ops/Agent capabilities; no claim of old SSE replay |
| C16 | v0.27.0 migration, retry after failure, fresh install, second/third edit + restart; preserve topology/data and legacy refusal semantics |
| C17 | Independent builds/locks/packaging/contract suites, complete release docs and same-SHA CI |

Gate B: platform-local implementation and relevant deterministic tests plus genuine native acceptance complete; all limitations explicit. Gate C: integrate only reviewed platform branches based on the frozen contract; verify combined exact candidate SHA, independent platform builds, full CI and shared conformance. Run applicable native/public ingress acceptance on that candidate or prove artifact equivalence per existing workflow. Maintain final evidence ledger and release checklist; release metadata, wheel/image/installer assets, registry and packaged Skills must agree. Gate D: maintainer reviews evidence and explicitly authorizes tag/publish/deploy separately. No release from blocked native gate without explicit scope disposition.

## 9. Development organization and execution discipline

Repository-wide coordination is based on Linux/VPS workdir ServerFS: public ADR/contracts/vectors, docs/maintainer invariants, Skills, bilingual site/product docs, root CI/release/registry metadata, integration review and evidence ledger. Native implementation exclusively in matching platform directories/environments. No cross-platform imports or shared private IPC requirement.

| Track | Proposed branch | Writable scope | Environment |
| --- | --- | --- | --- |
| Common planning/contract | feat/v0.28.0-contract | contracts/, docs/, narrowly required root coordination | VPS |
| Linux | feat/v0.28.0-linux | linux/** | VPS |
| macOS | feat/v0.28.0-macos | macos/** | MacBook |
| Windows | feat/v0.28.0-windows | windows/** | WorkPC |
| Integration | integration/v0.28.0 | reviewed branch merges + common release work | VPS |

Names are proposed; inspect remote/local refs and outstanding work before creating branches. Start from one verified release/main base; freeze and distribute contract commit before platform implementation. Linux common work and Linux native track need isolated checkout/worktree or serialized changes to avoid branch collisions; do not switch a dirty checkout or overwrite another track. Local contract branch preparation is complete; no commit or push has occurred. Commit, push, PR merge, tag, publish and deployment require explicit authorization per AGENTS.md; prior version approval is not blanket authority.

**Authorship and execution:** ChatGPT personally designs, reads actual sources, writes every source/test/script/document change, reviews diffs and decides acceptance. Prefer direct ServerFS deterministic file/Repo Ops tools and GitHub read tools; use local native execution for analysis when appropriate. Host Agents may only execute exact ChatGPT-authored commands that cannot be executed via available deterministic interfaces (Git/worktree, tests/builds, native service probes); no source/test/doc generation, fixes, refactors, design decisions or autonomous implementation. For necessary generated artifacts, use an explicitly reviewed deterministic generator, not Agent authorship. Require scoped commands, no unrelated mutations, exact output/exit code and inspect resulting state/diff; if verification fails, ChatGPT diagnoses and writes the correction. Never delegate reasoning or use Agent as a generic shell bypass. Do not call an Agent when direct MCP operations suffice.

**Parallel cadence:** after Gate A, progress each reachable native track independently; batch direct read/edit/review calls and run platform-native verification concurrently where interfaces allow. Share only contract/evidence. If one host is unavailable, continue others and keep its gate blocked. Report at meaningful milestones or material blockers, not after every edit; record durable task status/evidence to resume safely across chats. No simulated background work or fabricated command output.

**Phase order and checkpoints:**
- A0: verify refs and host reachability; preserve this plan when moving to new branch. Status: VPS contract branch aligned and all three hosts reachable; macOS/Windows source status inspected; native development branches pending distribution of the frozen contract commit.
- A1: freeze contract/ADR, security/change matrix, fixtures and ownership; Gate A. Status: authored and locally reviewed; commit/distribution and final branch alignment pending authorization.
- B1: parallel file-only policy/restart vertical slices L1-L2/M1/W1; deterministic tests and real restart proof. Status: pending.
- B2: parallel Owned/Shared lifecycle and revocation/state safety L3/M2/W2; task/fault/negative proof. Status: pending.
- B3: native lifecycle/ingress, migration and real acceptance L4/M3-M4/W3-W4; Gate B per platform. Status: pending.
- C1: integrate and review, update current documentation/Skills/site and release artifacts, same-SHA gates; Gate C. Status: pending.
- D1: explicit release/deployment authorization, publication and separate production verification; Gate D. Status: pending.

Each checkpoint must record exact SHA, changed files, executed checks/results, unresolved risk, next action and whether authorization is needed. Maintain a concise versioned evidence ledger under docs/releases/ once implementation begins; do not prepopulate PASS. Stop and diagnose after repeated equivalent failure rather than random edits. Keep all changes surgical, native-first and reproducible.

## 10. Immediate next action

### 2026-12-02 A0/A1 checkpoint

- GitHub main and release tag baseline: `666cc04e015ae2cca908cfbf1a6008fbda046d17`. VPS direct Repo Ops verified switch from `integration/v0.27.0` (`28ddfb47...`) to local `feat/v0.28.0-contract` at that release commit, no upstream. Git-only command output reported identical SHA-256 for this plan before/after switch (`a6b8cb8816a804a4fcd54351d1fcbe5344b843726420984d10c407c0cc1b8535` before subsequent intentional checkpoint edits).
- macOS: Git-only read-only probe reported clean `integration/v0.27.0`, HEAD `69b090d834d4039cdbe14ca257880dccda608a45`, release commit available locally, two existing detached scratchpad worktrees; preserve them. Windows: MCP connectivity recovered; direct Repo Ops verified clean `integration/v0.27.0` at release commit. No native branch switched yet.
- A1 artifacts: [ADR](../architecture/v0.28.0-configuration-deployment-decoupling.md), [contract](../../contracts/v0.28.0/configuration-lifecycle.md), [vectors](../../contracts/v0.28.0/configuration-lifecycle-vectors.json). Directly authored by ChatGPT; read-back verified, JSON parsed and 17 unique C01-C17 IDs confirmed; no product tests or native acceptance run. Host Agents only executed scoped Git commands; no code/doc authorship.
- Next: obtain explicit commit/push authorization for common contract baseline, review final diff and publish it on the new contract branch. Align three platform branches to the same contract commit without discarding existing work. Start B1 in parallel, do not wait for Linux implementation. No production instance changes, tag, release or deployment.
