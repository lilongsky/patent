---
paths:
  - "workspace/**/attempts/**"
  - "workspace/**/workflow_state.json"
  - "workspace/**/search_rounds/**"
  - "workspace/**/fulltext_batches/**"
  - "workspace/**/a_results/**"
description: 专利检索轮次、屏障、去重、gap search 和 novelty 终止规则
---

# Patent Rounds

每个专利检索轮次严格执行：`search -> screen -> fetch -> compare`。

## 轮内屏障

- `screen` 只做摘要筛选和建议，无权直接触发下一轮 `search`。
- `screen.need_fulltext` 为空时，本轮 `a_confirmation_status = not_applicable_no_candidates`。
- selected `screen.need_fulltext` 非空时，必须等待每篇文献都有 selected F attempt 到达 `success` / `abandoned`，再逐篇启动单文献 `compare`。
- 必须等待每篇文献都有 selected compare attempt 到达 `completed` / `abandoned`，协调者才能形成 `a_confirmation`。
- 只有当前轮达到 `a_confirmed` 或 `completed`，才能创建后续 `search` round。
- 同轮不同文献的多个单文献 `fetch`、单文献 `compare` 可并发；同一文献同一 attempt 不得重复启动，也不得让同一 `round_id` 的下一阶段抢跑。

## 文献去重

- 以规范化 `doc_id` 为主键；有专利族标识时保留公开文本最完整且日期合格的一件。
- 同一文献被多个 round 命中时，只追加 `source_round_ids` / `search_goals`；已有合格 selected F/compare attempt 时复用其指针，不得重复启动或覆盖。
- 已有 selected 全文但 selected compare 未完成，只启动单文献 compare attempt；已有合格 selected compare 则复用。
- `optional_fulltext` 默认只登记，不阻塞 `judge`；只有协调者提升为 `need_fulltext` 后才进入 `fetch` / `compare`。
- 目标专利、晚于 `prior_art_cutoff_date` 的文献、`judge` 指定排除的 D1/D2 不得进入候选队列。

## 后续轮创建

后续 `search` 必须同时接收来源轮次 `screen` 建议和 `compare` 全文确认。两者冲突时，以 `compare` 为准。

- 当前仍在 `novelty_search` 且 `search` / `screen` / `compare` 任一侧显示覆盖不足、`screen` 要求重搜、`screen` 有 `novelty_stop_blocker`、或 `compare` 仍有必要特征缺失/部分公开：创建新的 `novelty_search` round 补覆盖。
- selected screen/compare 显示仍有未检索、缺失或部分公开的必要特征时，协调者写 `search_gap_exists=true`；若 `search_source_priority.preferred="patent"`，启动专利 `gap_search`，否则仅在论文优先来源受控终止后仍有缺口时启动。
- `gap_search` 必须冻结 `base_docs`、`target_features`、`source_round_id`、`previous_a_result_files`。
- `novelty_search` 和 `gap_search` 可并行，但各自完整执行 `search -> screen -> fetch -> compare`；`gap_search` 不替代 `novelty_search`，也不计入 novelty 的连续无进展终止计数。

## Novelty 终止

任一满足可终止：

1. `compare` 确认至少一篇高置信文献覆盖全部必要特征，且协调者确认检索覆盖充分。
2. `coverage_complete = true`，`compare` / `screen` 均无可执行新方向。
3. 连续 2 个完整专利检索轮次经 `compare` 确认后没有新增高价值文献或缺口收敛。
4. 完整专利检索轮次达到 10。
5. 配额或工具失败，且 state 写明 `termination_reason`。

禁止用含糊的 `sufficient_evidence_collected`。受控终止原因：`full_coverage_doc_found` / `coverage_complete_no_more_direction` / `stagnation_with_incomplete_coverage` / `max_rounds_with_incomplete_coverage` / `tool_failure`。

`coverage_complete` 至少满足：
- selected `feature` / `search` / `screen` 为 `retrieval_contract_version: 2`；缺少该字段的 `attempt_legacy_001` 可继续提供历史候选与证据，但不能单独证明当前检索覆盖完成。
- 每个独立权利要求的必要特征均被至少一条 accepted CQL 覆盖。
- `search` 的 `covered_feature_ids`、`screen` 的 `coverage_observations`、`compare` 的 `unmatched_features` / `partially_matched_features` 交叉检查后，不存在未检索或仅部分确认的必要特征。
- 机器翻译表达轨与地道英文表达轨均有 accepted 查询，且核心词组实质不同；novelty search 还须有 accepted 功能链查询。
- 至少一条 accepted 召回查询不以 CPC/IPC 为必要条件；至少一条 accepted 查询保持权利要求概念的原始抽象层级，不由下位实现、实施例或推定代理词收窄。
- `screen.coverage_observations.ungrounded_covered_feature_ids` 为空；不能用宽泛技术主题词隐含覆盖具体特征。
- `screen` 未指出仍有未检索的关键特征簇，且未要求继续 `novelty_search`。

以下任一情况禁止将 `novelty_search` 写为 `completed`：
- `search` 的 accepted query 未覆盖某个必要特征。
- `screen` 输出 `re_search_needed=true`、`unsearched_essential_feature_ids` 非空，或 `novelty_stop_blocker=true`。
- `compare` 确认仍有必要特征缺失/部分公开，且这些缺口尚未经过下一轮 `novelty_search` 覆盖。

若 `coverage_complete=false` 却停止，最终报告必须披露检索局限，不能写“已穷尽检索”。

## Gap Search

`gap_search` 不是 `novelty_search` 结束后的独立流程，也不是 `judge` 参与的普通循环。它由 `search_gap_exists=true` 触发，专利来源最多 2 轮，可与后续 `novelty_search` 补覆盖 round 并行。每轮根据 selected screen/compare 的 `unsearched_essential_feature_ids`、`gap_features_for_search`、`unmatched_features`、`partially_matched_features` 和 `feature_matrix` 确定目标缺口；`confirmed_partial` 只判断单篇文献能否作为 D1/组合基础，不控制 gap 是否存在。只有 `search_gap_exists=false`，或优先论文已完整覆盖并记录 `reason: "covered_by_preferred_source"` 时，专利 gap 才可写 `not_needed`。

`gap_search` 的候选准入可以基于摘要代理线索：摘要出现代理特征，且该代理特征在技术场景下合理可能导向目标缺口特征时，`screen` 可将文献放入 `optional_fulltext` 或 `need_fulltext`。是否真正公开目标缺口特征只能由 `fetch` / `compare` 在全文阶段确认，不得因摘要未明示就提前排除。

专利优先时，专利 `gap_search` 达到 2 轮、无有效候选、失败，或 `fetch` / `compare` 后仍未确认目标缺口特征，协调者必须启动论文 `gap_search` 补检相同 `target_features`。论文优先时顺序相反：论文 gap 受控终止后仍有缺口，才启动专利 gap。任一来源失败只终止该来源，不得阻止切换后备来源。
