# v0.28.0 configuration lifecycle contract

Status: **development target; not deployed behavior**. Baseline v0.27.0 at `666cc04e015ae2cca908cfbf1a6008fbda046d17`. Implements the [ADR](../../docs/architecture/v0.28.0-configuration-deployment-decoupling.md) and [Plan](../../docs/plans/dev_plan_v0.28.0.md). MUST/MUST NOT are normative for supported named persistent instances. Standalone stdio retains existing behavior. Preserve all v0.27.0 externally advertised features and refusals unless a separate approved delta says otherwise.

## 1. Administrator inputs

One authoritative private `serverfs.toml` per Core/Owned pair. Shared Bridge owner has a separate owner-admin policy and explicit per-Core attachment scope. Platform-specific owner fields and derived formats remain local; owner may retain existing private JSON parser. No duplicated independently editable Owned policy. Never use a generated binding/grant as administrator input.

Preserve the existing TOML vocabulary: `[server]`, `[defaults]`, `[[workdirs]]`, optional `[agent]` and existing provider/ACP/proxy/action substructures. Workdir keys: `alias`, `path`, `description`, `read_only`, `agent_mode`, `agent_runtimes`, `repo_ops_enabled`, `repo_actions`. Native baseline defaults include `allow_hidden`, `max_read_bytes`, `max_read_lines`, `max_write_bytes`, `binary_transfer_enabled`, `max_binary_transfer_bytes`. Preserve existing platform bounds/defaults and provider options. `read_only` defaults true, Agent disabled, Repo Ops disabled. An Agent workspace-write root must be explicitly writable; disabled Agent cannot carry runtime allowlist. Alias regex remains ^[A-Za-z][A-Za-z0-9_-]{0,31}$; native absolute existing root and native identity required, no parent traversal or redirected components. Reject duplicates, wrong types and unknown keys, including arbitrary env interpolation. Preserve strict cross-validation of enabled providers/profiles and action integrity pins.

Linux TOML MUST preserve all effective legacy env-slot policy dimensions and limits, including per-workdir hidden, size, binary, default-deny and extra-deny controls, using existing lower-case policy field names (`allow_hidden`, `disable_default_deny`, `extra_deny_globs`, `max_read_bytes`, `max_read_lines`, `max_write_bytes`, `binary_transfer_enabled`, `max_binary_transfer_bytes`); list-valued globs are arrays of strings, not dotenv strings. Global extra denies remain a floor; no bypass of reserved names. Preserve Linux slot cap (16); assign slots through platform-local derived mapping, stable for unchanged roots. Native macOS/Windows retain existing supported default/per-workdir scope; do not silently introduce deny bypass or claim Linux-specific knobs there. Actual parser review must enumerate platform-specific fields and precedence in each runbook before implementation. Existing experimental feature env overrides remain supported only where documented and cannot override security policy. Ordinary workdir policy has no conflicting env override after migration.

Linux .env is deployment-only. Native path validation must be performed by actual host filesystem APIs, not merely lexical cross-platform parser. No secret/provider credential, token, arbitrary caller-controlled executable/argv or service endpoint in mutable workdir policy. Operator-owned existing runtime and Repo Ops profiles remain subject to their existing constraints. File-only configuration does not require Bridge credentials or runtime installation.

## 2. Local operator interface

Canonical new CLI grammar: `serverfs instance {config-path|validate|restart|status} --instance ID`. The installed host-local management entrypoint may be implemented as a platform-local executable/module with the same verbs and explicit selection, documented invocation and no implicit default target. Provide a stable operator-facing invocation in each platform's runbook. No MCP tool or network management endpoint. Shared owner management is an independently authorized local invocation selecting the owner by explicit Bridge ID (not through attached Core's restart). It uses the same validate/restart/status semantics; native grammar is platform-local.

- config-path: absolute path to authoritative editable file, local trusted operator only; no secret output.
- validate: read-only, no stop/start, grant publication or config mutation. Validate exact candidate and affected scope; not a reservation, restart revalidates.
- restart: one operation includes validation, safe reconciliation and actual readiness verification. Refusal is nonzero. No mandatory separate validate. No auto-build/pull/install/credential rotation.
- status: report configured versus loaded state, actual component readiness and whether change is pending/failed. Do not confuse disk digest with loaded runtime evidence. Provide `--json` for validate/restart/status; JSON stdout is one object, diagnostics stderr. Do not emit raw secrets, private roots, action argv or credential-derived hashes. config-path does not require JSON.

Target JSON envelope (additive fields allowed, no new public MCP schema):
```json
{
  "schema_version": 1,
  "target_kind": "core",
  "target_id": "example",
  "operation": "status",
  "outcome": "ok",
  "configuration_state": "applied",
  "configured_revision": "opaque-revision",
  "effective_revision": "opaque-revision",
  "affected_components": [],
  "components": [{"kind":"core","id":"example","state":"ready","effective_revision":"opaque-revision"}],
  "reason_code": null
}
```

target_kind core/bridge; operation validate/restart/status; outcome ok/refused/failed; configuration_state applied/pending/invalid/applying/failed/unknown. A stopped/unverified component must not be represented as ready. Component state ready/stopped/starting/failed/unknown; component kind core/bridge/connector/sidecar. Component revision is opaque or null when absent/unverified; component revisions need not equal global revision, but status must verify the compatible expected component projection. Configured/effective revision is opaque non-secret identifier or null; same valid effective policy should have stable revision across unchanged restarts (platform-local generation or safe normalized digest); never expose a digest of secret inputs, raw paths or low-entropy private policy to remote clients. Local status may report redacted failure reason. Validate success can still mean pending; restart success MUST mean applied and relevant readiness verified. If config changes during restart, either refuse or apply captured snapshot and return pending/nonzero (not applied to current file). Status observation itself may succeed while reporting pending/failed; CLI callers inspect configuration_state. No-op restart may restart selected Core, must not reinstall or touch unrelated services.

Exit status: 0 successful operation (restart only when applied); 2 invalid config/CLI input; 3 refused unsafe or unauthorized transition/unsupported scope; 4 apply/readiness failure; 5 busy/concurrent or pending newer edit. Existing platform shell exceptions may be mapped to these codes at management boundary. Stable reason codes: INVALID_CONFIG, PRIVATE_INPUT_UNSAFE, ROOT_CONFLICT, OWNER_AUTH_REQUIRED, COMPONENT_NOT_INSTALLED, UNSAFE_TASK_STATE, BUSY, CONFIG_CHANGED, ACTIVATION_FAILED, GENERATION_MISMATCH, NOT_VERIFIED. Use precise redacted details; do not leak secrets/absolute roots via public MCP errors.

## 3. Reconciliation and change classification

MUST compare normalized effective component projections and actual installed topology/mount definitions, not raw text. Metadata/file-only policy -> Core; Bridge-sensitive changes (root, alias, access, mode, runtime, actions, deny where applicable) -> authorized owner policy + dependent Core, with no unnecessary Bridge restart for Core-only changes. Proxy/provider settings -> Bridge only when scope allows. For Linux exact mount source/target/RO changes -> recreate selected Core from existing verified image; otherwise keep container identity for policy-only restart. No broad mounts, implicit dependencies, image rebuild/pull, Docker socket or changed unrelated container IDs. Preserve native job/registration/credential identities. Connector unchanged when safe; narrowly pause only when existing guard requires; no new Tunnel or session replay promise.

An installed Owned Bridge can be disabled/re-enabled by policy within existing installed topology; enabling an uninstalled owner/runtime is refused with COMPONENT_NOT_INSTALLED. Shared Core restart never operates owner; owner approval is required for any change to exact Bridge-backed binding, including removal/narrowing when required by current matching. No implicit widening or silent intersection. Preserve macOS Shared limitations and v1/v2 selection. Identity, owner, IPC endpoint, port/host/auth/Connector type, service account, package/credential changes are separate explicit operations.

## 4. Transaction, authorization and recovery

Trust boundary: administrator control logic outside MCP request handling; Core must never issue or mutate owner grants. Securely open trusted private files/directories, reject unsafe permissions, symlink/reparse/hardlink attacks as applicable, workdir overlaps and private state exposure. Capture validated bytes, canonical native directory identity and exact policy snapshot; revalidate identity at activation. Same-user OS permissions alone cannot isolate an unrestricted Agent; actual provider/native containment must be tested, unsupported unsafe configuration refused. Never claim security against arbitrary same-user code without enforcement.

Order:
1. serialize selected instance/owner and overlapping-writer inventory checks; validate candidate without stopping;
2. for valid change, fence affected admissions, reconcile active tasks/leases, prove quiescence and provider termination when required;
3. publish complete private derived generation, durably mark applying/failure as needed; reject mixed generations and automatic stale activation, even on restart/reboot;
4. start/verify owner then dependent Core as needed; verify real authenticated MCP and actual permissions, mounts/native identity, readiness and ingress independently;
5. mark applied only on successful observed outcome. Recheck configured snapshot; if a later edit exists, report pending.

Invalid preflight does not stop old service; status must clearly say old authority still applies, including when requested revocation failed validation. Once affected access is fenced, no automatic permissive fallback; if failure prevents proof of quiescence, preserve recovery guard and report not applied, do not pretend revocation succeeded. Explicit operator recovery uses fresh validation. Atomic publication and durable generation markers are internal, not shared runtime code.

Signed-v2: stable Core/key identity and independent owner-approved methods/aliases, exact current policy digest; current grant validated for each request, replay/freshness checks preserved; old envelope/binding rejected after revocation, no downgrade. Existing credential bytes retained during ordinary updates. No task methods on Repo-only alias. macOS Owned v1 retains its native checks. Cross-Core and foreign root isolation are mandatory.

## 5. Tasks and durable state

Metadata-only Core restart must preserve Bridge process/tasks when unaffected. When owner restart would disrupt unrelated active tasks, refuse until safe or require separately scoped operator action. Removed/rebound/renamed root, narrowing access or disabling runtime must not grant old work any new authority. Drain, stop or refuse; verify process exit before accepting revoked writer authority as ended. Task/result/approval/session/idempotency records remain associated with original native root identity and Core scope; old alias/approval/key never authorizes replacement root. Current authorization gates historical reads. Preserve leases/recovery guards, task stores, partial result spools and ownership. Never reset state to make a migration pass; signed-v2 continuation and Windows signed retry remain unavailable under v0.27.0 scope.

## 6. Acceptance and release

[Machine-readable vectors](configuration-lifecycle-vectors.json) define black-box scenarios, not executed tests. Each platform maps fixtures to its supported topology and native root format; no common runtime imports. Include real allowed/denied MCP behavior, exact SHA/version, commands, before/after component identity and durable state evidence. Unit/fake tests do not replace native acceptance. Migration from v0.27.0 must preserve identity, state and permissions; one-time binary upgrades may be necessary, subsequent policy restart never redoes them. No silent legacy env precedence or auto rollback to broader authority. Maintainer scope decision (2026-12-09): version support is forward-only. Fresh current-version installation and v0.27.0-to-v0.28.0 upgrade are required; reverse version migration, historical-version maintenance and downgrade acceptance are explicitly out of scope. Preserve failed-upgrade safety and same-version recovery; existing historical rollback evidence is not a compatibility guarantee. Gate A freezes these public semantics after review; Gate B is native implementation/evidence per platform, Gate C exact-SHA integration, Gate D explicit release approval. Any contract change requires central review before independent implementation. No production changes authorized by this contract.
