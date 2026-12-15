# v0.30.0 development plan — Filesystem Capability Enhancement

Status: implementation in candidate branch `integration/v0.30.0`. FS-02 and FS-03 are implemented in source, contracts and platform tests. FS-01 is explicitly deferred from v0.30.0 by the native feasibility decision; the existing no-move invariant remains unchanged. FS-04 is conditional on measured defects; FS-05 is deferred. Exact-SHA CI, version-matched assets, native migration and actual Host consumption are separate gates; measured evidence and remaining limitations are in the [acceptance checklist](../v0.30.0-release-checklist.md). Final-SHA automated gates and release authorization remain mandatory. This plan confers no release or deployment authorization.

## Goal and rationale

Expand the deterministic filesystem surface where it removes real AI workflow friction while preserving ServerFS's strongest properties: scoped Workdirs, native race-resistant path handling, revision-guarded mutation and structured MCP contracts. Do not turn the Core into a general executor, document renderer or storage/version-control platform.

Comparative inspiration: [Gemini PC Agent v1.6.1](https://github.com/AmajinXLab/gemini-pc-agent/tree/d9ee115447a0b3c7130b7b09038358aa573da3bb), notably its move_path, read_image, exact-text CRLF handling and undo/diff experience. Its path-based operations and best-effort undo are not a suitable security implementation for ServerFS. The review baseline is ServerFS [8d760df](https://github.com/NTLx/ServerFS_MCP/tree/8d760df098abb165ab2bc5443988cc8e13c65a4b); use the actual v0.29.0 successor at development start.

Binding references: [maintainer invariants](../maintainers/invariants.md), [workflow](../maintainers/workflow.md), [public contracts](../../contracts/README.md), [v0.28.0 lifecycle contract](../../contracts/v0.28.0/configuration-lifecycle.md), [v0.29.0 plan](dev_plan_v0.29.0.md). Current invariants expressly exclude move/rename/copy; this plan proposes a narrow exception only after the new public contract and native feasibility are reviewed. Do not silently weaken the current invariant.

## Scope and priorities

| ID | Priority | Outcome | Release intent |
| --- | --- | --- | --- |
| FS-01 | P0 (deferred) | Same-Workdir revision-aware move/rename | Excluded from v0.30.0; no public tool or weaker fallback |
| FS-02 | P0 | Native image delivery to multimodal MCP Hosts | Reuse existing binary-read authorization and bounded reads |
| FS-03 | P0 | Read-only bounded text change preview/Diff | Prefer current Git inspection or a narrow deterministic edit preview |
| FS-04 | P1 | Text encoding/newline compatibility | Only from measured real-world failures, no silent normalization |
| FS-05 | P2 | Revision-aware file history and restore | Separate feasibility/security decision; defer by default if complexity is not justified |

P0 defines the intended release scope, subject to contract review and native safety feasibility. If an outcome cannot be achieved with equivalent protections, narrow or explicitly defer it; do not ship a weaker implementation on one platform just to claim feature parity.

## Architecture and compatibility invariants

- One product, three independent implementations. Share only public schemas and external black-box acceptance. Linux retains Docker exact mounts; macOS retains native FD-relative semantics; Windows retains NTFS HANDLE-based checks, native revision and sharing semantics. Use native primitives, not forced cross-platform runtime reuse.
- All path-bearing channels use the same workdir resolution, deny/hidden/reserved-name rules and trusted root identity. No symlink/junction/reparse escape, unsafe hardlink modification or raw absolute path disclosure. No arbitrary host paths, caller shell, generic fetch or external image URL.
- Read-only remains default. New mutations require explicit existing writable Workdir authority, the mutation lock and applicable cross-process writer lease. No Agent fallback when deterministic operation refuses.
- Revisions are optimistic concurrency evidence, not content hashes or universal CAS against arbitrary external writers. Preserve atomic commit, metadata and failure reporting semantics; document the exact external-race limits for each platform.
- Binary/image transfer, Agent and Repo Ops remain independently gated. Existing upload/ingress sidecar isolation and network limits remain intact.
- Do not change existing tool schemas or frozen contract fixtures in place. Specify any additive public surface, annotations, outputSchema, registration/capability matrix and stable errors in versioned contracts. Update invariants only for explicitly approved exceptions.
- Preserve v0.28/v0.29 lifecycle and authority semantics. No new permanent component, hot reload or remote configuration administration.

## FS-01 — Revision-aware move/rename (deferred)

Decision for v0.30.0: **deferred**. No `move_path` tool, schema or platform implementation is included. The existing no-move invariant remains unchanged. The reviewed POSIX rename primitives cannot atomically bind source-name identity verification to publication; a concurrent replacement can cause a directory to be moved instead of the authorized regular file. A Windows handle-bound design alone does not establish the same public contract across all three platforms. Reconsider only after a defensible cross-platform source-object guarantee is available, or an explicitly approved narrower external-writer threat model is documented. No copy/delete fallback is permitted.

Future rationale if FS-01 is reconsidered: creating a replacement file and deleting its source is inefficient and can lose atomicity, metadata and user intent. A narrow deterministic rename would be justified only if native semantics support the required boundary.

Future-only candidate operation (not part of the v0.30.0 public contract; any re-entry requires a new contract review):

    move_path(workdir, source, destination, expected_source_revision)

Future MVP boundary if FS-01 is reconsidered: existing regular file, same workdir, same filesystem, destination absent; relative paths only. Source and destination must both be independently authorized under current policy. No overwrite, directory moves, cross-workdir transfers, cross-filesystem copy/delete fallback or recursive behavior. A future overwrite mode would require separately reviewed destination revision and native safe replacement guarantees, not just an overwrite boolean.

Future implementation requirements:
- Resolve source/destination against the same trusted root identity; secure both parent objects using owning-platform native primitives. Reject denied/hidden/reserved names, redirected components, unsupported types, overlapping/ambiguous identities and unsafe link cases.
- Hold the existing mutation lock and applicable writer lease over validation/publication. Verify expected source revision as close to publication as native semantics permit. Use atomic no-replace publication; never implement absent-destination enforcement as a check followed by a replacing rename.
- Preserve file identity/metadata to the extent guaranteed by the native operation. Return structured relative source/destination, committed outcome and current destination revision derived from the committed object. If commit is visible but post-commit durability/observation is uncertain, do not report an uncommitted failure or invite blind retry.
- Review Linux atomic no-replace primitive/filesystem support, Darwin equivalent, and Windows handle-relative native rename/share/identity behavior before choosing implementation. Refuse unsupported filesystem/primitive combinations. Explicitly define same-name and case-only rename (including case-insensitive volumes), cross-device, missing parent, busy and stale revision behavior; do not silently substitute weaker semantics.
- If the source identity cannot be safely protected under the documented external-writer threat model, refuse the operation on that boundary or defer the feature. Do not claim universal CAS.

Future re-entry acceptance: successful rename and subsequent stat/read, metadata and revision, stale revision, destination already present/concurrently created, read-only, denied source/destination, symlink/junction/reparse replacement, hardlinks, cross-device, case collisions, active Agent writer lease, commit/interruption and no-copy fallback. Run native race tests on each supported platform and prove no unauthorized side effects. Existing binary and text mutation behavior remains unchanged.

## FS-02 — Native image delivery

Problem: base64 or generic binary resources are not always consumed directly as images by multimodal Hosts. Start by examining existing download_binary_file and resource behavior and actual target Host rendering; add an image-specific tool only if there is a measurable capability/UX gap.

Candidate behavior: read an authorized regular image file under a binary-enabled Workdir and return standard MCP ImageContent alongside matching structured metadata where supported. No remote URL access, arbitrary MIME passthrough, filesystem writes or image editing. Use the existing secure bounded file-read pipeline and revision semantics, not a separate path opener.

- Restrict supported image formats initially to proven Host-supported raster formats (e.g. PNG/JPEG; decide any others from evidence). Validate content signature and format, not only filename. Reject malformed, oversized or unsupported data; enforce effective Workdir binary limits and bounded response size.
- Prefer original bytes when within limits. Do not introduce image decoding/resizing or a new dependency unless the target Host requires it. If decoding is necessary, add dimension/pixel/decompression bounds, metadata handling and adversarial fixtures; no arbitrary SVG or external resource loading.
- Avoid leaking private paths and raw bytes into logs. Do not widen binary capability for read-only or file-only deployments; read-only can read an image only when existing binary policy allows it.
- Define outputSchema, image block and metadata compatibility; do not break existing mixed binary result contracts. Keep fallback to existing binary download for unsupported Hosts.

Acceptance: actual image display in at least one target multimodal Host, authorized read-only use, structured metadata correctness, absent/disabled binary permission, denied path, corrupt/mismatched type, excessive size, concurrent file modification and safe resource bounds. Claim only measured formats/Hosts/platforms.

## FS-03 — Bounded read-only diff / edit preview

Goal: allow the operator or Host to review the impact of a proposed deterministic edit without writing a temporary file or running arbitrary commands.

First evaluate existing Repo Ops inspection and exact-edit validation. For Git-backed workdirs, reuse existing supported diff output rather than duplicate Git. For non-Git files, consider one revision-aware read-only preview using the same exact-match edit pipeline as edit_text_file, applying the edits in bounded memory and returning a limited unified diff, expected revision and counts/truncation metadata. Candidate interface and registration are subject to contract review.

Preview must check current revision and applicable edit eligibility, including write authorization if presenting an executable edit preview. Reuse text encoding/size checks and path policy; no new filesystem copy, lease reservation, state write or approval. A successful preview is not authorization, transaction or guarantee that later commit will succeed. Actual edit must revalidate everything. Bound input, edited result, diff output and computation cost; never log file bodies or diffs. Preserve existing errors for mismatch, ambiguous edits and stale revisions.

Acceptance: preview versus actual successful edit agree on content; file bytes, revision and persistent state remain unchanged after preview; stale/mismatched and oversized requests fail; new revision after preview refuses stale commit; Git and non-Git paths retain their respective authorization. Measure call/token savings over reading before/after separately.

## FS-04 — Text compatibility (conditional)

Audit existing UTF-8/BOM and newline behavior on all platforms. Collect actual Windows CRLF or legacy encoding failure cases before changing semantics. Prefer better error/hint messages and explicit opt-in semantics over automatic newline substitution. If non-UTF-8 support is justified, allowlist specific text encodings and require explicit selection; reject binary/invalid sequences, preserve BOM/newline style and exact-match counts, and enforce byte limits on encoded input/output. No lossy decoding or implicit rewrite of existing files. Preserve default strict UTF-8 behavior and existing schemas unless an additive contract is approved.

Acceptance: LF, CRLF, mixed endings, BOM, Unicode, invalid sequences, exact-match conflicts, output size and platform-specific metadata preservation. Defer if current behavior is adequate.

## FS-05 — History and recovery (research only by default)

Do not copy Gemini's best-effort pre-mutation snapshot stack. Reuse Git history where applicable. Determine whether non-Git deterministic file editing/deletion has enough demonstrated recovery demand to justify a new retention burden. Do not promise capture of provider, user or external-process writes.

If approved after feasibility review, restrict first implementation to explicitly enabled history for direct ServerFS regular-file mutations. Private storage must be outside exposed roots, with bounded per-file/total capacity, retention and explicit handling when snapshot persistence fails. Bind records to immutable root/instance identity, relative path, prior and committed revision or verified absence, operation and outcome. No raw credentials, broad recursive snapshots, hidden bypass or automatic restore. Crash handling must distinguish an attempted change from a committed one and avoid ambiguous replay.

Restore is a new authorized revision-checked mutation using the native pipeline and leases. Revalidate current Workdir/root/rights, current object revision (or proven absence), and snapshot integrity. Prevent restoring over newer user edits or into a remapped root; no unguarded overwrite or restoration of revoked authority. Prefer local operator control initially; any remote restore surface requires separate explicit approval.

Admission decision must cover retention/privacy, disk exhaustion, atomic publication and crash ordering, metadata fidelity, migration and deletion semantics, native race tests, user value vs existing backup/Git tools. If those cannot be met simply, leave FS-05 deferred. No generic Undo database, filesystem watcher or snapshot daemon.

## Implementation sequence and verification

1. Rebaseline against released v0.29.0 and relevant platform filesystem tests. Capture actual call flows and gaps. Review existing native primitives, supported filesystems and public contracts before approving additive schemas.
2. Record FS-01 as deferred with no public schema or registration. Freeze the minimal FS-02/03 contracts and shared black-box scenarios, including precise limitations and registration conditions. Implement in owning platform subtrees; independent native tests before integrating.
3. Evaluate FS-04 from user evidence and FS-05 against its admission gate. Do not expand filesystem scope or create extra persistence merely to complete a roadmap item.
4. Run contract and native regressions, actual Host image acceptance and concurrency/fault injection; validate v0.29.0 forward migration, docs/Skills and distribution at one candidate SHA.

Release definition of done:

- [ ] Every included filesystem feature has a reviewed public schema and native evidence, including refused and interrupted operations; existing 28-tool baseline combinations (plus any accepted v0.29.0 delta) remain compatible.
- [ ] No move/rename tool is registered in v0.30.0; the existing no-move invariant remains, with no copy/delete fallback or weaker single-platform implementation. Any future move requires a reviewed cross-platform source-object safety design and native race acceptance.
- [ ] Image delivery renders in an actual supported Host; resource ceilings, binary gates and error/metadata contracts hold.
- [ ] Diff/preview agrees with the edit pipeline and produces no mutation; all optional/deferred features and limitations explicitly documented.
- [ ] Independent Linux/macOS/Windows tests, native kernel/companion builds where affected, lint and relevant black-box security/contract fixtures pass; exact integrated SHA gates and version-matched artifacts per maintainer workflow.
- [ ] Fresh install and supported forward migration from v0.29.0 preserve identity, policy, credentials, task state and recovery fences. No cross-version downgrade; production rollout separately authorized.
- [ ] English/Chinese docs and version-matched Skills explain capabilities, limits and refusal handling. Record actual evidence, skips and residual risks; no source-only support claims.

## Explicit non-goals

No generic Shell or command execution, cross-workdir move/copy, recursive mutation, force overwrite, universal binary editor, unrestricted encoding conversion, generic URL/image processing, transparent file synchronization, general filesystem version-control system, GUI/browser automation, MCP aggregation, or new permanent management process. No broad cleanup of existing native implementations unrelated to a measured defect.
