# {publication_number} - {patent_title} 专利审查报告

> 本报告由专利审查流水线生成，依据 selected evidence、selected Judge 和各 subagent 的明确指针整理。报告用于人工阅读、复核和归档；结构化数据以同目录 `report.json` 为准。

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

### 3.1 独立权利要求概述

{摘录或概括权利要求1，不宜整段堆砌过长文本。说明保护主题是方法、装置、系统、介质还是产品结构。}

### 3.2 技术问题

{来自 e_result/report.json 的 technical_problem。必要时补充说明说明书中记载的现有技术缺陷。}

### 3.3 必要技术特征

| 特征编号 | 技术特征 | 来源权利要求 | 是否必要 | 备注 |
| --- | --- | --- | --- | --- |
| F1 | {feature_cn} | {source_claim} | {is_essential} | {feature_type/key_terms} |
| F2 | {feature_cn} | {source_claim} | {is_essential} | {feature_type/key_terms} |

### 3.4 从属权利要求的附加限定

{按权利要求编号概括从属权利要求引入的新限定；若 report.json 已有 claims_analysis 或 claim_by_claim_conclusion，优先引用其结论。}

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

### 4.4 后续检索建议

{仅当 coordinator 传入的 `follow_up_search.required` 为 `true` 时插入本节；`false` 时省略整个标题和内容。先显示 `reason`，再按 `search_purpose` 分组。每个目的合并其去重后的 `target_features`，只展示一条中文和一条英文表达式。每组依次使用目的标题、`目标特征：`（特征 ID 按 payload 顺序以 `、` 连接）、`中文检索式：` 加一个 fenced expression、`英文检索式：` 加一个 fenced expression；不得跨组调换或增加表达式。}

**建议原因：** {reason_zh}

{`reason_zh` 由 coordinator 传入的 reason 映射为中文标签：案件级终局驳回、仅剩公知常识证据需求、没有可用的比对结果、普通技术特征缺口在补充检索后仍未填补、无需补充检索建议；报告正文不展示机器枚举值。}

#### {search_purpose}

目标特征：{target_features}

中文检索式：

```text
{query_zh}
```

英文检索式：

```text
{query_en}
```

{上面两条表达式必须逐字取自 coordinator 在任务消息中传入的 `follow_up_search` payload（该 payload 与其写入 `report.json.follow_up_search` 的值相同）；不得翻译、规范化、改写或执行。}

{本节表达式中的中英文专利词和同义词按技术方案独立构建；`S` 表示同句，`AND`/`OR` 可与 `S` 混用，`P` 表示同段，`nW`/`nD` 分别表示有序/无序距离 n。英文 `?`、`#`、`+` 分别表示 0—1 个字符、1 个字符和任意长度字符串；`a-b` 写作 `(a 1W b)`。邻近运算元可用 OR 组，AND 组合须展开为独立邻近关系（如 `A S (C AND D)` 写成 `((A S C) AND (A S D))`），`P`/`nW`/`nD` 同理。}

## 五、主要对比文件

| 文献 | 角色 | 匹配率/置信度 | 可引用性 | 关键结论 |
| --- | --- | --- | --- | --- |
| {D1} | 最接近现有技术 | {score} | {可引用/不可引用} | {summary} |
| {D2} | 辅助对比文件 | {score} | {可引用/不可引用} | {summary} |

### 5.1 最接近现有技术 D1

{说明 D1 的技术领域、解决的技术问题、公开的技术方案，以及为什么它是最接近现有技术。}

### 5.2 其他高相关文献

{概括其他高相关文献为何不能单独破坏新颖性，或者为何可作为 D2 参与创造性组合。}

## 六、新颖性分析

### 6.1 单篇对比原则

{说明新颖性仅以单篇文献是否公开全部技术特征为标准。}

### 6.2 权利要求1的新颖性

| 对比文件 | 已公开特征 | 未公开/未明确公开特征 | 是否破坏新颖性 |
| --- | --- | --- | --- |
| {doc_id} | {matched_features} | {unmatched_features} | {是/否} |

**分析：**  
{结合 compare 和 judge 结论，说明单篇文献是否公开了权利要求1的全部技术特征。重点写清缺失的技术特征、逻辑关系或参数约束，而不是只列特征编号。}

**结论：**  
{权利要求1具备/不具备新颖性。若不具备，指出破坏新颖性的单篇文献和对应公开位置。}

### 6.3 从属权利要求的新颖性

{如权利要求1具备新颖性，通常可说明从属权利要求在引用基础上具备新颖性；若从属特征另有独立风险，单独列明。}

## 七、创造性分析

### 7.1 第一步：确定最接近现有技术

{说明 D1 的选择理由：技术领域、技术问题、公开特征数量和技术效果接近程度。}

### 7.2 第二步：区别特征和实际解决的技术问题

| 区别特征 | D1 未公开内容 | 实际解决的技术问题 | 技术效果 |
| --- | --- | --- | --- |
| {F编号/文字} | {未公开点} | {problem} | {effect} |

### 7.3 第三步：是否存在技术启示

#### 7.3.1 D1 + D2 组合

{分析 D2 是否公开区别特征，D1 是否有结合动机，D2 与 D1 的技术领域/技术问题是否相同或相近，组合后是否仍缺特征。}

#### 7.3.2 D1 + 公知常识

| 特征 | 是否主张公知常识 | 证据 | 是否足以补足 |
| --- | --- | --- | --- |
| {feature} | {是/否} | {教材/手册/独立专利证据} | {是/否} |

{若 judge 输出 `common_knowledge_evidence`，逐项说明。若无充分证据，应明确“不能仅凭常识补足”。}

#### 7.3.3 预料不到的技术效果或协同效果

{若 report.json 有 unexpected_technical_effect 或相关论证，说明区别特征带来的技术效果是否超过本领域技术人员的合理预期。}

### 7.4 创造性结论

{明确写出权利要求1是否具备创造性。若建议授权，说明现有技术未给出技术启示；若建议驳回，说明 D1+D2/公知常识如何覆盖全部特征，以及为什么本领域技术人员有动机结合。}

## 八、逐项权利要求结论

| 权利要求 | 新颖性 | 创造性 | 风险 | 说明 |
| --- | --- | --- | --- | --- |
| 1 | {具备/不具备} | {具备/不具备} | {高/中/低} | {reason} |
| 2-{n} | {具备/不具备} | {具备/不具备} | {高/中/低} | {reason} |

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

{用简洁段落给出最终意见：建议授予专利权/建议以新颖性驳回/建议以创造性驳回/未发现足够现有技术但仍存在检索局限。必须与 coordinator 明确传入的 selected Judge `claims_allowable`、`rejection_type`、`novelty_conclusion` 和 `inventive_step_conclusion` 保持一致；`report.json` 的一致性由发布门校验，不要求 report agent 读取它。若 selected Judge 的 `legal_conclusion_ready=false` 或 `claims_allowable=null`，只能写因覆盖障碍暂不能形成确定结论，并列出已确认事实和所需后续证据，不得写成授权或驳回。}

<!-- REPORT_END -->
