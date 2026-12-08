# ServerFS documentation

Start with the [English README](../README_EN.md) or [简体中文 README](../README.md). The development documentation targets ServerFS MCP v0.28.0; the published baseline remains v0.27.0 until publication is independently verified. See the [v0.28.0 release notes](releases/v0.28.0.md) and [release checklist](v0.28.0-release-checklist.md) for the target scope and actual acceptance/publication status.

## Architecture and release scope

- [v0.28.0 configuration/deployment ADR](architecture/v0.28.0-configuration-deployment-decoupling.md), [configuration lifecycle contract](../contracts/v0.28.0/configuration-lifecycle.md) and [development plan](plans/dev_plan_v0.28.0.md) — managed instance policy and native reconciliation.
- [v0.28.0 evidence ledger](releases/v0.28.0-evidence.md) — observed development results, not final candidate acceptance.

- [Accepted platform independence ADR](architecture/v0.27.0-platform-independence.md) — the three independent platform implementation boundaries.
- [Approved v0.27.0 development plan](plans/dev_plan_v0.27.0.md) — engineering plan and release gates.
- [Approved scope amendment](../contracts/v0.27.0/release-scope-review.md) and [release notes](releases/v0.27.0.md) — measured capability subset, deferred outcomes and outstanding publication gates.
- [v0.27.0 release checklist](v0.27.0-release-checklist.md) — pinned CI/native evidence, unresolved final-candidate gates and publication boundaries.

Start at [AGENTS.md](../AGENTS.md). The owning platform trees are [Linux](../linux/), [macOS](../macos/), and [Windows](../windows/); run their own build/test commands from those directories.

## Operations

- [Managed instance configuration and restart](managed-instance-operations.md) — local `serverfs instance` and Shared Owner restart commands.
- [Linux Docker deployment](../linux/deployment/linux/README.md), [macOS native deployment](../macos/deployment/macos/README.md), [Windows native deployment](../windows/deployment/windows/native-operations.md).
- [Windows Cloudflare](windows-cloudflare-tunnel.md), [Cloudflare Connector](cloudflare-tunnel.md).
- [Static API Key](api-key.md), [OAuth](oauth.md), [Linux Bridge](../linux/agent_bridge/README.md), [macOS Bridge](../macos/agent_bridge/README.md), [Windows Bridge](../windows/agent_bridge/README.md), [operational Skills](../skills/README.md).
- [English website docs](https://ntlx.github.io/ServerFS_MCP/docs/) · [中文网站文档](https://ntlx.github.io/ServerFS_MCP/zh-cn/docs/).

## Engineering and release history

| Directory | Purpose |
| --- | --- |
| [`plans/`](plans/) | Version-specific development plans and historical design/discovery records; not current operational authority. |
| [`architecture/`](architecture/) | Architecture decisions, platform and protocol contracts. |
| [`deployment/`](deployment/) | Standalone platform-specific operational documents; component README entry points stay beside their implementation. |
| [`maintainers/`](maintainers/) | Maintainer invariants, workflow and validation requirements. |
| [`releases/`](releases/) | Versioned release notes and evidence ledgers. |
| [`diagnostics/`](diagnostics/) | Diagnostic reports, operator taskbooks and acceptance evidence. |

Existing top-level acceptance/checklist records under `docs/` retain their established paths and historical scope. Historical documents retain their original technical claims and release status. Resolve current behavior using the implementation, tests and version-matched operational guides.

Repository root retains `AGENTS.md`, `CLAUDE.md`, bilingual README and license. Component README entry points, executable/configuration inputs, tool-specific state, the canonical `skills/` package and Astro's `site/src/content/docs/` source tree remain at their required locations. Put new standalone project documentation in the appropriate `docs/` category; do not scatter version plans or acceptance reports at repository root.
