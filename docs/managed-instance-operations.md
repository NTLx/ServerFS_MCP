# Managed instance configuration and restart

This guide documents the local administrative interface introduced for the v0.28.0 configuration-lifecycle work. It does not add a remote MCP configuration tool.

Run the command on the host that owns the instance, not inside the Core container. If `serverfs` is not installed on the host PATH, invoke the platform project entry point from the repository root: `uv run --project linux serverfs ...` on Linux, `uv run --project macos serverfs ...` on macOS, or `uv run --project windows serverfs ...` on Windows.

## Daily workflow

Locate the effective administrator configuration:

```sh
serverfs instance config-path --instance <instance-id>
```

Edit that file with a local editor, then apply it:

```sh
serverfs instance validate --instance <instance-id>
serverfs instance restart --instance <instance-id>
serverfs instance status --instance <instance-id>
```

`validate` is an optional read-only preflight. `restart` always performs its own validation; running `validate` first is not required.

The `instance-id` is the managed Core instance identifier. It is not a Connector ID or a Shared Bridge ID.

## Command semantics

| Command | Behavior |
| --- | --- |
| `config-path` | Prints the private administrator configuration path used by the instance. |
| `validate` | Parses and validates the current candidate configuration and its local security/deployment constraints without stopping services. |
| `restart` | Validates, compares configured and effective state, coordinates the required native components, applies derived policy, then verifies readiness. |
| `status` | Reports configured/effective state and whether unapplied changes remain. |

`config-path` returns one path on stdout. `validate`, `restart`, and `status` return one JSON object on stdout (`--json` is accepted explicitly; JSON is the default); diagnostics go to stderr. These host-local administrative commands are separate from MCP stdio serving.

A normal successful apply returns exit code `0`. Exit code `5` with reason code `CONFIG_CHANGED` means the administrator configuration changed again while the operation was in progress; inspect `status`, review the latest file contents, and run `restart` again. For Core instance commands, exit code `5` with reason code `BUSY` means another activation currently holds the instance lifecycle lock; do not retry in a tight loop—wait for it to finish, then inspect `status` and retry only if the configuration is still pending. Other non-zero results mean the operation was refused or failed; do not treat them as successful application.

## Shared Bridge Owner

A Shared Bridge Owner has a separate lifecycle from any one Core. When changing owner-level policy, restart the Owner and its complete attached Core set:

```sh
serverfs owner validate --bridge-id <bridge-id> --json
serverfs owner status --bridge-id <bridge-id> --json
serverfs owner restart --bridge-id <bridge-id> --json
```

`status` observes the verified live topology without requiring idle Agent tasks or acquiring writer leases. `validate` additionally checks restart preconditions, including task and lease readiness. Both are read-only with respect to configuration and service lifecycle. A successful observation of a pending configuration does not mean it has been applied. An unverified or failed topology must not be reported as healthy or applied.

This operation is distinct from `serverfs instance restart`. The latter applies one named Core's configuration; the former coordinates the Shared Owner's policy and all attached Cores. Do not manually edit generated Core Grants, Core Bindings, or other derived authorization files.

The Owner restart command is intended for a clean, previously applied topology. If an interrupted operation leaves a pending or failed Shared commit, do not retry blindly or delete generated state. Cross-invocation recovery is deliberately not exposed until native stop-continuity evidence is sufficient on that platform; preserve the state for an explicit recovery procedure.

## Platform behavior

The command semantics are common; the implementation remains platform-native.

- **Linux:** Docker-first. A configuration change that leaves bind mounts unchanged can restart the existing Core container. A change to the mounted workdir set or mount flags may recreate only the Core container using the existing image and persistent state. The Agent Bridge remains a host-managed service; Core must not receive Docker Socket access.
- **macOS:** Uses the existing signed application and SMAppService/launchd registration. Ordinary configuration changes do not re-sign or re-register the application. Only affected Core/Bridge components are coordinated.
- **Windows:** Uses the existing Task Scheduler, Job Objects, Named Pipe identity and private DACLs. Ordinary configuration changes do not recreate the Python environment or re-register stable scheduled tasks. No WSL dependency is introduced.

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
