# Report Output

For a v7 report, `start` supplies the exact attempt-local `draft_file`, coordinator-owned manifest staging path, and immutable `output_file`. The agent writes Markdown only to `draft_file`; it does not read workflow state, construct or edit the report manifest, or write a root delivery file. The dispatch freezes these inputs:

- `role_io.selected_inputs` lists each exact selected result, target/comparative full text, original material, and normalized material with its case-relative `path` and verified `sha256`. It is the complete file allowlist for the report task.
- `role_io.selected_evidence_results` identifies the selected Fetch, Search, Screen, Paper, PScreen, Compare, and Judge result pointers and hashes. These are the typed result records; full texts and materials remain separately identified in `selected_inputs`.
- `role_io.report_context` contains `summary` and `sha256`. The summary freezes `current_intent`, registered `materials`, `candidates`, all `obligations`, `required_obligations`, `maintenance`, and `evidence_revision`. The Report agent uses these facts to disclose material handling and outstanding work without reading state.

For every v7 `start`, the coordinator initializes an existing attempt-local `report.preflight.json` from the current validated selected evidence; no historical Report base is required. It binds the frozen `selected_input_bindings` and `report_context`, current Judge summary and provisional status, and all Compare occurrences. Repeated initialization preserves coordinator-authored query expressions and rejects changed evidence or material/obligation context. Duplicate publication/DOI groups retain every provenance occurrence and the Judge's explicit `compare_identity_resolutions`; Report follows the selected matrix without merging conflicting occurrences. The coordinator may call the strict check repeatedly while the draft is corrected, then freezes the attempt-local `report.md` and `report.json`. During `accept`, the coordinator recomputes `report_context` from current state and rejects a stale summary or changed obligations before selecting the attempt. Only after selection does it publish matching root delivery files. The report output manifest is separate from the frozen input bindings in `role_io`; the Report agent may read the assigned inputs but may not change either coordinator-owned context. The remaining detailed manifest fields and content rules below describe the report data contract; legacy helper flags or paths are used only when the coordinator dispatch explicitly assigns that compatible route.

最终必须同时生成：

- `report.json`：机器可读结构化结果，保留各结果文件关键字段、检索循环、证据链和最终判定。
- 新 profile 的 `report.json` 还必须含 `selected_judge: {path, sha256}` 和完整 `judge_summary`（`claims_allowable`、`rejection_type`、`novelty_conclusion`、`inventive_step_conclusion`），并与 state selected Judge 的精确路径和实际哈希一致；顶层 `follow_up_search` 由 coordinator 按本文件的门控和接口准备。
- 存在 selected 审查辅助材料时，`report.json` 另含 `review_support_manifest` 数组；每项为 `{support_doc_id,title,path,sha256}`，路径和哈希绑定 selected `review_support_document` Markdown。该数组与 selected evidence manifest 分离，不能赋予材料 prior-art 身份。
- `report.md`：由 `report` agent 基于 coordinator 明确传入的 selected evidence/Judge 指针写入 attempt-local `report.preflight.md`；校验通过后由 coordinator helper 冻结成 attempt-local `report.md`。仅当该 attempt 被 `accept` 选中后，v7 coordinator 才发布字节一致的根 `report.md` / `report.json`。它不是 JSON 展开，也不得从 `report.json` 机械转换。

当前 patent gap 的 selected Search/Screen 若为直接 EPO v4，报告必须沿 coordinator 传入的 selected pointers 展示 EPO query 目的、accepted/zero-result/typed failure 状态、候选 ranking provenance 和必要的检索局限；raw evidence 的路径与 SHA-256 只作为 manifest provenance 使用，不能把 Search/Screen 摘要筛选升级为全文公开或法律结论。历史 v2/v3/PatSnap evidence 继续按其原合同标注。

## Contract-6 MiniMax WebSearch 候选

若案件含 contract-6 WebSearch loop 或 gap route，报告必须沿 coordinator 传入的
selected result/receipt pointer 披露其 `provider_status`、`outcome`、查询数量和终止
原因；`accepted`、`zero_results`、`provider_failure`、`transport_failure` 和
`service_failure` 必须分别保留语义，失败不得写成无结果。网页 title、URL、snippet、
`published_at` 和 `provider_raw` 只属于候选来源 provenance，不能直接进入 coverage、
NPL/D1/D2、Compare 或法律结论。

只有通过现有 exact URL `external_document` Fetch、身份/公开日/完整文本校验并被
selected 的结果，才能由 Compare 逐特征引用。Judge/Report 必须等所有已启动网页
候选的 Fetch/Compare 和其他相关 Fetch/Compare 都到达终态；详细 state、receipt 和
绑定字段见 [web-search-fallback.md](../../patent-workflow/references/web-search-fallback.md)。

### 历史网页证据

若 selected Fetch 含 `web_history_contract_version: 1`，报告沿 coordinator
传入的 `archive_evidence` 指针披露 receipt/result SHA-256、selected snapshot
ID、provider、capture timestamp 和覆盖/失败状态。页面自己声称的公开日与档案服务
当时抓取网页的时间分列；历史 snapshot 没有页面公开日或标题不同不应被
补写成当前页面元数据。HTML 引用 Fetch 的 Markdown 证据及其 hash，raw HTML
hash 只作 provenance；PDF 披露 archive PDF 与 OCR bridge input/output 的
链路，不能把 PDF bytes hash 当作 Markdown hash。corroboration 无 archive body
时，若 Fetch 已核验页面公开日在 cutoff 前，报告可沿当前页面 Compare 引用并
交由 Judge 评价日期基础；late/unknown 页面没有历史 body 时只能作为 lead。

发布门：`report.preflight.md` 最后一个非空行必须是固定结束标记 `<!-- REPORT_END -->`，且不得有未闭合的 fenced code block 或行内反引号。协调者先准备 `report.preflight.json` 并检查 draft/manifest、证据清单、selected Judge 一致性和本规则，再冻结 attempt-local 结果；只有 state 接受该 attempt 后，才更新根交付文件。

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

## 后续检索建议（仅最终报告附加章节）

`follow_up_search` 是 coordinator 准备并传给 `report` 的独立只读 payload；`report` 不读取或写入 `report.json`，也不重新判断门控。接口固定为：

v7 `start` 已建立当前证据的 staging manifest，并返回独立 `follow_up_search`、`target_features`、`manifest_ready` 与 `pending_requirements`。`manifest_ready=false` 且待补 `coordinator_follow_up_search_expressions` 时，清单只供核对；空 suggestions 不得通过 strict check 或发布。Report agent 不能编写检索式或改清单。

coordinator 把自己编写的完整 `follow_up_search` 对象保存到精确的案件相对 JSON 路径后，通过受支持接口完成 staging manifest：

```bash
python3 scripts/prepare_report_manifest.py \
  --workspace-root "{workspace_root}" \
  --attempt-id "{attempt_id}" \
  --current-evidence \
  --follow-up-file "attempts/report/{attempt_id}/follow-up.json"
```

该命令重新核对当前 selected evidence、Judge、冻结的材料/义务上下文，验证并规范化协调者的表达式，只更新当前 attempt 的 staging manifest；不会读取旧 Report 作为基底。省略 `--follow-up-file` 时只初始化/复用当前清单，并保留已有表达式。成功完成后把返回的 `follow_up_search` 传给 Report agent。真实检索式依然必须由协调者独立构建，helper 不生成语义分析或查询词。

legacy retry 保留原 base-manifest 路由和 stale-evidence 门。需要单独发现门控时，登记 running `report` attempt 和匹配 marker 后可运行只读门：

```bash
python3 scripts/prepare_report_manifest.py \
  --workspace-root "{workspace_root}" \
  --attempt-id "{attempt_id}" \
  --attempt-dir "{attempt_dir}" \
  --follow-up-context
```

该门只校验 selected provenance，不读取或写入 `report.json`，也不写任何文件；返回 `status: "ready"`、`follow_up_search`（其 `suggestions` 为空）、`target_features`、`selected_judge`、`judge_summary` 等上下文。若 `required=true`，coordinator 依据返回的普通 F 目标独立构建中英文表达式并写入完整 base manifest；发现阶段的空 suggestions 不能直接发布。之后运行不带 `--follow-up-context` 的通常 manifest 准备命令完成绑定、校验和规范化，并把该次命令返回的规范化 `follow_up_search` 传给 `report`。新报告 manifest 使用 `schema_version>=2`，v2 发布必须含该字段；已完成的 schema-1 报告即使缺少该字段仍可读取。

```json
{
  "required": true,
  "reason": "unresolved_retrieval_gap",
  "suggestions": [{
    "target_features": ["F2"],
    "search_purpose": "围绕普通技术特征缺口检索",
    "query_zh": "...",
    "query_en": "..."
  }]
}
```

允许的 `reason` 只有 `case_level_final_rejection`、`common_knowledge_only`、`no_usable_comparison`、`unresolved_retrieval_gap` 和 `no_follow_up_needed`；这些枚举只保留在 JSON，Markdown 使用对应的固定中文标签。门控按优先顺序执行：案件级终局驳回必为 `required=false`；只剩公知常识取证必为 `false`；非驳回（包括 provisional/null 结论）且没有可供最终判断使用的 selected Compare 为 `true`；已有 Compare 且普通技术 F 在补充检索路线完成后仍未填补为 `true`；其余为 `false`。`required=false` 时 `suggestions=[]`，并省略“后续检索建议”章节。单篇现有技术未覆盖全部新颖性特征不单独触发；`coverage_gap_exists` 是工作流状态，不等于普通技术缺口。普通缺口和公知常识缺口并存时只保留普通缺口。补充检索虽找到新文献但缺口仍未填补，仍可保留建议。终局驳回时既有检索历史及其中的查询式仍照常展示；门控只抑制本附加建议章节，不全局删除历史查询。

coordinator 在写入接口前按 `search_purpose` 合并并去重 `target_features`；`report` 在检索历史之后按任务消息中已合并的 suggestions 逐项展示，每个目的只展示一个中文和一个英文 fenced code expression；目的数量没有固定上限。表达式和 `report.json` 中的字符串必须逐字一致，渲染不得翻译、规范化、删改或重新生成。建议只覆盖 selected Feature 已有的 retrieval scope；方法与装置/系统/设备/存储载体平行项沿用现行范围，不新增 carrier/hardware 检索目标。

每个目的必须独立成一个目的标题组，依次写 `目标特征：F...、F...`（按 payload 顺序）、`中文检索式：` 及一个 fenced expression、`英文检索式：` 及一个 fenced expression；不得跨组复用、调换或增加表达式。

建议式的词汇规则只适用于本附加章节：中英文专利字段词和同义词根据技术方案分别构建，不能把中文直接翻译成英文。`S` 表示同句，`AND`/`OR` 可和 `S` 混用；`P` 表示同段，`nW` 表示有序词/字符距离 n，`nD` 表示无序距离 n，复杂关系用括号。英文 `?` 匹配 0—1 个字符，`#` 匹配 1 个字符，`+` 匹配任意长度字符串；`a-b` 写成 `(a 1W b)`。邻近运算元允许 OR 组；AND 组合须展开为独立邻近关系，例如 `A S (C AND D)` 展开为 `((A S C) AND (A S D))`，对 `P`、`nW`、`nD` 同理。

## 获取失败论文清单

`report.json` 必须包含顶层数组 `failed_paper_fulltexts`；无失败项时也必须写 `[]`。协调者从 `workflow_state.json` 登记的论文 fetch task、document 状态和 selected pointers 读取，不得扫描目录或按 mtime 猜测。纳入范围为：

- 论文 document 的登记 selected 或最终 terminal F attempt result 为 legacy `mode: "paper_doi"` 或 v7 `mode: "candidate_document", doc_type: "paper"`，且 `status` 为 `failed` / `partial`；
- 或该论文 document 的 `f_status` 已记为 `abandoned`。

每项至少包含：`external_doc_id`、`doc_id`、`title`、`doi`、`source_round_id`、`status`、`error_code`、`failure_reason`、`identity_check_status`、`affected_feature_ids`、`manual_fulltext_status`、`h_result_file` 和 `f_result_file`。其中：

- `status` 取最终状态 `failed` / `partial` / `abandoned`；
- `failure_reason` 优先使用 F result 的 `error`，并保留 `error_code`；
- `identity_check_status` 来自 F result 的 `identity_check.status`；没有 F result 时写 `null`；
- `affected_feature_ids` 从 selected H result 中同一 `external_doc_id` 的 `matched_features` 取得，只保留最终仍未覆盖或仅部分确认的特征；
- `manual_fulltext_status` 根据 manual-fulltext barrier、document 的 abandonment reason 和 manual F attempt 如实写 `not_required` / `requested` / `user_declined` / `manual_failed`；
- `h_result_file` / `f_result_file` 必须写 selected 或最终失败 attempt 的相对结果指针；没有对应结果时写 `null`。

新 Report dispatch 的 `role_io.failure_disclosure` 正式携带 `papers`、独立 typed `inputs` 和 `unavailable_inputs`。`papers` 与 manifest 的 `failed_paper_fulltexts` 完全一致；Report 只能从该 payload 和已授权来源写表，不能为获得失败事实偷读 manifest 或 state。每个来源按原 attempt 自身 `contract_version` 验证：v7 必须有登记 SHA-256；任意版本已声明 hash 都必须匹配。legacy 无历史 hash 时只将本次读到的 bytes 冻结为 `dispatch_observed_sha256`，`result_availability: "observed_legacy"`，不修改旧 attempt 或声称它已有历史 hash 保护。缺失结果、尚未产生结果的事实也冻结；dispatch 后出现、消失或改写会使 check/publish/accept 拒绝。未 selected 的披露输入不进入 `selected_evidence_results` / `selected_evidence_manifest`；确实 selected 的 H/PScreen 若复用同一来源，保留原 selected 角色绑定，同时在披露 payload 中保留独立 provenance。当前 selected 或运行中的 Report 严格匹配当前失败披露全集；terminal 且未 selected 的历史 Report 仅验证自身冻结披露来源、登记和缺失观察，不受后来无关失败新增影响。带新披露 payload 的 v7 完成记录还必须以既有 `result_sha256` / `report_manifest_sha256` 核对正文和 manifest 原始 bytes；实际文件路径必须绑定该 Report attempt，不能凭 manifest 中的旧 attempt_id 降为历史校验。是否属于旧版兼容路径依据实际文件所绑定 attempt 的原始 `role_io`，不能通过删除新 manifest 的披露字段或 `attempt_id` 选择兼容模式。原登记无新披露 payload 的既有完成 Report 继续走历史兼容路径；运行中的旧 Report 缺少必需披露输入时须新开 attempt。

coordinator 将同一清单作为案件级 report attempt 的显式输入；`report.md` 在“检索和筛选过程”中以表格展示，至少显示标题、DOI、最终状态、失败原因、原 F/H 结果指针、身份校验状态、相关缺口特征和人工全文处理状态。

## 组织顺序

1. 结论速览：是否建议授权、驳回类型、新颖性、创造性、最接近现有技术、主要区别特征。
2. 权利要求基础、用户审查辅助材料（如有）、检索过程、后续检索建议（如有）、获取失败论文清单、最接近现有技术。
3. 逐项新颖性分析。
4. 创造性三步法分析。
5. 公知常识/技术启示分析。
6. 从属权利要求处理、风险和退守建议。
7. 不可引用或相关度不足文献、检索局限、数据来源。

## 数据来源

coordinator 读取 `workflow_state.json` 并生成 `report.json`。`report` agent 不读取 state 或 `report.json`，只读取任务消息明确传入的 selected `task_info_file`、`feature_result_file`、`compare_result_files`、`judge_result_file`、独立传入的 `follow_up_search` payload 和可选 `review_support_files`；需要核对引文时，只读取对应 compare 明确记录并由 coordinator 传入的 `selected_fulltext_file`。不得扫描目录、按 mtime 或固定文件名猜测结果。

检索局限必须按 `search_source_priority` 说明 novelty 顺序，并按每个 `gap_source_routes` 的实际缺口特征、来源顺序、切换结果和受控终止原因说明 gap 过程。Contract-6 route 还要说明 `source_progress.web`、WebSearch result/receipt 的 typed outcome 以及候选是否完成 exact Fetch/Compare；不得把 `zero_results` 或 provider/transport/service failure 合并为同一“未找到”。禁止把 `paper_search_recommended=false` 写成未检索论文的原因，也禁止把 `confirmed_partial=false` 写成不存在检索缺口的原因。gap 后备来源未执行时，只能说明该 route 的优先来源已完整覆盖，并引用其 `completion_reason: "covered_by_preferred_source"`。

## 写作要求

- 使用清晰中文 Markdown 标题和表格。
- 避免大段原始 JSON。
- 忠实转述 compare 和 judge，不改变 `match_status`、公开程度或最终法律结论；报告不是第二个 judge。
- 关键判断必须有“事实依据 + 法律/审查逻辑 + 结论”。
- 边界案例标注风险等级和可能 OA 路径。
- `claims_allowable=false` 时写明建议驳回的权利要求、驳回理由和可引用证据组合。
- `claims_allowable=true` 时说明为什么单篇文献不破坏新颖性，以及为什么 D1+D2/公知常识仍不能破坏创造性。

## 新 Report 的冻结正文门禁

新登记 Report 的 `role_io.report_semantics` 从选定 Feature、Judge 和各 Compare 的原始结果及 path/hash 派生，不授权 Report 重新作法律判断。coordinator 把同一对象写入 manifest，并把该对象作为显式任务输入交给 Report。

正文必须有且只有一个 `## 逐项权利要求与全文证据` 区，逐 claim 展示所有自身和继承的必要 F、权利要求原文、每个选定 Compare 来源及 SHA-256、公开程度、全文引文、原文位置和引用特征。这个可读表由 `report_semantics.evidence_markdown(payload)` 定义；不得遗漏一个 claim/F 或替换来源、引文及公开程度。正文仍由 Report 撰写，其余解释章节保留事实与法律逻辑。

唯一 `## 最终结论` 区按 `report_semantics.conclusion_markdown(payload)` 呈现案件是否建议授权、驳回类型、新颖性、创造性以及各 claim 的法律结论，不得添加相反结论或改写该区的字段；案件结论、驳回类型、新颖性结论和创造性结论的权威标签只能由该区提供，其他当前正文不能重复。该区按冻结 Judge 原文精确核对，即使当前 Judge 的结论讨论“先前 OA”，也仍是当前冻结结论，不能按历史引用过滤或为通过门禁改写 Judge。校验正文及 manifest 时以实际 Report 文件绑定其登记 attempt；缺字段、移用其他 attempt 的 manifest、删身份字段均不能选入兼容路径。

冻结证据区和最终结论区必须出现在可见 Markdown 正文；HTML 注释、隐藏 HTML 或代码示例不能代替这些区。普通审查正文中的当前授权、驳回、新颖性和创造性命题也必须与同次冻结 Judge 的案件及逐 claim 结论一致，包括“符合授权条件”“应予驳回”“欠缺创造性”等通常表达。Judge 尚无确定结论时，Report 不能自行补出确定法律判断。

并列法律谓词各自绑定其权利要求范围、极性与来源，逗号、顿号、“而”“且”或连续出现的下一显式 claim 主体均不能隐藏第二个判断；“权利要求1、2”编号列表、“权利要求1至3”区间和多个主体共同使用一个谓词仍保持共同范围。真正在法律谓词上的“可能”、条件或风险仍表示不确定；句尾“申请人可能提出复审请求”等另一行为的不确定性，不会取消前文已经作出的确定法律判断。

明确标为先前 OA、历史审查意见或申请人意见的引用允许呈现相反观点；这类来源自己的“案件结论”等标签不作为本报告的权威标签计数。归属必须清楚，单独使用 block quote 不会把当前判断变成他人观点；引用结束后的当前审查正文仍受 Judge 门禁约束。技术原文证据逐字按冻结投影校验，不作为 Report 作者重新作出的法律命题。

`report_validation_context` 冻结当次覆盖、检索来源、轮次、documents、support 和 loop 状态。terminal 且未选定的历史 Report 以自身冻结 selected 输入及该上下文校验 Judge、Feature、Compare、后续检索门、辅助材料和 Web 历史；新 selected 或运行中 Report 仍严格校验当前输入与当前义务。较早 v7 I/O 未登记该上下文时，support 仅按原 terminal manifest 的登记 SHA-256 及冻结 Fetch 图恢复，不采用后来选定的 support。任何历史输出及已登记输入 bytes/hash 不得重写。
