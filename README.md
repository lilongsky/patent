# Autonomous Patent Review System (基于 Claude Code 的自动化专利审查系统)

当前版本：v2.0.1（2026-07-13）

本项目是一个基于 **Claude Code** 的多 subagent 专利审查流水线，使用 EPO OPS 检索、Google Patents 优先的全文获取和 OCR/文本提取。v2 将原来的长 `CLAUDE.md` 合同拆成薄协调者合同和路径触发的 `.claude/rules/*.md` 规则文件，并把旧 `agent-a` 到 `agent-h` 改为语义化 subagent 名称。

## 核心能力

- **语义化 subagent**：协调者调用 `feature`、`search`、`screen`、`fetch`、`compare`、`judge`、`paper`、`pscreen`，不再以 `agent-a` 等文件名作为主入口。
- **薄协调者合同**：`CLAUDE.md` 只保留调度、状态控制、硬边界和主流程；细规则按场景放入 `.claude/rules/`。
- **文件驱动断点恢复**：每个任务写入 `workspace/{publication_number}/`，协调者通过 `workflow_state.json` 和各 subagent 结果文件恢复进度。
- **明确初始化合同**：`fetch` 生成目标正文和著录结果，协调者据此创建含 claims、`YYYYMMDD` 日期边界和申请人类型的 `task_info.json`；cutoff 未确认时停止检索。
- **严格 CDFA 轮次**：专利检索按 `search -> screen -> fetch -> compare` 完成，每轮先汇合全文和特征比对，再决定是否补检。
- **分层全文获取与并发**：`fetch` 优先使用 Google Patents 页面/PDF，再尝试其他公开来源和 EPO 结构化全文；同轮多篇文献可由独立 `fetch` 并发处理。
- **gap search 与论文分支**：专利缺口由 `compare` 确认后触发 `gap_search`；必要时再走 `paper -> pscreen -> fetch -> compare` 的论文候选循环。
- **论文证据命名空间**：论文逻辑 ID 使用 `NPL:{external_doc_id}`，文件名使用 `NPL_{external_doc_id}`，避免与专利文献冲突。
- **外部文献接入**：若 `prior_art_literature.json` 存在，`judge` 会按 cutoff 和证据层级重新核验。
- **可读报告输出**：最终同时生成 `report.json` 和按 `docs/report_md_template.md` 整理的中文 `report.md`。

## Subagent 分工

| 当前名称 | 旧代号 | 职责 |
| --- | --- | --- |
| `feature` | Agent E | 拆解权利要求、必要技术特征、英文检索素材和技术问题 |
| `search` | Agent C | 设计并执行 EPO CQL，输出检索结果 |
| `screen` | Agent D | 摘要初筛，判断 `need_fulltext` / `optional_fulltext` / `not_relevant` |
| `fetch` | Agent F | 获取目标专利、候选专利、论文 DOI 或外部文献全文 |
| `compare` | Agent A | 基于全文做逐特征比对和 A 确认 |
| `judge` | Agent B | 终审新颖性/创造性，必要时请求公知常识证据 |
| `paper` | Agent G | AMiner 论文检索并补 DOI / `abstract_slice` |
| `pscreen` | Agent H | 只读论文 enriched log 做摘要初筛 |

## 规则文件

| 文件 | 用途 |
| --- | --- |
| `CLAUDE.md` | 协调者入口、硬边界、主流程、B 前 barrier |
| `.claude/rules/workflow-state.md` | `workflow_state.json` schema、断点恢复和状态枚举 |
| `.claude/rules/cdfa-rounds.md` | CDFA 轮次、去重、gap search 和 novelty 终止 |
| `.claude/rules/paper-branch.md` | 论文检索、论文筛选和论文全文接入 |
| `.claude/rules/external-prior-art.md` | 外部 `prior_art_literature.json` 接入和过期处理 |
| `.claude/rules/common-knowledge.md` | 公知常识证据补强循环 |
| `.claude/rules/report-output.md` | `report.json`、`report.md` 和报告模板要求 |

## 工作目录

每个任务使用独立目录：

```text
workspace/{publication_number}/
  task_info.json
  workflow_state.json
  e_result.json
  f_result.json
  search_rounds/{round_id}/c_result.json
  search_rounds/{round_id}/d_result.json
  paper_rounds/{paper_round_id}/g_result.json
  paper_rounds/{paper_round_id}/h_result.json
  fulltext_batches/{batch_id}/{doc_id}_f_result.json
  a_results/{doc_id}.json
  external_texts/{external_doc_id}.md
  external_fulltext_results/{external_doc_id}_f_result.json
  b_result.json
  b_evidence.json
  b_iterations/iteration_{N}_b_result.json
  report.json
  report.md
```

已完成的 round、batch 和 subagent 结果文件视为不可变；重做必须创建新的 round、batch 或 iteration 文件，不能覆盖旧结果。

## MCP 配置

默认专利主线需要 EPO 和 PaddleOCR-VL；论文分支需要 AMiner 和 Anna's Archive。

| MCP | 用途 | 来源/运行方式 | 环境变量 |
| --- | --- | --- | --- |
| EPO OPS MCP | EPO OPS 检索、摘要、权利要求和配额查询 | Go 源码在 `mcp_servers_mac/epo-ops-mcp/`，执行 `go build -o epo-ops-mcp .` 后由 Claude settings 指向本地二进制 | `EPO_CLIENT_KEY`, `EPO_CLIENT_SECRET` |
| PaddleOCR-VL | PDF/扫描件 OCR 和布局提取 | Python 服务在 `mcp_servers_mac/paddleocr_direct/`，通过 `uv run` 启动 | `PADDLEOCR_MCP_AISTUDIO_ACCESS_TOKEN` |
| AMiner MCP | 论文标题检索、DOI/摘要补齐 | Python 服务在 `mcp_servers_mac/aminer_mcp/`，论文分支条件触发 | `AMINER_API_KEY` 或 `AMINER_TOKEN` |
| Anna's Archive MCP | 按 DOI 下载 `pscreen` 放行论文全文 | 本仓库不提交平台二进制；从上游 releases 下载或自行构建到 settings 指定路径 | `ANNAS_SECRET_KEY`, `ANNAS_DOWNLOAD_PATH`, `ANNAS_BASE_URL` |

本地二进制和私密 settings 均被 `.gitignore` 忽略。公开示例请使用 `{publication_number}`、`{doc_id}` 等语义占位符。

## 安装

依赖：

- Claude Code CLI
- Python 3.10+ 和 `uv`
- Go 1.20+
- Git

初始化：

```bash
git clone https://github.com/lilongsky/patent.git
cd patent
cp .claude/settings.example.json .claude/settings.local.json
```

编辑 `.claude/settings.local.json`，填入所需密钥并按本机路径调整 `mcpServers.*.command`。

构建 EPO MCP：

```bash
cd mcp_servers_mac/epo-ops-mcp
go build -o epo-ops-mcp .
```

如启用论文分支，另行准备 Anna's Archive MCP 二进制并放到 settings 指定路径。

## 使用

在仓库根目录启动 Claude Code：

```bash
claude
```

示例指令：

```text
启动专利分析流程，目标专利号为 {publication_number}，请严格按照 CLAUDE.md 中定义的标准流程执行。
```

恢复中断任务：

```text
检查 workspace/{publication_number}/ 下的文件并继续断点恢复。
```

若要加入外部非专利或网络检索结果，把文件写入：

```text
workspace/{publication_number}/prior_art_literature.json
```

协调者会在恢复、启动 `judge` 前和生成报告前重新计算该文件 SHA-256；内容变化会归档旧 `judge` 结果并重跑受影响的外部 `fetch`、`judge` 和报告步骤。

## 流程约束

1. 协调者只调度、维护 `workflow_state.json` 和生成最终报告，不替 subagent 完成专属判断或工具调用。
2. `search` 只能在 `prior_art_cutoff_date` 已核验后启动，不能用当前日期或目标专利公开日兜底。
3. EPO CQL 必须使用英文和 OPS 支持的语法；prox 写作 `ta=foo prox/distance<=3 ta=bar`。
4. `screen.need_fulltext` 非空时，必须等待本轮 `fetch` / `compare` 汇合后才能创建下一轮。
5. `gap_search` 由 `compare` 确认的缺口驱动，不是 `judge` 后补流程。
6. 若 `paper` 无法调用 AMiner MCP，协调者不得自行 AMiner 兜底；应将论文轮标记为 `failed_mcp_unavailable`。
7. `judge` 不自行 OCR 或转换全文，只读取 `fetch` 已生成的专利文本、`external_texts/*.md` 和结果指针。
8. 最终必须同时输出 `report.json` 和 `report.md`；`report.md` 应使用中国大陆专利审查逻辑，不展开原始 JSON。
9. 论文 `novelty_search` 最多 3 轮、论文 `gap_search` 最多 2 轮；连续 2 轮无新增价值时受控终止。

提交前可运行静态合同校验（用于检查 agent 声明、关键合同标记和旧 workspace 记录，不代替真实 Claude Code dry run）：

```bash
python3 scripts/validate_workflow_contract.py
python3 scripts/validate_workflow_contract.py --workspace
```

完整调度契约以 `CLAUDE.md` 和 `.claude/rules/*.md` 为准；迁移对应关系见 `docs/migration-map.md`。
