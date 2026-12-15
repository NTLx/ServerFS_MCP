# ServerFS MCP — macOS

**English** · [简体中文](README.md)

This is the independent macOS implementation of ServerFS MCP v0.30.0. Use matching [v0.29.0](https://github.com/NTLx/ServerFS_MCP/releases/tag/v0.29.0) source and published artifacts for stable operations; this branch is the unpublished v0.30.0 candidate, not for production deployment.

## Native boundary

Apple Silicon arm64, macOS 27.x and local APFS; native Swift/SMAppService and Unix IPC.

The Core owns the MCP surface and workdir policy. An optional Bridge owns host Agent execution and Repo Ops; Connectors have independent lifecycle and credentials. File-only mode needs neither a Bridge nor Tunnel. Keep explicit grants, disjoint writable roots and private state; no generic shell or central manager.

## Daily configuration

Prefer managed mode for new persistent instances. On the owning host use `serverfs instance config-path --instance <id>`, edit the private TOML, apply it with `serverfs instance restart --instance <id>` and check `serverfs instance status --instance <id>`. Shared Owner policy requires independent owner authority. v0.30.0 forward upgrades target v0.29.0 only and require verified migration for the exact topology; cross-version downgrade is unsupported.

## Develop and validate

Run from this directory, whether it is a standalone copy or part of the repository:

```bash
uv sync --frozen
uv run ruff check .
uv run ruff format --check .
uv run pytest
uv build --wheel
cd agent_bridge
uv sync --frozen
uv run pytest
uv build --wheel
```

Build the native Service Manager template using the platform-local native build script in a fresh private output directory. Do not replace an installed App.

## Local references

- [Platform deployment runbook](deployment/macos/README.md)
- [Agent Bridge](agent_bridge/README.md)
- [Configuration example](serverfs.toml.example)
- [Product documentation](https://ntlx.github.io/ServerFS_MCP/docs/)

Build/test inputs live in this tree; the monorepo's external contract and release checks are separate. Build success is not authorization for native registration, service migration or publication.

The candidate adds `preview_edit_text_file` (revision-checked preview without writing) and optional `read_image` (native PNG content under binary authorization). See the [filesystem contract](../contracts/v0.30.0/filesystem.md).
