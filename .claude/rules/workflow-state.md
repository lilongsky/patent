---
paths:
  - "workspace/**/workflow_state.json"
  - "workspace/**/b_iterations/**"
description: workflow_state 控制面、断点恢复、状态枚举和旧文件迁移规则
---

# Workflow State Contract

`workflow_state.json` 是小型任务账本，只保存阶段、轮次、selected attempt 文件指针、`fetch` / `compare` 状态、running tasks、重试计数、barrier、外部输入指纹和终止原因。

禁止复制全文、摘要、完整检索式列表、`coverage_observations`、特征矩阵、长 reasoning 或最终报告摘要。需要业务细节时读取 state 指向的结果文件。

## 写入协议

1. 启动 agent 前，协调者按 `.claude/rules/attempt-recovery.md` 分配 `task_key` / `attempt_id` / `attempt_dir` / `output_file`，先登记任务并写为 `running`。
2. agent 结果文件和 artifact 生成且通过该 agent 的最小字段校验后，再写为 `completed` 并设置 `selected_attempt`。
3. 结果缺失、JSON 无效或必填字段缺失时写为 `failed`，按重试上限重试或 `abandoned`。
4. 每次更新递增 `revision`，先写临时文件再原子替换。
5. 恢复时，state 与不可变 attempt 结果冲突时，以已存在且校验通过的结果文件为事实来源，并修复 state；不得原地修改 agent 结果。

## Schema 3 必备区域

- `schema_version`, `contract_version`, `revision`, `task_id`, `phase`
- `next_round_seq`, `next_batch_seq`, `prior_art_cutoff_date`
- `external_inputs.prior_art_literature`
- `target_patent`
- `search_loops.novelty_search/gap_search/common_knowledge_evidence`
- `paper_search_loops`
- `rounds`, `paper_rounds`, `documents`, `tasks`, `running_tasks`, `barriers`

`phase` 只用于人类概览，不能作为调度依据。真实状态由 `search_loops`、`rounds`、`documents`、`running_tasks` 和 `barriers` 联合判断。

## 最小初始值

- 所有日期字段统一为 `YYYYMMDD` 或 `null`。
- `target_patent` 使用 `status`、`selected_f_attempt`、selected `result_file`、selected `fulltext_file`，不得另造 `f_status` / `f_result_file` 同义字段。
- `external_inputs.prior_art_literature` 初始为 `{ "status": "absent" }`。
- `search_loops.novelty_search/gap_search/common_knowledge_evidence` 均显式存在，初始 `status: "not_started"`。
- `paper_search_loops.novelty_search/gap_search` 均显式存在，初始 `status: "not_started"`。
- `rounds`、`paper_rounds`、`documents`、`tasks` 为 `{}`，`running_tasks` 为 `[]`。

论文自动获取路径耗尽且仍需用户提供全文时，`phase` 可写 `awaiting_manual_fulltext`；真实暂停条件为 `barriers.manual_fulltext.status == "blocked"`，恢复后写 `resolved`。该 barrier 只保存待处理 `external_doc_id`、人工文件 SHA-256（如有）和结果文件指针，不复制标题、DOI、特征矩阵或长说明。

## 状态和重试

- search loop: `not_started` / `running` / `completed` / `not_needed` / `blocked`
- round: `registered -> c_running -> c_completed -> d_running -> d_completed -> f_running -> f_completed -> a_running -> a_confirmed -> completed`
- 异常状态：`failed` / `abandoned`
- document `f_status`: `not_started` / `running` / `success` / `partial` / `failed` / `awaiting_manual` / `abandoned`
- document `a_status`: `not_started` / `running` / `completed` / `failed` / `abandoned`
- `search`、`screen`、`fetch`、`compare` 各最多 2 次尝试；仍失败则 abandoned。
- `abandoned` 必须有 `reason`，不得无限恢复重试。

自动尝试和人工恢复分开计数：`automatic_attempts_used` 受重试上限约束；人工文件以 SHA-256 为键，每个新 SHA-256 只允许一个 manual attempt，不增加自动尝试计数。

## Task 和 attempt 记录

`tasks[task_key]` 至少包含：

```json
{
  "agent": "fetch",
  "status": "running",
  "attempts": [
    {
      "attempt_id": "attempt_001",
      "status": "running",
      "attempt_dir": "attempts/fetch_NPL_paper_007/attempt_001",
      "output_file": "attempts/fetch_NPL_paper_007/attempt_001/result.json",
      "input_files": ["attempts/pscreen_1/attempt_001/result.json"],
      "artifact_files": []
    }
  ],
  "selected_attempt": null
}
```

`running_tasks` 只是当前 running attempt 的索引，每项必须包含 `task_key`、`agent`、`attempt_id`、`attempt_dir`、`output_file`、`input_files` 和 `status`。只有结果和 artifact 通过校验后才能从中移除。

`documents[doc_id]` 对全文和比对分别保存 `f_attempts` / `selected_f_attempt`、`a_attempts` / `selected_a_attempt` 及其结果文件指针。下游不得根据固定文件名或 mtime 推断当前结果。

## 旧合同迁移

无 state 时按现有文件推断一次并创建 schema 3 / contract 3。迁移旧 state 时重建 round/doc/task 状态，不复制业务详情，不移动、不拆分、不覆盖历史结果文件。

已有 `schema_version: 3` 仍必须执行一次语义兼容检查。state 应登记 `contract_version: 3`；缺失或小于 3 时：

- 重新读取 C/D/A 文件计算 novelty coverage，不直接继承旧终止结论。
- `sufficient_evidence_collected` 和 `coverage_assessment_complete` 不得映射为 completed；只有满足 `.claude/rules/cdfa-rounds.md` 的条件时，改写为对应受控 `termination_reason`。否则将 novelty loop 恢复为 `running`；无法自动判定时写 `status: "blocked"`、`reason: "revalidation_required"`，不得伪造终止原因。
- 旧 `gh_rounds_used` / `ghfa_rounds_used` 只作为历史计数输入，统一重建为语义化 `metadata_rounds_used` / `fulltext_rounds_used`。
- 旧 `task_info.json` 缺少初始化合同字段时，从目标 `f_result.json` 和目标正文补齐可核验字段；日期仍无法确认时保留 `null`，设置 `barriers.prior_art_cutoff.status: "blocked"`，不得猜测或启动 `search`。
- 记录 `migration_from_contract`、`migration_at`，递增 `revision`；不得修改历史 agent 结果文件。
- 固定路径旧结果逐个执行完整 agent schema 校验；通过者登记为 `attempt_legacy_001` 并设置 selected pointer，未通过者只登记 failed legacy attempt，创建新 attempt，不得补写旧文件。

## 中断恢复入口

每次恢复先执行 `.claude/rules/attempt-recovery.md` 的 running task 对账，再使用下表决定业务继续点。未完成 running task 对账前不得启动任何新 agent 或 `judge`。

| 存在文件 | 继续点 |
| --- | --- |
| 无 `task_info.json` | 初始化 |
| 无 selected `feature` result | 启动 `feature` attempt |
| 有 selected `feature`、无 selected `search` result | 启动 `search` attempt |
| 有 selected `search`、无 selected `screen` result | 启动 `screen` attempt |
| `screen` 后文献无 selected F attempt | 只为该 doc 启动单篇 `fetch` attempt |
| selected F 齐但 selected compare 缺失 | 只为该 doc 启动单篇 `compare` attempt |
| `compare` 有高相似但有缺口 | 启动 `gap_search` 专利轮次；若 novelty 覆盖仍不足，同时启动 `novelty_search` 补覆盖 |
| 专利 `gap_search` 无候选/达上限后仍有目标缺口 | 启动论文 `paper_search_goal="gap_search"`，不受 `paper_search_recommended` 限制 |
| 论文自动获取失败，其他论文轮次结束后仍有相关缺口 | 按 `.claude/rules/paper-branch.md` 设置 `manual_fulltext` barrier，提示用户提供本地全文或明确放弃 |
| `manual_fulltext` barrier blocked 且用户提供本地文件 | 以文件 SHA-256 创建对应论文的新 manual fetch attempt；身份通过后只创建该篇新 compare attempt，再计算 barrier |
| `compare` 全部完成、`judge` 未开始 | 校验 `judge` 前 barrier，确认 novelty 已按受控 `termination_reason` 终止后启动 `judge` |
| `judge` 请求公知常识证据 | 执行证据检索轮次后重启 `judge` |
| `judge` 完成但缺报告 | 生成 `report.json` + `report.md` |
| 两个报告均存在 | 询问是否重新开始 |
