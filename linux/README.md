# ServerFS MCP — Linux

**简体中文** · [English](README_EN.md)

本目录是 ServerFS MCP v0.30.0 的 Linux 独立实现。使用 [v0.29.0](https://github.com/NTLx/ServerFS_MCP/releases/tag/v0.29.0) 对应的源码和已发布安装产物进行稳定版运维；本分支是 v0.30.0 开发候选，尚未发布，不得用于生产部署。

## 原生边界

Linux amd64/arm64；Core 和可选接入层使用 Docker Compose v2.24+，Bridge 使用宿主机 systemd 用户服务。

Core 负责 MCP 接口和 workdir 策略；可选 Bridge 负责宿主机 Agent 与 Repo Ops；Connector 独立管理生命周期和凭据。纯文件模式不需要 Bridge 或 Tunnel。保留显式授权、不重叠的可写根目录及私有状态，不引入通用 Shell 或中央管理器。

## 日常配置

新建持久实例优先使用 managed 模式。在所属宿主机运行 `serverfs instance config-path --instance <id>`，编辑私有 TOML 后运行 `serverfs instance restart --instance <id>`，并检查 `serverfs instance status --instance <id>`。`.env` 仅用于部署选择；挂载变更可能重建目标 Core 容器，但不重新构建镜像。 Shared Owner 的策略须由 Owner 管理，不由 Core 自行授权。v0.30.0 的正向升级目标为 v0.29.0，须有适用拓扑的已验证迁移方案；不支持跨版本降级。

## 开发与验证

在本目录执行，独立源码副本与仓库内子目录使用相同命令：

```bash
uv sync --frozen
uv run ruff check .
uv run ruff format --check .
uv run pytest
uv build --wheel
cd agent_bridge
uv sync --frozen
uv run pytest
uv build --wheel
```

Core 镜像验证在平台根目录使用 Docker Compose 和独立临时镜像标签，不覆盖正式发布镜像。

## 本地参考

- [平台部署手册](deployment/linux/README.md)
- [Agent Bridge](agent_bridge/README.md)
- [策略示例](serverfs.toml.example) · [部署示例](.env.example)
- [产品文档](https://ntlx.github.io/ServerFS_MCP/zh-cn/docs/)

构建和测试输入均位于本源码树；仓库级公共契约和发布检查独立执行。构建成功不代表授权注册原生服务、迁移已有实例或发布。

候选文件系统新增 `preview_edit_text_file`（不写入的 revision 校验编辑预览）和可选 `read_image`（受二进制授权约束的原生 PNG 内容）。详见[文件系统契约](../contracts/v0.30.0/filesystem.md)。
