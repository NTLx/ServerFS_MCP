# Managed instance configuration and restart

This guide documents the v0.29.0 local administrative interface for existing managed instances. It does not add a remote MCP configuration tool. Use the matching verified release and the installed CLI; do not apply these instructions to an older instance or treat an unpublished candidate as stable.

Run the command on the host that owns the instance, not inside the Core container. If `serverfs` is not installed on the host PATH, invoke the platform project entry point from the repository root: `uv run --project linux serverfs ...` on Linux, `uv run --project macos serverfs ...` on macOS, or `uv run --project windows serverfs ...` on Windows.

## Daily workflow

Replace `blue` with the actual managed Core ID. Locate the authoritative administrator configuration:

```sh
serverfs instance config-path --instance blue
```

Edit that file with a local editor, then apply it:

```sh
serverfs instance preview --instance blue
serverfs instance validate --instance blue
serverfs instance restart --instance blue
serverfs instance status --instance blue
```

`preview` is a read-only impact summary. It reports configured/effective revision agreement, whether a restart is required, the Linux Core container action when known, and a field-level effective-to-configured capability diff when the running Core is reachable. The diff reads only the authenticated loopback `serverfs://capabilities` resource and reuses the native parser for the proposed configuration; it does not persist a second policy snapshot, dispatch MCP tools, call the Bridge/provider, or expose host paths and secrets. The native operator checks Core identity and its effective revision before and after the resource read. If identity, authentication or the proposed policy cannot be verified, the diff is explicitly `not_checked`. The capability diff is not a complete policy or restart-plan diff. `preview` is scoped to the selected Core policy and its observed capability projection; it does not produce a complete deployment diff for `.env`/Compose or independently managed Connector service settings, and `affected_components` is not a complete native service-restart list. Use the platform deployment runbook for Connector, tunnel, reverse-proxy and other deployment-level changes. Review aliases and runtime identifiers before sharing the report. Preview uses the observation-only owner preparation path, which checks durable task blockers when reconciling a changed owner policy but does not acquire existing writer leases. For an existing Owned policy transition, a verified nonterminal task or pending interaction is reported as `ACTIVE_TASK_CONFLICT` (`active_task_conflicts: detected`); other durable task/session/history blockers are reported as `DURABLE_TASK_STATE_BLOCKED`. Both produce `outcome: blocked` with a nonzero exit status. A task database failure, missing evidence, staged refusal or unsupported topology does not prove either category. `not_checked` is not evidence that no task conflict exists. Independent writer-lease availability and Connector health remain unverified. The actual restart retains all native lease and admission checks. `validate` is a deeper read-only preflight. `restart` always performs its own validation; running `validate` first is not required.

For troubleshooting, emit a redacted Core-scoped report:

```sh
serverfs instance support-bundle --instance blue
```

The command writes JSON to stdout and performs no file write or upload. If Core configuration preview fails, it still attempts independent native Bridge/Connector observations; unavailable evidence remains `not_verified`. Redirect the report only to an access-restricted local file. The report includes Core state and the configuration preview; raw process logs, private paths, credentials, grants, file contents, task IDs, prompts, results and provider payloads remain omitted. The embedded configuration preview can contain the selected Core's public workdir aliases and runtime identifiers; task and trace aggregates do not identify their individual workdir aliases. Review those labels and the instance ID before sharing. `native_observations.agent_diagnostics` is a bounded per-Core aggregate built from signed `task.list` discovery and signed `diagnostics.task` reads for up to eight recent tasks across authorized Agent-enabled aliases. Each diagnostic read is explicitly workdir-scoped and repeats the Bridge's durable Core/workdir task-owner check; the process-wide `diagnostics.snapshot` method is never used. Only counts and durations by fixed operation kind, plus lease, recovery and terminal outcome counts, are emitted. Missing or evicted traces are `partial`, additional pages are `truncated`, and failed or malformed evidence is `not_verified`. The top-level `agent_tasks` object contains only aggregate counts from signed, read-only `task.list` calls for Agent-enabled aliases: active, queued, starting, running, approval/question waits and pending interactions. `known`, `truncated`, `not_verified` and `not_applicable` distinguish complete, partial and unavailable task observations. These are point-in-time counts, not a quiescence proof. The `native_observations.runtime_readiness` field contains only allowlisted runtime names and their boolean availability, obtained through existing signed, read-only `runtime.list` calls for authorized Agent workdirs. The catalog is a deduplicated union across selected aliases and intentionally does not attribute a runtime to a specific alias; conflicting availability for the same identifier or any failed selected probe makes the whole observation `not_verified`. Probes are bounded and may perform local executable-version or existing IPC checks; they do not submit tasks, install/start providers or enumerate models. `known` means all selected probes returned a valid catalog; partial or failed evidence is `not_verified`. Runtime availability is a local adapter observation, not proof of account authentication, model availability or successful task execution. The `native_observations` field also adds bounded local evidence without serializing manifests, PIDs, paths or credentials. Linux reports the Bridge admission record phase and verified Connector container states; macOS reports local registration/process observations for independently owned components; Windows reports selected-instance Scheduler/process observations. `bridge.availability` reports `ready` only when native attachment checks and signed local `bridge.ping` succeed for all aliases in the verified applied attachment. `unavailable` requires local failure evidence; an unverified attachment, pending transition, or incomplete probe is `not_verified`. A successful Bridge probe proves local RPC only, not permission to execute other methods or public ingress. Connector process observations do not establish public ingress readiness. On all three platforms, `native_observations.guard_presence` reports metadata presence for the current Core's verified attached aliases only (at most 16); it does not read contents or acquire writer leases. The additive `native_observations.owner_guard_inventory` reports an independent Owner-wide inventory for every configured workdir, including Agent-disabled workdirs. It returns only bounded counts: `configured_alias_count`, `recognized_guard_artifact_count`, `matched_guard_artifact_count` and `unmatched_guard_artifact_count`. A recognized alias-hash artifact is matched when its filename corresponds to a currently configured Owner alias; legacy slot files and stale alias hashes are counted as unmatched. `configured_alias_count - matched_guard_artifact_count` indicates configured aliases without a matching artifact. No names, paths or payloads are exposed. Owner inventory examines at most 2,048 directory entries and 512 recognized guard artifacts; exceeding either bound or observing changing/unsafe metadata returns `not_verified`. Both observations use stable metadata-only snapshots and do not read file contents or acquire writer leases. The native checks reject redirected, multiply-linked, oversized or changing artifacts; Windows also verifies each artifact's current-user DACL. `known` is a point-in-time metadata observation, not proof of a valid guard, active lock owner, abandoned execution, quiescence or safe restart. Unavailable, unsafe or changing evidence is `not_verified`; disabled Bridge/file-only instances may report `not_applicable`. Writer-lease liveness remains unchecked because no uniform read-only query exists. An incomplete Connector inventory is `not_verified` or `truncated`; macOS Shared Core Connector ownership is `not_supported`. Review aliases and runtime identifiers before sharing.

The instance ID is the managed Core instance identifier. It is not a Connector ID or a Shared Bridge ID.

## Command semantics

| Command | Behavior |
| --- | --- |
| `config-path` | Prints the private administrator configuration path used by the instance. |
| `preview` | Reports revision agreement, restart impact, a live effective-to-configured capability diff when available, and the Linux container action when known; never applies configuration. |
| `support-bundle` | Emits a redacted JSON report with Core status, configuration preview, bounded native process/admission and signed Bridge RPC evidence, aggregate active-task counts, per-Core Agent task diagnostics, local Agent Runtime availability and Owner-wide guard artifact counts; task identifiers/content, raw logs and public ingress health are omitted. |
| `validate` | Parses and validates the current candidate configuration and its local security/deployment constraints without stopping services. |
| `restart` | Validates, compares configured and effective state, coordinates the required native components, applies derived policy, then verifies readiness. |
| `status` | Reports configured/effective state and whether unapplied changes remain. |

`config-path` returns one path on stdout. `preview`, `support-bundle`, `validate`, `restart`, and `status` return one JSON object on stdout (`--json` is accepted explicitly; JSON is the default); diagnostics go to stderr. These host-local administrative commands are separate from MCP stdio serving.

A normal successful apply returns exit code `0`. Exit code `5` with reason code `CONFIG_CHANGED` means the administrator configuration changed again while the operation was in progress; inspect `status`, review the latest file contents, and run `restart` again. For Core instance commands, exit code `5` with reason code `BUSY` means another activation currently holds the instance lifecycle lock; do not retry in a tight loop—wait for it to finish, then inspect `status` and retry only if the configuration is still pending. Other non-zero results mean the operation was refused or failed; do not treat them as successful application.

## Shared Bridge Owner

A Shared Bridge Owner has a separate lifecycle from any one Core. When changing owner-level policy, select the actual owner ID in place of `bridge-blue`. Validate, then restart the Owner and its complete attached Core set:

```sh
serverfs owner validate --bridge-id bridge-blue --json
serverfs owner status --bridge-id bridge-blue --json
serverfs owner restart --bridge-id bridge-blue --json
```

`status` observes the verified live topology without requiring idle Agent tasks or acquiring writer leases. `validate` additionally checks restart preconditions, including task and lease readiness. Both are read-only with respect to configuration and service lifecycle. A successful observation of a pending configuration does not mean it has been applied. An unverified or failed topology must not be reported as healthy or applied.

This operation is distinct from `serverfs instance restart`. The latter applies one named Core's configuration; the former coordinates the Shared Owner's policy and all attached Cores. Do not manually edit generated Core Grants, Core Bindings, or other derived authorization files.

The Owner restart command is intended for a clean, previously applied topology. If an interrupted operation leaves a pending or failed Shared commit, do not retry blindly or delete generated state. There is no general recovery mutation command. Linux Shared supports its documented native stop-continuity proof for eligible stopped owner state; other ambiguous or unproven prior generations remain fail-closed. Preserve state and use only a documented, independently verified procedure.

## Platform behavior

The command semantics are common; the implementation remains platform-native.

- **Linux:** Docker-first. A configuration change that leaves bind mounts unchanged can restart the existing Core container. A change to the mounted workdir set or mount flags may recreate only the Core container using the existing image and persistent state. The Agent Bridge remains a host-managed service; Core must not receive Docker Socket access.
- **macOS:** Uses the existing signed application and SMAppService/launchd registration. Ordinary configuration changes do not re-sign or re-register the application. Only affected Core/Bridge components are coordinated.
- **Windows:** Uses the existing Task Scheduler, Job Objects, Named Pipe identity and private DACLs. Ordinary configuration changes do not recreate the Python environment or re-register stable scheduled tasks. No WSL dependency is introduced.

### Narrow Linux upgrade recovery

The ordinary restart command does not choose a different image. The verified Linux recovery cases are narrowly limited to the [runbook's completed legacy File-only migrations and narrow recovery section](../linux/deployment/linux/README.md#completed-legacy-file-only-migrations-and-narrow-recovery): controller interruption after authenticated candidate readiness but before final commit, and missing Core alone after a completed schema-1/2 independent File-only migration and forward upgrade. Both require the current topology and policy to be independently verified. Do not generalize these cases to missing networks, pending policy, attached Owners, Connector/File Ingress loss or partial selector publication. Preserve the private evidence and refuse ambiguous recovery.

## Security and operational boundaries

- Treat the administrator configuration as a control-plane resource. Keep its file and parent directory private and writable only by the trusted local administrator.
- Never place the configuration directory inside an MCP-exposed writable workdir.
- Keep secrets and signing credentials separate from ordinary policy configuration.
- Do not edit generated runtime policy, Binding, Grants, service manifests or installation metadata by hand.
- Invalid configuration must be rejected before the current service is stopped.
- Permission revocation, workdir removal and path replacement can require affected Agent work to stop. Existing tasks must not silently inherit a replacement path or a broader policy.
- Do not delete task, event, lease, receipt or credential state to make a restart succeed.
- No hot reload, file watcher, central configuration service or remote MCP configuration mutation is part of this design.

If validation or restart refuses, inspect the redacted error and `status`, correct the administrator configuration, and retry. Do not bypass a refusal by weakening Bridge grants or platform-native filesystem isolation.


## Safe stop semantics

A task cancellation, Connector stop, Core stop and Bridge Owner stop are different operations. Select the narrowest scope and verify the resulting state.

| Intent | Existing operation | Boundary |
| --- | --- | --- |
| Cancel one Agent task | `cancel_agent_task` or the optional Agent Tasks App | Records cancellation and requests a bounded best-effort Provider/process stop. A `cancelled` status is not proof that the process exited or its writer lease/recovery guard was released. Verify cleanup; never clear a guard manually. |
| Close local ingress | Stop only the selected Connector using its platform-native operation | Stops that local Connector component, not external DNS/Tunnel configuration. Verify public ingress separately. Core and Bridge lifecycle remain independent. |
| Stop a File-only Core | macOS: named `stop --component core`; Windows: named `core ... stop`; Linux managed: no public stop command in this candidate | A Core stop closes its MCP sessions. It does not prove an Agent Provider process has exited. Managed Linux must not substitute raw Compose or systemd operations for a missing managed stop command. |
| Stop an Owned pair | macOS: `owned-stop`; Windows: stop the exact Core, then its exact Bridge after Core-offline verification | Stop the selected Connectors first. The Windows Bridge stop requires its dependent Core to be offline. Linux managed Owned currently has no public stop command. |
| Stop one Shared Core | macOS: `shared-stop --bridge-id <id>`; Windows: stop only the selected `core` component | Stops only that Core. It never stops the Shared Bridge Owner or peer Cores. Linux managed Shared currently has no public stop command. |
| Stop a Shared Bridge Owner | Owner-level operation only; Windows exposes the named `bridge stop` path after its dependent Core is offline | A Shared Core cannot stop its Owner or another Core. Current Linux and macOS Owner CLIs expose validate/status/restart, not a standalone Owner stop. Do not use raw service-manager commands to bypass this boundary. |

Use the [Linux runbook](../linux/deployment/linux/README.md), [macOS runbook](../macos/deployment/macos/README.md), and [Windows native operations guide](../windows/deployment/windows/native-operations.md) for exact platform command syntax. On Linux, selected-service `docker compose stop` instructions apply only to the explicitly non-managed Compose topology with its complete saved project/env/overlay selection; they do not authorize raw Compose operations against a managed named instance. The Windows legacy `serverfs service stop` is not a substitute for the named-component controller.

Before stopping a Core or Owner, account for active tasks, attached Cores, Connectors, writer leases and recovery guards. Unknown prior Provider execution remains unknown and fail-closed. A service stop is not a task-cancellation acknowledgement, and a task-cancellation acknowledgement is not proof of process exit. No forced kill, global cleanup, guard deletion or recovery mutation is part of this workflow.
