---
title: macOS 原生部署
description: 在 Apple Silicon 上选择原生 stdio 或命名 HTTP 实例。
---

ServerFS 支持 Apple Silicon、原生 arm64、macOS 27.x 与本地 APFS，遵循当前用户的文件权限和 macOS 隐私保护。持久 HTTP 服务通过签名的 SMAppService / LaunchAgents 管理，无需 Docker、Rosetta 或 root LaunchDaemon。

## 选择合适的模式

<div class="sf-table-scroll" role="region" aria-label="模式 / 适用场景" tabindex="0">

| 模式 | 适用场景 |
| --- | --- |
| 本地 stdio | MCP 客户端在本机，无需持久服务 |
| 纯文件 Core | 需要认证后的 HTTP 文件访问，不需要 Bridge |
| Owned Bridge | Core 需要专属 Agent 或 Repo Ops 执行边界 |
| Shared Bridge | 多个 Core 接入已有的 v2 Bridge owner；每个 Core 支持 1–16 个 owner 授权的 Agent Workdir；不支持 Repo Ops |

</div>

纯文件与 owned Core 可按需接入 OpenAI 和 Cloudflare Connector。Shared Core 不提供 Connector staging 接口。Owned v1 使用专属本机 socket 和策略校验。Managed Owned staging 必须显式选择 v1 或签名 v2；不能原地切换已有实例协议。共享接入使用独立签名 v2 grant。

## 部署步骤

使用经过验证的 v0.30.0 产物和[原生手册](https://github.com/NTLx/ServerFS_MCP/blob/v0.30.0/macos/deployment/macos/README.md)。已有 v0.29.0 实例仅在适用拓扑的正向升级路径已验证时升级。

1. 在 `macos/` 平台根目录准备版本匹配的 Core 环境（按需另备 Bridge 环境），在新的私有位置构建签名模板 App。
2. 准备私有原生 TOML、独立 loopback 端口及私有 HTTP 准入输入。Host 白名单必须精确匹配所配置的 hostname 及其后的 loopback authority。
3. 使用命名 CLI（`python -m serverfs_mcp.darwin_instance_cli --instance <id>`）。纯文件 Core 使用 `stage --managed-policy`，随后执行 `serverfs instance restart --instance <id>`；Owned 使用 `owned-stage --managed-owned --agent-protocol v1` 或 `v2`，按手册执行初次启动；Shared 使用 owner 签发的精确 binding 和固定 runtime，Managed staging 和启动使用 `--managed-shared`。固定范围的 Managed Shared Owner 安装器仅支持固定的初始发现与就绪范围，不代表通用 Agent 提交能力；以手册的明确限制为准。
4. 如系统要求，在系统设置中批准登录项。先验证 Core，再启动可选 Connector。

:::note[普通策略变更]
后续 Managed Core 策略变更参见[配置](../configuration/)：执行 `serverfs instance config-path --instance <id>` 找到已安装的 TOML，在本地编辑，再执行 `instance restart` 和 `instance status`。Owner 策略另行操作。普通配置变更不重复 staging、不替换或重新签名已安装的 App、不直接编辑派生 grant。
:::

同一 Provider 的额外 Connector ID 需在纯文件/owned Core staging 时预声明。OpenAI HTTP 使用独立控制面密钥文件与静态 Core bearer 文件；Tunnel 凭据不能替代调用方认证。

## 验证与运维

检查匿名请求拒绝、认证后 MCP initialize、安全的 Workdir 访问及显式开启的 Agent/Repo Ops 能力。Job 注册成功不能证明公网可达。按精确身份操作 Connector，确认无关组件未停止，并在重启后建立新会话。

先停 Connector，再停相应 Core 或 owned pair。Shared Core 不管理 Bridge owner。命名 staging 命令用于新建实例，已有部署应制定明确的迁移与同版本恢复方案；不支持跨版本降级。普通 launchd 进程组清理不是通用旧 Provider 停止证明，执行状态未知时保留恢复 guard。Managed 生命周期的发布验收及限制见 [v0.30.0 清单](https://github.com/NTLx/ServerFS_MCP/blob/v0.30.0/docs/v0.30.0-release-checklist.md)。
