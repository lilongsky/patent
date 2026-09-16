# MiniMax 网页检索兜底接入

## 目标与工作区

- 工作目录：`/Users/longskyli/Desktop/Codex/patent-minimax-websearch`
- 分支：`codex/minimax-websearch-fallback`
- 基线：`156a4c1`（创建时的 `runtime/codex`）
- 修复 MiniMax `web_search` 的实际调用与错误呈现，并接入 patent 的最后检索来源。
- 保持现有专利、论文的优先顺序；两类来源结束且仍没有可用证据补足当前检索目标时，才启动网页检索。

## 分工

| 负责人 | 工作范围 | 交付 |
| --- | --- | --- |
| 主 agent | 计划、接口决策、执行监管、结果复核 | 本文及最终验收 |
| `minimax_service`（luna max） | 服务诊断、repo 内 MCP 实现及启动支持 | 根因、可调用工具、服务测试与真实查询验证 |
| `workflow_integration`（luna max） | 状态、调度、角色权限、结果合同与说明 | novelty/gap 最后来源闭环 |
| `acceptance_tests`（luna max） | 独立行为测试与回归 | 基线结果、用户场景验收、缺陷复测 |

## 执行步骤

1. 从当前 patent 创建独立工作树和分支。**已完成**。
2. 核查 MiniMax 现状，确定最小工具与状态接口。**已完成**：现有官方 MCP 可正常检索；明确缺口是 patent 未注册该工具、未建立第三来源调度。
3. 修复 MCP 服务并接入受检的最后来源调度。**已完成**。
4. 验证网页结果沿既有来源获取、日期核验和证据处理链流转。**已完成**，独立测试已走通正式发布与 Web-bound Fetch/Compare。
5. 独立执行行为测试、仓库回归、配置合同检查和真实 MiniMax 只读查询。**已完成**。
6. 主 agent 复核变更、测试与原项目状态，交付分支。**已完成**。

## 验收条件

- 专利或论文已经提供足够证据时，不启动网页检索。
- 专利、论文或其全文获取/比对尚未结束时，不提前启动网页兜底。
- 两类来源都受控结束且目标仍未满足时，网页检索可启动；gap 只处理实际剩余目标。
- MiniMax 成功零结果、提供商错误和传输错误可区分，错误不冒充“没有结果”。
- 网页候选保留真实 URL 与工具来源；搜索摘要本身不被当作已确认的全文证据。
- 网页分支的结束情况进入判断/报告前检查，历史完成案件保持可读。
- 新工作树的注册加载本次实现；PatSnap 保持禁用。
- 凭据不进入版本控制或测试输出；真实查询使用普通公开主题。

## 验证结果

### 真实 MiniMax 基线

- 精确使用现有 MiniMax 配置，在独立临时缓存中完成 `initialize`、`tools/list` 和 `web_search`。
- 普通公开查询 `Python programming language official website` 返回提供商状态码 `0`、`success` 和 10 条真实结果。
- 相同凭据及查询在 `https://api.minimaxi.com` 和官方当前示例的 `https://api.minimax.cn` 均成功。现有旧地址本次未复现故障。
- 上游 FastMCP 导入兼容问题已由现有客户端配置的 `mcp<2` 处理；它不是此次测试发现的本机故障。
- 本次修复集中在项目内调用、受检结果留存和最后来源的完整接入；不把已有服务成功描述为故障。

### 实施前基线

- `python3 -m unittest -q tests.test_report_follow_up_search_acceptance`：23 项通过。
- `python3 -m unittest discover -s tests -q`：运行 811 项，5 项失败、20 项错误。独立测试 worker 将问题定位到新工作树未创建被忽略的 `workspace/` 目录，以及 profile 角色路径仍绑定原 checkout 所造成的配置校验失败与级联错误。
- 当前系统 Python 未安装 pytest；函数式测试将使用隔离的 `uv run --with pytest --with httpx --with python-dotenv` 环境。
- 隔离环境完整 pytest 基线：849 项通过、6 项失败，659 个 subtests 通过；失败均为上述角色配置路径及其校验级联问题。

### 新服务验证

- 新 adapter 的 12 项离线行为测试通过，覆盖工具清单、成功与失败分类、原始字段保留、HTTP/HTTPS 候选、空摘要及不可变 receipt。
- 通过本分支 `scripts/mcp_launcher.py minimax -- ...` 对 `https://api.minimax.cn` 执行普通公开查询，MCP 初始化、工具列举和调用全部成功；只暴露 `web_search`，返回 10 条候选。
- 提供商原始状态码为 `0`；规范化结果为 `provider_status=success`、`outcome=accepted`。
- 主 agent 独立读取工具生成的 receipt 并复算字节 SHA-256：`c394bd8527efa1844898a9a1ce9a9b144e6b21e5a157c8ed05ae8b5cc9b26e5b`，与执行 worker 记录一致；规范化结果和原始 organic 均为 10 条。
- 13 个角色配置均通过 TOML 解析；仅 `search` 启用 MiniMax 的 `web_search`，其他角色显式禁用该 MCP。
- 新工作树的启动测试使用临时假 checkout 验证工作目录与 12 个角色路径覆写，2 项通过；不会读写真实本地凭据文件。`codex mcp get minimax --json` 也已确认当前 checkout 的本地注册可见。
- 随后的空日期规范化将 `published_at: ""` 改为 `null`。已用同一真实查询的 `provider_raw` 在当前适配器离线重放：10 条结果全部通过流程 receipt 校验，原始提供商内容保持一致；未为格式调整重复真实查询。

### 独立流程验收

`python3 -m unittest -v tests.test_web_fallback_acceptance tests.test_minimax_worktree_startup`：**32 项通过，0 项失败**。

覆盖的关键行为：

- 专利、论文来源结束后，才允许最后网页检索；已有足够覆盖时无需网页检索。
- 剩余目标被限制在冻结 route 内；网页补齐目标后，原有 selected WebSearch 结果保持有效。
- 实际适配器 receipt 经 Search 专用 preflight/publish 正式发布，再沿精确 URL Fetch、身份/公开日证据核验和 NPL Compare 完成证据链。
- 身份证据缺失、日期达到或超过截止日、URL 或候选内容被篡改、receipt 缺失/越界均被拒绝。
- 网页检索结束后允许其后续 Fetch/Compare 运行；这些工作结束前，最终 Judge/Report 门不放行。
- 成功零结果与提供商、传输、服务错误分开；历史 contract 5 保持可读。

该验收使用临时案件和受控输入，未启动真实专利案件或让真实检索结果自动形成法律结论。

### 全仓回归与主 agent 复核

```sh
uv run --cache-dir /private/tmp/patent-minimax-uv-cache \
  --with pytest --with httpx --with python-dotenv \
  python -m pytest --import-mode=append -q
```

- **899 passed，669 subtests passed，31.07 秒**。主 agent 已直接复核测试进程的实际输出和退出码 `0`。
- 最终角色说明与查询停止规则收尾后，Web fallback 定向复测再次通过：**30 passed，10 subtests passed**。
- `python3 scripts/validate_workflow_contract.py`：`workflow contract: OK`，退出码 `0`。
- `git diff --check` 通过。
- 原目录 `/Users/longskyli/Desktop/Codex/patent` 的 Git 状态仍干净；本次分支为 `codex/minimax-websearch-fallback`。
- `.codex/mcp.local.env` 权限为 `600`，并确认被 Git 忽略；临时检查记录同样未进入交付内容。

### PR #10 审查修复与回归

- PR：[#10](https://github.com/lilongsky/patent/pull/10)，目标分支 `runtime/codex`。
- 按用户要求由 Astra high 独立审查，主 agent 分配修复并复核结果；生产修复和回归测试继续由 Luna Max 执行。
- 修复已覆盖目标仍可启动 WebSearch、`not_needed` 跳过未解决目标、失败结果绕过回执校验，以及截断 HTTP 响应导致 MCP 退出四类问题。
- WebSearch 的结束轮次现在必须绑定唯一、已登记且状态一致的 terminal attempt；未知结果指针、仍在运行或已中断的 attempt 不能关闭检索。未被结束轮次引用的历史 runtime failure 保持可读。
- 使用真实本地 HTTP 服务验证响应截断后的 typed failure、immutable receipt，以及同一 MCP 进程后续调用成功。
- 新增负例已在旧提交的独立副本上验证能发现缺陷；合法失败 draft 的正式 preflight/publish、能力缺失检查点、历史失败恢复和已有全文比对路径继续通过。
- 最终完整 pytest：**914 passed，688 subtests passed，33.51 秒**；Web fallback 定向验收 **44 passed，29 subtests passed**；适配器定向测试 **13 passed**。
- `python3 scripts/validate_workflow_contract.py` 返回 `workflow contract: OK`；`git diff --check` 通过。

### 官方接口依据

- [MiniMax 文档索引](https://platform.minimaxi.com/docs/llms.txt)：用户提供的官方入口，当前重定向至 `platform.minimax.cn`。
- 按用户提供的网络搜索 MCP 说明，公开工具为 `web_search(query)`，当前中国区示例地址为 `https://api.minimax.cn`。本项目的 `workspace_root` / `output_file` 是本地适配层为留存受检结果增加的参数。
- 本次未切换到 MiniMax CLI；project-local stdio 适配器复用了官方 MCP 使用的搜索接口，并限制为单一网页检索工具。

在本目录运行 `./scripts/start_patent_codex.sh` 使用本次实现。详细操作合同见
[网页兜底流程](../.agents/skills/patent-workflow/references/web-search-fallback.md)。
