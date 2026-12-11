---
title: Connector 诊断
description: 分别诊断 Core 可达、Connector 注册、公网 MCP 与响应投递。
---

本指南用于入口故障，不要直接重启整个部署。先记录精确 Core/Connector、平台、版本、端点、故障时间及近期变更。直接 HTTP 不存在待诊断的 Connector。

## 1. 定位故障边界

<figure class="sf-plate">
  <a href="/ServerFS_MCP/figures/docs/tunnel-diagnostics-zh.svg"><img src="/ServerFS_MCP/figures/docs/tunnel-diagnostics-zh.svg" alt="依次检查 Core 准入、Connector 就绪、Provider 路由、认证后远程 MCP、长连接或响应投递。" /></a>
  <figcaption>在首个失败边界定位；不要重启无关组件。</figcaption>
</figure>

<div class="sf-table-scroll" role="region" aria-label="检查 / 成功表示" tabindex="0">

| 检查 | 成功表示 |
| --- | --- |
| Core 监听与认证后的 MCP initialize/tools/list | 本地 Core 和调用方准入正常 |
| 所选 Connector 进程与就绪状态 | 目标本地入口进程运行 |
| Provider 注册、DNS/TLS 和路由 | 外部服务可到达目标路由 |
| 认证后的远程 MCP 与安全读取 | 指定客户端端到端可用 |
| 长连接 SSE / 已完成响应 | 对应会话及投递路径正常 |

</div>

按顺序检查，定位首个失败边界。核对实际 Host 与凭据，不泄露密钥。API Key 401、OAuth challenge 或 resource mismatch 见 [API Key](../api-key/)与 [OAuth](../oauth/)，不要扩大白名单或关闭安全机制。

## 2. 检查所选组件

在 `linux/` 平台根目录操作，使用目标 project 的实际安装配置，不另造旧版 env。对于 Managed Core，先检查 `serverfs instance status --instance <id>`，按 [v0.28.0 手册](https://github.com/NTLx/ServerFS_MCP/blob/v0.28.0/linux/deployment/linux/README.md)确认支持的 Connector/迁移流程。对于显式非 managed Compose project，使用其已有的完整 env、overlay 和 profile。在 Bash 中保留 [Linux 运维手册](https://github.com/NTLx/ServerFS_MCP/blob/v0.28.0/linux/deployment/linux/README.md)所述完整 Compose 命令数组，下方以 `deployment` 表示。不要为了诊断另建不完整的部署组合。

```bash title="Bash 示例"
# 根据实际部署选择 openai-tunnel 或 cloudflared。
service=cloudflared
"${deployment[@]}" ps serverfs-mcp "$service"
"${deployment[@]}" logs --tail=100 "$service"
```

macOS 使用命名实例 `status` 或 `owned-status`，确认精确 staged Connector。Windows 使用组件 CLI 的 `status` 并指定 Core 与 Connector ID。原生状态与日志路径见 [macOS](../macos-native/) 或 [Windows](../windows-native/)。Job 已注册或进程正在运行不能证明公网可达。

## 3. Cloudflare

确认 Tunnel 身份、Provider 路由未涉及无关 hostname，以及 origin 从 cloudflared 的网络空间实际可达（Linux 服务 DNS，原生 loopback）。检查凭据文件权限、Provider 注册和出站网络、公网 DNS/TLS、实际转发 Host，最后验证认证后的公网 MCP。Provider 已连接不等于 Core 已授权。见 [Cloudflare Connector](../cloudflare-tunnel/)。

## 4. OpenAI

Linux 命名 HTTP 的健康监听固定为内部 loopback 8080。原生 job 可能使用动态分配端口，不应假定为 8080。

```bash title="Bash 示例"
"${deployment[@]}" exec openai-tunnel \
  /usr/bin/tunnel-client health --port 8080 --require-control-plane-poll --json
```

该探针要求就绪且 daemon 启动以来至少完成一次成功的 control-plane poll，不能证明持续轮询或结果投递。对于支持详细 health route 的客户端，只查看相关诊断快照（使用实际健康端口及可信本地 HTTP 客户端，已测试的 Alpine 镜像含 wget）。

```bash title="Bash 示例"
"${deployment[@]}" exec openai-tunnel \
  wget -qO- 'http://127.0.0.1:8080/health?details=true'
```

<div class="sf-table-scroll" role="region" aria-label="证据 / 含义" tabindex="0">

| 证据 | 含义 |
| --- | --- |
| `/healthz` / `/readyz` | 存活 / 启动就绪 |
| `/health/mcp` | 上游 MCP 观测；无观测可能只是没有流量 |
| `/health/control-plane` | 已完成轮询、失败及退避；正在 long poll 属正常 |
| `/health/response-delivery` | 完成结果是否被上游接收，与轮询独立 |
| `/health/queue`、`/health/dispatcher` | 积压、背压与活动操作 |

</div>

Component route 可能返回 HTTP 200 但 JSON 显示 degraded。健康路由与参数取决于实际客户端构建；核对其 help 与版本要求。`tunnel-client doctor --explain` 是 preflight，不能替代运行中进程的证据。

MCP 访问失败时检查命名 HTTP upstream URL、精确 Host 与匹配的静态 Core bearer 文件。控制面凭据另行配置。轮询失败时检查 Provider 网络与 Connector 独立代理；该代理不配置镜像拉取。轮询成功但收不到结果时先检查响应投递。命名 OpenAI HTTP 不支持 OAuth-only Core。

## 5. 恢复与验证

:::note[限定范围的恢复]
在已授权的局部修复前保留证据。按平台流程仅重启出错组件，确认无关 Core、Bridge 与 Connector 身份不变。验证新的远程 MCP 会话，按需另行检查 SSE，不假定旧会话重放。
:::

Agent 排障应只读取相关小型状态快照与近期脱敏日志，不读取完整 env、无限制日志或原始响应载荷。禁止公开健康/管理端口与凭据。报告实测状态、时间、失败边界和剩余不确定性。
