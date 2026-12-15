---
title: ServerFS MCP
description: 选择最小 Core 拓扑，按需配置入口和宿主机执行能力。
---

ServerFS MCP 为 AI 客户端提供对显式配置的本地目录（Workdir）的受控访问。默认只读；写入需要明确策略和 revision 检查。可选能力包括有界二进制传输、确定性 Repo Ops 和宿主机 Agent 委托，不提供通用 Shell。

Linux、macOS、Windows 拥有独立的平台实现与安装产物，共享公开 MCP 契约。使用匹配的源码、经过验证的产物和平台手册。自 v0.28.0 起，managed 配置将安装与普通策略修改分离，编辑私有 TOML 后重启指定实例即可。v0.29.0 增加配置预览、脱敏诊断报告和能力发现 Resource。使用经过验证的 [v0.29.0 发布产物](https://github.com/NTLx/ServerFS_MCP/releases/tag/v0.29.0)；已有 v0.28.0 实例须通过适用拓扑的已验证正向升级路径，不支持跨版本降级。

v0.30.0 候选版本新增 `preview_edit_text_file`（有界、revision 校验、不写入、不占用 Writer Lease；实际编辑仍须使用 `edit_text_file` 并提供同一预期 revision）以及可选的 `read_image`（沿用二进制授权与限制，通过标准 MCP ImageContent 返回校验后的原始 PNG）。图像显示取决于 Host。详见[文件系统契约](https://github.com/NTLx/ServerFS_MCP/blob/integration/v0.30.0/contracts/v0.30.0/filesystem.md)。候选版本尚未发布。

## 从这里开始

1. 阅读[架构](./architecture/)，理解独立 Core、可选 Connector 和可选 Agent Bridge，以及各平台支持边界。
2. 按[快速开始](./getting-started/)选择宿主机上的最小部署。Linux 使用 Docker Compose；[macOS](./macos-native/)和 [Windows](./windows-native/)遵循原生部署流程。
3. 依据[配置](./configuration/)与[安全](./security/)设定精确 Workdir、访问策略和 HTTP 准入。如需宿主机执行，在初始配置时选择 Owned 或 Shared；验证 Core 文件访问与所需的各项接入。

## 按需选择组件

<div class="sf-table-scroll" role="region" aria-label="需求 / 指南" tabindex="0">

| 需求 | 指南 |
| --- | --- |
| 远程或本地直接 HTTP，无 Tunnel | [快速开始](./getting-started/) |
| Cloudflare 公网入口 | [Cloudflare Connector](./cloudflare-tunnel/) |
| OpenAI 入口 | [快速开始](./getting-started/)与 [Tunnel 诊断](./tunnel-diagnostics/) |
| HTTP 调用方认证 | [API Key](./api-key/)或 [OAuth](./oauth/) |
| 有界整文件传输 | [二进制传输](./binary-transfer/) |
| 确定性 Git 与命名仓库动作 | [Repo Ops](./repo-ops/) |
| 原生或 ACP Agent 任务 | [Agent Bridge](./agent-bridge/)与 [ACP](./acp/) |
| 可选建议能力 | [Jev 建议器](./jev-advisors/) |

</div>

:::note[组件所有权]
Connector 不拥有 Core 或 Bridge 的生命周期。每个签名 Bridge 接入需要显式 Core grant；共享 Core 不管理 Bridge owner。Agent 和 Repo Ops 按 Workdir 分别启用。普通策略修改仅在已安装拓扑内生效；增加未安装的 Bridge 或改变入口须通过独立的受支持操作。
:::

## 能力组合（v0.30.0 候选）

工具集合由已启用的能力决定，入口方式不会增加文件或 Agent 权限。

<div class="sf-table-scroll" role="region" aria-label="能力组合 / 工具数" tabindex="0">

| 能力组合 | 工具数 |
| --- | ---: |
| 文件系统 | 12 |
| 文件系统 + 二进制 | 15 |
| 文件系统 + Repo Ops | 16 |
| 文件系统 + 二进制 + Repo Ops | 19 |
| 文件系统 + Agent | 23 |
| 文件系统 + 二进制 + Agent | 26 |
| 文件系统 + Agent + Repo Ops | 27 |
| 完整可选能力 | 30 |

</div>

Agent 工具包含 `list_agent_tasks`；有效任务发现需要支持该方法的签名 v2 接入和已授权别名。工具已注册不代表每个平台和协议均支持所有操作。

已提交的部分结果可按快照读取。签名 v2 幂等重试仅限已验收的 Linux/macOS 受管 Codex 配置且实际声明支持时；Windows 签名重试与签名 v2 原生续接不可用。可复用 Provider 只读审批不可用。详见 [Agent Bridge](./agent-bridge/)。

## 运维与维护

使用 [Agent Skills](./agent-skills/)指导版本匹配的安装、配置、诊断、升级与组件操作。特定部署场景可参阅[宿主机可观测性](./host-observability/)与[受限网络 ARM64](./restricted-network-arm64/)。精确发布版本及实机验收另见[v0.29.0 发布清单](https://github.com/NTLx/ServerFS_MCP/blob/v0.29.0/docs/v0.29.0-release-checklist.md)。
