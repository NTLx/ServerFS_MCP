---
title: 快速开始
description: 部署并验证最小 Core，再按需接入其他组件。
---

## 1. 选择部署形态

<figure class="sf-plate">
  <a href="/ServerFS_MCP/figures/docs/getting-started-zh.svg"><img src="/ServerFS_MCP/figures/docs/getting-started-zh.svg" alt="选择拓扑、准备前置条件、配置并启动实例，再验证 MCP。" /></a>
  <figcaption>示意流程；实际步骤遵循所选平台部署手册。</figcaption>
</figure>

先阅读[架构](../architecture/)。macOS 或 Windows 上的本地 MCP 客户端可以使用原生 stdio，不需要持久 HTTP 服务。面向持久远程 MCP 时，选择满足需求的最小拓扑。本页演示纯文件 HTTP；如需宿主机执行，请按平台手册在初始配置时选择 Owned 或 Shared，不能仅靠修改 managed 纯文件实例的策略接入 Bridge。

<div class="sf-table-scroll" role="region" aria-label="平台 / 部署入口" tabindex="0">

| 平台 | 部署入口 |
| --- | --- |
| Linux amd64 / arm64 | Docker Compose；使用下方直接 HTTP 示例 |
| Apple Silicon macOS 27、APFS | [纯文件 HTTP 运维步骤](https://github.com/NTLx/ServerFS_MCP/blob/v0.30.0/macos/deployment/macos/README.md#3-stage-and-start-a-file-only-core) · [原生部署概览](../macos-native/) · 本地 stdio |
| Windows 11 x64、NTFS | [纯文件 HTTP 运维步骤](https://github.com/NTLx/ServerFS_MCP/blob/v0.30.0/windows/deployment/windows/native-operations.md#3-install-and-configure-a-file-only-http-core) · [原生部署概览](../windows-native/) · 本地 stdio |

</div>

使用经过验证的 [v0.30.0 正式发布产物](https://github.com/NTLx/ServerFS_MCP/releases/tag/v0.30.0)及匹配源码，仅支持从直接前序版本 v0.29.0 正向升级。新建实例优先采用受支持的 managed 路径；已有 v0.29.0 实例仅在相应拓扑的正向升级路径已验证时升级，普通策略变更不得重新安装。

## 2. Linux：managed 纯文件 HTTP Core

安装 Docker 与 Compose v2.24+。新建实例时，准备经过验证的本地 Core 镜像、匹配的宿主机 CLI、未占用的 loopback 端口，以及所有者私有 0700 目录内权限为 0600 的 TOML。Workdir 必须真实存在且不与私有服务根目录重叠。策略示例：

```toml title="TOML 示例"
[[workdirs]]
alias = "docs"
path = "/srv/serverfs-blue/docs"
read_only = true
```

```bash title="Bash 示例"
# 确认已验证且存在于本机的版本镜像；inspect 不会拉取镜像。
IMAGE_REF=ghcr.io/ntlx/serverfs_mcp:0.29.0
IMAGE_ID=$(docker image inspect --format '{{.Id}}' "$IMAGE_REF")
serverfs stage-file-only --instance blue --config /absolute/private/serverfs.toml --image-id "${IMAGE_ID:?Verified local image ID required}" --http-port 18080
serverfs instance restart --instance blue
serverfs instance status --instance blue
serverfs instance config-path --instance blue
```

Staging 不拉取或构建镜像，也不启动服务；它创建私有安装状态，在私有 `.env` 中生成唯一 bearer 凭据，仅在本地读取并配置客户端，禁止输出到日志。后续修改 `config-path` 返回的已安装 TOML，再重启同一实例。这不是旧版迁移命令。Owned/Shared 配置及支持的入口以 [v0.30.0 Linux 运维手册](https://github.com/NTLx/ServerFS_MCP/blob/v0.30.0/linux/deployment/linux/README.md) 为准。

需要内部网络、OAuth、额外入口或文件入口等特殊 overlay 组合时，使用当前 Linux 手册的显式 Compose 路径，不得将非 managed 的 env 槽位策略与 managed TOML 混用。

## 3. 连接并验证

在 MCP 客户端中选择 Streamable HTTP，地址为 `http://127.0.0.1:18080/mcp`，并在客户端私有认证 header 字段中配置 bearer 凭据。该 loopback 地址只适用于客户端和 Core 位于同一宿主机的场景，除非另行配置访问路径。

:::note[验收标准]
容器运行或 TCP 健康检查成功并不代表 MCP 验收通过。验证 initialize、tools/list、list_workdirs、目标目录的安全读取、只读目录的写入拒绝，以及缺少或错误凭据时的拒绝。v0.30.0 关闭全部可选能力时包含 12 个工具，新增 `preview_edit_text_file`。
:::

如果 MCP Host 支持 Resources，可读取 `serverfs://capabilities`，获取当前 Core 有效配置的 Workdir 与可选能力摘要；内容经过脱敏，不包含宿主机路径和凭据。`availability: not_checked` 明确表示尚未探测，不代表健康状态；该资源不会连接 Bridge 或 Provider。Agent 工具已注册时，可使用 `list_agent_runtimes` 查询实时 Runtime；`list_workdirs` 仍是 Workdir 清单的权威来源。

## 4. macOS 和 Windows：原生 stdio 或托管 HTTP

本地 MCP 客户端可以在 macOS 和 Windows 上直接通过 stdio 运行 Core。先使用[Reader 模板](../configuration/)，将示例路径替换为平台原生绝对路径，再配置客户端，使用匹配版本的 ServerFS Python 环境执行：

```text
serverfs serve --config <absolute-private-config-path>
```

此方式不会注册持久服务，也不需要 HTTP 地址或 Bearer 请求头。TOML 必须保持私有，并从一个真实存在、且 `read_only` 为 `true` 的工作目录开始。

需要持久 HTTP 服务时，使用表格中对应平台的托管式 File-only 步骤。该流程会创建命名 Core 及其私有认证输入；按运维手册在本机提供或读取 Bearer 凭据。验证匿名访问被拒绝、认证后的 `initialize`、`tools/list`、`list_workdirs`、安全读取和写入拒绝。不要将 Linux Docker 命令直接翻译到 macOS 或 Windows。

## 5. 按需选择能力与入口

- 直接远程 HTTP：配置精确 Host/Origin 准入及独立管理的 HTTPS 反向代理，公网访问需要调用方认证。认证模式见 [API Key](../api-key/)和 [OAuth](../oauth/)。
- 仅 Tunnel 或内部网络：使用 Linux 手册中对应的显式 Compose 拓扑。按对应 Provider 增加 [Cloudflare](../cloudflare-tunnel/) 或 OpenAI overlay/profile 与独立凭据；直接 HTTP 不要求任何 Tunnel。
- Agent 委托或确定性 [Repo Ops](../repo-ops/)：选择平台支持的[宿主机 Bridge](../agent-bridge/) 安装拓扑，明确 Core 身份和 Workdir/方法范围。已安装的纯文件实例增加 Bridge 需要独立的受支持安装或迁移，而非普通策略重启。不要仅为启用 Repo Ops 而启动 Agent Provider。
- [二进制传输](../binary-transfer/)：显式启用能力；可选文件入口采用独立 sidecar。

v0.30.0 的安装、显式 Compose 配置与正向升级边界见 [Linux 运维手册](https://github.com/NTLx/ServerFS_MCP/blob/v0.30.0/linux/deployment/linux/README.md)。不支持跨版本降级；失败时保留状态与授权门禁。其他平台使用各自原生手册，不直接翻译 Docker 命令。
