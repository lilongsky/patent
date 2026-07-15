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

先读取 `workflow_state.json`，再只读取其中 selected pointers 指向的 task info、feature、search、screen、paper、pscreen、fetch、compare、judge 和外部输入结果。不得通过 `search_rounds/*`、`paper_rounds/*`、`a_results/*`、mtime 或固定文件名猜测当前结果；legacy 文件只有登记为 selected legacy attempt 后才可进入报告。

检索局限必须按 `search_source_priority`、两个来源的 novelty/gap loop 状态和受控终止原因说明实际顺序与切换结果。禁止把 `paper_search_recommended=false` 写成未检索论文的原因，也禁止把 `confirmed_partial=false` 写成不存在检索缺口的原因。后备来源未执行时，只能说明优先来源已完整覆盖，并引用其 `reason: "covered_by_preferred_source"`。

## 写作要求

- 使用清晰中文 Markdown 标题和表格。
- 避免大段原始 JSON。
- 关键判断必须有“事实依据 + 法律/审查逻辑 + 结论”。
- 边界案例标注风险等级和可能 OA 路径。
- `claims_allowable=false` 时写明建议驳回的权利要求、驳回理由和可引用证据组合。
- `claims_allowable=true` 时说明为什么单篇文献不破坏新颖性，以及为什么 D1+D2/公知常识仍不能破坏创造性。
