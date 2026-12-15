# Linux Docker deployment

This runbook covers ServerFS MCP v0.29.0 on Linux amd64/arm64. Use these operations only with verified published matching artifacts, not an unpublished candidate as a stable installation. Use verified matching artifacts and run commands from the `linux/` platform root. Managed named instances are the preferred installation path for the supported direct-HTTP topologies; the explicit Compose path below remains for deployments that require its independently selected ingress/auth/sidecar overlays. Do not mix their activation or policy editors. Forward upgrade targets v0.28.0 only through a documented, verified path for the exact topology.

## Managed file-only installation

Use a matching host Core CLI, a verified existing local Core image ID, Docker Compose, and an unused named instance and loopback port. Prepare an owner-private mode-0700 `~/.config/serverfs` directory if absent; do not change permissions on an existing foreign directory. Keep the source `serverfs.toml` in its own owner-private directory, mode 0700, with the file mode 0600. Use actual workdir paths outside all private runtime roots.

```bash
# Use the verified local release image; inspect does not pull it.
IMAGE_REF=ghcr.io/ntlx/serverfs_mcp:0.29.0
IMAGE_ID=$(docker image inspect --format '{{.Id}}' "$IMAGE_REF")
serverfs stage-file-only --instance blue --config /absolute/private/serverfs.toml --image-id "${IMAGE_ID:?Verified local image ID required}" --http-port 18080
serverfs instance validate --instance blue
serverfs instance restart --instance blue
serverfs instance status --instance blue
serverfs instance config-path --instance blue
```

Staging does not start Docker resources, pull/build an image, or configure a Bridge or Connector. It creates a private installation and generates its unique bearer credential in the private `.env`. Read that credential locally only for client configuration; never print it in logs. Connect to `http://127.0.0.1:18080/mcp` and verify authenticated MCP and denied writes for read-only workdirs.

For subsequent changes, edit the installed TOML returned by `config-path`, then validate and restart the same instance. Description-only changes preserve the Core container; mount changes recreate only the selected Core as required. Existing IDs, conflicting Docker inventory and unsafe inputs are refused. Do not adopt or delete partial staging state automatically.

### Managed Owned installation

For a fresh direct-HTTP Core with a dedicated host Bridge, prepare the independent single-Core manifest and exact Bridge policy described in the owner provisioning section below. The Bridge policy must match the effective TOML projection (including defaulted runtime/limit fields); the binding slots must match the Core's initial mount plan. Do not manually edit generated grants. Provision using `linux_v0250_provision /absolute/private/manifest.json --managed-owned`, install and select the matching Bridge release, and install the systemd template. After operator-reviewed `systemctl --user daemon-reload`, leave the new owner **inactive and disabled**. Do not start it with the legacy manual start sequence.

```bash
serverfs stage-owned --instance core-blue --bridge-id bridge-blue --config /absolute/private/serverfs.toml --image-id "${IMAGE_ID:?Verified local image ID required}" --http-port 18080
serverfs instance validate --instance core-blue
serverfs instance restart --instance core-blue
serverfs instance status --instance core-blue
serverfs instance config-path --instance core-blue
```

The first restart validates both blocked journals, starts and verifies the dedicated owner, then activates the Core. Subsequent policy edits use the same instance restart path. A failed activation is not permission to rerun the create-only installer or manually start the Bridge. Verify the actual installed owner and signed Core attachment after activation. The canonical user-systemd template and exact-image native lifecycle have separate acceptance gates.

### Managed Shared installation

Prepare a new independent owner and the complete, explicitly authorized Core inventory using the manifest format below. Use `linux_v0250_provision /absolute/private/manifest.json --managed-shared` instead of the legacy provisioning command. Create the independent owner `serverfs.toml` (0600) once in the newly provisioned private owner root `~/.config/serverfs-agent-bridge/instances/bridge-blue/`. Its effective Bridge projection must match the provisioned owner policy. Do not overwrite existing installations or generated grants, bindings or attachments. Install/select the matching Bridge release and reload the installed systemd template as in the Owned procedure; leave this new owner inactive and disabled.

```bash
serverfs stage-shared --instance core-blue --bridge-id bridge-blue --config /absolute/private/blue/serverfs.toml --image-id "${IMAGE_ID:?Verified local image ID required}" --http-port 18080
serverfs stage-shared --instance core-green --bridge-id bridge-blue --config /absolute/private/green/serverfs.toml --image-id "${IMAGE_ID:?Verified local image ID required}" --http-port 18081
serverfs owner validate --bridge-id bridge-blue
serverfs owner status --bridge-id bridge-blue
serverfs owner restart --bridge-id bridge-blue
serverfs owner status --bridge-id bridge-blue
```

Stage every Core in the fixed owner inventory before first activation. Each has its own private HTTP credential and blocked policy record. Owner validate/status report pending and stopped before activation. Incomplete inventory is refused before starting services. Only the independent owner command starts the owner and commits all attached Cores together. Later metadata-only Core changes use the instance validate/restart/status workflow without restarting the owner or peers. Owner policy changes require the independent owner workflow. These commands do not attach a new Core to a running owner or adopt a failed installation.

The managed Shared workflow refuses incomplete attachment inventory and Core-initiated Owner activation. Owner stop evidence is bound to the native systemd cgroup and current lifetime generation; active leases, unresolved Guards and stale proof fail closed. Non-proxy Codex execution through an independent shared daemon is refused. Ordinary descendant containment does not cover deliberate same-user escapes.

These managed entry points cover the documented direct-HTTP file-only, Owned and fixed Shared topology. The following explicit Compose instructions cover overlay-based deployments and initial owner provisioning; they are not an alternative managed initializer. Do not use raw Compose operations or env-slot edits to reconcile a managed instance.

## 1. Explicit Compose topology and optional ingress

Each HTTP Core is a separate Docker Compose project. Direct HTTP is a Core publication option, not a Connector. The optional OpenAI and Cloudflare Connector services can target that Core independently. The optional Agent Bridge runs under a host login user through a named systemd user unit; the Core's container does not contain Agent executables or provider credentials.

| Decision | Select |
| --- | --- |
| Base | `compose.yml` + `compose.http.yml` (always for this layout) |
| Direct HTTP | `deployment/linux/compose.publish-http.yml` |
| Internal-only HTTP | `deployment/linux/compose.internal.yml` |
| No Bridge | `deployment/linux/compose.bridge-disabled.yml` |
| Authorized host Bridge | `deployment/linux/compose.bridge-v2.yml` |
| Cloudflare | `compose.cloudflare.yml` + `deployment/linux/compose.cloudflare-profile.yml`, profile `cloudflare` |
| OpenAI | `deployment/linux/compose.openai-http.yml`, profile `openai-http` |

Choose exactly one exposure overlay and one Bridge overlay. Append the OpenAI HTTP overlay *after* the Cloudflare overlays when using both providers. The supplied layout has one service per provider per project; it is not a per-Connector-ID native CLI. With no Tunnel profile and a published port, no Tunnel credential is required. With neither Tunnel nor published port, only explicitly attached networks can reach the Core.

The publication defaults to host loopback. It adds a non-internal ingress network because Docker may omit host publication when all attached networks are internal. Do not treat a published Core as having the same egress isolation as an internal-only Core. Reverse proxy, TLS certificates, external Tunnel resources and DNS remain operator-managed.

## 2. Explicit Compose deployment (non-managed policy)

Prerequisites: Docker, Compose v2.24+ (for the internal overlay's reset tag), an actual version-matched ServerFS image or trusted locally built image, and an existing directory the configured nonroot container UID/GID can read. The checkout's `.empty/.serverfs-disabled` placeholder must be present for unused workdir slots. Do not publish the default example's `/srv/projects` automatically.

Create a private environment file (mode 0600) outside exposed workdirs and Git, using `.env.example` only as a starting reference. Do not overwrite an existing configuration. For an explicitly selected non-managed, read-only Compose deployment, the relevant settings are below. For a new managed direct-HTTP instance use the first section instead. Replace example paths/UID/GID and the image tag with real verified values; a local build must use its own scratch tag, not overwrite the published v0.29.0 image. The example placeholder for the API key must be replaced locally with a unique high-entropy secret before use.

```dotenv
SERVERFS_IMAGE=<verified-version-matched-image>
SERVERFS_UID=1000
SERVERFS_GID=1000
SERVERFS_HTTP_HOST=0.0.0.0
SERVERFS_HTTP_PORT=8000
SERVERFS_HTTP_PATH=/mcp
SERVERFS_HTTP_PUBLISH_HOST=127.0.0.1
SERVERFS_HTTP_PUBLISH_PORT=18080
SERVERFS_HTTP_ALLOWED_HOSTS=serverfs-mcp:8000,127.0.0.1:18080
SERVERFS_HTTP_ALLOWED_ORIGINS=
SERVERFS_HTTP_API_KEY=<generate-a-unique-secret-locally>
SERVERFS_OAUTH_ENABLED=false
WORKDIR_01_ALIAS=docs
WORKDIR_01_PATH=/srv/serverfs-blue/docs
WORKDIR_01_READ_ONLY=true
SERVERFS_AGENT_BRIDGE_ENABLED=false
SERVERFS_AGENT_MODE=disabled
SERVERFS_AGENT_RUNTIMES=
WORKDIR_01_AGENT_MODE=disabled
WORKDIR_01_REPO_OPS_ENABLED=false
CONTROL_PLANE_API_KEY=
CONTROL_PLANE_TUNNEL_ID=
```

The container listens on port 8000 in this example; port 18080 is the host publication. List exact actual Host authorities, including any reverse proxy or public route; do not disable Host or Origin protection. Empty Origin allowlist rejects non-empty Origin headers. Leave unused slots' alias and path empty and their read-only flag true.

In Bash from the `linux/` platform root, retain the exact Compose argument array for every operation on this deployment:

```bash
ENV_FILE=/absolute/private/blue.env
core=(docker compose -p serverfs-blue --env-file "$ENV_FILE"
  -f compose.yml -f compose.http.yml
  -f deployment/linux/compose.publish-http.yml
  -f deployment/linux/compose.bridge-disabled.yml)

"${core[@]}" config --quiet
# For a published image not already present:
"${core[@]}" pull serverfs-mcp
"${core[@]}" up -d --no-deps --no-build serverfs-mcp
"${core[@]}" ps serverfs-mcp
```

Skip the pull when using an already built local image. If building from source, select a unique scratch image tag in the private env and build that image instead of pulling a published release. Never overwrite a published tag with a local build. Check every exit code; stop on error. Do not print expanded Compose configuration because it may contain credentials.

The healthcheck proves the listener accepts TCP connections; it does not prove authenticated MCP. Configure a Streamable HTTP client with `http://127.0.0.1:18080/mcp` and the private bearer key. Verify initialize, `tools/list` (11 tools with all optional capabilities disabled in v0.29.0; 12 in the v0.30.0 candidate), `list_workdirs`, and a safe read of the intended workdir. Verify missing/wrong credential denial and rejected mutation in the read-only workdir. Use a new session for each transport test. No Agent task or Tunnel is needed.

For an internal-only deployment replace the publication overlay with the internal overlay. Test from a client on an authorized network. For OAuth use [the OAuth guide](https://github.com/NTLx/ServerFS_MCP/blob/v0.29.0/docs/oauth.md) and the separate auth service; do not apply the static bearer example unchanged. For binary transfer/file ingress, enable the appropriate policies and optional sidecar independently. See [configuration](https://ntlx.github.io/ServerFS_MCP/docs/configuration/) and [API Key](https://github.com/NTLx/ServerFS_MCP/blob/v0.29.0/docs/api-key.md).

## 3. Add or operate a Connector

Only after Core readiness, choose the exact external resource. Never reuse a production Tunnel or token for an isolated new instance. Keep private credential files outside exposed roots. When a deployment chooses new overlays, use the full final array for all subsequent operations; append only the new selection to the existing array, preserving every previously enabled auth, file-ingress and Bridge option. A change to Core settings (such as Host admission) may require a separate deliberate Core update before the Connector can work.

### Cloudflare

Configure an externally managed Tunnel with origin `http://serverfs-mcp:8000` (using the actual container port); ensure the public Host is admitted by the Core. Configure `CLOUDFLARE_TUNNEL_TOKEN_FILE` with the absolute path of a private 0600 file readable by the configured `CLOUDFLARED_UID/GID`. Select an independently verified `CLOUDFLARED_IMAGE`. The token authenticates cloudflared, not the MCP caller.

For the file-only direct-HTTP example above, select this array (for tunnel-only, use the internal-only exposure overlay instead):

```bash
cf=("${core[@]}" -f compose.cloudflare.yml
  -f deployment/linux/compose.cloudflare-profile.yml --profile cloudflare)
"${cf[@]}" config --quiet
"${cf[@]}" pull cloudflared
"${cf[@]}" up -d --no-deps --no-build cloudflared
"${cf[@]}" ps cloudflared
```

See [Cloudflare Connector](https://github.com/NTLx/ServerFS_MCP/blob/v0.29.0/docs/cloudflare-tunnel.md) for public route and admission verification.

### OpenAI HTTP

The named HTTP path uses the actual `tunnel-client` with HTTP upstream mode. Select a verified version of `OPENAI_TUNNEL_IMAGE`; ensure it supports the file-based key and extra/discovery headers used by the overlay. Configure `CONTROL_PLANE_TUNNEL_ID`, `OPENAI_CONTROL_PLANE_KEY_FILE` and `SERVERFS_CORE_BEARER_FILE`. The latter two are distinct private external files. The Core bearer file contains the exact single-line `Bearer <Core API key>` header value, with no trailing newline. This path requires a static Core bearer key, not OAuth-only admission. Allow the actual upstream authority `serverfs-mcp:<HTTP port>` in the Core's Host allowlist.

```bash
oa=("${core[@]}" -f deployment/linux/compose.openai-http.yml
  --profile openai-http)
"${oa[@]}" config --quiet
"${oa[@]}" pull openai-tunnel
"${oa[@]}" up -d --no-deps --no-build openai-tunnel
"${oa[@]}" ps openai-tunnel
"${oa[@]}" exec openai-tunnel /usr/bin/tunnel-client health --port 8080 --require-control-plane-poll --json
```

For both providers, combine the base selection and both provider overlays, with the OpenAI overlay last; select both profiles. Use the complete final array for status, logs, start/stop and verification. Public registration and discovery must be checked separately; local upstream readiness is not public acceptance.

### Lifecycle and verification

Check external registration, DNS/TLS and exact route, then authenticated MCP initialize, tools/list and file access from the intended client. Test denied admission and separately record long-lived SSE behavior when required. Use `stop <selected-service>` and `up -d --no-deps --no-build <selected-service>` (after ensuring the intended image/config) to operate only the Connector. Verify unchanged unrelated Core/Bridge/Connector identities and establish a fresh authorized session after restart. Do not assume old-session SSE replay. No generic `up -d`, `down` or whole-project restart as a Connector-only action.

## 4. Optional host Bridge: owned or shared

A file-only Core needs no host Bridge or provider credentials. A dedicated owner or a shared owner uses the same signed attachment mechanism. Linux provisioning requires distinct non-default Core and Bridge IDs, including a dedicated owner; this differs from native macOS/Windows owned naming. Ownership is established by the deployment and explicit grants, not a magic Compose project name. A shared Core never operates its owner.

The signed-v2 overlay can attach 1–16 explicitly granted Agent and/or Repo Ops-enabled workdirs per Core, in any selected slots `/workdirs/01`–`/workdirs/16`. A bounded `schema_version: 2` Core binding maps each alias to its independent policy revision and Compose slot; the earlier `schema_version: 1` single-alias binding remains supported. Unselected slots are disabled or file-only by explicit policy, never implicitly Agent-enabled. Each Core receives one independent signing credential/grant for exactly its authorized alias set; separate Bridge owners must not claim overlapping writable roots. The provisioner remains create-only, not live grant append, migration or rotation.

### Prepare the owner policy

The Bridge config is private JSON, parsed by the installed Bridge version. Prepare an alias-keyed policy (`lease_key=alias`, no `slot` property) with `protocol_mode=v2`, the requested Bridge ID, exact canonical host root, actual owner UID/GID, fixed instance paths and explicit Agent/Repo Ops choices. Do not copy the standalone fake-runtime example into an operational owner. Provider credentials remain in the host-side native runtime environment.

For example, a read-only Repo Ops inspection policy (no Agent provider) can use the following structure. The example assumes the login user is `operator` with UID/GID 1000 and a real local Git repository at the indicated root. Substitute the actual canonical paths and numeric IDs.

```json
{
  "bridge_id": "bridge-blue",
  "protocol_mode": "v2",
  "lease_key": "alias",
  "socket_path": "/home/operator/.config/serverfs-agent-bridge/instances/bridge-blue/bridge/run/bridge.sock",
  "state_dir": "/home/operator/.config/serverfs-agent-bridge/instances/bridge-blue/bridge/state",
  "lock_dir": "/home/operator/.config/serverfs-agent-bridge/instances/bridge-blue/bridge/locks",
  "allowed_peer_uid": 1000,
  "allowed_peer_gid": 1000,
  "enable_fake_runtime": false,
  "workdirs": [
    {
      "alias": "repo",
      "host_path": "/srv/serverfs-blue/repo",
      "read_only": true,
      "agent_mode": "disabled",
      "agent_runtimes": [],
      "repo_ops_enabled": true
    }
  ]
}
```

Store it as an owner-private file, e.g. `/absolute/private/bridge-policy.json`. Prepare the separate nonsecret manifest with at least one explicit Core method list; for this example grant only health and repository inspection. Other methods are not implied by enabling Repo Ops.

```json
{
  "bridge_id": "bridge-blue",
  "root": "/home/operator/.config/serverfs-agent-bridge/instances/bridge-blue",
  "bridge_config": "/absolute/private/bridge-policy.json",
  "expected_uid": 1000,
  "expected_gid": 1000,
  "cores": [
    {
      "instance_id": "core-blue",
      "alias": "repo",
      "container_path": "/workdirs/01",
      "host_path": "/srv/serverfs-blue/repo",
      "methods": ["bridge.ping", "repo.inspect"]
    }
  ],
  "existing_writable_roots": []
}
```

The empty existing-roots list is appropriate only for a host with no other declared writable roots. Inventory existing deployments first; fill in actual paths. Add further Core entries only when their complete policies and method scopes are reviewed. An Agent-enabled owner additionally needs explicit provider/runtime policy and corresponding signed task/runtime methods; use [Agent Bridge](https://ntlx.github.io/ServerFS_MCP/docs/agent-bridge/) and [Repo Ops](https://ntlx.github.io/ServerFS_MCP/docs/repo-ops/) for the relevant capability contract.

### Initial owner provisioning and signed bindings

From the `linux/` platform root use the locked Bridge environment and a private absolute manifest path. The instance parent must already be owner-owned mode 0700. The target root must not exist.

```bash
uv sync --project agent_bridge --frozen
uv run --project agent_bridge --no-sync python -m serverfs_agent_bridge.linux_v0250_provision /absolute/private/manifest.json --managed-owned
```

For a Shared owner select `--managed-shared` instead of `--managed-owned` and follow the fixed attachment inventory above. Omit those flags only for an explicitly selected non-managed Compose installation. Provisioning creates one new owner-private Bridge and 1–32 initial Core bindings. The
destination is fixed to
`~/.config/serverfs-agent-bridge/instances/<bridge_id>/`, matching
`serverfs-agent-bridge@<bridge_id>.service`; prepare the `instances` parent as
current-user-owned mode 0700 first. The manifest is a nonsecret JSON file and
contains exactly: `bridge_id`, `root`, `bridge_config`, `expected_uid`,
`expected_gid`, exactly one of legacy `core` or `cores`, and
`existing_writable_roots`. Each Core entry uses either the legacy single-alias form (`instance_id`,
`alias`, `container_path`, `host_path`, `methods`), restricted to slot 01, or
`instance_id`, `workdirs`, `methods`, where `workdirs` contains 1–16 explicit
`{alias, container_path, host_path}` mappings. For the array form, select unique
aliases and unique slots `/workdirs/01`–`/workdirs/16`. `methods` is a least-privilege
list for that Core, with `bridge.ping` required; the Bridge additionally enforces
each alias's policy. Include both `task.list` and `task.get` for task discovery. The trusted Bridge config
must already name the new root's `bridge/state`, `bridge/locks`, and
`bridge/run/bridge.sock`, use v2 and the requested Bridge ID, and define only
alias-keyed policies. Every policy must be assigned to at least one Core; each
canonical host bind source must exactly match its policy. The Compose slot and
slot-local settings must agree with the issued binding and grant; the signed
attachment preflight validates every mapping.

The command reads bounded regular manifest/config files (1 MiB maximum),
validates all policies and Core mappings, derives each digest from the parsed
policy, generates distinct local 32-byte secrets/key IDs, then atomically
publishes the complete new directory without replacement. Each Core gets a
private binding directory and independent grant; same-alias sharing uses the
same policy digest and alias lease while retaining per-Core task/grant identity.
Distinct aliases with overlapping roots are rejected. Workdirs may not overlap
the instances parent or the new private root, including when read-only. Declared
`existing_writable_roots` are checked for overlap, but are operator-supplied and
are not global deployment discovery. Grant and binding files are private;
secret values are never emitted. Symlinked paths, invalid IDs/mappings/methods,
duplicate JSON keys, unused policies, overlaps, and existing destinations are
rejected. Paths are checked against the Linux AF_UNIX maximum of 107 encoded
bytes (excluding terminating NUL) before publication. A signed attachment
requires an Agent- or Repo Ops-enabled policy; use the disabled Compose overlay
for pure file service. Neither the instance config nor application directory
may overlap an exposed workdir. It does not
install or enable a unit, edit a Compose project, or modify an existing service.

### Install and select a Bridge release

After provisioning, use the Linux-only release installer from the `linux/` platform
root. The release label is chosen by the operator (use a distinct label for
each installed release, ideally including its version and commit). For example:

```sh
repo="$(pwd)"
uv_bin="$(command -v uv)"
uv run --project agent_bridge --no-sync python -m serverfs_agent_bridge.linux_v0250_install \
  stage bridge-blue v0.29.0-blue --source "$repo/agent_bridge" --uv "$uv_bin"
uv run --project agent_bridge --no-sync python -m serverfs_agent_bridge.linux_v0250_install \
  select bridge-blue v0.29.0-blue
uv run --project agent_bridge --no-sync python -m serverfs_agent_bridge.linux_v0250_install \
  install-template --source "$repo/deployment/linux/serverfs-agent-bridge@.service"
```

The stage operation copies only the selected source and lock metadata under
`~/.local/share/serverfs-agent-bridge/instances/<bridge_id>/releases/<label>`,
then installs with `uv sync --frozen --no-dev --no-editable`. Add `--offline`
when the required cache is already present. It checks the installed candidate
against the private Bridge config and grants and verifies its CLI before
writing a completion marker. Failed builds never replace the current pointer.
A completed release cannot be overwritten in place. The select operation
checks the candidate again and atomically replaces only the selected Bridge's
`current` symlink; it refuses a running, failed or ambiguous user unit.
The previous release directory is retained for evidence. Cross-version downgrade is unsupported. Stage, select and template publication never start,
stop, enable or reload services. The installer modifies only the named owner's release selection.

Template publication is idempotent for the same trusted content and refuses
an existing differing file. After explicit operator review, run
`systemctl --user daemon-reload`. For managed initial activation leave the owner inactive and disabled and use the corresponding instance/owner restart above. For explicitly non-managed activation start only `serverfs-agent-bridge@<bridge_id>.service`, verify the authenticated socket, and authorize enablement at login separately.
For updates, stage first, stop the named instance (including any manually
launched process using its socket), select the new label, then start the same
unit. On failure preserve the private state, leave the affected scope fail-closed and use only verified same-version recovery. Do not select an older executable against newer state. Check compatibility before the forward version change. Keep provider
settings explicit per instance and preserve the same run, state and lock
directories across restart. Serialize manual systemctl/config changes with
the installer; its lock only serializes installer operations on that instance.
The installer does not copy provider credentials into the release or Core
mounts.

### Attach a non-managed Compose Core

This procedure is only for an explicitly selected non-managed topology. For managed Core staging and activation use the first sections instead. Start the owner separately and confirm its user-unit status, then configure the Core's fresh private env, `/absolute/private/core-blue.env` in this example. Use the same documented HTTP settings as the file-only example, with a distinct project (`serverfs-core-blue`), unused publication port and independent caller credentials. For the inspection-only example replace slot 01 and Bridge settings as follows (adjust actual paths and identity):

```dotenv
SERVERFS_UID=1000
SERVERFS_GID=1000
SERVERFS_AGENT_MODE=disabled
SERVERFS_AGENT_RUNTIMES=
SERVERFS_LINUX_INSTANCE_ID=core-blue
SERVERFS_LINUX_BRIDGE_ID=bridge-blue
SERVERFS_LINUX_BRIDGE_SOCKET_DIR=/home/operator/.config/serverfs-agent-bridge/instances/bridge-blue/bridge/run
SERVERFS_LINUX_BRIDGE_LOCK_DIR=/home/operator/.config/serverfs-agent-bridge/instances/bridge-blue/bridge/locks
SERVERFS_LINUX_CORE_BINDING_DIR=/home/operator/.config/serverfs-agent-bridge/instances/bridge-blue/core-bindings/core-blue
WORKDIR_01_ALIAS=repo
WORKDIR_01_PATH=/srv/serverfs-blue/repo
WORKDIR_01_READ_ONLY=true
WORKDIR_01_AGENT_MODE=disabled
WORKDIR_01_AGENT_RUNTIMES=
WORKDIR_01_REPO_OPS_ENABLED=true
```

Select `deployment/linux/compose.bridge-v2.yml` *instead of* the disabled overlay. It explicitly enables the infrastructure and mounts only the three private directories read-only; it does not render host policy or copy provider credentials. Set the UID/GID to the actual nonroot owner and verify actual host/container peer identity; a nominal user mapping is not proof of the socket peer. The provisioned binding is fixed `core-bridge-binding.json` (0400 or 0600, one link); socket and lock directories must already exist; verify they belong to the correct owner. Keep global Agent defaults disabled and use slot-local policy. All unused placeholders remain read-only; additional active roots must be disjoint.

### Read-only signed attachment preflight (explicit Compose model)

After provisioning and before starting an attached Core, validate the complete
resolved Compose model as the Bridge owner. In a Bash shell from the `linux/` platform
root, with the exact selected files and profiles (example direct HTTP):

```bash
set -o pipefail
attached=(docker compose -p serverfs-core-blue
  --env-file /absolute/private/core-blue.env
  -f compose.yml -f compose.http.yml
  -f deployment/linux/compose.publish-http.yml
  -f deployment/linux/compose.bridge-v2.yml)
"${attached[@]}" config --format json |
  uv run --project agent_bridge --no-sync python -m serverfs_agent_bridge.linux_v0250_preflight \
    --bridge-id bridge-blue --core-id core-blue --project serverfs-core-blue
```

Keep this pipeline private: do not print, tee, upload, or log the resolved model
(which can contain HTTP and connector credentials). The validator prints only
a pass marker or fixed refusal stage; it does not write files or open the task
database. Use matching explicit IDs and the same project, env file and overlays
for the subsequent deployment.

The signed-v2 preflight compares the actual bind sources and modes, owner
UID/GID, exact Bridge/Core identities, private socket/lock/binding mounts and
**every** alias/policy revision against the signed owner grant. It checks the
runtime set, read-only flag and Repo Ops policy separately for each authorized
slot, including valid non-01 slots, and requires all ungranted slots to remain
file-only or disabled. It rejects privileged/namespace overrides, unexpected
mounts, ungranted Agent/Repo flags, writable disabled placeholders, overlapping
active roots and exposure of the owner's private directories. Global Agent
defaults remain disabled. This is a static Compose-model check, not proof of
daemon UID mapping, socket liveness, cross-project isolation or protection
against concurrent changes. Verify the selected authenticated Bridge aliases
after Core startup; changing a schema-1 single-alias installed binding in place is
not a supported migration.
Keep independent writable roots disjoint across all deployments and run the
signed Ping/runtime checks after startup. Verify the actual bind sources exist.

Only after the preflight succeeds and the intended image is available, start the Core with `"${attached[@]}" up -d --no-deps --no-build serverfs-mcp` and inspect `"${attached[@]}" ps serverfs-mcp`. Check file MCP independently of Bridge readiness, then signed Agent/Repo Ops discovery and owner isolation. In the inspection-only example, verify `inspect_repo` succeeds for the authorized alias and that repository mutation methods and Agent delegation are not authorized. Keep Bridge state, socket and locks private and preserve the owner lifecycle when operating a Shared Core. A Bridge outage does not authorize requests or bypass leases.

## 5. Operation, update and retirement

Keep each Core's complete Compose selection, private env, image pin and host Bridge identity as deployment records. Diagnose by component: Core TCP and authenticated MCP first, external Connector registration/route next, signed Bridge attachment and runtime discovery last. Check actual task and writer-lease state before any Bridge update or stop.

- Managed Core: edit the authoritative TOML located by `serverfs instance config-path`, then `serverfs instance restart` and `status` with the selected ID. Non-managed Compose Core: use the exact project/overlays. A Core restart terminates its active transport sessions; reinitialize. Do not restart an unaffected Bridge.
- Connector: operate only its selected service with the full deployment selection. After an authorized change verify public MCP and unrelated identities.
- Bridge: stage/select versioned owner releases and use the named user unit. The same private state is retained across restart; verify schema compatibility before forward upgrade and preserve failure state; no cross-version downgrade. Never clear active locks or recovery guards to force progress. For shared ownership, determine every attached Core and coordinate with the actual owner before disrupting service.

**Managed stop limitation:** the current Linux managed CLI exposes `serverfs instance` operations for `config-path`, `preview`, `support-bundle`, `validate`, `restart` and `status`; `serverfs owner` exposes `validate`, `restart` and `status`. It does not expose a public managed Core or Owner stop operation. Do not bypass this gap with raw Compose or `systemctl --user stop` against a managed instance/Owner. The selected-service Compose stop instructions above apply only to the explicitly non-managed Compose topology. For task-level cancellation use `cancel_agent_task`; stopping a Core or Bridge is not proof that Provider execution ended. See the [cross-platform safe-stop semantics](../../../docs/managed-instance-operations.md#safe-stop-semantics).

For retirement, stop the selected ingress first, then its Core. Remove only the intended disabled resources after verifying scope. Stop or retire a Bridge only with owner authorization and after its attached Cores and active work are accounted for. Do not issue a whole-project removal while unrelated components must remain available. Retain private state and credentials according to an explicit retention plan; no implicit deletion or global cleanup.

## v0.30.0 candidate: forward-upgrade boundary

The v0.30.0 candidate controller accepts v0.29.0 as its immediate predecessor. It is not yet a published release. For candidate acceptance, the existing managed selectors below retain their semantics: `serverfs instance upgrade --instance ID --image-id sha256:<verified-local-v0300-image-id>`; for a dedicated owner, `serverfs instance upgrade --instance ID --bridge-release LABEL`; for a Shared owner, `serverfs owner upgrade --bridge-id ID --release LABEL`. Use only matching controller and independently verified target artifacts in authorized disposable acceptance. Do not change policy, rotate credentials, manually select owner releases or downgrade. Require the exact topology's current-candidate evidence, not the historical results below. See the [v0.30.0 candidate checklist](../../../docs/v0.30.0-release-checklist.md).

## Historical stable v0.29.0: forward upgrade from v0.28.0

The target is an existing v0.28.0 deployment, not a new managed installation. Verify the exact installed topology, immutable artifact identity, active tasks/leases, credentials and private state before any authorized cutover. Use a documented, verified component-scoped version switch only where it applies. The named host Bridge has staged immutable release selection as described above; the explicit non-managed Compose path may replace only the selected service with its verified target image. The managed Core upgrade path is separate from ordinary restart and does not change the installation identity or policy. Other topology-specific version-switch paths require separately verified evidence. Do not edit derived manifests or invoke raw Compose or systemd against a managed instance to invent an upgrade procedure.

### Managed Core image upgrade

For an existing applied, running v0.28.0 managed Core without a legacy migration record, or with a completed schema-1/2/3/4 independent File-only migration and verified retired historical identities, or an eligible completed schema-1 direct Bridge migration described below, the v0.29.0 controller has an explicit local target image-ID upgrade path. Independent installed Connectors retain their exact image, credential and process identities (including stopped or absent state), and project networks remain unchanged. When File Ingress is installed, its image selector is shared with Core: the transaction stops Core first, stops the sidecar, switches the image, starts and verifies the new sidecar, then recreates Core. Ordinary restart retains the previous component identity semantics. Verify the exact topology against the actual release acceptance evidence; the initial direct-HTTP gate does not prove the additional layouts. First obtain and independently verify the published target artifact and matching controller; no pull or build is performed by the command. Verify the exact topology and preserve private state before the authorized change. The upgrade does not apply pending policy edits.

```sh
serverfs instance status --instance blue
serverfs instance upgrade --instance blue --image-id sha256:<verified-v0290-image-id>
serverfs instance status --instance blue
```

The controller checks the installed previous and target image versions in isolated local containers without host mounts or credentials. It verifies the applied native policy, exact mounts, authenticated MCP, selected Docker project and network. The existing activation journal fences admission before stopping the old Core. The only deployment selector change is the pinned Core image. It keeps the port, bearer, installation identity, TOML, root identities and policy projection, then recreates that Core (and its coupled sidecar, if installed) and checks the new effective revision, sidecar health and authenticated MCP. A drifting Connector does not authorize changing it; failure attempts a scoped stop of the affected verified components. A same-version or reverse upgrade is refused. If the transaction fails, retain the private state and failed admission record; it never selects the previous image automatically. Do not force Compose, delete guards or rerun fresh staging. Stop at a separately verified recovery plan when identity or completion is uncertain. Acceptance status is tracked in the release checklist; an implementation or an unexecuted test is not proof of native upgrade support.

**Owned and Shared precondition:** the selected Owner must already be running with compatible upgraded worker capabilities and an applied activation generation. The Core-only command verifies unchanged Owner authority (signed attachment, generation, invocation, applied journal and Shared inventory), preserves attached credentials, and never stops or upgrades the Owner or another Core. The mixed-version Core/Bridge gate has passed for both Owned and Shared; see the release checklist. Do not mistake independently tested Bridge release selection for an authorized managed Owner upgrade.

### Shared Owner release upgrade

Stage the verified v0.29.0 Bridge release under a new immutable release label using the matching installer. Do not select it manually. For a running, applied v0.28.0 Shared Owner with complete fixed topology, no pending policy changes, no active tasks, leases or unresolved guards, use the matching host controller only after this exact topology has passed its release gate:

```bash
serverfs owner upgrade --bridge-id bridge-blue --release <verified-staged-v0290-label>
```

This is an Owner-wide maintenance operation: every dependent Core is fenced/stopped, the existing joint transaction creates a new activation generation without changing configured policy or credential scope, and the staged Bridge release is selected under the original live native stop witness before activation. It does not change any Core image selector. After the Owner and all Cores are verified and committed, upgrade each Core image separately. Same-version, reverse, pending policy, incomplete inventory or unverifiable stop requests are refused; failure preserves the fenced state, never automatically reselects the previous release. Do not use this operation for Owned or historical Bridge layouts outside the exact completed schema-1 direct scope below.

### Owned Bridge release upgrade

After staging the verified v0.29.0 Bridge release, use the selected dedicated Core's host controller, with no pending policy changes, active work or unresolved guards:

```bash
serverfs instance upgrade --instance blue --bridge-release <verified-staged-v0290-label>
```

The exact-baseline Owned and Shared native gates passed at candidate `98049111`; use verified published matching artifacts only. This explicitly selects only the dedicated Bridge release, not the Core image. It uses the existing pair activation journals and the same native stop witness, staged release, deployment lock and start fence. It retains the existing Owner generation, grants, configuration and Core projection, checks new invocation and signed readiness, then resumes the original Core container. Upgrade the Core image separately with `--image-id`. These two selectors are mutually exclusive. Do not use this command against a Shared Owner. Other legacy-migrated Bridge layouts and interrupted Owner upgrades still require separately verified procedures. No raw stop, manual pointer change or guard deletion.

### Completed legacy File-only migrations and narrow recovery

For schema-1 direct HTTP, schema-2 published HTTP, schema-3 Cloudflare-only and schema-4 OpenAI-only or dual Connector File-only migrations, the original legacy container/network must be retired and the current applied topology verified. Never rewrite the private historical `legacy-v0270.json`. The exact historical migration-to-upgrade fixtures passed on hosted Linux, most recently at `ebb6f18` ([CI evidence](https://github.com/NTLx/ServerFS_MCP/actions/runs/49220683158)). Connector fixtures use local provider stand-ins, not live public ingress.

A controller interruption **after authenticated candidate readiness and before final activation commit** was tested with independent Connectors. Expired admission is refused; an explicit local `serverfs instance restart --instance blue` can reauthorize the already selected image only when the installed topology and unchanged policy are verifiable. This does not cover interruption at arbitrary selector publication boundaries.

If a completed schema-1/2 independent File-only migration has subsequently upgraded to v0.29.0 and the selected Core container alone is missing, the same explicit restart can recover it using the current pinned image, unchanged applied revision, exact historical slots, intact derived projection/Compose and retained managed network. Both historical direct and published HTTP fixtures passed twice. A pending policy edit, missing or foreign network, changed derived artifact, uncertain activation or other topology is not eligible. Do not recreate missing networks, alter receipts or force raw Compose to make recovery pass. Status and preview remain read-only; inspect them before considering the documented restart. This is not a general missing-container reconstruction procedure.

Missing Connector/File Ingress/network recovery and other interrupted boundaries remain outside the verified scope.

### Completed direct legacy Owned and Shared migrations

For an already running and applied v0.28.0 Owned or Shared installation originally migrated from v0.27.0, the existing Owner-then-Core forward upgrade commands above also cover completed schema-1 direct HTTP migrations with unchanged original policy, slots, credentials, installation identity, and retained managed network. All Shared attachments must satisfy that scope. The original migration stage and receipt must be intact; the historical evidence is not live authorization. Current signed Owner authority, native stop proof and all existing activation gates remain mandatory. Both full three-version fixtures passed twice ([native evidence](https://github.com/NTLx/ServerFS_MCP/actions/runs/49228194435)), including refusal of a changed network receipt. Do not use this path for historical Bridge Connector/File Ingress combinations, mixed or changed migration scope, missing containers, or interrupted Owner recovery. Never repair a historical receipt or use the v0.27 migration coordinator again to force admission.

The historical [v0.27.0-to-v0.28.0 legacy migration](https://github.com/NTLx/ServerFS_MCP/blob/v0.28.0/linux/deployment/linux/README.md#forward-migration-from-v0270) is retained with its original release and is not the upgrade path for v0.28.0 managed state. Do not re-run `migrate-v0270` or stage a new instance to simulate a same-instance upgrade. Stop at a migration plan if the exact topology lacks verified support. See the [release checklist](../../../docs/v0.29.0-release-checklist.md) for actual acceptance and remaining gaps.

## Acceptance

Verify the selected Core, Bridge and Connector identities, authenticated MCP, applicable signed grants, allowed/denied operations and retained state. For a Linux v2 deployment attachment, confirm the signed preflight and the live host/container peer identity. For shared owners, live multi-Core acceptance must demonstrate per-Core grant isolation, independently scoped lifecycle operations, writer-lease enforcement and continued access by unaffected peers. For signed-v2 Agent tasks, use scoped discovery and only the negotiated managed Codex idempotency capability described in the [Agent Bridge guide](../../agent_bridge/README.md). See the [v0.29.0 release notes](../../../docs/releases/v0.29.0.md) and [release checklist](../../../docs/v0.29.0-release-checklist.md).
