---
title: Agent Bridge
description: 可选的宿主机 Agent 委派与确定性 Repo Ops。
---

Agent Bridge 在宿主机运行，独立于 MCP Core 和 Connector，负责 Agent 执行、任务状态、写入协调与 Repo Ops。

## 选择接入模式

<div class="sf-table-scroll" role="region" aria-label="模式 / 适用场景" tabindex="0">

| 模式 | 适用场景 |
| --- | --- |
| `disabled` | 纯文件服务，无需 Bridge。 |
| `owned` | 一个 Core 拥有专用 Bridge。 |
| `shared` | 独立管理的 Bridge 为同一宿主机上显式授权的 Core 提供服务。 |

</div>

Linux 命名实例使用宿主机用户级 systemd 服务及签名 Unix Socket 接入。macOS 使用原生 SMAppService 和 Unix Socket；Owned v1 保留私有 manifest、策略与 IPC 校验；Managed Owned staging 必须显式选择 v1 或签名 v2。Windows 使用原生计划任务和 Named Pipe 授权。部署见 [Linux v0.28.0 指南](https://github.com/NTLx/ServerFS_MCP/blob/v0.28.0/linux/deployment/linux/README.md)、[macOS](../macos-native/) 或 [Windows](../windows-native/)。

:::caution[独立 Owner 权限]
共享 Core grant 限制允许的方法与 workdir 别名。共享 Core 无权启动、停止或退役 owner。相同 UID/SID 不代表授权；独立 owner 的可写目录不得重叠。owner 的凭据、状态与配置必须位于对外 workdir 之外。Managed 实例的普通 Core 策略按[配置](../configuration/)流程应用；Shared 策略使用独立授权的 owner 流程。初始助手生成的 grant 不是日常编辑入口。macOS Managed Shared 安装器仅支持固定的初始发现与就绪范围，不代表通用 Provider 执行。
:::

## 按需启用能力

Core 默认提供 11 个文件工具。二进制传输增加 2 个，Agent 委派增加 11 个（含按授权别名发现任务），[Repo Ops](../repo-ops/) 独立增加 4 个。仅启用 Repo Ops 也需要 Bridge，但不需要可用的 Agent Provider，更不会创建 Agent 任务。

Agent 委派不是 Shell 或任意 argv 接口。Codex、Claude、Qoder 及已配置的 [ACP profile](../acp/) 需要授权的可写 workdir 和 `workspace-write` 策略。并非各平台的所有接入方式都支持全部能力，例如 macOS 命名 Shared Core 支持 1–16 个 owner 授权的 Agent Workdir，不支持 Repo Ops；Linux 签名接入支持 1–16 个显式授权的 Agent 和/或 Repo Ops 槽位。

## 提交与跟踪任务

<figure class="sf-plate">
  <a href="/ServerFS_MCP/figures/docs/agent-bridge-zh.svg"><img src="/ServerFS_MCP/figures/docs/agent-bridge-zh.svg" alt="核实授权范围与 runtime、提交任务、跟踪有界事件与状态、按需回应实际 Provider 请求，最后检查结果与清理。" /></a>
  <figcaption>终态不代表清理完成或租约已释放。</figcaption>
</figure>

1. 调用 `list_workdirs` 确认别名、访问权限、Agent 策略与 runtime 白名单；通过 `list_agent_runtimes` 查看当前能力。发现操作不会安装或启动 Provider。
2. 可选调用 `list_agent_models`。Codex 使用 runtime 模型目录，Qoder 使用当前账户目录；Claude 和 ACP 明确报告不支持发现。发现操作不启动推理。
3. 使用 `submit_agent_task` 提交一个已授权目标，写清允许变更范围、停止条件与验收证据。可选 `model` 只影响本次任务，不传则沿用原生默认或续接会话行为。无效选择不会被静默替换。
4. 在支持该方法的签名 v2 接入中，调用 `list_agent_tasks(workdir, status="active", limit=20, cursor=None)` 找回单个已授权 Agent 别名的保留任务 ID；状态为 `active`、`terminal` 或 `all`，每页 1–100 条，使用不透明游标续页。不代表全局查询或原生会话续接。通过 `get_agent_task` 查询状态，通过 `read_agent_task_events` 按游标读取有界事件。遇到实际 Provider 请求时使用 `respond_agent_approval` 或 `answer_agent_question`；ServerFS 不自动批准；识别出的 Workdir 外写入审批会被阻止，公开脱敏标签不是私有资源身份。只有明确支持实时 steering 的 runtime 才使用 `send_agent_message`。
5. 读取结果并独立验证目标是否完成；确需取消时使用 `cancel_agent_task`。

在支持 MCP Apps 与 server tool calls 的 Host 上，启用可选 Agent Tasks 视图后，可以在重新读取所选任务并显式确认后请求取消。返回终态不证明 Provider 进程已退出或 lease 已释放；启动下一个写任务前必须确认清理完成。

### 幂等重试与会话续接

- v1 接入：在实际支持时使用相同的 `idempotency_key` 和相同提交内容找回保留任务；同 key 对应不同内容返回 `AGENT_IDEMPOTENCY_CONFLICT`。会话续接取决于 runtime 和当前策略。
- 签名 v2 接入：仅 Linux/macOS 已验收的受管 Codex 配置且 `list_agent_runtimes` 对实际 runtime 返回 `signed_v2_idempotency=true` 时，才使用客户端预先生成的 `v2.<expires_unix_seconds>.<32 lowercase hex characters>`。新 key 到期时间不得超过 24 小时及当前保留期限。响应丢失后，在有效期内以相同 key 和相同参数重试；返回原任务，不重新执行。冲突或过期失败关闭（`AGENT_IDEMPOTENCY_CONFLICT` / `AGENT_IDEMPOTENCY_EXPIRED`）。
- Windows 签名 v2 幂等重试及所有签名 v2 原生会话续接均不可用。能力未声明时省略对应字段；通过授权别名找回任务，不盲目重跑，不降级至 v1。
- `correlation_id` 仅用于关联诊断，不用于去重。任务记录执行 manifest，标准化事件使用 v1 envelope。

macOS 上按需通过 `qoder_bin` 选择与锁定 SDK 兼容的已验证 Qoder CLI。Qoder 支持原生会话续接、approval、question 与取消，但不支持实时 steering，也不能在 Bridge 重启后重新附着到旧的运行中进程。以实际声明的 runtime 能力为准，不从其他 Provider 类推。

## 限制与恢复

<div class="sf-table-scroll" role="region" aria-label="配置项 / 默认值" tabindex="0">

| 配置项 | 默认值 |
| --- | --- |
| 任务超时 | 2 小时 |
| Approval/question 超时 | 30 分钟 |
| 活跃任务上限 | 4 |
| 终态保留期 | 7 天 |
| 内联结果阈值 | 256 KiB |
| 持久化结果上限 | 8 MiB |

</div>

这些 Bridge 策略不同于 Core RPC 超时与 Provider event-idle 超时。命名 owner 使用各平台独立的私有配置。

结果先标准化并对 workdir 路径脱敏，再持久化，不是 Provider 原始日志。超过内联阈值时，`get_agent_task` 返回有界预览、字节数和 SHA-256；通过 `read_agent_task_result` 分块读取存储的准确 UTF-8 文本（每块最多 64 KiB）。超出结果上限返回 `AGENT_RESULT_TOO_LARGE`。按需读取相关区块即可。

`get_agent_task.result.completeness` 区分 `none`、`partial`、`complete`；`snapshot_id` 标识当前已提交快照。部分结果只包含安全归类、脱敏且已持久化的用户可见输出，并非任务成功。通过 `read_agent_task_result` 从 offset 0 获取最新快照；部分结果后续页必须传入相同 `snapshot_id`。缺失或失效快照分别返回 `AGENT_RESULT_SNAPSHOT_REQUIRED` / `AGENT_RESULT_SNAPSHOT_STALE`，从 offset 0 重新获取，不拼接不同快照。最终结果替换部分结果；超时、取消或中断可保留最后已提交快照至正常回收，不保证未提交输出或模型计算中途恢复。Windows Claude 的原生 hook 可能产生 `.remember` 残留，不应承诺无副作用。

对目录盘点与内容读取优先使用受 Workdir 策略约束的结构化文件工具，再提交分析任务；Provider 原生可复用只读审批不可用。Apps/Elicitation/MRTR 默认关闭，不属于已支持的 Host 交互；继续使用普通工具审批/问答流程。Events、Tasks、Subscriptions 不公开。

断开客户端或停止轮询不会取消健康的任务。超出 Bridge 配置的任务执行期限时，以 `AGENT_TASK_TIMED_OUT` 中断。交互超时后变为 stale，任务以 `AGENT_INTERACTION_TIMED_OUT` 中断。取消（含 approval 的 `cancel_task`）在 RPC 返回前持久化，Provider interrupt 为尽力执行，限时 10 秒。终态不代表 Provider 已退出或写入租约已释放。

workspace-write 任务、Repo Ops 与文件修改通过 writer lease 协调。异常退出后，持久化 recovery guard 可拒绝写入并返回 `WORKDIR_RECOVERY_REQUIRED`。只有 reconciliation 证明 Provider 已停止，才能清除 guard；保留的非终态记录会以 `AGENT_PROVIDER_INACTIVE` 中断。状态未知时失败关闭。不要删除 guard、重启无关 Provider 或盲目重跑中断任务。原生生命周期约束覆盖普通后代进程树，不覆盖同 UID/SID 的刻意逃逸或独立外部守护进程。不支持通用跨调用恢复修改。

## 出站代理与可选顾问

Provider 认证由原生 runtime 管理。Linux Bridge 运行配置包含私有 `proxy` 与 runtime 的 `use_proxy`，应使用权威 managed 策略或手册规定的独立 owner/runtime 操作，不能直接编辑派生 JSON 应用策略。Agent 代理端点必须无凭据；认证上游需经无凭据本地 broker 转接。Linux Codex 代理模式使用 Bridge 专属的 standalone app-server，不改动用户共享 daemon；Claude 和 Qoder 接收受控代理设置。Managed Shared 拒绝停止证明范围之外的非代理 Codex 共享守护进程。Windows 命名 Bridge owner 支持 通过受保护的无凭据 `--agent-proxy-env-file` 对 runtime/ACP 显式启用代理；直连 runtime 不继承环境中的代理变量。Tunnel 与 Jev 的出站独立配置。

可选 [Jev 顾问](../jev-advisors/) 在提交前、带显式任务上下文的原生模型发现阶段或真实 approval 请求出现时提供建议。建议始终为 `automatic=false`，不能改变 runtime、model、策略、writer lease 或 Provider 决策。未配置 Key 时，Agent 流程不依赖 Jev。

## 验证与诊断

先验证目标 owner、接入方式、workdir 授权和 runtime 发现，再在授权范围内执行小任务。命名实例按平台指南诊断；通用 `serverfs diagnostics snapshot --format json` 和 `serverfs diagnostics task <task-id> --format json` 依赖兼容的本地端点，不能作为签名命名接入的验收证据。

诊断通过私有 RPC 提供有界投影，不新增公开工具，也不是持久化分布式追踪系统。任务诊断可能返回 `available`、`unknown_task`、`not_retained` 或 CLI 的 `bridge_unavailable`。重启不会重建丢失的内存历史。勿对外暴露私有日志或凭据。

委派任务只需写清目标、精确范围、允许变更、停止条件和所需证据；按真实能力边界拆分。ServerFS 原样转发 prompt，不得通过伪装或碎片化指令绕过 Provider 安全检查，也不得削弱授权及审计。


任务取消不等于服务停止。停止 Connector 只停止对应的本地入口组件；外部 DNS/Tunnel 配置仍需单独检查。停止 Core 会关闭其 MCP 会话，但不证明 Provider 进程已退出。Shared Core 无权停止 Bridge Owner 或其他 Core。应按平台原生管理实例手册执行精确范围的操作。当前 managed Linux 候选版本尚未提供公开的 Core/Owner stop 命令，不得以原始 Compose/systemd 操作替代。
