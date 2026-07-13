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

## 组织顺序

1. 结论速览：是否建议授权、驳回类型、新颖性、创造性、最接近现有技术、主要区别特征。
2. 权利要求基础、检索过程、最接近现有技术。
3. 逐项新颖性分析。
4. 创造性三步法分析。
5. 公知常识/技术启示分析。
6. 从属权利要求处理、风险和退守建议。
7. 不可引用或相关度不足文献、检索局限、数据来源。

## 数据来源

必须结合：`task_info.json`、`e_result.json`、`workflow_state.json`、`search_rounds/*/c_result.json`、`search_rounds/*/d_result.json`、`fulltext_batches/*/*_f_result.json`、`paper_rounds/*/g_result.json` / `h_result.json`（如存在）、`external_fulltext_results/*_f_result.json`（如存在）、`a_results/*.json`、`prior_art_literature.json`（如存在）、`b_result.json`。

## 写作要求

- 使用清晰中文 Markdown 标题和表格。
- 避免大段原始 JSON。
- 关键判断必须有“事实依据 + 法律/审查逻辑 + 结论”。
- 边界案例标注风险等级和可能 OA 路径。
- `claims_allowable=false` 时写明建议驳回的权利要求、驳回理由和可引用证据组合。
- `claims_allowable=true` 时说明为什么单篇文献不破坏新颖性，以及为什么 D1+D2/公知常识仍不能破坏创造性。
