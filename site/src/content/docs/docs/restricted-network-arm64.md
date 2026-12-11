---
title: Restricted-network ARM64 Deployment
description: Prepare a version-matched Linux ARM64 image set for a restricted or offline host.
---

This guide applies to Linux ARM64 Docker deployments. ServerFS release workflows build amd64 and arm64 images. Use the verified published v0.28.0 ARM64 image and matching checkout; an independently built local image is a separate artifact.

## 1. Separate image acquisition from runtime networking

<div class="sf-table-scroll" role="region" aria-label="Network path / Required when" tabindex="0">

| Network path | Required when |
| --- | --- |
| Docker daemon → registry | Pulling any selected image |
| Host → source/dependency cache | Obtaining the checkout or installing a host Bridge |
| Connector → provider | Using that OpenAI or Cloudflare Connector |
| Authorization service → identity provider | Enabling OAuth |
| File ingress sidecar → allowed HTTPS source | Enabling file-parameter ingress |
| Host Agent → provider | Running a configured native Agent |

</div>

:::note[Independent network paths]
A file-only Core with direct HTTP needs neither Tunnel nor Agent credentials. A disconnected registry does not imply disconnected runtime traffic, and a proxy configured for one component does not configure the others.
:::

Check the target using `uname -m`; a native ARM64 deployment expects `aarch64` or `arm64`. The downloading host may be a different architecture.

## 2. Choose the exact image

Get the version-matched checkout and a trusted exact image reference from the intended release or a verified local build. Avoid `latest` and ambiguous development tags. The examples use shell variables; replace the placeholder with the actual verified, version-tagged image reference and use the same reference on both machines.

```bash title="Bash example"
IMAGE='<exact-version-tagged-image-reference>'
ARCH=linux/arm64
docker pull --platform "$ARCH" "$IMAGE"
docker image inspect --format '{{.Os}}/{{.Architecture}} {{.Id}}' "$IMAGE"
```

For an already built, trusted local ARM64 image, skip the pull above and inspect that exact local image instead. Require `linux/arm64`; record the expected image ID. Validate the source against the trusted release manifest/digest or your verified local build. Image architecture alone is not authenticity.

If the target can access GHCR through a proxy, configure the Docker daemon using the [official Docker daemon proxy guide](https://docs.docker.com/engine/daemon/proxy/) and execute the pull on the target. Docker daemon proxy configuration is host-level and outside ServerFS ownership. Otherwise acquire the image on a connected machine and transfer it using the next section.

## 3. Transfer images when the target cannot reach the registry

<figure class="sf-plate">
  <a href="/ServerFS_MCP/figures/docs/restricted-network-arm64-en.svg"><img src="/ServerFS_MCP/figures/docs/restricted-network-arm64-en.svg" alt="Fetch an exact ARM64 image on a connected machine; save image and checksum; transfer and verify checksum, architecture and trusted identity; activate without pull or build." /></a>
  <figcaption>Image transfer integrity does not alone establish publisher identity.</figcaption>
</figure>

On the connected machine, after the ARM64 pull and inspection:

```bash title="Bash example"
ARCHIVE=serverfs-core-linux-arm64.tar
docker image save --platform "$ARCH" -o "$ARCHIVE" "$IMAGE"
```

Use platform-selective save only if the installed Docker API supports it. Otherwise first ensure the local tag contains the intended ARM64 image, then use `docker save -o "$ARCHIVE" "$IMAGE"`. In either case create the checksum *after* the final archive:

```bash title="Bash example"
sha256sum "$ARCHIVE" > "$ARCHIVE.sha256"
docker image inspect --format '{{.Os}}/{{.Architecture}} {{.Id}}' "$IMAGE"
```

Use save/load, not export/import. Save/load retains the image/tag/layer model used by Compose. Transfer the tar, checksum, exact image reference and expected image ID through a trusted channel. The archive checksum checks transfer integrity; it does not by itself establish publisher authenticity.

On the target, set the same actual image reference and archive filename again:

```bash title="Bash example"
IMAGE='<same-exact-version-tagged-image-reference>'
ARCHIVE=serverfs-core-linux-arm64.tar
sha256sum -c "$ARCHIVE.sha256" &&
  docker image load -i "$ARCHIVE" &&
  docker image inspect --format '{{.Os}}/{{.Architecture}} {{.Id}}' "$IMAGE"
```

Stop if the checksum fails, the architecture is not `linux/arm64`, or the image ID does not match the trusted recorded ID. Do not accept accidental emulation as equivalent to native ARM64.

## 4. Start only the selected Core without pulling or rebuilding

For a fresh v0.28.0 managed file-only Core, use the locally loaded, verified image ID (not just its mutable tag) and matching host CLI. Prepare the private TOML and unused loopback port as in [Getting Started](../getting-started/), then use `serverfs stage-file-only --instance blue --config /absolute/private/serverfs.toml --image-id sha256:<verified-image-id> --http-port 18080` and `serverfs instance restart --instance blue`. Staging does not pull or build the image; verify `instance status` and authenticated MCP. Use the [v0.28.0 runbook](https://github.com/NTLx/ServerFS_MCP/blob/v0.28.0/linux/deployment/linux/README.md) for the supported managed topology.

For explicit non-managed Compose topologies, follow the version-matched [Linux runbook](https://github.com/NTLx/ServerFS_MCP/blob/v0.28.0/linux/deployment/linux/README.md) and retain the exact project, env and overlays. Start the selected service with `--no-build --pull never`; do not add unneeded services.

Fail closed on missing images or invalid configuration. With all optional capabilities disabled, verify authenticated MCP initialize, tools/list (11 tools), list_workdirs and safe read/negative write checks, as described in Getting Started. The same exact project, env and overlay selection applies to later operations.

## 5. Optional components on a restricted network

Prepare only what the chosen topology needs:

- Cloudflare: separately acquire the selected `CLOUDFLARED_IMAGE`, verify the ARM64 variant and transfer it. The runtime also needs its independent public Tunnel route and provider connectivity.
- OpenAI: separately acquire the verified `OPENAI_TUNNEL_IMAGE` that supports the named HTTP upstream and file-based credential options; verify ARM64 compatibility and transfer it. If runtime proxying is needed, use `SERVERFS_OPENAI_TUNNEL_USE_PROXY` with the documented `SERVERFS_PROXY_*` settings. This does not configure Docker daemon pulling or any other component's proxy. See [Tunnel Diagnostics](../tunnel-diagnostics/).
- OAuth and file ingress: their Linux services use the same `SERVERFS_IMAGE`; prepare their separate configuration, persisted auth state and actual required provider/fetch egress. A local image does not establish runtime external connectivity.
- Host Agent Bridge: prepare the version-matched Bridge source, uv cache and dependencies on the host. Use the documented offline installer option only when the required cache is available; provider executables, credentials and routing remain host-side. Repo Ops-only does not require a provider execution baseline.

Use the [Linux runbook](https://github.com/NTLx/ServerFS_MCP/blob/v0.28.0/linux/deployment/linux/README.md) for exact overlay/profile selection, signed attachment and scoped start/stop. Maintain the complete selected Compose arguments; use `--no-build --pull never` for offline starts, and start/check required dependencies according to their runbooks. Public Connector, OAuth and native Agent behavior requires its own live verification, not merely successful image transfer.
