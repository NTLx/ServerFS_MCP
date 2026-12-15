# ServerFS MCP — Windows

**English** · [简体中文](README.md)

This is the independent Windows implementation of ServerFS MCP v0.30.0. Use matching [v0.29.0](https://github.com/NTLx/ServerFS_MCP/releases/tag/v0.29.0) source and published artifacts for stable operations; this branch is the unpublished v0.30.0 candidate, not for production deployment.

## Native boundary

Windows 11 x64, local NTFS, Rust ABI3 filesystem kernel, current-user Task Scheduler, Job Objects and Named Pipe. No WSL, VM or administrator-owned service. Core owns MCP and workdir policy; optional Bridge owns host Agent execution and Repo Ops; Connectors have separate lifecycles and credentials. File-only mode requires neither Bridge nor Tunnel. Keep explicit grants, disjoint writable roots and private state.

## Daily configuration

Prefer managed mode for new persistent instances. On the owning host use `serverfs instance config-path --instance <id>`, edit the private TOML, apply it with `serverfs instance restart --instance <id>` and check `serverfs instance status --instance <id>`. Shared Owner policy requires independent owner authority. v0.30.0 forward upgrades target v0.29.0 only and require verified migration for the exact topology; cross-version downgrade is unsupported.

## Develop and validate

From this Windows platform root in PowerShell, with native Python, uv and Rust installed:

```powershell
uv sync --frozen
cargo test --locked --manifest-path native/windows/Cargo.toml
uv tool run --from maturin==1.8.2 maturin build --release --features pyo3 --locked -m native/windows/Cargo.toml
$wheel = @(Get-ChildItem native/windows/target/wheels/serverfs_windows_native-0.29.0-cp312-abi3-win_amd64.whl)
if ($wheel.Count -ne 1) { throw 'Expected matching native Wheel' }
uv pip install --no-deps --python .venv/Scripts/python.exe $wheel[0].FullName
uv run ruff check .
uv run ruff format --check .
uv run pytest
uv build --wheel
Set-Location agent_bridge
uv sync --frozen
uv run pytest
uv build --wheel
```

Stop on every failed command. Full native lifecycle gates require an isolated Windows test account or host, not a production owner. All Core, Bridge and native Wheels must match version 0.29.0; verify the complete artifacts against the release checklist.

## Local references

- [Native operations](deployment/windows/native-operations.md)
- [Agent Bridge](agent_bridge/README.md)
- [Configuration example](serverfs.toml.example)
- [Product documentation](https://ntlx.github.io/ServerFS_MCP/docs/)

Build and test inputs live in this tree. External contract and release gates are separate. Build success does not authorize native registration, migration or publication.

The candidate adds `preview_edit_text_file` (revision-checked preview without writing) and optional `read_image` (native PNG content under binary authorization). See the [filesystem contract](../contracts/v0.30.0/filesystem.md).
