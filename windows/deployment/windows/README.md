# Windows native deployment

This platform-local runbook covers ServerFS MCP v0.29.0. Use verified matching source and artifacts; prefer managed policy for new named installations.

ServerFS supports Windows 11 x64 and local NTFS with a matching prebuilt Rust/ABI3 native wheel. Persistent components run as ordinary current-user Task Scheduler tasks with windowless launchers. No WSL, VM, SCM service or elevation is required.

## Choose a deployment

| Requirement | Guide |
| --- | --- |
| Local MCP client | Installed `serverfs serve --config <absolute TOML path>` (stdio) |
| Persistent HTTP file access | File-only Core |
| Agent delegation or Repo Ops | Owned or shared Bridge with explicit signed Core grants |
| Public ingress | Optional Cloudflare / OpenAI Connector tasks |

For the complete ordered installation procedure, use the [native component operations guide](native-operations.md). It includes initial offline Wheel installation, a minimal TOML, private configuration, named instance activation, Connector provisioning and scoped retirement. Start with only the capabilities you need.

The initial configuration helpers create fresh instances; they are not policy editors, migration or key-rotation tools. For ordinary managed changes edit private TOML and use `serverfs instance restart --instance ID`. Forward upgrade targets v0.28.0 only through a documented, verified path for the exact topology. Preserve private state and fail-closed guards on failure; no cross-version downgrade.


The unpublished v0.30.0 candidate targets v0.29.0 as its predecessor; require current exact-topology acceptance before any installed-instance upgrade. See the [candidate checklist](../../../docs/v0.30.0-release-checklist.md). Historical v0.29.0 instructions above remain stable-release references.
