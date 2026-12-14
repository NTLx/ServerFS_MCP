---
title: 配置
description: 配置 Core、Workdir 与可选能力。
---

每个 Core 拥有独立配置。对于 managed 命名实例，编辑私有管理员 TOML 后重启指定实例即可应用普通策略变更。安装身份、HTTP 准入与 Connector 凭据独立管理。已有 v0.28.0 实例使用其版本匹配的管理命令；升级至 v0.29.0 须有适用拓扑的明确迁移方案与验收证据。

## 1. 选择配置格式

<div class="sf-table-scroll" role="region" aria-label="平台 / Managed Core 策略 / 持久 HTTP 与组件" tabindex="0">

| 平台 | Managed Core 策略 | 持久 HTTP 与组件 |
| --- | --- | --- |
| Linux | 私有 TOML，最多 16 个 Workdir | 命名 Compose project、部署专用 env、暴露及 Bridge overlay、可选 Connector profile |
| macOS / Windows | 原生 TOML，最多 64 个 Workdir | 私有 HTTP 准入输入、命名服务 manifest、独立 Bridge/Connector 配置 |

</div>

使用 v0.29.0 各平台独立模板：[Linux TOML](https://github.com/NTLx/ServerFS_MCP/blob/v0.29.0/linux/serverfs.toml.example)、[Linux 部署 env](https://github.com/NTLx/ServerFS_MCP/blob/v0.29.0/linux/.env.example)、[macOS TOML](https://github.com/NTLx/ServerFS_MCP/blob/v0.29.0/macos/serverfs.toml.example)、[Windows TOML](https://github.com/NTLx/ServerFS_MCP/blob/v0.29.0/windows/serverfs.toml.example)。替换所有生效的示例路径，私有输入不得位于暴露的 Workdir 内。不要将 Linux 旧版 env 槽位策略与 managed TOML 混用。

## 2. 定义最小必要 Workdir

Managed TOML（Linux 示例；其他平台请替换为所属主机实际存在的绝对路径）：

```toml title="TOML 示例"
[[workdirs]]
alias = "docs"
path = "/srv/serverfs-example/docs"
read_only = true
```

别名唯一，以字母开头，最多 32 个字母、数字、下划线或连字符。路径必须是实际存在且已授权的目录，不允许重定向路径组件或父目录遍历。不要暴露私有服务根目录、凭据目录或整个用户主目录。可写 Workdir 同时需要显式策略和操作系统写权限。Linux 的只读策略还控制 bind mount。

### 四种起步模板

选择一种策略形态并替换示例别名与路径。以下只是 TOML 配置片段，不是运行时安全配置档或安装命令。

- **Reader**：`read_only = true`，关闭 Agent 与 Repo Ops，不需要 Bridge。
- **Editor**：`read_only = false`，关闭 Agent 与 Repo Ops，不需要 Bridge。
- **Repository**：可写 Workdir，设置 `repo_ops_enabled = true`；需要授权 Bridge，但不需要 Agent runtime。
- **Agent Workspace**：可写 Workdir，设置 `agent_mode = "workspace-write"` 和精确 runtime 白名单；需要授权 Bridge，并在宿主机独立安装、认证 Provider。

**Reader**
```toml title="Reader 模板"
[[workdirs]]
alias = "docs"
path = "/absolute/existing/path"
read_only = true
```

**Editor**
```toml title="Editor 模板"
[[workdirs]]
alias = "workspace"
path = "/absolute/existing/path"
read_only = false
```

**Repository**
```toml title="Repository 模板"
[[workdirs]]
alias = "repo"
path = "/absolute/existing/repository"
read_only = false
repo_ops_enabled = true
```

**Agent Workspace**（以 Codex 为例；仅在宿主机已安装并完成认证时启用）
```toml title="Agent Workspace 模板"
[agent]
enabled = true

[agent.codex]
enabled = true
codex_bin = "codex"
use_proxy = false

[[workdirs]]
alias = "workspace"
path = "/absolute/existing/workspace"
read_only = false
agent_mode = "workspace-write"
agent_runtimes = ["codex"]
```

Repo Ops 检查不需要启用 Agent runtime。若要使用命名的 `run_repo_action`，还必须显式配置 `repo_actions` 白名单；不要为了让模板显得完整而随意添加命令。只读 Repository Workdir 可以检查，但不能 commit 或 push。Agent 的 `workspace-write` 同时要求 `read_only = false` 和精确 runtime 白名单。

这些片段只表达 Core 策略。Linux 仍需单独配置 Compose/宿主机 Bridge 部署与 attachment；macOS 和 Windows 则使用各自原生 provision 流程。修改 TOML 不会安装 Bridge、创建 attachment grant 或 Provider 凭据，也不能授权 Shared Owner 变更。组合 Shared、Agent 和 Repo Ops 前，先核对平台支持矩阵。

## 3. 理解策略继承

<div class="sf-table-scroll" role="region" aria-label="设置 / Linux managed TOML / macOS / Windows TOML" tabindex="0">

| 设置 | Linux managed TOML | macOS / Windows TOML |
| --- | --- | --- |
| 隐藏文件、读写限制、二进制传输 | `[defaults]` 与逐 Workdir 覆盖 | 全部 Workdir 共用 `[defaults]` |
| 额外 deny glob / 内建 deny 覆盖 | 支持；额外规则取并集 | 保留内建 deny，不接受这些覆盖字段 |
| 只读、Agent mode/runtimes、Repo Ops | 逐 `[[workdirs]]` 配置 | 逐 `[[workdirs]]` 配置 |

</div>

Linux 未填写的覆盖项继承默认值；额外 deny 规则不能替代全局安全底线。保持内建 deny 开启，仅对目标 Workdir 启用 Agent 或 Repo Ops。原生 TOML 拒绝未知字段，不要照搬 Linux 专属配置项。

默认限制包括文本每页读取 512 KiB / 500 行、单次文本变更 1 MiB、整文件二进制传输 8 MiB。Linux 二进制限制是默认值，直接传输使用显式 managed Workdir 覆盖值；文件入口另外执行其全局上限。见[二进制传输](../binary-transfer/)。

## 4. 独立配置 HTTP 准入

Linux 按[运维手册](https://github.com/NTLx/ServerFS_MCP/blob/v0.29.0/linux/deployment/linux/README.md)选择仅内部 HTTP 或直接端口发布。Core 监听端口与宿主机发布端口分离。Linux Host 白名单留空时派生 `serverfs-mcp:<HTTP_PORT>`，只允许实际需要的 authority。Origin 白名单留空拒绝非空 Origin。保留 DNS rebinding 防护，公网访问使用 HTTPS。

命名原生 HTTP 准入要求精确配置 hostname 和 loopback authority，使用 [macOS](../macos-native/) 或 [Windows](../windows-native/) 手册，而非 Linux env 模板。

选择一种调用方认证方式：

- [静态 API Key](../api-key/)：优先使用 Authorization Header，URL 参数可能被日志记录。
- [OAuth](../oauth/)：使用独立配置的授权服务与私有 introspection。

显式 Compose 路径默认关闭两者；managed 直接 HTTP staging 则生成唯一私有 bearer key。不得发布未认证的 Core。原生 HTTP 必须配置一种认证方式。本地 stdio 不使用 HTTP 认证。Connector 凭据独立；命名 OpenAI HTTP Connector 要求静态 bearer 认证。

### 可选的 Tailscale Serve / Funnel

ServerFS 不管理 Tailscale，也不会创建 Tailscale 映射。可以在现有 direct-HTTP Core 前放置**由管理员独立管理**的 Tailscale Serve 反向代理，并将 Core 的 loopback 监听端口作为后端。Core 原有的 Host/Origin 校验、DNS rebinding 防护和调用方认证必须保持开启。

- **Serve** 将 HTTPS 入口提供给能够访问同一 tailnet 的设备。它不会让不在该 tailnet 上的云端 MCP 客户端自动访问私有入口。
- **Funnel** 会将选定入口公开到互联网。必须按公网暴露处理：配置强度足够的 ServerFS API Key 或 OAuth，仅允许精确的公网 Host 和所需 Origin，并在启用前取得明确授权。
- Host 白名单应匹配 Core 经代理后实际收到的 authority；浏览器调用方的 Origin 需要单独配置。通过真实 Tailscale 入口执行带认证请求，分别验证两项规则。不要假定 tailnet 成员身份可以替代 ServerFS 认证，也不要把 Serve 进程运行视为 MCP 公网入口健康证明。
- Tailscale 在外部终止 HTTPS；条件允许时，后端应继续仅绑定 loopback。不要仅为适配代理而将 Core 监听扩大到 LAN 或公网网卡。
- 映射在 ServerFS 之外管理。修改前检查已有 Serve/Funnel 状态，只移除归属于该 ServerFS 入口的映射；避免可能影响其他应用的全局 reset 操作。

以上仅为部署指引。ServerFS 不安装 Tailscale 依赖、不修改防火墙、不配置 Serve/Funnel，也不宣称已完成真实入口验证。公开 Funnel 投入使用前，必须另行验证认证、Host/Origin 准入及映射清理。

## 5. 按需启用能力

<div class="sf-table-scroll" role="region" aria-label="能力 / 策略与前提" tabindex="0">

| 能力 | 策略与前提 |
| --- | --- |
| [二进制传输](../binary-transfer/) | 显式开启；上传要求可写；文件入口另行配置 |
| [Repo Ops](../repo-ops/) | 逐 Workdir 启用，需已授权宿主机 Bridge，无需 Agent runtime |
| [Agent 委托](../agent-bridge/) / [ACP](../acp/) | 需授权 Bridge 与 runtime 白名单；运行要求 workspace-write 和可写 Workdir |
| [Jev](../jev-advisors/) | Bridge 侧可选建议，不授予权限 |

</div>

Linux 支持 1–16 个显式授权的 Agent 和/或 Repo Ops 槽位。macOS Shared 支持 1–16 个 owner 授权的 Agent Workdir。macOS Shared Core 不支持 Repo Ops；新建 Owned Core 可显式选择签名 v2，逐别名配置 Agent/Repo Ops grant。Windows 初始共享配置需要精确策略子集与独立 grant。按照平台手册配置；开启能力的开关不能替代有效绑定。

Provider 可执行文件与凭据保留在宿主机。各组件的出站代理独立配置。Linux managed Owned 策略由 Core TOML 派生；独立 Shared Owner 拥有独立管理员策略，生成的私有 Bridge JSON 不是日常编辑入口。Agent 代理端点必须无凭据。Windows 命名配置支持通过受保护、无凭据的 `--agent-proxy-env-file` 按 Runtime/ACP 设置 `use_proxy=true`；不能假定修改 Core env 就会改变 owner。

## 6. 应用并验证 managed 策略

<figure class="sf-plate">
  <a href="/ServerFS_MCP/figures/docs/configuration-zh.svg"><img src="/ServerFS_MCP/figures/docs/configuration-zh.svg" alt="定位权威 TOML，本地编辑，可选预检，重启指定实例并核实生效策略。" /></a>
  <figcaption>仅适用于普通 Core 策略；Owner 策略与安装身份独立管理。</figcaption>
</figure>

在所属宿主机上确认目标 managed Core，再定位权威配置文件（将 `blue` 替换为实际实例 ID）：

```sh title="Shell 示例"
serverfs instance config-path --instance blue
```

使用本地编辑器修改私有 TOML。先执行只读 `preview` 查看配置与生效状态、是否需要重启，以及 Linux 是否需要创建/重建 Core 容器；它不会修改文件或重启服务。运行中的 Core 身份、认证及策略证据均通过核验时，预览比较当前生效能力与拟议配置，无须保存第二份策略快照。这是能力差异而非完整生命周期预测；支持的 Owner 策略变更会进行只读的持久化任务阻塞检查，不会获取写入 lease，独立 Connector 健康仍未核验。可选的 validate 是更深入的只读预检，不会预留配置；restart 始终重新校验。

```sh title="Shell 示例"
serverfs instance preview --instance blue
serverfs instance validate --instance blue
serverfs instance restart --instance blue
serverfs instance status --instance blue
```

排障时可以生成脱敏的 Core 诊断报告：

```sh title="Shell 示例"
serverfs instance support-bundle --instance blue
```

命令将 JSON 输出到 stdout（如需重定向到文件，请使用仅操作者可访问的本地目录）。报告省略原始日志、文件内容、凭据、任务 ID、提示词及结果。顶层 `agent_tasks` 仅包含通过签名只读 `task.list` 按 Agent 授权别名汇总的数量：活跃、排队、启动中、运行中、等待审批/提问及待处理交互。`known`、`truncated`、`not_verified`、`not_applicable` 区分完整、部分和不可用的观察结果；这些只是某一时刻的计数，不构成任务已静默或可安全重启的证明。原生观察字段还提供有限的本地 Bridge 准入/进程状态、针对已核验生效 attachment 全部授权别名的有界签名本地 `bridge.ping` 结果，以及 Connector 进程状态。`bridge.availability` 区分 `ready`、`unavailable`、`not_verified`、`not_applicable` 和 `not_checked`；ping 成功仅证明本地 RPC 可用，不代表 Provider/Runtime 就绪、所有方法或授权均有效，也不代表公网入口健康。`connectors.process_inventory` 和 `connectors.processes` 提供有界的本地 Connector 进程观察；由于没有探测公网 MCP 入口，`connectors.availability` 刻意保持 `not_checked`。Connector 进程状态不能证明公网入口健康。三个平台的 `native_observations.guard_presence` 均仅对已核验 attachment 的 Guard 文件进行有界元数据计数，不读取内容、不获取 Writer Lease。存在 Guard 也可能意味着任务正常运行；计数不能证明需要恢复、任务静默或可安全重启。无法核验或不安全的元数据报告为 `not_verified`。Owner 全量清单覆盖所有已配置 Workdir，包括 Agent 禁用的别名。它仅返回有界计数：配置别名、识别到的 Guard 文件、匹配文件及未匹配文件。旧 slot 文件和过期别名哈希计为未匹配；`configured_alias_count - matched_guard_artifact_count` 表示没有匹配 Guard 文件的配置别名数量。该元数据扫描会校验目录快照稳定性，并限制为最多 2,048 个目录项和 512 个识别到的 Guard 文件；不安全、超限或变化中的证据返回 `not_verified`。这些计数不能证明 Guard 有效、Writer 正在运行、任务已静默或可以安全恢复。Writer Lease 活跃状态仍为 `not_checked`，因为 POSIX `flock` 和 Windows `LockFileEx` 无法提供统一可靠的只读所有权查询。分享前请检查 Workdir 别名和 Runtime 标识是否敏感。

restart 成功意味着已应用捕获的策略并验证受影响组件的就绪状态。检查配置状态与实际生效状态；pending、invalid、failed 或 unknown 均不代表已应用。Linux 挂载源或标志变更时，可能使用已有镜像仅重建目标 Core 容器。原生平台的普通策略变更不重新安装运行时或注册服务。

:::caution[Shared Owner 权限边界]
Shared Core 不能改变 owner 权限。Owner 级策略须获得独立授权，通过 `serverfs owner validate/status/restart --bridge-id <id>`（分别执行对应子命令）协调全部附属 Core。不要手工修改派生 grant/binding，不要盲目重试 pending/failed Shared commit。不提供通用跨调用恢复修改接口；保留 lease/guard 并失败关闭。安装、端点、认证、凭据变更仍属独立操作。
:::

Linux 已验证两类严格限定的同版本恢复：候选 Core 通过认证就绪检查、但尚未提交激活事务时升级控制器中断；以及 schema-1/2 历史迁移完成并正向升级后，独立纯文件 Core 容器单独丢失。后一场景要求已应用策略不变、历史槽位完全一致、派生声明完整且保留原 managed 网络。两者均不允许更换已选镜像或重建未知拓扑。显式重启前须阅读 [Linux 恢复手册](https://github.com/NTLx/ServerFS_MCP/blob/v0.29.0/linux/deployment/linux/README.md#completed-legacy-file-only-migrations-and-narrow-recovery)。其他恢复边界仍须独立验收。正向升级与恢复不同：已完成且保持原策略的 schema-1 直连 Owned/Shared 迁移实例已通过先升级 Owner、再升级 Core 的原生验收，仍须核实历史证据与当前签名授权。参见[历史 Bridge 升级范围](https://github.com/NTLx/ServerFS_MCP/blob/v0.29.0/linux/deployment/linux/README.md#completed-direct-legacy-owned-and-shared-migrations)。

参见 [Managed 实例运维指南](https://github.com/NTLx/ServerFS_MCP/blob/v0.29.0/docs/managed-instance-operations.md) 中的命令结果与拒绝边界。验证认证后的 MCP、预期工具、安全读取及拒绝行为；配置文件正确或 task 正在运行不等于权限已经验证。见[安全模型](../security/)。
