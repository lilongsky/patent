# {publication_number} - {patent_title} 专利审查报告

> 本报告由专利审查流水线生成，依据 `report.json` 及各 subagent 中间结果整理。报告用于人工阅读、复核和归档；结构化数据以同目录 `report.json` 为准。

## 一、结论速览

| 项目 | 结论 |
| --- | --- |
| 公开号 | {publication_number} |
| 专利名称 | {patent_title} |
| 申请人 | {applicant} |
| 审查日期 | {examination_date/report_date} |
| 是否建议授权 | {claims_allowable: 是/否} |
| 驳回类型 | {rejection_type: novelty/inventive_step/no_prior_art/none} |
| 新颖性结论 | {novelty_conclusion} |
| 创造性结论 | {inventive_step_conclusion} |
| 最接近现有技术 | {closest_prior_art_id} |
| 主要区别特征 | {missing_features/distinguishing_features} |

**总评：**  
{用 1-2 段话概括最终结论。若建议授权，说明没有单篇现有技术公开全部必要技术特征，且 D1+D2/公知常识仍不能给出技术启示。若建议驳回，说明适用的条款、证据组合和被影响权利要求。}

## 二、审查依据和判断标准

1. 新颖性依据《中华人民共和国专利法》第二十二条第二款进行判断：发明或者实用新型不属于现有技术，也没有抵触申请。评价时坚持“单篇对比”原则，即只有单一现有技术文件公开权利要求的全部技术特征时，才可认定该权利要求不具备新颖性。
2. 创造性依据《中华人民共和国专利法》第二十二条第三款进行判断：与现有技术相比，发明应当具有突出的实质性特点和显著的进步。创造性分析采用中国专利审查指南中的“三步法”：
   - 确定最接近的现有技术；
   - 确定区别特征和实际解决的技术问题；
   - 判断现有技术整体上是否给出将区别特征应用到最接近现有技术以解决该技术问题的技术启示。
3. 对于以公知常识补足区别特征的情形，应给出教材、工具书、技术手册或独立专利证据。不得仅以“本领域常规技术手段”作无证据结论。

## 三、权利要求和技术方案基础

### 3.1 技术问题

{来自 e_result/report.json 的 technical_problem。必要时补充说明说明书中记载的现有技术缺陷。}

### 3.2 检索用技术特征

| 特征编号 | 技术特征 | 来源权利要求 | 是否必要 | 备注 |
| --- | --- | --- | --- | --- |
| F1 | {feature_cn} | {source_claim} | {is_essential} | {feature_type/key_terms} |
| F2 | {feature_cn} | {source_claim} | {is_essential} | {feature_type/key_terms} |

> 上表仅供检索。后文证据对应不得使用 `feature_cn`、翻译或同义词代替权利要求原文。

## 四、检索和筛选过程

### 4.1 检索策略

| 轮次 | 检索式/关键词 | 检索工具 | 调整原因 |
| --- | --- | --- | --- |
| 第1轮 | {round_1_queries} | {search_tools} | {round_1_adjustment_reason} |
| 第2轮 | {round_2_queries} | {search_tools} | {round_2_adjustment_reason} |

### 4.2 筛选结果

| 项目 | 结果 |
| --- | --- |
| C-D 循环次数 | {cd_loop_count/total_rounds} |
| 初筛文献数量 | {total_documents_evaluated/total_results} |
| 需要全文文献数量 | {total_need_fulltext/patents_fulltext_fetched} |
| 最高相关文献 | {max_relevance_doc} |
| 最高相关度/置信度 | {max_relevance_score/confidence} |
| 是否需要继续检索 | {re_search_needed} |

**筛选小结：**  
{说明检索是否覆盖了核心特征、同义词、IPC、英文表达和必要的论文/非专利文献。}

### 4.3 论文全文获取失败清单

{数据来自 report.json.failed_paper_fulltexts；无失败项时写“无”，不得省略该字段。}

| 论文标题 | DOI | 最终状态 | 失败原因 | 身份校验 | 相关缺口特征 | 人工全文处理 |
| --- | --- | --- | --- | --- | --- | --- |
| {title} | {doi} | {status} | {error_code}: {failure_reason} | {identity_check_status} | {affected_feature_ids} | {manual_fulltext_status} |

## 五、主要对比文件

| 文献 | 角色 | 匹配率/置信度 | 可引用性 | 关键结论 |
| --- | --- | --- | --- | --- |
| {D1} | 最接近现有技术 | {score} | {可引用/不可引用} | {summary} |
| {D2} | 辅助对比文件 | {score} | {可引用/不可引用} | {summary} |

### 5.1 最接近现有技术 D1

{说明 D1 的技术领域、解决的技术问题、公开的技术方案，以及为什么它是最接近现有技术。}

### 5.2 其他高相关文献

{概括其他高相关文献为何不能单独破坏新颖性，或者为何可作为 D2 参与创造性组合。}

## 六、逐项权利要求对应、新颖性和创造性分析

> 以下完整结构对每项权利要求重复生成，不得只详细渲染权利要求1。“相当于”后的每个引号片段均由已验证 ledger span 确定性注入。权利要求族复用只在 judge 明确 accepted 时使用，且成员新增单元必须单独分析。

### 权利要求X

**完整原文：**

{claim_text_exact，必须与 task_info.json 完全一致}

#### （一）对比文件1（{d1_doc_id}）公开的内容

**对比文件1内容[{disclosure_location}]（{direct_quote/faithful_summary}，{direct/partial/equivalent}）：**

“{prior_art_content}”

（相当于本申请权利要求X中的：“{claim_excerpt_parts[0]}”、“{claim_excerpt_parts[1]}”）。

{同一段落涉及多个特征时拆成多个对应项；未公开限定不得留在上述原文片段中。}

#### （二）对比文件1（{d1_doc_id}）未公开的内容

- “{d1_missing_claim_texts[0]}”
- “{d1_missing_claim_texts[1]}”

#### （三）对比文件2（{d2_doc_id/未采用}）是否公开上述未公开内容

**对比文件2内容[{disclosure_location}]：**

“{direct_quote 或 faithful_summary}”

（相当于本申请权利要求X中的：“{D2 确实公开的 claim span 原文}”）。

- 判断：{直接公开/部分公开/等同但非直接公开}
- 理由：{reason}

{D2 未公开时只列原 D1 gap、未公开判断及理由；部分公开时“相当于”中只保留确实公开的原文 span，且 claim_excerpt_parts 与 excluded_limitations 必须按原顺序无缝还原该 D1 gap。}

#### （四）结合后的剩余区别特征

- “{remaining_distinguishing_claim_texts[0]}”

{仅输出 D1+D2 后仍未公开的权利要求原文；D2 部分公开时这里只输出其 excluded_limitations（可为多个按原顺序片段），不得重新保留完整 D1 gap；为空时写“无”。}

#### （五）结合动机及惯用手段

**结合动机：**

{combination_motivation；不得与 D1/D2 直接公开混写。}

**惯用手段/公知常识：**

- 权利要求原文：“{claim_text_exact gap}”
  - 认定状态：{established/insufficient/not_asserted}
  - 证据：{教材/手册/标准/技术词典/独立证据}
  - 分析：{reason；证据不足时明确“尚不足以认定”并触发 evidence_search_request}

**该权利要求结论：**

- 新颖性：{novelty_conclusion}
- 创造性：{inventive_step_conclusion}
- 风险：{risk}

## 九、不可引用或相关度不足文献说明

| 文献 | 原相关度/置信度 | 不可引用或不足原因 | 缺失特征 | 后续检索建议 |
| --- | --- | --- | --- | --- |
| {doc_id} | {score} | {primary_reason} | {missing_features} | {suggestion_to_c} |

## 十、风险评估和应对建议

### 10.1 主要风险

{说明可能的 OA 路径，例如 D1 + 公知常识、D1 + D2，或者审查员可能如何重新定义实际解决的技术问题。}

### 10.2 答复或修改建议

{若建议授权但存在边界风险，给出优先退守方案。若建议驳回，给出可尝试补救的限定方向。}

## 十一、检索穷尽性和局限

| 项目 | 说明 |
| --- | --- |
| 专利检索覆盖 | {patent_search_scope} |
| 检索来源顺序 | {说明 search_source_priority 的优先来源、后备来源和依据} |
| 非专利文献检索 | {说明论文 novelty/gap loop 的轮次、结果和终止原因；未执行时只能引用 covered_by_preferred_source，不得以 paper_search_recommended=false 解释} |
| 全文获取情况 | {fulltext_extraction} |
| 工具或数据限制 | {limitations} |

## 十二、最终结论

{用简洁段落给出最终意见：建议授予专利权/建议以新颖性驳回/建议以创造性驳回/未发现足够现有技术但仍存在检索局限。必须与 `report.json` 中的 `claims_allowable` 和 `rejection_type` 保持一致。}
