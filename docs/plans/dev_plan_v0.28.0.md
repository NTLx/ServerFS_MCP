# ServerFS MCP v0.28.0 — Configuration & Deployment Decoupling

> Status: **CONTRACT FROZEN / SELECTED FRESH AND MIGRATION NATIVE ACCEPTANCE / GATES B AND C OPEN / NOT RELEASE-AUTHORIZED** (2026-12-08). Gate A is complete. Selected native migration and fresh lifecycle acceptance passes on all three platforms for the recorded topologies. Fresh macOS managed Owned v1 and released-v1 migration (live released Owner/stopped released Core to candidate runtimes, retaining the signed released App) pass. The old full-pair startup and signed App replacement EX_CONFIG remain separate unresolved observations; do not infer their internal cause. macOS Shared normal restart and all three journal crash boundaries have positive native evidence, with an earlier intermittent Core-only refusal still unexplained. Windows Owned and Shared dual dummy Connector lifecycle acceptance pass. All three platforms' recursive Python format/lint gates passed. Final independent Core/Bridge source repeats pass across all three platforms (11927 passed, 515 skipped, zero failures); misplaced macOS Core-only socket namespace tests were moved unchanged to Core. Fresh macOS managed Owned v2 native repeat passes. Root workflow regressions pass (26), distribution 202 and synthetic Pages shell guard 16 cases pass. Second candidate hosted Linux, Windows and Pages jobs pass, including canonical Linux installed unit and exact-image lifecycle; queued macOS assertion cancelled, dependent macOS/asset gates not executed. Exact-candidate local macOS suites and isolation pass; ordinary-user Windows Shared, Core rollback and candidate Bridge restart pass; historical v0.26.0 Bridge rollback blocked by verified legacy absent-task refusal. Pages sequencing corrected to build-only on main pushes and explicitly gated post-release dispatch; actual deployment not executed. Third candidate Linux/Windows/Pages CI pass, macOS queued cancellation remains; five exact-run wheel artifacts, preview provenance and version parity independently verified. Immediate published v0.27.0 source Bridge rollback passes on Windows (published Core and Bridge hashes match, native locally rebuilt), Linux installed signed single real Claude and macOS Shared single real Claude diagnostics pass. Windows real Claude repeat passed (1 passed/100.07 s) with test-only primary-error/state diagnostics and unchanged runtime, timeout and ACL; previous intermittent timeout remains unexplained. Public ingress remains open. Historical v0.26.0 rollback and cross-version downgrades are out of scope by the maintainer's 2026-12-09 forward-only decision. Redundant standalone macOS assertion VM removed; full independent assertions before checkout retained in both suites, workflow 26/distribution 202 pass. Fourth candidate Linux/Windows/Pages CI pass; both macOS jobs cancelled without runner assignment (runner_id=0, no steps); no registered self-hosted runner. Do not rerun unchanged candidate without a runner disposition. The final exact-SHA candidate run 48226996334 passed all Linux, macOS, Windows, MCP conformance and Pages-build gates; the exact-run bundle of seven wheels plus one Plugin was assembled and checksum-verified. Pages deployment and edge-container publication were intentionally skipped. Detailed interfaces below remain binding targets; evidence is recorded in the [release checklist](../v0.28.0-release-checklist.md) and [ledger](../releases/v0.28.0-evidence.md).
>
> Continuation (2026-12-09): macOS PR #57 and Windows PR #58 have been merged into `integration/v0.28.0` (merge commits `42837770c56cefa5596787be6dea39055cf54c5b` and `474b3e6c69a9610fcf24a46aa2effdca70131c09`). Exact integrated push SHA `474b3e6c69a9610fcf24a46aa2effdca70131c09`, run 48222476795, passed Linux Bridge (1219/30 skipped), Linux Docker forward upgrade/restart (1), macOS Core/Bridge and installed-wheel checks, Windows Native/Agent/Scheduler gates, and Pages build; Pages deployment was skipped. Linux Core source passed (2049/48 skipped), but its distribution suite had 201 passed and one stale assertion failure: remote SHA still expected the historical Windows reverse sequence. Local integration commit `110d215` already changes that contract to forward-only; local distribution suite passes 202 and the exact assertion passes 1. The synchronized integration branch was pushed as `f73d6de8f4df5f7126d89b302515d8d918080fa9`; GitHub `integration/v0.28.0` now matches. The VPS worktree was clean immediately after push; a subsequent scoped Linux test-only assertion correction and corresponding documentation updates were committed and pushed as `26a21d79994d0b0b86ae08ca7dfd99a15203d449`. Exact push CI run 48225095236 has passed Linux Core/distribution, Linux Bridge suite, Docker forward-upgrade/restart, macOS Core/Bridge, Windows Scheduler and Pages build. The Linux forward Bridge systemd upgrade gate failed only at a stale final cleanup assertion expecting `current` to point back to release A after a successful upgrade to release B. A local test-only correction now expects release B; Ruff checks pass. The VPS cannot execute this gate locally because its existing ServerFS user template correctly trips the test's clean-manager safety precondition; the hosted disposable runner verified the correction in run 48226996334: transient systemd, the shipped persistent template and the canonical installed unit all passed. Windows Native and Agent jobs and Linux container-check all completed successfully. Windows Agent suite segments were `1122 passed, 101 skipped`, `120 passed, 6 skipped`, and `151 passed, 7 skipped`; the standalone installed-wheel/platform-isolation gate passed, including the installed v0.27 contract comparison (12 variants, 28 definitions). The exact successor commit `26a21d79994d0b0b86ae08ca7dfd99a15203d449` passed CI run 48226996334: all 13 required jobs succeeded, including Linux Core/Bridge, transient and persistent systemd upgrade/restart, canonical installed unit, exact-image Docker upgrade/restart, macOS Core/Bridge, Windows Native/Agent/Scheduler workflow, MCP conformance, Pages build and the eight-asset bundle gate. The bundle is artifact `16249360553` (SHA256 `8198914ddf53d4b9c845fd9d06e8f20b8434861fc85f531a7bb64cd14bc4dc59`). A documentation-only evidence successor, `47a257249dcbc8d03d2cb6309cf118f8c1e93bf2`, re-ran all required gates and the asset bundle in CI run `48241748500`; all 13 required jobs and the eight-asset bundle gate passed. The exact-run bundle is artifact `16256100320` (archive SHA256 `c325c5cbb1b6499d72ee2a4ce4ef6af7c5ba60cf31e76173308d7698aea4f6b6`), containing seven wheels and one Plugin. Pages deployment and Edge container publication remained skipped. The 47a site build generated English and Chinese routes; static acceptance verified 1,737 local links with zero failed pages, while external links were not checked. A final documentation review found cross-version rollback wording in the Windows runbook and bilingual macOS/Windows site pages; these were corrected to forward-only upgrades and same-version/fail-closed recovery. The resulting site-source edits still require a successor build/static acceptance before Gate C documentation closure. WorkPC ordinary-user native Scheduler evidence is recorded on Windows tree `d9648d51a72f436e5536eab43ba3fe28cbf46d73`: Core and historical-to-candidate Bridge forward-upgrade/restart passed `2 passed, 0 skipped` in 203.81s. GitHub comparison confirms the only Windows-path differences from final candidate `26a21d...` are three Scheduler test files, whose WorkPC working-tree contents are byte-identical to the final integration branch; no Windows product source changed. The Shared crash/gate suite passed `18/18` on candidate `bfaad494...`, and those Windows test paths are unchanged through final candidate. A later duplicate rerun launched but returned no pytest summary; it is not counted. Its process exited and a read-only check found no remaining `w27gate*` directories or Scheduler tasks. Linux cross-invocation recovery remains NOT_VERIFIED; a separate start-generation prototype did not produce a stop receipt and was discarded after two failed native attempts. No main merge, stable tag/publication or production deployment is authorized.
>
> Release baseline: GitHub `main` and `v0.27.0` tag use the published baseline `666cc04e015ae2cca908cfbf1a6008fbda046d17`. Frozen common contract `c1ac26ba2f86ea286beb5b0556c20ee9668d7678` is the common platform-branch base. On 2026-12-08 the maintainer requested continuation into the scoped development commits, pushes and integration CI; All three platform branches were committed, pushed and their disjoint trees verified. First exact integration SHA `d6ce34b181d4825e217acdff7601d0473d661544` passed combined metadata, distribution, Plugin and Linux contract checks. First hosted CI (run 48089966985) proved canonical Linux systemd, exact-image Docker lifecycle and rollback, and Pages build/static checks; Linux Bridge and Windows fixture failures require a corrected successor. Local correction gates passed (Linux clean Bridge 1221 passed/28 skipped; Windows ordinary-user targeted 41 passed without skips). Second SHA `bfaad494e21c8bf65fac88b2ea2b0b4f9dfcd800` corrected first-run fixture failures in CI run 48092880720; macOS hosted cancellation prevented the full bundle. Third SHA `5a4e55b2b55a5bba59305e6b752c2216c4c26576` CI run 48097236530 confirms Pages ordering and Linux/Windows gates; macOS hosted cancellation again prevents full bundle. Fourth SHA `50eb05ccff6a41a2a2d8c816df5766c44bc4d20d` (CI 48102514452) passed all non-macOS build/test gates. Windows provider diagnostic-only commit `e0ecb13232aa0841c678823eb19ead049fc9e446` is pushed on its platform feature branch. At that point, the fourth candidate was frozen pending runner disposition; later integration commits and the final exact-SHA CI are recorded in the 2026-12-09 continuation above. No main merge, stable tag/publication or production deployment is authorized by this continuation.
>
> Binding constraints: [AGENTS.md](../../AGENTS.md), [invariants](../maintainers/invariants.md), [workflow](../maintainers/workflow.md), [platform independence ADR](../architecture/v0.27.0-platform-independence.md), [v0.27.0 release notes](../releases/v0.27.0.md), [release checklist](../v0.27.0-release-checklist.md), [approved scope](../../contracts/v0.27.0/release-scope-review.md). These links target the release baseline, not necessarily the older VPS checkout. Preserve historical release evidence.

## 1. Product outcome and scope

**Install once. Configure freely within authorized boundaries. Restart to apply.**

A local trusted administrator edits the instance's authoritative policy file and invokes one supported instance restart. ServerFS validates, derives internal policies, reconciles only affected components, and verifies actual readiness and effective revision. No manual grant/digest synchronization, repeated initial provisioning, runtime installation, credential regeneration or whole-project redeployment for ordinary policy changes.

This is a third independent architectural axis: v0.25.0 separated component lifecycles; v0.27.0 separated platform implementations; v0.28.0 separates installation, administrator configuration and runtime state. One product and release, three independently implemented native projects. No new shared runtime implementation.

**Native-first implementation rule (maintainer clarification, 2026-12-03):** Prefer the host's existing service manager, process containment, IPC, filesystem permissions and atomic file operations over application-level substitutes. Reuse existing platform-specific rendering and lifecycle code. Simplicity and efficiency are consequences of choosing native mechanisms, not reasons to remove required behavior or safety. Apply this rule to the entire design, implementation, test strategy and deployment workflow; add another abstraction or persistent record only when an observable requirement cannot be met by the existing native mechanisms.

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

**Gate A: COMPLETE — local contract freeze (2026-12-02).** ADR, configuration lifecycle contract, representative valid/invalid fixtures and acceptance vectors were reviewed and committed together at `c1ac26ba`. VPS, WorkPC and Mac platform branches were subsequently verified at that exact base. ChatGPT has reviewed the committed contract and found no blocking ambiguity in the change classes, authorization boundary, restart transaction or refusal semantics. Remote tracking status was checked on WorkPC and Mac; VPS has no upstream configured. This is a local design freeze, not a release authorization. No new shared runtime source.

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

Use private backup and guarded, repeatable publication; refuse ambiguous legacy state/unknown versions or root identity. Document exact forward migration and failure recovery. Support the latest release and upgrade from the immediately preceding stable release; cross-version downgrade is not supported or a release gate (maintainer decision 2026-12-09). Preserve fail-closed refusal, private backups and same-version recovery. No automatic rollback to more permissive policy or incompatible state. After successful migration use one policy source (legacy policy inputs rejected or explicitly treated as historical; no silent precedence). Keep released tags/assets/notes immutable. Test fresh install as well as migrated install and repeated policy edits. Production deployment separately authorized.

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

Branch names are now established: `feat/v0.28.0-linux` (VPS), `feat/v0.28.0-windows` (WorkPC), and `feat/v0.28.0-macos` (Mac). All three were verified at the frozen contract base `c1ac26ba`. VPS has no upstream configured; WorkPC and Mac track their matching `origin/feat/v0.28.0-*` refs with no reported ahead/behind at the last status check. Each worktree contains local, unstaged implementation changes; do not switch, reset, overwrite or merge a dirty checkout. Keep platform implementations in their native worktrees. Commit, push, PR merge, tag, publish and deployment require explicit authorization per AGENTS.md; prior version approval is not blanket authority.

**Authorship and execution:** ChatGPT personally designs, reads actual sources, writes every source/test/script/document change, reviews diffs and decides acceptance. Prefer direct ServerFS deterministic file/Repo Ops tools and GitHub read tools; use local native execution for analysis when appropriate. Host Agents may only execute exact ChatGPT-authored commands that cannot be executed via available deterministic interfaces (Git/worktree, tests/builds, native service probes); no source/test/doc generation, fixes, refactors, design decisions or autonomous implementation. For necessary generated artifacts, use an explicitly reviewed deterministic generator, not Agent authorship. Require scoped commands, no unrelated mutations, exact output/exit code and inspect resulting state/diff; if verification fails, ChatGPT diagnoses and writes the correction. Never delegate reasoning or use Agent as a generic shell bypass. Do not call an Agent when direct MCP operations suffice.

**Parallel cadence:** after Gate A, progress each reachable native track independently; batch direct read/edit/review calls and run platform-native verification concurrently where interfaces allow. Share only contract/evidence. If one host is unavailable, continue others and keep its gate blocked. Report at meaningful milestones or material blockers, not after every edit; record durable task status/evidence to resume safely across chats. No simulated background work or fabricated command output.

**Phase order and checkpoints:**
- A0: **complete**. Release baseline and local refs checked; VPS, WorkPC and Mac branches verified at the same contract base. Mac ServerFS connectivity is intermittent and must be rechecked before each native operation.
- A1: **complete locally**. ADR, contract, security/change matrix, fixtures and vectors reviewed and committed at `c1ac26ba`; platform branches aligned to that commit. No release authorization implied.
- B1: **in progress**. Mutable policy and Core restart slices exist in the local platform worktrees. Linux targeted operator/activation suite: 75 passed. Windows first Core-focused suite: 145 passed before the latest transaction-lock/status hardening; expanded regression is running. Mac native baseline suite is running. None is a full platform acceptance.
- B2: **in progress / incomplete**. Linux Shared attachment/operator path and Windows managed Shared Core binding/restart path are being implemented. Shared Owner activation/update orchestration is not yet wired end-to-end; keep managed Shared provisioning entrypoints gated. macOS still needs mutable Shared manifest and Core-only restart integration.
- B3: pending native lifecycle/ingress, migration and real acceptance L4/M3-M4/W3-W4; Gate B per platform.
- C1: pending integration/review, current documentation/Skills/site and release artifacts, same-SHA gates; Gate C.
- D1: pending explicit release/deployment authorization, publication and separate production verification; Gate D.

Each checkpoint must record exact SHA, changed files, executed checks/results, unresolved risk, next action and whether authorization is needed. Maintain a concise versioned evidence ledger under docs/releases/ once implementation begins; do not prepopulate PASS. Stop and diagnose after repeated equivalent failure rather than random edits. Keep all changes surgical, native-first and reproducible.

## 10. Current implementation checkpoint

### 2026-12-03 — contract aligned; Shared Core vertical slices under verification

- **Common baseline:** contract commit `c1ac26ba`; Linux, Windows and macOS platform branches all checked out at that exact SHA. The release baseline remains `666cc04e015ae2cca908cfbf1a6008fbda046d17`. No platform implementation commit, merge, push, tag or deployment was performed in this continuation.
- **Linux:** `LinuxOperator` now refuses a Shared attachment with no enabled Agent/Repo Ops capability using the stable `OWNER_AUTH_REQUIRED` refusal, and uses the read-only Shared owner inspection path for exact attachment/generation proof. Focused Ruff + pytest: **75 passed**. Managed Core mount planning still refuses binary transfer; this is an explicit open P0 compatibility gap, not a feature silently declared supported.
- **Windows:** internal managed Shared Core manifest binding, pinned Bridge ID, generation-bound owner admission, Core-only activation/restart, and fail-closed status checks are implemented in the local worktree. The provisioning CLI's `--managed-shared` entrypoint remains deliberately gated: the full Shared Owner activation/update lifecycle is not yet wired. The earlier focused suite passed 145 tests; generation-transaction and owner-lock regression tests were then added, and the expanded root/Bridge regression suite is pending. Root lint/format, Bridge lint/format and native Rust format checks now pass.
- **macOS:** `feat/v0.28.0-macos` is aligned to `c1ac26ba`; read-only Git audit found 33 modified and 25 untracked files, no staged changes, and no local/remote divergence at last status check. Existing Owned lifecycle and Shared-v2 binding/owner-state work is present in the local worktree. Focused baseline Ruff/pytest is running. Managed Shared mutable policy and Core-only restart are not yet implemented.
- **Shared Owner boundary:** Shared Core must never stop/restart or mutate its owner. Core-only restart must lock/revalidate the owner activation generation and prove the owner process/binding is unchanged. Owner-authorized scope changes must be coordinated by the owner across the affected attachment set. Until this is implemented and tested end-to-end on a platform, its managed Shared provisioning/activation entrypoint stays hidden.
- **Current next actions:** finish the Windows expanded regression and verify the new generation/lock tests; finish Mac baseline tests and implement its native Shared Core-only lifecycle; investigate Linux binary-ingress/mount parity; then implement and test Shared Owner activation/reconciliation before enabling any managed Shared provisioning CLI. Run full platform suites and native disposable-instance acceptance only after the relevant vertical slices pass.
- **Safety/authorization:** all implementation changes remain local and uncommitted. No production services, live connectors, installed versions, release tags or remote branches were changed. Commit/push/PR/release/deployment remain gated by explicit authorization.

## 11. Linux Shared Owner — cross-invocation stop proof and recovery acceptance (2026-12-04)

**Decision for the next development slice, not an implemented or accepted feature.** Keep `serverfs owner validate --bridge-id ID` read-only. Do not expose or invoke a production restart/recover operation. Windows approval and macOS endpoint/registration blockers remain independent; do not resubmit or approve their tasks.

### 11.1 Problem and scope

`linux_managed_owner_process.py` currently captures a running systemd invocation, main PID, live pidfd and cgroup-v2 path/device/inode; `require_owner_stopped` verifies that exact process exit and the empty or removed cgroup. `publish_stopped_shared_update` requires this live evidence. The existing `[shared-update]` Docker/systemd fixture preserves it in one Python ExitStack across failure and recovery. A subsequent independent manager cannot inherit that pidfd. A failed activation journal, no socket, PID 0, absent /proc entry or successful stop exit code alone does not establish historical quiescence. The existing installed template has Restart=on-failure; also prove no queued/automatic activation.

First supported slice: same boot, same trusted user systemd manager, named installed fixed Shared topology with unchanged installation/endpoint and already-supported providers; the failed transaction's complete prepared artifacts are coherent and every affected Core and Owner was fenced and demonstrably stopped. No attach/detach, root replacement, widening, mixed/partial publication repair, lost stop-proof reconstruction, boot or manager replacement recovery in this slice. Refuse those cases without making them worse. A never-admitted candidate is not an old running Owner, and a committed dormant Owner is not an interrupted active Owner.

### 11.2 Selected mechanism — durable stop receipt, not a serialized pidfd

Retain the existing one-shot native manager and activation journals. Add at most one manager-private versioned stop-proof record per named Owner (proposed `bridge/state/recovery-stop.json`); no central manager, service keeper, new daemon, remote operation, or protocol changes. Only the local trusted coordinator may publish it after real native proof. A missing, invalid or consumed receipt means NOT_VERIFIED; do not infer stop from the activation phase. Do not persist an fd integer or treat a new pidfd opened for a recorded numeric PID as evidence for the old process.

A receipt is an attestation of an observation already made, not a capability or proof of current state by itself. Its validity depends on the installation's existing trusted-control-plane assumptions; it cannot resist arbitrary writes by unrestricted same-UID code. Require the existing provider containment proof separately. Do not add a signing secret accessible to the same principal merely to claim stronger isolation.

Minimum receipt contents (private, bounded, strict schema; final field names follow native implementation review):
- Owner installation/Bridge ID, state-directory and installed service/interpreter identity, host boot ID, user identity and native user-manager incarnation (verify a stable native identity across independent invocations; do not use just the manager PID). Exact unit identity and pinned effective registration, including template, executable, config and relevant stop/restart/delegation settings.
- Failed transaction ID, actual last admitted Owner generation and captured invocation ID, observed main PID for diagnostics only, old cgroup native identity, and the fact that same-process pidfd exit plus recursive cgroup quiescence was verified. Track all possible start attempts within the transaction: the receipt may cover the final stopped invocation only if all earlier invocations were proved stopped before any subsequent start, and no attempted startup has unknown identity or exit.
- Final post-stop native snapshot: loaded exact unit, inactive/dead, MainPID=ControlPID=0, no unit job, no pending automatic activation, same old cgroup absent or same identity recursively empty, endpoint absent; retain available native invocation and monotonic state/exec timestamps as continuity checks. A missing/replaced/unobservable registration or ambiguous continuity (including cleared native history) refuses initial-slice recovery.
- Complete independently discovered affected Core set and installation IDs, exact stopped container identities, failed Owner/Core journal revisions/transactions, and fingerprints of the coherent prepared private config, Owner Ledger, grants, bindings and Core derived/Compose records. Distinguish prepared and last actually admitted generations. Do not bind administrator TOML to the old receipt as an immutable policy; freshly capture/validate current requests at recovery.
- Private evidence only; no raw secrets, provider data, private roots, process arguments or credential-derived fingerprints in public status/logs. Use existing secure directory/file readers, strict duplicate-field/size/type checks, 0600 single-link file, same-directory atomic replace and file + parent fsync; verify readback. Keep locks and guard files intact. Do not use log/journalctl history as the sole proof.

### 11.3 Ordering and acceptance invariants

1. **Before a transition:** independently pin all installed affected Cores and the Owner. Revalidate under the existing stable Core-ID lock order then Owner lock. Capture current policy, native identities, task/lease/guard state and stop evidence; an invalid preflight must not disrupt the running topology. Durably invalidate any prior stop receipt before any new activation mutation or authorization that might permit a start. Failure to persist invalidation refuses the operation.
2. **Fence and stop:** write the complete blocked/failed admission state, stop only the pinned Cores and Owner, capture the exact running invocation before each stop (including a newly attempted generation). Require live pidfd exit, exact cgroup absent or recursively empty, native stopped state and endpoint absence. Confirm each Core container is stopped (not restarting) with matching install/container identity and no replacement. Hold/recheck relevant leases and durable task/approval/recovery guards. Provider escape/unknown process identity is a blocker, not resolved by cgroup proof. Do not remove sockets, clear locks, change unit policies or kill by numeric PID to manufacture evidence.
3. **Receipt publication on failed transaction:** only after all affected journals durably record the same failed transaction, all relevant processes are stopped, all prepared records agree and all stop/idle proofs still hold under locks, atomically publish the receipt. If a start may have occurred after the last verified stop, a stop failed, publication is partial, or any record cannot be proved, leave receipt missing/invalid. Crash before atomic receipt publication is intentionally nonrecoverable by this first slice. A crash after rename but before the writer's final fsync/return is different: on the same boot a complete visible record may be independently revalidated, but cannot prove the prior writer returned from fsync. A future mutation must durably establish/invalidate that record under locks before authorization. Missing, torn or unverifiable records refuse; reboot is out of scope. A writer reporting fsync failure must not report a completed receipt or continue activation.
4. **Independent recovery preflight:** a new process opens all original private records and locks anew, with no inherited pidfd, Python object or supervisor. Require exact failed transaction + coherent artifact fingerprints, same boot/manager/registration, stable post-stop systemd snapshot, no queued job, same cgroup absence/identity and emptiness, no socket, exact stopped Core set/containers, and renewed lease/task/provider safety. Recheck native and record identities before returning an admissible decision and again at the mutation boundary. A receipt alone, even if syntactically valid, is insufficient. No action on unknown, changed, busy or unsupported state; use existing redacted refusal categories (NOT_VERIFIED, OWNER_AUTH_REQUIRED, UNSAFE_TASK_STATE, BUSY, CONFIG_CHANGED as applicable).
5. **Future recovery transaction (not exposed now):** consume/invalidate the receipt durably under all locks before a new generation can be authorized. Recapture administrator inputs, require no authority widening and coherent previous state, generate a new transaction and generation, and retain existing credential/task ownership/lease/guard identities. Never authorize either failed or superseded generation. Verify all authenticated Core HTTP and signed IPC behavior, exact mount/permission changes and peer/independent Owner isolation before committing applied state. A new failure needs newly established stop proof, never the consumed receipt. Core-only operations cannot mint or consume an Owner receipt.

The first-slice refusal on native unit garbage collection, reboot, user-manager replacement or partial publication is intentional. It trades availability for a narrow proof. In particular, systemd can unload inactive units and reset observable history: test whether the installed template retains enough evidence after the original manager exits and a realistic delay, without a live helper or test-only hold. If not, do not ship this slice as ordinary restart recovery; revisit whether durable stop proof + strictly verified no intervening admission can safely allow the unloaded-unit case. Do not silently weaken continuity checks or change unit retention policy to make a test pass.

### 11.4 Acceptance matrix (all planned; no new PASS)

| ID | Evidence or injected counterexample | Required observable result |
| --- | --- | --- |
| R01 | Real named synthetic service, child in new POSIX session but same cgroup; A holds real pidfds, fences, stops, verifies, persists receipt, exits; B starts independently with close_fds and no inherited evidence | B can independently verify receipt and native stopped topology; child exit independently observed by test harness; both journals remain failed until separately authorized fresh activation. |
| R02 | Stop returns success but old pidfd not exited; main dead but cgroup populated by descendant | No receipt; refuse; no grant/derived publication. |
| R03 | A is killed before stop, during stop, after native proof before receipt rename, or around write/rename/fsync | B refuses missing/torn/unverifiable evidence even with inactive unit/socket absent. If the complete atomically published record is visible on the same boot, B independently revalidates it as R04; it does not infer that A completed fsync. No automatic stop or restart. |
| R04 | A exits after receipt rename, before or after fsync/normal return | B verifies complete visible receipt without memory/FD handoff; receipt valid only with all remaining conditions. Future consumption must be durably recorded before authorization. |
| R05 | Receipt missing, malformed, duplicated fields, oversized, wrong mode/owner/link, replaced parent, wrong Owner/transaction/generation/Core set or artifact fingerprints; replay consumed receipt | Refuse without creating/repairing/deleting authority records; preserve guards. |
| R06 | Old numeric PID reused by unrelated process; cgroup inode replaced or populated, redirected/missing ancestor, native unit identity differs | PID reuse never authenticates old exit or targets unrelated process; reject changed/ambiguous cgroup or registration; positive receipt is not dependent on old numeric PID remaining unused. |
| R07 | Same unit started again after stop, restart job pending, auto-restart backoff, unit state changes during capture; boot/user-manager incarnation changes; history cleared by unload/reload | Refuse stale/ambiguous receipt or unstable observation; no change to production systemd manager. |
| R08 | Crash after receipt invalidation and before publish/authorize, during each partial artifact publication, during Owner startup, after first Core starts, or mid-commit | No old receipt authorizes recovery; mixed/incomplete records cannot be admitted by this recovery verifier. Only a subsequent complete stop proof can produce a new valid receipt. Independently test actual admission fencing at each crash point (see R12). |
| R09 | Lease held by separate process; active/recovery guard, unsafe durable task/approval/session state, escaped or unsupported provider | Refuse regardless of native stop receipt; never clear task state or guards. |
| R10 | Missing/additional/foreign Core, running/restarting/replaced stopped container, changed image/mount/endpoint, pending config changed during verification, conflicting Core-only manager | Refuse or report busy/config changed; no unrelated service changes. |
| R11 | Real fixed two-Core topology failed after readiness, complete stop proof; independent B verifies then fixture-only future recovery | Fresh generation, old/failed generation signed requests denied, peer binding/credential identity retained, permission narrowing effective, independent Owner/Connector unchanged; all fixture cleanup verified. |
| R12 | Partial commit leaves some applied journals, or failure cleanup cannot prove stop for a newly attempted Owner | No admissible receipt; no stale process authorization via recovery; report unresolved state, not applied. Linux apply_shared_activation commits Owner first, then individual Cores; do not assume all already-applied journals are fenced on hard process death. Native crash-admission behavior at this boundary is a separate mandatory gate before exposing a mutation entry; fix the actual invariant if it fails, not the test. |

### 11.5 Isolation and execution sequence

- Stage 1: pure schema/state-machine and fault injection tests, no native operations. Include every receipt publication/invalidation boundary and concurrent lock/refusal case. Exercise separate OS processes, not only exception simulation; check byte-for-byte unmodified journals/grants/state on rejected read-only verification.
- Stage 2: opt-in native process proof with an explicit random fixture unit, private temporary state, synthetic non-provider child (including new session), same host UID; harness A/B are fresh interpreters with closed inherited descriptors, only private fixture files passed. Fixture parent may hold child pidfds solely as an independent ground-truth observer, not share them with B. Use actual systemd/cgroup/pidfd, not mocks for positive proof. Use a pinned fixture registration and test actual installed-template-like behavior after normal unit GC delay. Do not touch the production unit template, restart the shared user manager, reboot host or deliberately escape a process into a production cgroup; use mocks for those negatives here and a disposable VM/host for native boot/manager/escape coverage if separately authorized. If native identity/history cannot be captured reliably, report the blocker; no substitute PASS.
- Stage 3: extend existing opt-in `test_linux_managed_joint_acceptance.py` with fresh A/B processes and a separately pinned synthetic Owner service, two real HTTP Core containers, independent Owner and unrelated fixture witness. Reuse the local pinned image, unique IDs and private HOME; no new images pulled, production units/containers modified, permission expansion, or production restart/recover. Only fixture-only internal transaction callbacks may exercise recovery after Stage 1/2 pass and explicit scope remains satisfied. Verify before/after native identities, journals, grant behavior, task/lease artifacts, all cleanup. Record exact exit codes and test counts, distinguish skipped/mocked scenarios from native acceptance.
- Stop criterion for this design checkpoint: approved-scope acceptance conditions, negatives and test topology recorded; no implementation or test PASS claimed here. Next implementation must prove the receipt writer/consumer and actual native continuity feasibility before exposing any mutation entry. Preserve the existing formal read-only validate command; no production restart/recover and no Git commit/push/release. Full per-platform and same-SHA release gates remain separate.

### 11.6 Native systemd evidence review (2026-12-04)

Official D-Bus documentation confirms that the Manager interface exposes
`UserspaceTimestampMonotonic`, `NJobs`, `NInstalledJobs`, `NFailedJobs`
and `ListJobs`. The Unit interface exposes the current `Job`, `InvocationID`,
`CollectMode`, `NeedDaemonReload`, `FragmentPath` and `DropInPaths`; the
Service interface exposes `NRestarts`, `ExecMainStartTimestampMonotonic`,
`ExecMainExitTimestampMonotonic` and `ControlGroupId`. These are candidate
evidence fields, not yet an accepted receipt schema. Verify that the user
manager reports a nonzero, stable `UserspaceTimestampMonotonic` before relying
on it. The current prototype's manager tuple (boot ID, UID, bus ID, systemd1
unique name, manager PID and /proc start time) is stronger than PID alone and
remains the fallback candidate if the Manager timestamp is unavailable.

The installed template `linux/deployment/linux/serverfs-agent-bridge@.service`
currently specifies `Restart=on-failure`, `RestartSec=2s`,
`TimeoutStopSec=45s`, `KillMode=control-group`, and
`WantedBy=default.target`. The receipt must pin the effective registration,
not only these selected values: include a digest of the exact FragmentPath and
all DropInPaths plus a digest of the effective executable/configuration
properties, without persisting raw process arguments or environment secrets.
Also capture and validate `NRestarts`, `CollectMode`, `RestartUSec`,
`TimeoutStopUSec`, `UnitFileState`, activation/dependency edges
(`TriggeredBy`, `Triggers`, `OnFailure`, `OnSuccess`, `Refs`) and the
target Unit's current Job. Use `ListJobs` as an independent check for a
currently queued job. Do not require a globally unchanged `NInstalledJobs`
without accepting its false-refusal effect on unrelated user units.

Systemd may garbage-collect an inactive Unit when it is no longer referenced;
unloading loses its execution result and runtime statistics. Therefore B must
perform a non-loading `GetUnit` lookup first and refuse if the exact loaded
object, old `InvocationID`, monotonic execution history, or registration
identity is absent or changed. Never call `LoadUnit` to reconstruct history.
The default `CollectMode=inactive` must remain unchanged; do not add a live
helper, test-only pin, or retention override to make the test pass.

Prototype review and native continuity result (2026-12-09):
- `_linux_stop_receipt_prototype.py` now requires the exact captured nonzero
  post-stop `InvocationID`; cleared, empty or zero history is refused.
  `REGISTRATION_FIELDS` includes `NRestarts`, `CollectMode`, executable and
  environment properties, and automatic activation/dependency edges. The
  remaining registration-fingerprint gap is content hashing of the exact
  `FragmentPath` and every `DropInPaths` file; current hashing covers their
  reported paths/properties, not file contents.
- `test_linux_stop_receipt_prototype.py` now runs fresh-process A/B/C
  verification for both transient and runtime-file fixtures, with a 65-second
  no-helper/no-hold interval.
- Native run 2026-12-09: the opt-in test exited 0, `2 passed in 134.34s`.
  Both fixtures established `LIVE_PIDFD_CGROUP_STOP=PASS`, but independent
  non-loading `GetUnit` observation and receipt verification were refused
  immediately after stop and again after 65 seconds because the native Unit
  history was unavailable. Both reported
  `CROSS_PROCESS_CONTINUITY=NOT_VERIFIED`; both exact fixture cleanups passed.
  The pytest pass means the refusal-or-proof experiment behaved as designed;
  it is not a recovery acceptance.
- This demonstrates that a real stop can be proven in process A while process
  B cannot independently revalidate the systemd Unit history after stop under
  the tested transient and runtime-file registrations. Do not call
  `LoadUnit` to reconstruct history, change `CollectMode`, add a retention
  pin/live helper, or expose a recovery mutation entry. Cross-invocation Linux
  recovery remains `NOT_VERIFIED`. Any alternative must prove that every
  possible service start invalidates the receipt before the main Owner process
  can execute, and must independently verify manager, registration, jobs,
  cgroup, Core set, leases and guards after Unit GC; this is a design proposal,
  not an approved implementation.
- A separate test-only `ExecStartPre` start-generation receipt prototype was
  investigated. The initial helper incorrectly called the nonexistent
  `org.freedesktop.systemd1.Manager.GetId`; this was corrected to
  `org.freedesktop.DBus.GetId`. The first native run then showed systemd clears
  `ControlGroup` after stop; the prototype was changed to use the captured
  cgroup path/inode and check for an absent or empty cgroup. A second native run
  still failed to observe `stop-receipt.json`; the 65-second independent
  verifier and second-start invalidation checks were not reached. The exact
  synthetic unit/runtime files were cleaned and the manager later reported the
  fixture `not-found`/inactive with no failed unit remaining. The untracked
  prototype was removed. No product code or installed unit was changed; this
  experiment receives no acceptance credit and Linux recovery remains
  `NOT_VERIFIED`.
- `test_linux_admission_continuity_prototype.py` demonstrates that the
  existing activation baseline is receipt-blind. The Shared commit marker
  fences new Core HTTP requests and Bridge signed IPC while a Shared
  transaction is pending/failed, but it is not a stop receipt and does not
  prove old provider execution has terminated. Receipt invalidation must be
  checked by every future mutation/admission path before any recovery entry is
  exposed.

Linux implementation-order verification (2026-12-07): source inspection confirms
`apply_shared_activation` writes Owner `applied` first, then Core `applied`
journals in sorted Core ID order, and only then atomically writes the global
`committed` marker. This matches R12; no product order change is warranted.
Fresh-process crash tests now terminate the transaction child with `os._exit`
after Owner `applied`, after the first Core `applied`, and after the final Core
`applied` but before global commit. New interpreters exercise the real Core HTTP
middleware and Bridge `owner_admission`: pending/failed markers deny both, and
a committed marker admits only after all journals are applied. This proves the
journal-boundary admission fence; it does not prove old provider execution has
terminated or validate receipt invalidation/recovery. Keep those as separate
gates.

Cross-platform journal-boundary verification (2026-12-07): macOS and Windows
intentionally publish the sorted Core `applied` journals before Owner `applied`,
then the global `committed` marker. Native `test_shared_commit_crash.py` tests
hard-exit after each of those three publications and exercise the normal commit
positive control in separate interpreters. Both real Core HTTP middleware and
Bridge owner admission deny pending/failed state and admit committed state;
invalid API keys remain denied and the dead process releases both lock types.
macOS: 13 combined crash/gate tests passed in 1.76s; Windows: 18 in 9.36s.
Ruff lint and format checks passed on both new files. Preserve the existing
platform-native ordering; the shared invariant is global commit before ordinary
admission. These fixture callbacks do not prove native provider stop or receipt
recovery.

Native semantics references: [pidfd_open(2)](https://man7.org/linux/man-pages/man2/pidfd_open.2.html), [cgroup v2, populated](https://docs.kernel.org/admin-guide/cgroup-v2.html), [systemd.kill](https://www.freedesktop.org/software/systemd/man/latest/systemd.kill.html), [systemd.service](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html), [systemd D-Bus unit state, timestamps and jobs](https://www.freedesktop.org/software/systemd/man/latest/org.freedesktop.systemd1.html).

## 12. B3 native migration acceptance checkpoint (2026-12-07)

This checkpoint supplements the earlier B1/B2 implementation notes. It records selected B3 migration and lifecycle evidence only; it does not declare Gate B complete.

### Native acceptance completed

- **Windows Owned + dual Connector migration:** all migration/restart/cleanup markers PASS using the actual v0.27 runtime and real Windows Task Scheduler with local dummy WindowsApplication providers. The worker did not expose a separately verifiable numeric exit code; retain the marker evidence without overstating that detail.
- **Windows File-only + dual Connector migration:** exit 0, 21/21 markers PASS. SHA-pinned published v0.27.0 wheels, real Task Scheduler, active-Connector refusal, interrupted migration protection, retry, durable manifest/credential retention, Core/Connector restart isolation and exact cleanup.
- **macOS Owned + dual Connector migration:** exit 0, one isolated worker passed. Real published v0.27 wheels, signed App/LaunchAgents and local dummy Cloudflare/OpenAI processes; identity, credential, App and cleanup checks PASS.
- **macOS File-only + dual Connector migration:** exit 0. Published v0.27 Core wheel SHA verified; signed App/LaunchAgents, migration refusal/retry, Connector manifest/credential preservation, Core restart isolation and fixture cleanup PASS.
- **Linux Owned native migration:** exit 0, one isolated worker passed. Docker candidate image, random Compose project and transient user systemd Owner; migration, activation fence, no legacy adoption and cleanup markers PASS.
- **Linux Owned + dual Connector managed restart:** exit 0, one native Docker/systemd test passed in 219.78s. Core-only, mount change, coordinated restart, kernel RO, Owner alias revocation/restoration, disable/re-enable and cleanup markers PASS. Run this test from the Linux Core .venv, not agent_bridge/.venv, because its authenticated Core probe requires the pinned mcp==2.3.0 dependency.
- **Linux File-only + dual Connector migration:** one native Compose migration test passed in 65.93s; all migration, credential/image/host authority retention, Connector restart isolation and cleanup markers PASS. The runner did not separately print the numeric exit code; no failure was reported under pipefail.
- Final targeted Ruff checks for the Linux acceptance/migration harnesses, macOS migration harness and Windows Scheduler harness all exit 0.

All provider processes in these migration fixtures were local dummies. No actual Cloudflare/OpenAI provider traffic, production service changes, vote project changes or Git writes occurred.

### Remaining Gate B / Gate C work

- Canonical installed Linux `serverfs-agent-bridge@.service` lifecycle proof remains open. The new opt-in fixture now installs the exact shipped template through the production installer, verifies two starts/stops with PIDFD/cgroup evidence, and is restricted to a clean GitHub-hosted runner; it is wired into `integration-candidate.yml` after the persistent rollback test. Local safe-default collection skips before host access. CI now requires a single named non-skipped successful JUnit case. The gate remains open until the hosted candidate workflow passes; never force it onto the shared development/production user manager.
- Windows candidate workflow now explicitly runs the four Shared crash cases and the adjacent gate suite when the runner has an ordinary-user SID; the existing hosted built-in Administrator ACL refusal branch explicitly reports that neither Scheduler rollback nor crash acceptance ran. Separate ordinary-user same-candidate evidence remains mandatory in that case. Do not relax private-owner checks to obtain a green hosted run.
- Actual external ingress/provider acceptance remains open. Local dummy Connector lifecycle tests do not prove a live Cloudflare/OpenAI route.
- GitHub refs feat/v0.28.0-contract, feat/v0.28.0-linux, feat/v0.28.0-macos and feat/v0.28.0-windows all compare identical to frozen contract commit c1ac26ba2f86ea286beb5b0556c20ee9668d7678. No v0.28.0 PR, combined status check or push-triggered workflow run exists. VPS and WorkPC local worktrees remain dirty and unstaged; current platform changes are not on GitHub and have no same-SHA CI evidence.
- Integration branch, candidate metadata, full cross-platform CI and same-SHA conformance remain Gate C. Commit, push, PR, workflow dispatch, tag, publication and deployment still require explicit authorization.
