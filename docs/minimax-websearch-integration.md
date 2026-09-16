# MiniMax 网页候选来源：跨宿主合同

本实现移植自 [PR #10](https://github.com/lilongsky/patent/pull/10)
（`4b16fe6edca5f7575ac9ab901476ea4be448f7ac`），适用于 Claude Code、Codex 和 OpenCode。

专利和论文均受控结束、Fetch/Compare 已汇合且仍有实际检索目标时，Search
才启动最后一轮网页候选检索。每个 novelty goal 或 gap route 最多一轮、最多六条
query；首个 accepted 或 typed failure 即结束。已有充分覆盖时不启动网页来源。

网页摘要只提供候选。进入 Compare 前必须通过 selected exact-URL Fetch 核验
身份、截止日前公开日期和完整正文。原始响应、查询、URL、结果与 SHA-256 共同绑定
不可变 attempt。Judge/Report 等待全部相关 Fetch/Compare 终态，并披露失败和零结果。

## 公共实现与宿主边界

- `mcp_servers_mac/minimax_websearch/main.py`：仅依赖 Python 标准库的 stdio MCP，
  暴露 `web_search`，保留原始响应，并区分成功零结果、provider/transport/service failure。
- `scripts/web_search_fallback.py`：contract 6 的状态、回执、候选、Fetch 来源绑定和完成门。
- `scripts/prepare_agent_dispatch.py`：检查已登记 attempt 和实际工具能力；能力缺失保留
  running checkpoint，不伪造无结果。协调者负责写 checkpoint，Search 使用只读模式。
- `scripts/validate_workflow_contract.py`：共用 Search preflight/publish 和 Fetch/Compare
  校验。带 `--task` 时仅校验案件合同，不依赖 Codex profile；不带 `--task` 时仍检查
  仓库各宿主的静态配置。
- 三种宿主的 coordinator/search/fetch/compare 说明，以及 `.agents`、`.claude` skill
  和报告规则，遵循同一业务合同；历史 contract 4/5 继续可读。

本次不迁移 PR 中的 Codex profile 路径修复、启动脚本、模型/工具注册、结果模板目录，
也不迁移 runtime/codex 的 PatSnap 停用策略、EPO v4 或其他无关前置改动。
仅补入网页流程所需的公共 dispatch/capability checkpoint 与 Search 原子发布入口。

## 在宿主中接入

由使用者在所选宿主的 MCP 配置中注册项目内 stdio 服务，并让 Search 角色能够调用。
本次没有修改任何宿主的 MCP 注册、角色工具白名单、全局配置或凭据文件。
已有角色工具白名单的宿主需要同时允许此工具；仅启动服务还不够。

各宿主使用同一进程参数，路径替换为实际 checkout：

```text
command: python3
args:
  - /absolute/path/to/patent/scripts/mcp_launcher.py
  - minimax
  - --
  - python3
  - /absolute/path/to/patent/mcp_servers_mac/minimax_websearch/main.py
```

进程环境提供 `MINIMAX_API_KEY`；可选 `MINIMAX_API_HOST`（默认
`https://api.minimax.cn`）和 `MINIMAX_WEBSEARCH_TIMEOUT`（默认 30 秒）。从 checkout
启动，或显式设置 `MCP_CALLER_WORKSPACE_ROOT` 为调用者项目根；每次文件调用另传
案件的绝对 `workspace_root` 和本 attempt 内尚不存在的 `output_file`。

协议工具名为 `web_search`。回执使用固定来源标识 `mcp__minimax__web_search`；
若宿主将其显示为其他名称，先核对它确实映射到上述项目内服务，再把实际能力映射
为该规范标识传给 dispatch gate。不得用宿主自带网页搜索替代，也不得手写回执。

完整调度、迁移与结果字段见
[网页来源合同](../.agents/skills/patent-workflow/references/web-search-fallback.md)。
