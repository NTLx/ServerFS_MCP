# v0.28.0 active development plan

Status: integration and documentation cleanup; previously approved release remains held until documentation review and exact-successor validation. This is a working plan, not an acceptance record. Actual outcomes and open release gates live in the [release checklist](../v0.28.0-release-checklist.md). Detailed development history, decisions, negative fixtures and original R01–R12 stop-proof design are preserved at [the pre-cleanup plan](https://github.com/NTLx/ServerFS_MCP/blob/704a98722f66f7e1aa32be13d3cf632646534b27/docs/plans/dev_plan_v0.28.0.md).

## Goal and binding sources

Install once; edit authoritative private policy; restart the selected instance. Preserve immutable installation identity, independent component ownership, credentials, precise mounts, task/result/approval state and leases. No hot reload, central manager, remote config mutation or shared runtime code.

- [Current architecture](../architecture/v0.28.0-configuration-deployment-decoupling.md)
- [Normative lifecycle contract](../../contracts/v0.28.0/configuration-lifecycle.md) and [acceptance vectors](../../contracts/v0.28.0/configuration-lifecycle-vectors.json)
- [Invariants](../maintainers/invariants.md), [workflow](../maintainers/workflow.md) and [operator guide](../managed-instance-operations.md)

## Delivery scope

| Outcome | Requirement |
| --- | --- |
| P0-01 | Common public contract and black-box scenarios; no shared runtime implementation |
| P0-02 | Private administrator TOML, read-only validation, scoped restart and truthful configured/effective status |
| P0-03 | Owned policy derivation, independent Shared owner authority, exact signed grants and existing native v1 scope |
| P0-04 | Preflight before disruption; serialize, fence, prove required stop, publish coherently, verify readiness, fail closed |
| P0-05 | Fresh installation and explicit forward migration from v0.27.0 for supported topologies; no cross-version downgrade |
| P0-06 | Native and applicable provider/ingress acceptance, independent builds and exact integrated SHA, matched distribution and docs |

Linux keeps Docker Core/Connectors and host user-systemd Bridge; only the selected Core is recreated from its existing image when exact mounts change. macOS retains signed App/SMAppService, TCC and native IPC. Windows retains current-user Scheduler, Job Objects, protected DACL and Named Pipe. Keep platform-specific limitations explicit. Ordinary descendant process containment is required; deliberate same-UID/SID escapes and independent non-descendant daemons are outside its guarantee. Never infer prior provider stop from terminal task state or a new process. Linux Shared Owner's narrowly verified stop-proof path is not a general recovery API; unknown/partial generations remain fail-closed.

## Remaining work

1. Preserve the approved Gate B scope and evidence limits: actual public Connector ingress is deferred to authorized production migration; general recovery remains fail-closed and unavailable. Do not expand architecture or relabel unverified cases as passed.
2. Complete the documentation/archive cleanup, verify current links, Plugin, contract checks and actual bilingual site build. Recheck unsupported/retained legacy paths.
3. Review combined diff; obtain authorization for integration commit/push as required. Repeat exact-SHA CI and eight-asset bundle gate for the successor.
4. Once documentation and exact-SHA gates pass, honor the recorded release authorization and hold conditions in the checklist. Production migration requires separate approval. This plan is not itself an authorization.

Each platform owns its code/tests and native verification. Use direct deterministic operations for research, edits, review and acceptance; delegate only bounded host execution unavailable through direct interfaces. Preserve unrelated work. Keep this plan concise: record actual evidence once in the active checklist/ledger and archive completed development history through Git. Do not copy old checkpoints back into current guidance.
