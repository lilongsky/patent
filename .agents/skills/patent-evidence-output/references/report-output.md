# Report Output

最终必须同时生成：

- `report.json`：机器可读结构化结果，保留各结果文件关键字段、检索循环、证据链和最终判定。
- 新 profile 的 `report.json` 还必须含 `selected_judge: {path, sha256}` 和完整 `judge_summary`（`claims_allowable`、`rejection_type`、`novelty_conclusion`、`inventive_step_conclusion`），并与 state selected Judge 的精确路径和实际哈希一致。
- 存在 selected 审查辅助材料时，`report.json` 另含 `review_support_manifest` 数组；每项为 `{support_doc_id,title,path,sha256}`，路径和哈希绑定 selected `review_support_document` Markdown。该数组与 selected evidence manifest 分离，不能赋予材料 prior-art 身份。
- `report.md`：由 `report` agent 基于 coordinator 明确传入的 selected evidence/Judge 指针直接一次写入 attempt-local draft；coordinator 只校验 draft 与 manifest 后原子发布根文件。它不是 JSON 展开，也不得从 `report.json` 机械转换。

发布门：`report.md` 最后一个非空行必须是固定结束标记 `<!-- REPORT_END -->`，且不得有未闭合的 fenced code block 或行内反引号。报告必须先在 attempt-local draft 中完成 `report.json`、证据 manifest、selected Judge 一致性和本规则校验，再由 coordinator 原子替换根目录报告。

## report.md 必须体现

- 按权利要求类别和 F 逐字展示 selected claim-only Feature 的 `claim_quote`、对比文件、证据文本、位置、compare 对应解释和完全/部分/未公开结论。目标摘要、说明书、实施例或技术效果中未写入 `claim_quote` 的内容不得成为当前权利要求特征、区别特征或授权理由。
- 只有 `evidence_type=direct_quote` 的内容可标为“对比文件逐字原文”；`faithful_summary` 必须标为“忠实概括”；`none` 明确写“compare 未提供可定位原文”，不得补写或编造。
- 方法—装置、方法—系统、方法—介质等平行权利要求分组展示 `claim_relations.feature_pairs`，同时单列相关类别的差异和新增限定。确认装置/系统/设备/存储装置或存储介质项与方法项实质对应，或仅增加处理器、存储器等计算机通用载体特征时，默认不单独检索；即使存在特定硬件结构、连接关系或功能限定，也不改变案件级检索和判断，相关差异只在报告末尾简要说明。功能对应不自动等于装置或系统限定完全公开。
- 新颖性依据《专利法》第二十二条第二款。
- 创造性依据《专利法》第二十二条第三款。
- 创造性分析采用审查指南三步法。
- 涉及公知常识时必须说明证据来源，不得仅写“属于公知常识”。
- selected Judge 的 `legal_conclusion_ready=false` 或 `claims_allowable=null` 时，只能报告覆盖障碍、已确认事实和后续证据需求，不得落成授权或驳回结论。
- 逐篇列出最终仍为 `failed` / `partial` / `abandoned` 的论文全文获取任务，不得只写失败数量或笼统写“部分全文未取得”。
- `review_support_manifest` 非空时单列“用户审查辅助材料”，说明每份材料的声明用途和实际辅助作用；材料中的用户主张只作标明来源的上下文或争点提示。没有独立 selected prior-art/Compare/Judge 支持时，不得据此声称特征已公开、具备组合启示、属于公知常识或形成法律结论。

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

coordinator 将同一清单作为案件级 report attempt 的显式输入；`report.md` 在“检索和筛选过程”中以表格展示，至少显示标题、DOI、最终状态、失败原因、身份校验状态、相关缺口特征和人工全文处理状态。

## 组织顺序

1. 结论速览：是否建议授权、驳回类型、新颖性、创造性、最接近现有技术、主要区别特征。
2. 权利要求基础、用户审查辅助材料（如有）、检索过程、获取失败论文清单、最接近现有技术。
3. 逐项新颖性分析。
4. 创造性三步法分析。
5. 公知常识/技术启示分析。
6. 从属权利要求处理、风险和退守建议。
7. 不可引用或相关度不足文献、检索局限、数据来源。

## 数据来源

coordinator 读取 `workflow_state.json` 并生成 `report.json`。`report` agent 不读取 state 或 `report.json`，只读取任务消息明确传入的 selected `task_info_file`、`feature_result_file`、`compare_result_files`、`judge_result_file` 和可选 `review_support_files`；需要核对引文时，只读取对应 compare 明确记录并由 coordinator 传入的 `selected_fulltext_file`。不得扫描目录、按 mtime 或固定文件名猜测结果。

检索局限必须按 `search_source_priority` 说明 novelty 顺序，并按每个 `gap_source_routes` 的实际缺口特征、来源顺序、切换结果和受控终止原因说明 gap 过程。禁止把 `paper_search_recommended=false` 写成未检索论文的原因，也禁止把 `confirmed_partial=false` 写成不存在检索缺口的原因。gap 后备来源未执行时，只能说明该 route 的优先来源已完整覆盖，并引用其 `completion_reason: "covered_by_preferred_source"`。

## 写作要求

- 使用清晰中文 Markdown 标题和表格。
- 避免大段原始 JSON。
- 忠实转述 compare 和 judge，不改变 `match_status`、公开程度或最终法律结论；报告不是第二个 judge。
- 关键判断必须有“事实依据 + 法律/审查逻辑 + 结论”。
- 边界案例标注风险等级和可能 OA 路径。
- `claims_allowable=false` 时写明建议驳回的权利要求、驳回理由和可引用证据组合。
- `claims_allowable=true` 时说明为什么单篇文献不破坏新颖性，以及为什么 D1+D2/公知常识仍不能破坏创造性。
