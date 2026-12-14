---
title: Windows 原生部署
description: 在 Windows 11 上部署原生 stdio 或独立命名 HTTP 组件。
---

ServerFS 支持 Windows 11 x64、本地 NTFS 与匹配的预构建 Rust/ABI3 native wheel。持久组件由当前用户 Task Scheduler 管理，使用无终端窗口的 launcher 和 Job 进程约束。无需 WSL、VM、SCM 服务或管理员提权。

## 选择合适的模式

<div class="sf-table-scroll" role="region" aria-label="模式 / 适用场景" tabindex="0">

| 模式 | 适用场景 |
| --- | --- |
| 本地 stdio | MCP 客户端在本机，无需持久 HTTP 服务 |
| 纯文件 Core | 需要认证后的 HTTP 文件访问，无需 Agent 前置依赖 |
| Owned Bridge | Core 需要专属 Agent 或 Repo Ops 执行边界 |
| Shared Bridge | 多个 Core 显式共享 Bridge；初始配置助手支持最多 16 个具有独立 grant 的 Core |

</div>

所有命名 HTTP Core 均可按需接入 Cloudflare 和 OpenAI Connector。Core 管理调用方认证。Agent 与 Repo Ops 根据 Workdir 分别启用；Shared Core 不管理 owner。

## 部署步骤

使用经过验证的 v0.29.0 产物和[原生手册](https://github.com/NTLx/ServerFS_MCP/blob/v0.29.0/windows/deployment/windows/native-operations.md)。已有 v0.28.0 实例仅在适用拓扑的正向升级路径已验证时升级。

1. 从 `windows/` 平台根目录使用普通非提权 PowerShell 会话、可信的已安装 controller、匹配的 Core/Native Wheel 与可信 uv 离线缓存。仅在需要 Bridge 时额外准备 Bridge Wheel。
2. 使用 `install-v25-runtime.py` 安装新的私有组件运行时，再使用 `configure-v25-private.py` 及 `--managed-file-only`、`--managed-owned`、`--managed-shared` 三者之一和相应的拓扑输入。初始配置助手生成独立 bearer 凭据与适用的签名 grant，不启动任何 task。
3. 使用组件 CLI（`python -I -B -m serverfs_mcp.windows_v25.cli`）注册并启动所需 task。启动 Shared owner 前，先以禁用状态注册其所有 Core task。先启动 Bridge，再启动依赖它的 Core；先验证认证后的 MCP，再增加 Connector。
4. 如需公网入口，为 Connector 准备独立 ID、可信可执行文件和私有 Provider 凭据。OpenAI 需要静态 Core bearer 认证及匹配的 bundled cloudflared。

:::note[普通策略变更]
后续 Managed Core 策略变更参见[配置](../configuration/)：执行 `serverfs instance config-path --instance <id>` 找到已安装的 TOML，在本地编辑，再执行 `instance restart` 和 `instance status`。Owner 策略另行操作。普通配置变更不重新安装运行时、不重复执行初始助手、不重新注册 task、不直接编辑派生 grant。
:::

初始配置助手支持 bearer 认证，并可通过 owner 私有、无凭据的 `--agent-proxy-env-file` 配置 runtime/ACP `use_proxy=true`；请使用版本匹配的手册。OAuth 和其他特殊配置仍使用高级手动路径。不要混用两条配置流程，也不要绕过私有 ACL 和 reparse-point 检查。

## 验证与运维

检查 task 注册与实际运行状态、匿名拒绝、认证后的 MCP initialize、Workdir 访问及显式启用的能力；另行验证公网可达。启动、停止、重启及卸载均使用精确组件、实例和 Connector ID。

先停入口，再停对应 Core；退役 Bridge 前确认所有依赖 Core 和活跃任务。uninstall 仅移除已验证的 task，不删除私有数据。配置失败保留诊断证据，不得在部分状态上盲目重试。已有部署应采用明确的迁移与失败恢复方案。v0.29.0 的正向升级仅面向 v0.28.0，须有适用拓扑的已验证路径；不支持跨版本降级。原生 Job Object 禁止 breakaway，覆盖普通后代进程树；刻意保留句柄的逃逸与独立外部守护进程不在保证范围。

Managed 生命周期、原生 Provider 和公网入口的验收限制见 [v0.29.0 清单](https://github.com/NTLx/ServerFS_MCP/blob/v0.29.0/docs/v0.29.0-release-checklist.md)。
