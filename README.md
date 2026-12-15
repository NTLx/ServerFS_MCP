# ServerFS MCP

**简体中文** · [English](README_EN.md)

[![Release](https://img.shields.io/github/v/release/NTLx/ServerFS_MCP)](https://github.com/NTLx/ServerFS_MCP/releases/latest)

- [官网](https://ntlx.github.io/ServerFS_MCP/zh-cn/)
- [文档](https://ntlx.github.io/ServerFS_MCP/zh-cn/docs/)
- [Releases](https://github.com/NTLx/ServerFS_MCP/releases)

**ServerFS MCP v0.30.0 — 开发候选**

Linux、macOS 和 Windows 各自拥有独立的 Core、Agent Bridge、构建、测试与部署实现，共享公开 MCP 契约。支持按授权别名发现任务、已提交的部分结果快照和受限的签名 v2 幂等重试。详见[发布说明](docs/releases/v0.30.0.md)与[发布验收清单](docs/v0.30.0-release-checklist.md)。

ServerFS MCP 是一个跨平台、自托管的 MCP 文件系统服务。它将明确配置的本地目录（Workdir）开放给 AI 客户端，默认只读，写入具有 revision 保护；按需增加二进制传输、确定性仓库操作（Repo Ops）和宿主机 Agent 委托。不提供 Shell 或通用命令执行接口。

## 按需组合，而非整套安装

```text
MCP 客户端 ── 直接 HTTP / 可选 Tunnel Connector ── MCP Core ── Workdir
                                                    │
                                              可选 Agent Bridge
                                                    │
                                           宿主机 Agent / Repo Ops
```

- **MCP Core** 管理 MCP 会话、HTTP 调用方准入、Workdir 策略和文件操作。原生本地 stdio 不需要持久 HTTP 服务。
- **Connector** 是可选的 OpenAI 或 Cloudflare Tunnel 入口，独立管理其入口凭据与生命周期；直接 HTTP 不是 Connector。
- **Agent Bridge** 是可选的宿主机执行边界。Agent 委托和 Repo Ops 分别按 Workdir 授权，不会因为安装 Bridge 而自动开启。

持久部署可以有多套命名 Core（`instance_id`）、各自的入口（平台支持时以 `connector_id` 区分）和独立 Bridge owner（`bridge_id`）。Core 的 Bridge 模式是：

| 模式 | 选择理由 |
| --- | --- |
| disabled | 只需要文件能力，无需 Agent Bridge 或 Provider 凭据 |
| owned | 需要专属 Bridge，隔离任务、状态和运行时 |
| shared | 多个 Core 显式接入同一宿主机上已有的独立 Bridge owner |

Shared Core 不拥有 Bridge owner 的生命周期，也不能通过共享用户或 IPC 获得额外授权。独立 Bridge 不得占用重叠的可写根目录。组件独立不意味着没有依赖：启动与退役须符合各平台就绪、活动任务和停止门禁。

## 修改已有 managed 实例的配置

自 v0.28.0 起，安装、管理员策略与运行状态分离。v0.29.0 在现有管理入口增加只读配置预览和脱敏诊断报告。在所属宿主机定位私有策略文件、使用本地编辑器修改，然后应用配置，无需重新安装服务。将示例 ID `blue` 替换为实际 managed Core ID：

```sh
serverfs instance config-path --instance <id>
serverfs instance restart --instance <id>
serverfs instance status --instance <id>
```

可选的 `serverfs instance preview --instance <id>` 显示配置影响及证据边界；`validate` 是更深入的只读预检，restart 始终重新校验。Linux 挂载变化可能使用已有镜像仅重建目标 Core 容器。Shared Owner 策略变更须独立授权并协调附属 Core。安装、身份、HTTP 准入、凭据轮换与旧版迁移仍属于独立操作。详见[Managed 实例运维指南](docs/managed-instance-operations.md)。

## 选择平台

| 平台 | 部署方式 | 指南 |
| --- | --- | --- |
| Linux | Docker Compose 管理命名 Core 和可选 Connector；可用直接 HTTP 或内部网络；可选 Bridge 为宿主机用户级 systemd 服务 | [Linux 部署](linux/deployment/linux/README.md) |
| macOS | Apple Silicon、原生 arm64、macOS 27、APFS；签名 SMAppService / LaunchAgents 与认证 Unix IPC | [macOS 部署](macos/deployment/macos/README.md) |
| Windows | Windows 11 x64、本地 NTFS、匹配 Native Wheel；当前用户 Task Scheduler、Job Object 和 Named Pipe，无需 WSL/VM | [Windows 部署](windows/deployment/windows/native-operations.md) |

统一的是公开 MCP 契约与安全结果，不强求三个平台共用内部实现。具体组件组合、命名 Connector 支持范围、安装与升级限制以平台指南为准。不引入中央服务管理器。

## 能力与安全

v0.30.0 候选版本新增 `preview_edit_text_file`（有界、revision 校验、不写入、不占用 Writer Lease；实际编辑仍须使用 `edit_text_file` 并提供同一预期 revision）以及可选的 `read_image`（沿用二进制授权与限制，通过标准 MCP ImageContent 返回校验后的原始 PNG）。图像显示取决于 Host。详见[文件系统契约](https://github.com/NTLx/ServerFS_MCP/blob/integration/v0.30.0/contracts/v0.30.0/filesystem.md)。候选版本尚未发布。

基础文件系统提供 12 个工具。启用二进制传输增加 3 个；Agent 委托增加 11 个（含 `list_agent_tasks`，有效调用需要支持该方法的签名 v2 接入）；Repo Ops 增加 4 个。这些能力独立启用，完整组合共 30 个工具，实际可执行能力以接入协议、授权与 runtime 为准。Repo Ops 不启动 Agent；Agent 使用宿主机的原生 Codex、Claude、Qoder 或显式配置的 ACP profile，Jev 仅提供建议。

签名 v2 重试仅在当前 runtime 和接入声明 `signed_v2_idempotency=true` 时可用（已验收范围为 Linux/macOS 的受管 Codex；Windows 不支持）；不支持签名 v2 原生续接。已提交的部分结果可按快照读取，不表示任务成功或未提交输出可恢复。可复用只读 Provider 审批不可用，优先使用受策略约束的结构化读取。Apps/Elicitation 默认关闭且不作为已支持 Host 能力宣传；Events、Tasks、Subscriptions 不开放。

Workdir 限制、deny/reserved 路径策略、revision 检查与写入授权不因入口变化而扩大。HTTP Core 配置精确 Host/Origin 准入；公网接入须有调用方认证。Tunnel 凭据与 HTTP 调用方凭据分离。Bridge 接入需要逐 Core 的显式授权，不将同 UID/SID 视为可信身份。

支持 MCP Resources 的 Host 可读取 `serverfs://capabilities` 获取当前实例的配置能力摘要；它不是 Bridge 或 Provider 的在线健康证明，不支持 Resources 时继续使用原有发现工具。管理端可执行 `serverfs instance support-bundle --instance <id>` 获取脱敏 JSON 诊断报告；未知、未检查或部分证据不代表健康。

## 开发工作目录

各平台独立的源码、构建与测试工作目录分别为 [Linux](linux/)、[macOS](macos/) 和
[Windows](windows/)；公共协议契约及分发工具保留在仓库级别。
开发与验收以 [AGENTS.md](AGENTS.md) 与[维护者流程](docs/maintainers/workflow.md) 为准。

## 开始使用

先确定安装拓扑。仅需要文件访问时使用最小纯文件 Core；如需 Agent 或 Repo Ops，按平台手册配置 Owned 或 Shared 接入。按实际依赖顺序激活并验证 Core 及所选组件。后续可在已安装且获授权的拓扑内调整能力；增加未安装的 Bridge 或 Connector 属于独立管理操作。

- [架构与部署选择](https://ntlx.github.io/ServerFS_MCP/zh-cn/docs/architecture/) · [快速开始](https://ntlx.github.io/ServerFS_MCP/zh-cn/docs/getting-started/)
- [HTTP API Key](docs/api-key.md) · [OAuth](docs/oauth.md) · [Cloudflare Connector](docs/cloudflare-tunnel.md)
- [Agent Bridge](https://ntlx.github.io/ServerFS_MCP/zh-cn/docs/agent-bridge/) · [Agent Skills](skills/README.md)（七个 Skills 与仅包含 Skills 的 Plugin）
- [仓库文档索引](docs/README.md) · [维护者指南](docs/maintainers/README.md)

使用 v0.30.0 对应的已验证发布产物；若尚未发布，请勿将候选版本当作稳定版本。正向升级目标为 v0.29.0，须有适用拓扑的明确迁移步骤及验收证据；不支持跨版本降级。迁移失败时保留私有状态和安全门禁，不强制恢复旧权限。实际公网接入在各实例迁移时单独验证。
