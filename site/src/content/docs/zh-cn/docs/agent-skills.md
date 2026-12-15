---
title: Agent Skills
description: 按任务选择 ServerFS 运维 Skill，并使用仅包含 Skills 的可移植 Agent Plugin。
---

ServerFS 维护七个运维 [Agent Skills](https://github.com/NTLx/ServerFS_MCP/tree/v0.29.0/skills)，用于指导 Agent 安全使用已有产品接口。Skills 自身不安装 ServerFS 服务、不增加 MCP 工具、不授予权限。

## 选择一个 Skill

<div class="sf-table-scroll" role="region" aria-label="用户目标 / Skill" tabindex="0">

| 用户目标 | Skill |
| --- | --- |
| 新建本地或命名持久 Core | `serverfs-install` |
| 已有 Core 与 workdir 策略 | `serverfs-configure` |
| 从 v0.28.0 正向迁移 | `serverfs-upgrade` |
| 只读优先的故障定位 | `serverfs-diagnose` |
| 指定 OpenAI 或 Cloudflare Connector | `serverfs-tunnel` |
| HTTP 调用方认证 | `serverfs-auth` |
| Host Bridge、grant、runtime 或任务 | `serverfs-agent-bridge` |

</div>

Repo Ops 不新增独立 Skill：策略由 `serverfs-configure` 管理，接入由 `serverfs-agent-bridge` 管理，实际已授权仓库操作直接使用 [Repo Ops MCP 工具](../repo-ops/)。不要仅为执行确定性的 Git 操作而委派 Agent。

## 按需加载上下文

1. 读取匹配的 `SKILL.md`，确认安装版本、平台、精确组件 ID、目标与允许变更范围。
2. 按需加载匹配的平台或模式 Reference（若有）。选择 v0.29.0 的 `linux/`、`macos/` 或 `windows/` 作为平台根目录；平台 Runbook、配置模板与 Bridge 路径相对于该平台根目录，公共 `docs/` 和 `site/` 相对于仓库根目录，而不是 ZIP 目录。
3. 阅读相关 Runbook 章节、实际配置及受支持的 CLI/tool schema。无法确认时停止在非修改性指导阶段。
4. 使用有界证据，保留无关工作，记录实际验证和未验收事项。

仓库 Skills 索引用于导航与维护；必要的停止条件保留在每个运行时 Skill 中。避免把无关平台流程、历史报告、大范围日志或原始二进制数据加载到 Agent 上下文。

## 操作边界

:::caution[操作边界]
纯文件服务不需要 Bridge；Agent 和 Repo Ops 独立启用，Shared Core 不能管理 owner。Connector 凭据不等于调用方认证。Managed 实例的普通 Workdir 策略修改使用本地实例重启流程；安装、从 v0.28.0 正向迁移及独立授权的 Shared Owner 操作属于不同范围。不支持跨版本降级，未知恢复状态失败关闭。保留原生 create-only 安装限制。不用示例覆盖现有策略，不泄露私有状态、不清除 recovery guard，也不把注册成功当作实时就绪。Skills 不替代用户授权或产品本身的权限约束。
:::

## 可移植 Agent Plugin

根目录 `plugin.json` 是 skills-only 的可移植 Agent Plugins manifest。v0.29.0 发布产物为 `serverfs-plugin-v0.29.0.zip`。使用可信、版本匹配的产物，通过实际 Agent 客户端支持的 Plugin 安装方式导入。

ZIP 包含 `serverfs/plugin.json` 和七个 Skill 目录及 Markdown Reference，不含 Skills 索引、完整 checkout、`mcp.json`、实例端点 URL 或凭据。实际 ServerFS MCP 连接需另外配置；ZIP 不会自动复制 Skills 至 Provider 私有目录。

维护者可在版本匹配的 checkout 中使用仓库打包脚本验证和构建：

```bash title="Bash 示例"
python deployment/plugin/package_plugin.py validate --tag v0.29.0
python deployment/plugin/package_plugin.py build --output-dir /absolute/private/output --tag v0.29.0
```

使用 Python 3.12 或更新版本。本地构建/验证不等同于发布或远程服务验收。


v0.30.0 Skills 与 Plugin 随版本匹配源码同步，构建校验使用 `--tag v0.30.0`；安装使用经过验证的正式发布 ZIP。正向升级仅支持从 v0.29.0 迁移，不能沿用历史迁移证据。编辑预览和图像读取仅在服务实际注册且授权允许时使用。
