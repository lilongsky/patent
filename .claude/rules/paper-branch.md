---
paths:
  - "workspace/**/paper_rounds/**"
  - "workspace/**/external_texts/**"
description: 论文检索分支、AMiner 边界、论文全文获取和 compare 确认规则
---

# Paper Branch

论文分支只在用户明确要求、`feature.paper_search_recommended=true` 且有价值、`compare` / `judge` 反馈需要非专利文献，或专利 `gap_search` 未能找到/确认目标缺口特征时启动。`gap_search` 触发的论文分支不受 `paper_search_recommended` 限制。

论文分支不复用 `search/screen`，只用独立目录 `paper_rounds/{paper_round_id}/`。

## 元数据筛选循环

`paper -> pscreen -> 协调者判断是否下一轮 paper`

- `paper` 调 AMiner，输出 `g_result.json` 和 `logs/enriched_candidates.json`。
- 搜索结果缺摘要时，`paper` 可用免费 `/api/paper/info` 补 `abstract_slice`。
- `paper` 无法调用 AMiner MCP 时，协调者不得兜底调用 AMiner；该论文轮标记 `failed_mcp_unavailable` 并停止。
- `pscreen` 不调用 AMiner，只读 enriched log 做摘要筛选。
- 元数据筛选循环只消耗搜索和元数据，不启动 Anna、`fetch` 或 `compare`。

## Gap 触发

专利 `gap_search` 达到上限、无有效候选、或 `fetch` / `compare` 后仍未确认目标缺口特征时，协调者必须为这些 `target_features` 创建 `paper_search_goal: "gap_search"` 的论文轮；即使 `feature.paper_search_recommended=false` 也要执行。任务消息必须传入 `base_docs`、`target_features`、`previous_a_result_files`、`known_paper_ids` 和 `known_dois`。

## 全文确认循环

`paper -> pscreen -> fetch -> compare -> paper_a_confirmation -> 下一轮 paper`

- 只有 `pscreen.need_fulltext` 中 DOI 存在的论文，才能登记 `paper_doc_task`。
- 每篇论文一个 `fetch`。`fetch` 只能按 DOI 调 Anna，不得用标题、作者或关键词搜索 Anna。
- Anna 下载成功不等于全文成功；必须生成 `external_texts/{external_doc_id}.md`。
- `compare` 接收 `doc_type: scholar_paper`、`external_doc_id`、`h_result_file`。
- 只有 `compare` 全文确认仍有明确缺口且能指导下一轮论文检索，才创建下一轮 `paper`。
- 不设计 `pscreen -> fetch -> compare` 的局部循环；`pscreen` 不能反复直接调 `fetch` / `compare`。

## 终止

- `pscreen` 连续无有效候选并达到论文检索上限。
- `pscreen` 放行论文均已 `fetch` / `compare` 完成或 abandoned。
- `compare` 确认论文全文无法继续补足缺口。
- 协调者认为论文分支不再提供新增价值，并记录 `termination_reason`。
