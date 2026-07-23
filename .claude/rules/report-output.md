---
paths:
  - "workspace/**/report.json"
  - "workspace/**/report.md"
  - "docs/report_md_template.md"
description: 最终 report.json 和 report.md 的输出契约
---

# Report Output

最终必须同时生成：

- `report.json`：机器可读结构化结果，保留各结果文件关键字段、检索循环、证据链和最终判定。
- `report.md`：人工可读中国大陆专利审查报告。不是 JSON 展开，必须基于流水线结果归纳成可复核 Markdown。

## report.md 必须体现

- 新颖性依据《专利法》第二十二条第二款。
- 创造性依据《专利法》第二十二条第三款。
- 创造性分析采用审查指南三步法。
- 涉及公知常识时必须说明证据来源，不得仅写“属于公知常识”。
- 逐篇列出最终仍为 `failed` / `partial` / `abandoned` 的论文全文获取任务，不得只写失败数量或笼统写“部分全文未取得”。

## 获取失败论文清单

`report.json` 必须包含顶层数组 `failed_paper_fulltexts`；无失败项时也必须写 `[]`。协调者从 `workflow_state.json` 登记的论文 fetch task、document 状态和 selected pointers 读取，不得扫描目录或按 mtime 猜测。纳入范围为：

- 论文 document 的 selected F attempt result 为 `mode: "paper_doi"`，且 `status` 为 `failed` / `partial`；
- 或该论文 document 的 `f_status` 已记为 `abandoned`。

每项至少包含：`external_doc_id`、`doc_id`、`title`、`doi`、`source_round_id`、`status`、`error_code`、`failure_reason`、`identity_check_status`、`affected_feature_ids`、`manual_fulltext_status`、`h_result_file` 和 `f_result_file`。其中：

- `status` 取最终状态 `failed` / `partial` / `abandoned`；
- `failure_reason` 优先使用 F result 的 `error`，并保留 `error_code`；
- `identity_check_status` 来自 F result 的 `identity_check.status`；没有 F result 时写 `null`；
- `affected_feature_ids` 从 selected H result 中同一 `external_doc_id` 的 `matched_features` 取得，只保留最终仍未覆盖或仅部分确认的特征；
- `manual_fulltext_status` 根据 manual-fulltext barrier、document 的 abandonment reason 和 manual F attempt 如实写 `not_required` / `requested` / `user_declined` / `manual_failed`；
- `h_result_file` / `f_result_file` 必须写 selected 或最终失败 attempt 的相对结果指针；没有对应结果时写 `null`。

`report.md` 在“检索和筛选过程”中以表格展示该清单，至少显示标题、DOI、最终状态、失败原因、身份校验状态、相关缺口特征和人工全文处理状态。

## 组织顺序

1. 结论速览：是否建议授权、驳回类型、新颖性、创造性、最接近现有技术、主要区别特征。
2. 权利要求基础、检索过程、获取失败论文清单、最接近现有技术。
3. 逐项新颖性分析。
4. 创造性三步法分析。
5. 公知常识/技术启示分析。
6. 从属权利要求处理、风险和退守建议。
7. 不可引用或相关度不足文献、检索局限、数据来源。

## 数据来源

先读取 `workflow_state.json`，再只读取其中 selected pointers 指向的 task info、feature、search、screen、paper、pscreen、fetch、compare、judge 和外部输入结果。不得通过 `search_rounds/*`、`paper_rounds/*`、`a_results/*`、mtime 或固定文件名猜测当前结果；legacy 文件只有登记为 selected legacy attempt 后才可进入报告。

检索局限必须按 `search_source_priority`、两个来源的 novelty/gap loop 状态和受控终止原因说明实际顺序与切换结果。禁止把 `paper_search_recommended=false` 写成未检索论文的原因，也禁止把 `confirmed_partial=false` 写成不存在检索缺口的原因。后备来源未执行时，只能说明优先来源已完整覆盖，并引用其 `reason: "covered_by_preferred_source"`。

## 写作要求

- 使用清晰中文 Markdown 标题和表格。
- 避免大段原始 JSON。
- 关键判断必须有“事实依据 + 法律/审查逻辑 + 结论”。
- 边界案例标注风险等级和可能 OA 路径。
- `claims_allowable=false` 时写明建议驳回的权利要求、驳回理由和可引用证据组合。
- `claims_allowable=true` 时说明为什么单篇文献不破坏新颖性，以及为什么 D1+D2/公知常识仍不能破坏创造性。
