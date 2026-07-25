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

新生成的 `report.json` 必须使用 `report_contract_version: 2` 和 `claim_correspondence_contract_version: 1`，并经过 `judge_packet -> report_packet -> 单个 report plan -> 确定性物化`。历史报告缺少这些字段时仅走 legacy 只读兼容，不得原地迁移或覆盖。

## 精确权利要求对应

新报告至少包含：

- `task_info_file`：selected 任务原文文件指针；
- `selected_feature_result_file`：含 `claim_units` 的 selected feature 指针；
- `selected_judge_result_file`：提供最终逐权利要求结构的 selected judge 指针；
- `selected_compare_result_files`：state 中全部 selected compare attempt 指针；
- `workflow_state_file`、`report_packet_file`、`selected_report_plan_file`：控制账本、确定性 packet 和单个 selected report attempt 指针；
- `selected_fulltext_files`：D1/D2 doc_id 到 selected 全文 artifact 的映射；
- `claim_correspondence_analysis`：从 selected judge 结果逐字复制的完整数组。

协调者和 report agent 均不得自行撰写或改写“相当于”内容。report agent 只输出 ID 引用型计划，并从固定枚举选择 `transition_template_id`，不得输出自由 `transition_text`；`scripts/report_pipeline.py` 必须校验 workflow_state selected feature/compare/judge/report pointers、packet SHA-256、selected pointer 快照，以及 task/feature/全部 compare/judge/全部 selected 全文的当前 SHA-256，再注入受保护事实。`report.md` 必须由 `scripts/report_json_to_md.py` 确定性生成；“相当于”后的引号内容只能逐项来自 ledger span，转换脚本不得重新概括、合并为同义表达或补写技术点。

严格转换前必须失败关闭地校验：

- 每个 claim unit 的 `exact_text == claim[start_char:end_char]`，且同一权利要求的 units 从 0 到全文末尾无缝覆盖、无重叠；
- D1 每个 claim unit 恰有一个 ledger 状态；partial 的 disclosed/undisclosed spans 必须完整还原该 unit，D1 missing 只能由 ledger 计算；
- `claim_text_exact` 与 `task_info.json` 对应权利要求完全一致；
- `claim_excerpt_parts` 各片段逐字存在且保持原顺序；
- `direct_quote` 有位置且能在对应 selected 全文中定位；
- `partial`、`equivalent`、`missing` 不得汇总成 D1 完整直接公开；
- `d1_missing_claim_texts`、`d2_review_of_d1_gaps`、`remaining_distinguishing_claim_texts` 逻辑一致；D2 partial 的已公开/排除片段必须无缝还原 D1 缺口，且剩余区别只能是排除片段；
- 惯用手段/公知常识不得进入 D1/D2 直接公开集合；认定公知常识必须有教材、手册、标准、技术词典或独立证据；`technical_effect` 等模型标签不能代替覆盖和公开证据判断；
- excluded limitation（例如未公开的“定点测速前”）不得仍留在“相当于”的 `claim_excerpt_parts`。

忠实概括是否保持完整技术关系，仍由 compare 生成并由 judge 交叉质证；字符串校验不能替代该语义判断。

## report.md 必须体现

- 新颖性依据《专利法》第二十二条第二款。
- 创造性依据《专利法》第二十二条第三款。
- 创造性分析采用审查指南三步法。
- 涉及公知常识时必须说明证据来源，不得仅写“属于公知常识”。
- 逐篇列出最终仍为 `failed` / `partial` / `abandoned` 的论文全文获取任务，不得只写失败数量或笼统写“部分全文未取得”。

## 获取失败论文清单

`report.json` 必须包含顶层数组 `failed_paper_fulltexts`；无失败项时也必须写 `[]`。协调者从 `workflow_state.json` 登记的论文 fetch task、document 状态和 selected pointers 读取，不得扫描目录或按 mtime 猜测。纳入范围为：

- 论文 document 的显式 selected F attempt result 为 `mode: "paper_doi"`，且最终 `status` 为 `failed` / `partial` / `abandoned`。没有 selected pointer 时不按数组顺序、mtime 或目录扫描猜测最终 attempt，且不纳入正式清单。

每项至少包含：`external_doc_id`、`doc_id`、`title`、`doi`、`source_round_id`、`status`、`error_code`、`failure_reason`、`identity_check_status`、`affected_feature_ids`、`manual_fulltext_status`、`h_result_file` 和 `f_result_file`。其中：

- `status` 取最终状态 `failed` / `partial` / `abandoned`；
- `failure_reason` 优先使用 F result 的 `error`，并保留 `error_code`；
- `identity_check_status` 来自 F result 的 `identity_check.status`；没有 F result 时写 `null`；
- `affected_feature_ids` 从 selected H result 中同一 `external_doc_id` 的 `matched_features` 取得，只保留最终仍未覆盖或仅部分确认的特征；
- `manual_fulltext_status` 根据 manual-fulltext barrier、document 的 abandonment reason 和 manual F attempt 如实写 `not_required` / `requested` / `user_declined` / `manual_failed`；
- `h_result_file` / `f_result_file` 只写 workflow state 显式 selected 指针可追溯的相对结果；当前状态契约没有独立 final/terminal/reported pointer 时不得以 attempts 数组末项代替。没有显式指针时写 `null`，且无法确认最终状态的论文不纳入正式失败清单。

`report.md` 在“检索和筛选过程”中以表格展示该清单，至少显示标题、DOI、最终状态、失败原因、身份校验状态、相关缺口特征和人工全文处理状态。

## 组织顺序

1. 结论速览：是否建议授权、驳回类型、新颖性、创造性、最接近现有技术、主要区别特征。
2. 权利要求基础、检索过程、获取失败论文清单、最接近现有技术。
3. 对每项被实质分析的权利要求，先列完整原文，再依次列 D1 公开、D1 未公开、D2 对 D1 缺口的复核、结合后剩余区别、结合动机、惯用手段/公知常识、新颖性、创造性和风险。
4. 每项权利要求都必须使用相同详细结构，不得只展开权利要求1。
5. 从属权利要求处理、风险和退守建议。
7. 不可引用或相关度不足文献、检索局限、数据来源。

## 数据来源

确定性程序先读取 `workflow_state.json`，再只读取其中 selected pointers 指向的 task info、feature、fetch、compare、judge 和 report plan。严格报告引用的 judge/compare/fulltext/report attempt 必须与 state 当前 selected 完全一致；legacy 或自报路径不能绕过。不得通过 `search_rounds/*`、`paper_rounds/*`、`a_results/*`、mtime 或固定文件名猜测当前结果。

## 上下文软目标

judge packet 和 report packet 记录 `context_size_advisory`。512K tokens 只是软目标：超过时继续执行，不得判定无效、静默截断必要事实或自动拆分 judge/report agent。需要缩减时先排除非 selected attempt、搜索/工具日志、重复全文和内部 reasoning；完整权利要求、claim spans、必要证据、D1 缺口、D2 补足、剩余区别和正式结论不得删除。

检索局限必须按 `search_source_priority`、两个来源的 novelty/gap loop 状态和受控终止原因说明实际顺序与切换结果。禁止把 `paper_search_recommended=false` 写成未检索论文的原因，也禁止把 `confirmed_partial=false` 写成不存在检索缺口的原因。后备来源未执行时，只能说明优先来源已完整覆盖，并引用其 `reason: "covered_by_preferred_source"`。

## 写作要求

- 使用清晰中文 Markdown 标题和表格。
- 避免大段原始 JSON。
- 关键判断必须有“事实依据 + 法律/审查逻辑 + 结论”。
- 边界案例标注风险等级和可能 OA 路径。
- `claims_allowable=false` 时写明建议驳回的权利要求、驳回理由和可引用证据组合。
- `claims_allowable=true` 时说明为什么单篇文献不破坏新颖性，以及为什么 D1+D2/公知常识仍不能破坏创造性。
