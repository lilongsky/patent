---
paths:
  - "workspace/**/workflow_state.json"
  - "workspace/**/b_iterations/**"
description: workflow_state 控制面、断点恢复、状态枚举和旧文件迁移规则
---

# Workflow State Contract

`workflow_state.json` 是小型任务账本，只保存阶段、轮次、文件指针、`fetch` / `compare` 状态、running tasks、重试计数、barrier、外部输入指纹和终止原因。

禁止复制全文、摘要、完整检索式列表、`coverage_observations`、特征矩阵、长 reasoning 或最终报告摘要。需要业务细节时读取 state 指向的结果文件。

## 写入协议

1. 启动 agent 前，协调者先登记任务并写为 `running`。
2. agent 结果文件生成且通过最小字段校验后，再写为 `completed`。
3. 结果缺失、JSON 无效或必填字段缺失时写为 `failed`，按重试上限重试或 `abandoned`。
4. 每次更新递增 `revision`，先写临时文件再原子替换。
5. 恢复时，state 与不可变结果文件冲突时，以已存在且校验通过的结果文件为事实来源，并修复 state。

## Schema 3 必备区域

- `schema_version`, `contract_version`, `revision`, `task_id`, `phase`
- `next_round_seq`, `next_batch_seq`, `prior_art_cutoff_date`
- `external_inputs.prior_art_literature`
- `target_patent`
- `search_loops.novelty_search/gap_search/common_knowledge_evidence`
- `paper_search_loops`
- `rounds`, `paper_rounds`, `documents`, `running_tasks`, `barriers`

`phase` 只用于人类概览，不能作为调度依据。真实状态由 `search_loops`、`rounds`、`documents`、`running_tasks` 和 `barriers` 联合判断。

## 最小初始值

- 所有日期字段统一为 `YYYYMMDD` 或 `null`。
- `target_patent` 使用 `status: "success"`、`result_file: "f_result.json"`、`fulltext_file`，不得另造 `f_status` / `f_result_file` 同义字段。
- `external_inputs.prior_art_literature` 初始为 `{ "status": "absent" }`。
- `search_loops.novelty_search/gap_search/common_knowledge_evidence` 均显式存在，初始 `status: "not_started"`。
- `paper_search_loops.novelty_search/gap_search` 均显式存在，初始 `status: "not_started"`。
- `rounds`、`paper_rounds`、`documents` 为 `{}`，`running_tasks` 为 `[]`。

论文自动获取路径耗尽且仍需用户提供全文时，`phase` 可写 `awaiting_manual_fulltext`；真实暂停条件为 `barriers.manual_fulltext.status == "blocked"`，恢复后写 `resolved`。该 barrier 只保存待处理 `external_doc_id`、人工文件 SHA-256（如有）和结果文件指针，不复制标题、DOI、特征矩阵或长说明。

## 状态和重试

- search loop: `not_started` / `running` / `completed` / `not_needed` / `blocked`
- round: `registered -> c_running -> c_completed -> d_running -> d_completed -> f_running -> f_completed -> a_running -> a_confirmed -> completed`
- 异常状态：`failed` / `abandoned`
- document `f_status`: `not_started` / `running` / `success` / `failed` / `abandoned`
- document `a_status`: `not_started` / `running` / `completed` / `failed` / `abandoned`
- `search`、`screen`、`fetch`、`compare` 各最多 2 次尝试；仍失败则 abandoned。
- `abandoned` 必须有 `reason`，不得无限恢复重试。

## 断点恢复入口

无 state 时按现有文件推断一次并创建 schema 3。迁移旧 state 时重建 round/doc 状态，不复制业务详情，不移动、不拆分、不覆盖历史结果文件。

已有 `schema_version: 3` 仍必须执行一次语义兼容检查。state 应登记 `contract_version: 2`；缺失或小于 2 时：

- 重新读取 C/D/A 文件计算 novelty coverage，不直接继承旧终止结论。
- `sufficient_evidence_collected` 和 `coverage_assessment_complete` 不得映射为 completed；只有满足 `.claude/rules/cdfa-rounds.md` 的条件时，改写为对应受控 `termination_reason`。否则将 novelty loop 恢复为 `running`；无法自动判定时写 `status: "blocked"`、`reason: "revalidation_required"`，不得伪造终止原因。
- 旧 `gh_rounds_used` / `ghfa_rounds_used` 只作为历史计数输入，统一重建为语义化 `metadata_rounds_used` / `fulltext_rounds_used`。
- 旧 `task_info.json` 缺少初始化合同字段时，从目标 `f_result.json` 和目标正文补齐可核验字段；日期仍无法确认时保留 `null`，设置 `barriers.prior_art_cutoff.status: "blocked"`，不得猜测或启动 `search`。
- 记录 `migration_from_contract`、`migration_at`，递增 `revision`；不得修改历史 agent 结果文件。

| 存在文件 | 继续点 |
| --- | --- |
| 无 `task_info.json` | 初始化 |
| 有 `task_info.json` 无 `e_result.json` | 启动 `feature` |
| 有 `e_result.json` 无 `c_result.json` | 启动 `search` |
| 有 `c_result.json` 无 `d_result.json` | 启动 `screen` |
| `screen` 后缺 `{doc_id}_f_result.json` | 只为缺失 doc 启动 `fetch` |
| `fetch` 齐但 `compare` 缺失 | 只为缺失 doc 启动 `compare` |
| `compare` 有高相似但有缺口 | 启动 `gap_search` 专利轮次；若 novelty 覆盖仍不足，同时启动 `novelty_search` 补覆盖 |
| 专利 `gap_search` 无候选/达上限后仍有目标缺口 | 启动论文 `paper_search_goal="gap_search"`，不受 `paper_search_recommended` 限制 |
| 论文自动获取失败，其他论文轮次结束后仍有相关缺口 | 按 `.claude/rules/paper-branch.md` 设置 `manual_fulltext` barrier，提示用户提供本地全文或明确放弃 |
| `manual_fulltext` barrier blocked 且用户提供本地文件 | 只重跑对应论文 `fetch`；身份通过后只补跑该篇 `compare`，再计算 barrier |
| `compare` 全部完成、`judge` 未开始 | 校验 `judge` 前 barrier，确认 novelty 已按受控 `termination_reason` 终止后启动 `judge` |
| `judge` 请求公知常识证据 | 执行证据检索轮次后重启 `judge` |
| `judge` 完成但缺报告 | 生成 `report.json` + `report.md` |
| 两个报告均存在 | 询问是否重新开始 |
