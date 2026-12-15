# ServerFS MCP v0.30.0 candidate documentation

Start with the [English README](../README_EN.md) or [简体中文 README](../README.md). Use version-matched source and verified release artifacts.

## Install and operate

| Objective | Guide |
| --- | --- |
| Choose a deployment | [Linux](../linux/deployment/linux/README.md), [macOS](../macos/deployment/macos/README.md), [Windows](../windows/deployment/windows/native-operations.md) |
| Edit policy and restart a managed instance | [Managed instance operations](managed-instance-operations.md) |
| HTTP caller admission | [API Key](api-key.md), [OAuth](oauth.md) |
| Cloudflare ingress | [Cloudflare Connector](cloudflare-tunnel.md), [Windows Cloudflare](windows-cloudflare-tunnel.md) |
| Host Agent Bridge and Repo Ops | [Linux](../linux/agent_bridge/README.md), [macOS](../macos/agent_bridge/README.md), [Windows](../windows/agent_bridge/README.md) |
| Agent-operated maintenance | [Seven operational Skills](../skills/README.md) |

Choose the intended topology at provisioning: file-only for file access, or Owned/Shared for authorized host execution. Enable only required capabilities; changing installation topology is a separate operation. Managed policy is private TOML, applied through the local restart command without reinstalling. Shared Owner changes require owner authority. Installation, credential/endpoint changes and migration remain separate operations.

The v0.30.0 target is fresh installation and forward upgrade from v0.29.0. Verify publication and the exact topology's migration evidence before operating an installed instance. Do not downgrade or delete task state or guards to recover a failed upgrade.

## Product architecture and maintenance

- [Candidate filesystem contract](../contracts/v0.30.0/filesystem.md)

- [Configuration and deployment architecture](architecture/v0.28.0-configuration-deployment-decoupling.md)
- [Configuration lifecycle contract](../contracts/v0.28.0/configuration-lifecycle.md)
- [Public contracts](../contracts/README.md)
- [Maintainer instructions](../AGENTS.md) and [maintainer guide](maintainers/README.md)
- [Release notes](releases/v0.30.0.md) and [acceptance/publication record](v0.30.0-release-checklist.md)

## Documentation website

[English](https://ntlx.github.io/ServerFS_MCP/docs/) · [简体中文](https://ntlx.github.io/ServerFS_MCP/zh-cn/docs/)

## Historical records

Git is the archive; completed plans, superseded ADRs, prior diagnostics and old release records are not maintained as duplicate current files. The [pre-cleanup documentation tree](https://github.com/NTLx/ServerFS_MCP/tree/704a98722f66f7e1aa32be13d3cf632646534b27/docs) preserves the original records. Use release tags for older product behavior and `git log --all -- <path>` / `git show <commit>:<path>` for specific historical evidence. Do not load history for routine maintenance. Current executable compatibility inputs stay in `contracts/` and validation tooling; they are not alternate operating guides.
