---
paths:
  - "workspace/**/prior_art_literature.json"
  - "workspace/**/external_texts/**"
  - "workspace/**/external_fulltext_results/**"
description: 外部 prior_art_literature 输入、NPL 准入、全文正规化和变更触发规则
---

# External Prior Art

`prior_art_literature.json` 是外部工具写入的候选结果，不是已核验法律结论。其匹配结论只能作为线索。

## `judge` 前处理

- 每次恢复流程、启动 `judge` 前、生成报告前，都要重新计算 SHA-256。
- 若文件存在，登记到 `workflow_state.json.external_inputs.prior_art_literature`。
- 对重要外部文献，协调者逐篇启动单文献 `fetch` attempt，并在 state 选择通过校验的 F/fulltext artifact。
- 等所有登记外部 F 到达 `success` / `partial` / `failed` 后，才可启动 `judge`。
- `judge` 不得调用 OCR 或自行转换全文。

## 准入

- `judge` 必须以 `task_info.json.prior_art_cutoff_date` 重新核验日期边界。
- 外部文件的申请日、年份过滤或其他边界不得直接沿用。
- 只有非专利外部文献和论文分支文献使用 `NPL:{external_doc_id}`；若外部输入实际标识专利及其公开号，必须转入专利 `doc_id`、`comparative_docs` 和专利 fetch/compare 命名空间，不得添加 `NPL`。
- 没有 selected 正式全文 artifact 时，只能使用摘要并标记 `evidence_level: abstract_only`。

## 变更触发

- 若 `prior_art_literature.json` 新出现或 SHA-256 变化，且已有 selected B attempt：将 B/报告标记 stale，创建新 judge attempt；旧 B attempt 保持不可变。
- 外部文件变化时，将相应 selected F/fulltext attempt 标记 stale，只为受影响文献创建新 attempt。
- 外部文件不存在不是错误；state 记录 `status: absent`。
