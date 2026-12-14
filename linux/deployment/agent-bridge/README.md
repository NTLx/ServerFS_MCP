# Host Agent Bridge deployment

For ServerFS MCP v0.29.0 use the [Linux deployment runbook](../linux/README.md) and verified matching release artifacts. Bridge stays on the host so installed native runtimes remain accessible.

## Choose the mode

| Mode | Meaning |
| --- | --- |
| `disabled` | File-only Core; no Bridge installation or state. |
| `owned` | Dedicated owner with private runtime/state. Use the Linux signed attachment mechanism. |
| `shared` | Explicit same-host grants per authorized Core. A shared Core does not manage the owner. |

On Linux use the named provisioning/install modules, the per-owner user systemd unit and signed Compose attachment. Verify actual host/container socket peer identity; matching UID/GID alone is not authorization. New named deployments use managed staging and the local instance/owner policy workflow. The singleton scripts in this directory are not the managed installation path.

Enable Agent and Repo Ops independently per workdir. Repo Ops-only needs a ready Bridge, but not an available Agent provider. Keep credentials, bindings and `state.sqlite3` private, outside exposed workdirs. Independent owners must not overlap writable roots. Before work, verify attachment, allowed methods/aliases and a negative authorization case. Before stopping or retiring an owner, check dependent Cores, active tasks and recovery guards according to its runbook.

## Existing installations

An existing v0.28.0 installation requires a documented, verified forward upgrade path for the exact topology. Do not use singleton scripts to provision a managed named instance. No cross-version downgrade. Keep failed state and recovery guards intact.
