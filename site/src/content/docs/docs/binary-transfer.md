---
title: Binary Transfer
description: Enable bounded whole-file downloads and guarded uploads.
---

Binary transfer is optional. Enable it only if the client supports MCP binary resources or needs to upload raw bytes. Text-only workdirs do not need it.

## Enable transfer

<div class="sf-table-scroll" role="region" aria-label="Platform / Configuration" tabindex="0">

| Platform | Configuration |
| --- | --- |
| Linux managed | `binary_transfer_enabled = true` in `[defaults]` or per `[[workdirs]]` |
| macOS / Windows | `binary_transfer_enabled = true` in native TOML `[defaults]` (all workdirs in that Core) |

</div>

Apply managed policy through [Configuration](../configuration/). Explicit non-managed Linux Compose uses its env-slot settings instead; do not mix policy sources. No Bridge is needed for binary transfer itself. Ordinary workdir authorization still applies: downloads may use read-only roots, uploads require writable roots. If no workdir enables transfer, no binary tool is exposed.

## Download

Call `download_binary_file` with a workdir alias and relative path. The result contains the file bytes as an MCP EmbeddedResource/BlobResourceContents (base64 on the wire) plus structured metadata: size, MIME type, SHA-256 and opaque revision. Use the binary resource, not the metadata, to reconstruct the file. Check the hash when integrity matters.

## Native image reading

`read_image` uses the same alias, relative path and binary permission and returns MCP ImageContent with integrity metadata. v0.30.0 accepts validated non-interlaced 8-bit grayscale/RGB PNG (with or without alpha), capped at 8 MiB, 8192 pixels per axis, 8,388,608 pixels total, and the workdir limit. Use `download_binary_file` for other formats; no conversion, resize or URL access. Codex CLI 0.177.4 consumed native MCP image content in the isolated acceptance test; other Hosts and GUI rendering require separate acceptance.

## Upload

Call `upload_binary_file` with alias, destination path and exactly one source:

- `data_base64`: complete file encoded as strict RFC 4648 base64.
- `file`: ChatGPT/OpenAI file parameter, only when file ingress is available.

`overwrite=false` is create-only and rejects an existing path. For replacement use `overwrite=true` and the current `expected_revision` from stat/download. Replacement is atomic and refuses multiply linked regular files. Do not supply a revision for create-only. The explicit destination path is authoritative; file name or ID in client metadata never selects a filesystem path.

## Optional ChatGPT file ingress

For a supported explicit Linux Compose deployment, add the `file-ingress` Compose profile to the selected deployment and set `SERVERFS_FILE_INGRESS_ENABLED=true`. Configure exact hosts in `SERVERFS_FILE_INGRESS_ALLOWED_HOSTS` or explicitly enable `SERVERFS_FILE_INGRESS_ALLOW_OPENAI_BLOB_HOSTS=true` for the constrained `oaisdmntpr<suffix>.blob.core.windows.net` family. Generic wildcards and non-global DNS addresses are rejected. The isolated sidecar fetches temporary HTTPS files; Core does not browse arbitrary URLs. See [Security](../security/) for the trust boundary.

The upload tool advertises `_meta["openai/fileParams"] = ["file"]` on the enabled ingress path. Do not assume a named native Core has this sidecar: named macOS HTTP instances disable shared file ingress, Windows native uses direct binary transfer.  Check the actual tool schema and readiness, not just an env switch.

## Size and context limits

Default raw size is 8 MiB. Linux managed TOML uses `max_binary_transfer_bytes` in `[defaults]` and optional per-workdir overrides for direct transfer. Explicit Compose uses the global `SERVERFS_MAX_BINARY_TRANSFER_BYTES` and per-slot limit. File ingress also enforces its global ceiling. Native TOML uses `max_binary_transfer_bytes` in `[defaults]`. The HTTP request-body limit accommodates the largest enabled raw transfer after base64 expansion.

:::note[Transfer limits]
Whole-file transfer is not chunked or resumable. Base64 adds roughly one third to byte size and may consume substantial client context. Agents should use the binary resource or file parameter when supported; avoid copying large base64 strings into conversational prompts. For text inspection, use bounded text reads instead. Verify size, SHA-256 and destination revision after transfer.

:::