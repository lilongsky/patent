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
- 对重要外部文献，协调者逐篇启动 `fetch` 的 `external_doc_task` 模式，生成 `external_texts/{external_doc_id}.md`。
- 等所有登记外部 F 到达 `success` / `partial` / `failed` 后，才可启动 `judge`。
- `judge` 不得调用 OCR 或自行转换全文。

## 准入

- `judge` 必须以 `task_info.json.prior_art_cutoff_date` 重新核验日期边界。
- 外部文件的申请日、年份过滤或其他边界不得直接沿用。
- 外部文献和论文分支文献统一使用 `NPL:{external_doc_id}`，不得与专利 `doc_id` 混用。
- 没有 `external_texts/{external_doc_id}.md` 时，只能使用摘要并标记 `evidence_level: abstract_only`。

## 变更触发

- 若 `prior_art_literature.json` 新出现或 SHA-256 变化，且 `b_result.json` 已存在：先归档旧 B 结果到 `b_iterations/iteration_{N}_b_result.json`，将 B/报告标记 stale，再重启 `judge`。
- 外部文件变化时，相应 `external_texts` 和 `external_fulltext_results` 也标记 stale，只重跑受影响文献。
- 外部文件不存在不是错误；state 记录 `status: absent`。
