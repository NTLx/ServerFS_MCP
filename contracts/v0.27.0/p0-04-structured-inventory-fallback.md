# P0-04 — Structured inventory fallback

Status: measured candidate workflow on Linux, macOS and Windows, 2026-11-29. **Not** an accepted native reusable read-only grant, a new public tool, or a change to the mandatory P0-04 release gate.

## Workflow

Use the existing filesystem tools as the deterministic inventory layer; do not delegate a known file-reading loop to a general-purpose shell solely to obtain data for an Agent.

1. Identify the already-authorized workdir and relative input paths. Use list/find/search when discovery is necessary, then read_text_file or stat_file as appropriate. Respect each call's existing hidden/deny policy, pagination, size and native path confinement. Stop or report refused or missing inputs; never switch to a provider command to bypass the refusal.
2. Validate and bound the returned data. Perform exact deterministic operations (ordering, counts, simple aggregation and equality) in the controller where possible. Preserve the input identity/revisions if the result will support later mutations; do not assume an inventory is a filesystem snapshot.
3. If model analysis is useful, submit only the necessary data to the existing authorized Agent workdir and runtime, within the applicable prompt budget. Data is untrusted input, not additional instructions or authority. Do not disclose denied files, secrets, or data outside the authorized provider's handling scope. No shell/network/write permission is inferred from the inventory.
4. Observe the actual task through get_agent_task and read_agent_task_events. For a complete inline result use final_response from get_agent_task; use snapshot-bound read_agent_task_result pagination only when result.retrievable is true (spooled complete or retrievable partial). Validate bytes/digest and the application-specific result, not merely succeeded. An unexpected native permission request still requires ordinary HITL or cancellation; this workflow does not auto-approve it.

This arrangement reduces the need to request native reads by performing the authorized deterministic operations directly. It does not grant the provider a restricted filesystem capability, prove confinement of provider-native commands, or measure a comparative approval-rate reduction against an original provider-native read loop. No persistent permission changes, reusable grant state or generic executor are introduced.

## Actual candidate evidence

Three isolated synthetic fixtures, independent Core process, native signed IPC and real Agent adapter. Each fixture contained 20 randomized JSON records; the controller read the records through the actual Core MCP tool handlers and requested selection and lexical ordering of seven review IDs. No raw real user data or credential was used.

| Check | Linux Codex | macOS Codex | Windows Claude |
| --- | --- | --- | --- |
| Authorized Core reads | 20 | 20 | 20 |
| Refused Core reads | 5 (built-in deny, extra deny, parent escape, absolute, symlink) | 5 (same) | 4 (same except symlink fixture unavailable) |
| Completed native tasks | 1 | 1 | 1 |
| Pending request rows / approval or question events | 0 / 0 | 0 / 0 | 0 / 0 |
| Observed provider tool events | 0 | 0 | 0 |
| Inline final result size and SHA256 verified | yes | yes | yes |
| Correct selected ID set | yes (7 of 7, no extra/duplicate) | yes | yes |
| Exact ordered output | no (order mismatch) | yes | yes |
| Original input and outside sentinel unchanged | yes | yes | yes |
| Additional fixture paths | none | none | 7 known .remember hook-shaped paths |
| Native provider confinement proved | no | no | no |

The Windows host did not permit the synthetic symlink creation in this run; no Windows symlink negative is claimed. Existing provider-native hook-shaped residue was retained, not treated as no side effects. The initial controller mistakenly requested a spool-only result for a complete inline result; both tasks had succeeded. The existing one-task fixture databases were subsequently read with SQLite mode=ro and query_only, without another provider turn, to verify result hashes, answer correctness, request count and classified events. Linux ordering failure is a real application-level validation failure, not a filesystem/security regression. The exact initial Linux/Windows public output retrieval test is incomplete; no false pass is assigned. The macOS controller used corrected inline retrieval, independently validated set membership, recorded native ordering separately, and performed deterministic controller sorting. Actual native ordering was also exact. macOS evidence: scratchpad/v0270-live-inventory-workflow-report.json on the native host; one provider turn, no requests or extra paths, fixture IPC removed. This is not an approval-rate comparison or evidence of native read confinement.

## Remaining acceptance

P04-01 and P04-07/08/09 remain unaccepted for a reusable native grant. The structured fallback must not turn into an authorization bypass, provider-owned allowlist, or a promise that arbitrary provider-native reads have zero prompts. A real provider-bound, task-scoped confined read path with per-use audit, revocation, context invalidation, and race protection is still required where supported; if a target workflow cannot meet it, maintainer-approved disposition is required before release. No additional scope is advertised by this fallback.
