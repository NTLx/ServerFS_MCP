# ServerFS Agent Bridge

The optional host-side Bridge owns Agent execution, task state, writer coordination and deterministic Repo Ops. Core and Connector lifecycles are separate. Choose `disabled` for file-only service, `owned` for a dedicated Bridge, or `shared` for attachment to an explicitly authorized owner. Named shared attachments have per-Core grants and method/alias scope; macOS Owned defaults to v1 private native IPC and manifest/policy checks; new Owned instances can explicitly select signed v2. Shared Cores cannot manage the owner. Keep owner state and credentials private.

## Deployment

- [macOS native SMAppService](../deployment/macos/README.md)

This is the macOS Bridge implementation for ServerFS MCP v0.28.0. Use matching Core and Bridge artifacts and the platform runbook.

Repo Ops and Agent delegation are independently gated per workdir. Repo Ops never submits a provider task. Native Codex, Claude and Qoder plus fixed operator-configured ACP profiles are supported as documented; ACP needs workspace-write and must not infer unsupported capabilities. Provider authorization is provider-owned. Jev is advisory only. See the [Agent Bridge guide](https://ntlx.github.io/ServerFS_MCP/docs/agent-bridge/) for task lifecycle, model discovery, recovery, diagnostics and limits.

## Configuration and lifecycle

Use managed instance/owner policy operations for ordinary changes. Shared Core supports owner-bound Agent aliases, not Repo Ops; the fixed managed Shared Owner installer exposes discovery/readiness only, not general task submission. launchd cleans the ordinary process group before restart, but that is not proof of all prior provider executions stopping. Unknown provider stop retains the recovery guard and fails closed. Deliberate same-UID/SID escapes and external non-descendant daemons are not covered; no general recovery mutation API. Do not clear state or downgrade to recover.

## Approval boundary and private audit

Public pending approvals and task events continue to redact absolute host paths outside
the selected workdir to `<outside-workdir>`. That placeholder is **not** an
authorization target. For structured native `file_change`/`file_changes` requests
and provider filesystem *write* grants, the Bridge checks the proposed target
against the task's trusted workdir root and effective task cwd (including
existing symlinks). Missing or unresolvable file targets, traversal and explicit
outside-root write targets receive `scope_status=outside_workdir_write_blocked`
in the public approval. Only `deny`/`cancel_task` may resolve that request;
an attempted positive decision fails with `PERMISSION_OUTSIDE_POLICY` without
consuming the pending request. Read-only grants are unaffected. ACP option-only
requests contain no structured write-root targets: their opaque provider-issued
option IDs retain native approval semantics rather than being misclassified as
missing file paths. This exception is not evidence that ACP can confine writes.

This is a **remote approval-admission rule**, not an Agent sandbox or a way to
parse arbitrary commands. Provider-native shell commands, MCP tools and free
text remain governed by their provider sandbox/permission system; this check
cannot promise confinement for those operations or prevent concurrent host
path changes. Grant legitimate access to another directory only through the
operator's explicit per-workdir policy and signed Core/Bridge grants, not by
approving an ambiguous redacted path. Jev advice never approves requests.

The Bridge persists only a keyed HMAC-SHA256 fingerprint of the **original**
provider request, action class, task/request identity, timestamp and decision
in its owner-private SQLite `approval_audit` table. The HMAC key is generated
inside the private database and survives restarts. Original absolute targets,
raw prompts and credentials are not persisted in this audit table. Deleting
retained tasks cascades through their audit rows. These records are not
exposed by public MCP APIs. A complete on-host security review must still
verify owner ACL/mode, task expiry and live provider behavior.

## Task discovery and runtime compatibility

On signed-v2 attachments with explicit `task.list` and `task.get` grants, `list_agent_tasks(workdir, status="active", limit=20, cursor=None)` discovers retained tasks for one authorized Agent alias. Use `active`, `terminal` or `all` and opaque pagination. Signed v2 supports submission idempotency only for verified managed Codex when the attachment and runtime advertise the capability. Reuse the same key and arguments after an uncertain response. New keys use `v2.<expiry Unix seconds>.<32 lowercase hex digits>` with a lifetime of at most 24 hours and within the retention window. A retained claim returns the same task, not a new execution. Signed-v2 continuation is unavailable. Protocol v1 retains its documented task-by-ID and continuation semantics.

Read committed partial-result snapshots using the result's `snapshot_id` and `completeness`. For a nonzero partial-result offset, supply the same snapshot ID; a stale snapshot requires a fresh read. A committed snapshot does not include uncommitted output and is not a guarantee of recovery during model computation. Provider-native reusable read-only consent is unavailable; use policy-checked Core reads for analysis inputs.

Keep the native provider runtime and its SDK compatible. Select a verified Qoder executable explicitly with `qoder_bin` when necessary; verify the compatible CLI against the pinned SDK. Do not overwrite the operator's CLI, configuration or local memory.

## Development

Run from this directory:

```bash
uv sync --frozen
uv run ruff check .
uv run ruff format --check .
uv run pytest
```

The macOS Core suite and external public contract gate must also remain green.

## Two-process MCP E2E harness

The two-process end-to-end gate lives in `../tests/e2e/` and is run from the macOS
platform root with its Core environment, which starts this package as a separate host
process:

```bash
uv sync --frozen                        # in agent_bridge/
uv run python tests/e2e/run_e2e.py      # from the macOS platform root
```

It launches the Bridge over a real Unix socket and drives the published MCP surface
against it, covering runtime listing, submit/poll/events, approval and question
round-trips, steering, cancellation and the shared cross-process writer lease. The harness uses the public runtime ID `codex`, so it supplies the
deterministic `FakeAdapter` under the name `codex` on the Bridge side; the production
adapter keeps `name == "fake"`; it is not a public production runtime.

This is a standalone harness, not a pytest suite: its files are not named
`test_*.py`, and normal `uv run pytest` does not run it. Install both environments
before running the explicit harness command.

## Local fake-runtime smoke test

The example JSON is a POSIX-only, standalone protocol-v1 fixture with `fake` enabled. It is not a production configuration, a signed attachment, or a Windows Named Pipe example. Run it only as the current unprivileged user in a fresh private scratch directory, without exposing the socket or any real workdir:

```bash
fixture=$(mktemp -d)
mkdir "$fixture/workdir"
cp config.example.json "$fixture/config.json"
```

Edit the copied JSON: point `socket_path`, `state_dir`, `lock_dir` and `workdirs[0].host_path` to distinct locations under `$fixture` (the workdir already exists); keep real providers disabled. Then run `uv run serverfs-agent-bridge --config "$fixture/config.json"` in the foreground. Stop only this test process before removing its scratch directory. Null peer UID/GID defaults to the current POSIX UID/GID; it does not establish a named Core grant. Use the platform runbooks for production deployment and authorization.
