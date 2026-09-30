# Patent Rounds

## Contract-7 routing boundary

For a contract-7 case, use [Coordinator Actions v7](coordinator-actions-v7.md) for
round registration, attempts, executor binding, acceptance, policy updates, and
state transitions. `intervene` with `kind: open_round` registers the round; its
returned round and later `start` dispatch determine the exact role inputs and
`retrieval_contract_version`. Follow the role-method requirements below when
the dispatch selects the corresponding Search/Screen contract. Legacy helper
commands, state layouts, and transaction steps below apply only to their
recorded legacy version; they are not v7 write instructions.

In v7, round, retry, and source-order settings are coordinator defaults, not
extra user-approval gates. The coordinator may change a supported default with
`intervene` / `adjust_default` and a recorded reason. An explicit user budget,
forbidden source, or stop instruction remains binding. Provider range caps,
attempt identity, exact evidence pointers and hashes, and role-specific result
validators remain hard constraints.

For a selected v7 Search whose registered EPO windows all returned valid zero
results, close with `intervene / close_round`, `disposition: "no_candidates"`,
and a reason. This validates the current selected result, frozen inputs, raw
hashes, completed query windows, and settled provider usage before recording
the empty-source receipt. Do not create a fake Screen batch. Zero hits do not
increase the substantive-round count or prove Feature coverage; an active gap
route keeps its exact residual IDs and proceeds through its frozen source
order. Provider failure, unavailable evidence, unread windows, and real
candidates are excluded from this disposition.
Registered `local_invalid` / `invalid_local_arguments` diagnostics or receipts
with `upstream_called: false` remain hashed audit artifacts. They need no
synthetic provider query and contribute zero calls or candidates; only actual
provider receipts must match the selected zero-result windows.

If a v7 ordinary or gap Search ends without an official result, end its actual
execution first and explicitly close the source with `source_status: "failed"`
and its exact terminal receipt as defined in Coordinator Actions v7. A failed
or cancelled attempt remains immutable, including its failure/runtime proof,
raw receipts, verified calls, and unresolved provider allowance. Source
closure cannot discard running Screen work or registered candidate queues.

This reference contains several generations of retrieval methods. The outer
workflow `contract_version` is distinct from a round's
`retrieval_contract_version`: v7 may select a compatible Search/Screen method
by the latter and retain that method's provider limits and evidence tests, but
all v7 registration, counters/artifact receipts, attempts, acceptance, and
state transitions use the v7 action/dispatch interface. Any old `--ops-json`,
direct state transaction, `start_fetch_attempt.py`, or fixed legacy state
layout described below is executable only for its recorded legacy workflow
contract. The contract-6 `gap_source_routes` schema, fixed two-round route
budget, one-WebSearch limit, and `user_instruction_skip_search` gate do not
constrain v7: use registered v7 rounds and the currently recorded defaults.
The separately routed [Web Search fallback](web-search-fallback.md) is a
contract-6 route; it is not a v7 web-round adapter.

每个专利检索轮次严格执行：`search -> 脚本分批 -> 并行 screen -> fetch -> compare`。Search 的必要扩容在发布前完成；发布后候选集固定。

MiniMax WebSearch 不属于专利 round，也不改变该顺序。它只在本文件规定的
patent/paper gap 来源都已受控终止、仍有明确目标时作为 contract-6 的最后网页来源；
其状态、receipt、候选到 Fetch 的绑定和最终门控见
[web-search-fallback.md](web-search-fallback.md)。

WebSearch candidate history is a Fetch concern after Search/coordinator
selection. When the current page proves a publication claim before the cutoff,
Fetch must run archive corroboration and may retain the current page for
Compare even when no archive body is found. A `high_relevance` candidate uses
the all-pre-cutoff historical lookup even if its current page is late; missing
historical content remains a lead. If both triggers apply, use the wider query
while preserving the early-claim fallback. The sole history receipt and its
selected normalized body must pass the Fetch/workflow validators before this
candidate can contribute to a Compare/Judge chain.

新 profile 的 round/attempt 记录应区分 `provider_calls_used`、`attempts_used` 和 `completed_substantive_rounds`。provider 调用和格式重试可以增加前两者；schema/格式失败 attempt 的 substantive round 必须为 `0`，只有通过输入、证据和结果校验后完成的业务检索才可递增 substantive round。validator 不得把失败 attempt 的存在误算为已完成业务轮。

OPS 明确标记不可用的记录仍占 provider 位置。工具以 `unavailable_positions` 保留其绝对位置，同页可用文献继续交给 Screen；这些位置本身不是候选，不生成占位公开号。读取至末尾不等于证据全部可用，Search、Screen 与协调者必须保留该覆盖限制。全占位的 v4 窗口使用 `unavailable_results`，不当作零命中，不启动空 Screen。

所有新建 EPO Search round（v2 novelty/common 与 v4 patent gap）在 round、Search attempt 和 published result 三处登记 `epo_candidate_policy: "screen_batches_320_v1"`。首批预算最多 160 篇，Search 有技术相关性依据时可在同一 attempt 内扩到 240 或 320，整轮按公开号去重后最多 320。协调者派发时预先授权预算内扩容，Search 在 handoff 记录依据；无需新增用户确认，单纯总命中量大不构成扩容理由。每次请求最多 160，工具以最多 100 条的 provider range 读取（160 为 100+60）；续取从 `retrieved_through+1` 开始，已读 provider 位置与去重候选篇数分开。整轮最多 6 次实际 provider range 请求，账本按 raw 的 `provider_calls_used` 汇总，新 v2 `api_calls.epo_search` 同样计实际 range 次数。无 marker 或 `bounded_window_v1` 的历史结果保持原合同。未读结果/未试方向保留为未处理，不能宣称穷尽或 negative。现代 v2 novelty/common 若后来作为 provider-gap origin，必须保留当前 selected Feature 输入、selected 原 v2 Screen 及全部兄弟/required queue 的闭合链，不能改写历史。

## 轮内屏障

- `screen` 只做摘要筛选和建议，无权直接触发下一轮 `search`。
- 所有 Screen 批次都已完成、通过校验并 selected，汇总后的 `screen.need_fulltext` 为空，且 coordinator 未选中任何 `optional_fulltext` 候选派发或复用 Fetch/Compare 时，本轮才可写 `a_confirmation_status = not_applicable_no_candidates`；不能用先返回的一个空批次代表全轮。
- 本轮应处理的全文队列包括所有 selected `screen.need_fulltext`，以及 coordinator 已选中的 `optional_fulltext` 候选。每篇文献的 selected F attempt 一到达 `success` 就立即启动该篇单文献 `compare`，不得等待同轮其余 `fetch`；到达 `abandoned` 的文献不启动 `compare`。
- 必须等待每篇文献都有 selected compare attempt 到达 `completed` / `abandoned`，协调者才能形成 `a_confirmation`。
- 只有当前轮达到 `a_confirmed` 或 `completed`，才能创建后续 `search` round。
- 下一轮 Search 的 `previous_d_result_files` 必须按上一轮有序 `screen_task_keys` 包含全部 selected Screen 结果路径，并逐个登记在新 Search attempt 的 `input_files`。历史单 `screen_task_key` 转为单元素数组；上一轮合法零结果、没有 Screen 时传空数组。Search 用脚本逐项提取 `re_search_suggestion`、`re_search_needed`、`coverage_observations`、`summary`，不读取全部候选摘要；可以去重相同方向，不能漏掉某个批次的不同建议。`previous_a_result_files` 和 `previous_a_confirmation` 保持必需，Compare 全文确认优先于 Screen 摘要建议，不新增汇总 agent 或伪造合并 Screen artifact。
- 同轮不同文献的多个单文献 `fetch`、单文献 `compare` 可交错并发；同一文献必须保持 `fetch -> compare` 依赖，同一 attempt 不得重复启动，也不得让同一 `round_id` 的后续 search/judge 阶段抢跑。

## 文献去重

- 以规范化 `doc_id` 为主键；有专利族标识时保留公开文本最完整且日期合格的一件。
- 同一文献被多个 round 命中时，只追加 `source_round_ids` / `search_goals`；已有合格 selected F/compare attempt 时复用其指针，不得重复启动或覆盖。
- 已有 selected 全文但 selected compare 未完成，只启动单文献 compare attempt；已有合格 selected compare 则复用。
- 未选中的 `optional_fulltext` 默认只登记，不阻塞 `judge`，也不能清除 unavailable/unassessed 证据障碍；它不表示已全文审查。coordinator 一旦选择其中的文献派发或复用 Fetch/Compare，该文献即纳入本轮全文屏障，不能仍按“可选、不等待”处理。
- 新 `screen_batches_320_v1` 中，Screen 将探索线索写入 `optional_fulltext`，具体理由写在对应相关性条目的 `reason` 中，不向全文队列指针增加字段，也不自行占用探索名额。coordinator 收齐全部 selected Screen 后，若全轮没有明确强候选，从不同技术线索中合计选择最多 2 篇，按既有全文预算、日期门和跨轮去重规则派发 `fetch → compare`。这是整轮额度，不是每个 Screen 的额度，也不限制强候选的正常 `need_fulltext` 队列。选择通过正常 Fetch task 登记留痕，仍使用来源 Screen 的 `d_result_file`，不修改不可变 Screen 结果。历史单 Screen 策略保留每轮最多 2 篇探索性 `need_fulltext`。没有合理线索时可以为 0 篇；未选择或未实际完成全文/Compare 的候选保持未处理。
- unavailable/unassessed 候选进入 `need_fulltext` 时，当前状态是 `search_work_pending`，不能直接形成永久 coverage gap；全文成功并完成 compare 后可清除该障碍，全文失败或放弃则由协调者明确写 `coverage_gap_exists=true`。仅列入 `optional_fulltext` 而未完成 Fetch/Compare 仍算未解决，不得解锁 Judge；已被 coordinator 选中并实际完成全文确认的候选按其 Fetch/Compare 事实处理。
- 目标专利、公开日等于或晚于 `prior_art_cutoff_date` 的文献、`judge` 指定排除的 D1/D2 不得进入候选队列。

## 用户直接指定的对比专利

- 用户只给出对比专利公开号时，直接创建单篇 `comparative_docs` Fetch，设置 `input_origin: "user_publication_id"`，`batch_id` / `d_result_file` 均为 `null`；不得伪造 Search/Screen 产物。该 Fetch 可在 Feature 或主来源检索进行时独立运行，但其 Compare 必须等待 selected claim-only Feature、`task_info.json` 和该 Fetch 的 selected fulltext；该文献可用于比对，但不替代正常检索覆盖。
- 公开号是身份输入，不是本地文件提示。只有用户明确给出某个本地文件的 exact path，且明确将它与该公开号配对时，才可走 `user_local_pdf`；不得列出报告或附件父目录、递归 `fulltexts/`、glob sibling、按 mtime 选择，或从文件名推断 publication number。`CN...A` 必须保持 `A`；不能用同族 `CN...B` 或其他近似文件替代，Fetch identity check 失败即停止。
- Search/Screen 选中的普通候选必须设置 `input_origin: "screen_selected"`，并保留非空 `batch_id` / `d_result_file`。

- 本地专利 PDF 以 `round.source: "user_provided_local_pdf"` 登记，仍走 `comparative_docs` 和 `fetch_{doc_id}` 命名空间，不得改走 `external_document` 或添加 `NPL`。
- 协调者先用 `scripts/prepare_manual_input.py --kind patent_pdf` staging；在单篇 `doc_task` 中设置 `input_origin: "user_local_pdf"` 并传入 helper 返回的 task-relative `local_pdf_path` / SHA-256，同时将路径登记到 attempt 的 `input_files`。`batch_id`、`d_result_file` 为 `null`，但仍须传入 `doc_id`、`doc_type: "patent"`、`source_round_id` 和 `search_goal`。
- 新鲜 attempt 由 `scripts/start_fetch_attempt.py` 以 `--mode comparative_docs`、`--doc-id`、`--input-origin` 受检登记，并返回完整 envelope；协调者原样传给 Fetch。既有/恢复 attempt 才用 `prepare_agent_dispatch.py` 只读预检。委派消息还必须传入合同要求的 `publication_number`、`task_id`、`candidate_file` 和 `fulltext_output_file`。协调者只传结构化输入，不得在委派消息中重排来源或指定 EPO/Google/OCR 的调用顺序。
- `local_pdf_path` 存在时由 `fetch` 按其专利全文 reference 直接校验、OCR 和验明公开号；该 attempt 不再尝试在线全文源。
- selected F 的 `method: "local_pdf_ocr"` 成功且 selected claim-only Feature/`task_info.json` 已就绪后，协调者启动 `compare` 时显式传 `source_result_file: null`。`compare` 先读 selected F，继承其中的 `source_round_id`、`search_goal`、`d_result_file: null`，并跳过 screen 文件；这只适用于该用户直接提供的文献，不改变主来源 Search/Screen 覆盖要求。

## 后续轮创建

后续 `search` 必须同时接收来源轮次 `screen` 建议和 `compare` 全文确认。两者冲突时，以 `compare` 为准。

- 当前仍在 `novelty_search` 且 `search` / `screen` / `compare` 任一侧显示覆盖不足、`screen` 要求重搜、`screen` 有 `novelty_stop_blocker`、或 `compare` 仍有必要特征缺失/部分公开：创建新的 `novelty_search` round 补覆盖。
- selected screen/compare 显示仍有检索方向时，协调者写 `search_work_pending=true`，并按本文件的 Gap Source Routing 为实际缺口解析来源顺序；当前 v3 只接受 Search 明确提供且已验证的 `retrieval_target_feature_ids`，缺失或非法时契约失败，不得回退完整 `target_features`。accepted query 未覆盖该检索子集、ungrounded/narrowing 或 unavailable/unassessed/provider 缺证时才写 `coverage_gap_exists=true`。完整必要特征和 carrier 只作法律 provenance，不得把单篇未披露事实当检索失败；`re_search_needed`、`gap_features_for_search` 不单独升级 material gap，`novelty_stop_blocker` 仍按独立质量屏障处理，`search_work_pending` 仍是独立门。
- `gap_search` 必须冻结 `gap_route_id`、`base_docs`、`target_features`、`source_round_id`、`previous_a_result_files`。
- `novelty_search` 和 `gap_search` 可并行，但各自完整执行 `search -> screen -> fetch -> compare`；`gap_search` 不替代 `novelty_search`，也不计入 novelty 的连续无进展终止计数。

## Novelty 终止

For v7, determine stopping from validated Search/Screen/Compare evidence and
the user's open obligations. Coverage and evidence-quality tests below remain
relevant when their role contract is selected. The two-round stagnation and
ten-round ceilings in the legacy criteria are historical contract-6 policy
defaults, not v7 gates or extra user-confirmation requirements. In v7, use the
recorded `round_limit` default, adjust it with a reason when the evidence plan
requires it, and respect explicit user/provider bounds.

任一满足可终止：

1. `compare` 确认至少一篇高置信文献覆盖全部必要特征，且协调者确认检索覆盖充分。
2. `coverage_complete = true`，`compare` / `screen` 均无可执行新方向。
3. 连续 2 个完整专利检索轮次经 `compare` 确认后没有新增高价值文献或缺口收敛。
4. 完整专利检索轮次达到 10。
5. 配额或工具失败，且 state 写明 `termination_reason`。

禁止用含糊的 `sufficient_evidence_collected`。受控终止原因：`full_coverage_doc_found` / `coverage_complete_no_more_direction` / `stagnation_with_incomplete_coverage` / `max_rounds_with_incomplete_coverage` / `max_rounds_with_search_direction_remaining` / `tool_failure`。其中 `max_rounds_with_search_direction_remaining` 表示必要语义已检索覆盖但预算耗尽仍有未命中的进一步方向，不等于 coverage blocker。

`coverage_complete` 至少满足：
- contract-5 新建 selected gap patent round 必须由 state-owned `current_patent_gap_round_id` 明确指向唯一 `round_NNN` entry；当前 direct EPO entry 必须是 `source: patent`、`search_goal: gap_search`、`retrieval_contract_version: 4`，并唯一反向绑定 selected v4 `search_task_key` / 有序 `screen_task_keys`（旧策略保留单数指针）。validator 对每个 authoritative round 都要求 selected Search/Screen 版本匹配其 marker（marker4 为 v4；历史 marker3 为 v3，显式 legacy marker2 为 v2），非 selected attempt 保持 v2/v3 兼容；validator 只用这个 state pointer 选择当前轮，绝不按序号、dict 顺序、attempt 名或 result.round_id 推导；result.round_id 只能与权威 round 相等。历史 artifact 可读不等于当前覆盖完成，不能单独证明当前检索覆盖完成；state 只有在该 pointer 指向 marker4 并闭合 selected Search/Screen v4 时才可宣称当前 gap 已完成。
- 当前 selected direct EPO v4 的 accepted query 必须引用 EPO MCP 的真实 `SearchOutput`：`evidence_schema_version: 3`、`request.original_keywords`、`request.normalized_cql`、`request.cutoff`、`request.max_results`、`request.output_path`、tool-generated `query_id`、`results[*].id/title/abstract/rank`、`total_results` 和 `range`，续取时同时绑定 `start_position`、`retrieved_through` 和实际 `provider_calls_used`。新 `screen_batches_320_v1` 按公开号、路径、CQL、cutoff、读取位置和结果绑定，不要求额外 `raw_sha256`，也不新增 query/request hash 接受门。旧 `bounded_window_v1`、无 marker 及 EPO fallback v3 仍按自身历史哈希合同只读校验。
- selected `feature` 为 `retrieval_contract_version: 3`、`feature_scope: "claim_only"` 且每个 F 的 `claim_quote` 已通过 `task_info.json.claims` 锚定校验；selected `search` / `screen` 必须匹配权威 round marker。既有 Feature v2/`attempt_legacy_001` 可继续提供历史候选与证据，但不能启动新的检索链或单独证明当前检索覆盖完成。
- `search` 的 accepted CQL 覆盖分母是 authoritative `retrieval_target_feature_ids`；当前 v4 缺失或非法时契约失败，不得回退完整 `target_features`。历史 v3 同样要求显式 retrieval subset。显式 carrier 不因不进入检索式而制造 `unsearched_essential_feature_ids`。完整 route 仍保留作法律 provenance，由 `claim_relations`/Judge 审查方法到装置、介质、产品的对应限制。
- `search` 的 `covered_feature_ids`、`screen` 的 `coverage_observations` 交叉检查后，不存在 accepted query 未覆盖、ungrounded/narrowing 或 unavailable/unassessed/provider 缺证等质量障碍；compare 的 `unmatched_features` / `partially_matched_features` / `feature_matrix` 仅记录单篇披露事实。检索完成依据 以 validated raw、observations 和 queues 为准，Screen 的 advisory `coverage_complete` 标签不是充分条件；方向字段只有在形成且预算内仍授权的检索方向时才写 `search_work_pending`，受控 stagnation/max budget 可完成并记录 termination/局限。
- 新 `screen_batches_320_v1` 的 machine/native/functional 轨道诊断用于提示检索方向，缺少某轨不单独拒绝有效候选窗口；未尝试方向和真实表达重合必须如实记录，不能伪造差异或宣称已覆盖全部方向。历史策略保留原轨道要求。
- 至少一条 accepted 召回查询不以 CPC/IPC 为必要条件；至少一条 accepted 查询保持权利要求概念的原始抽象层级，不由下位实现、实施例或推定代理词收窄。
- `screen.coverage_observations.ungrounded_covered_feature_ids` 为空；不能用宽泛技术主题词隐含覆盖具体特征。
- `screen` 未指出仍有未检索的关键特征簇，且未要求继续 `novelty_search`。

以下任一情况禁止将 `novelty_search` 写为 `completed`：
- `search` 的 accepted query 未覆盖某个 authoritative `retrieval_target_feature_ids`。完整法律 route 的必要特征和 carrier 不因不进入检索式而触发该门。
- `screen` 输出 `unsearched_essential_feature_ids` 非空、质量障碍或 `novelty_stop_blocker=true`；单独 `re_search_needed=true` 只表示 `search_work_pending`。
- `compare` 只确认单篇文献缺失/部分公开本身，不禁止 completed；只有它同时形成仍授权的检索方向且尚未完成该方向时，才写 `search_work_pending` 并阻止确定性终止。

若 `coverage_complete=false` 却停止，最终报告必须披露检索局限，不能写“已穷尽检索”。

## Gap Search

旧 state 的 `search_gap_exists=true` 仅兼容读取；新流程由 `search_work_pending=true` 授权 gap search。

`gap_search` 不是 `novelty_search` 结束后的独立流程，也不是 `judge` 参与的普通循环。它由 `search_work_pending=true` 授权，专利来源最多 2 轮，可与后续 `novelty_search` 补覆盖 round 并行。每轮根据 selected screen/compare 的 `unsearched_essential_feature_ids`、`gap_features_for_search` 确定方向；`unmatched_features`、`partially_matched_features` 和 `feature_matrix` 仅描述单篇文献事实。上述 ID 必须存在于 selected claim-only Feature；不得把说明书内容新增为 gap 特征。`confirmed_partial` 只判断单篇文献能否作为 D1/组合基础，不控制 gap 是否存在。只有 `search_work_pending=false`，或优先论文已完整覆盖并记录 `reason: "covered_by_preferred_source"` 时，专利 gap 才可写 `not_needed`。

`gap_search` 的候选准入可以基于摘要代理线索：摘要出现代理特征，且该代理特征在技术场景下合理可能导向目标缺口特征时，`screen` 可按相关强度将文献放入 `optional_fulltext` 或 `need_fulltext`；新策略中仅有探索线索的候选进入 `optional_fulltext`，统一适用上述整轮最多 2 篇的选择规则。是否真正公开目标缺口特征只能由 `fetch` / `compare` 在全文阶段确认，不得因摘要未明示就提前排除。

### Gap Source Routing

启动任何 gap round 前，协调者必须读取形成缺口的 selected screen/pscreen/compare 文件和 selected feature，只针对当前 `target_features` 判断更可能出现于论文还是专利。该判断只决定来源先后，不是公开充分性或法律结论。

优先论文的信号：
- 算法内部机理、数学模型、目标函数、优化/训练方法；
- 实验测量规律、科学机理或定量关系。

优先专利的信号：
- 装置结构、空间/连接关系或部件配合；
- 制造工艺、工程控制链、产品集成或具体应用流程。

多个缺口特征来源倾向一致时合并为一个 route；来源倾向明显不同且可独立检索时拆分 route。信号混合、关系不可拆或置信度低时，使用整体 `search_source_priority` 作为该 route 的默认顺序。公式数量和申请人类型不得单独决定 gap route。

协调者在 contract-6 的 `workflow_state.gap_source_routes` 追加以下三来源 route；旧
contract-5 state 的两来源 route 仍按其历史合同读取，只有迁移到 contract 6 时才补入
`web`：

```json
{
  "gap_route_001": {
    "status": "resolved",
    "target_feature_ids": ["F7", "F8"],
    "source_files": ["attempts/compare_D1/attempt_001/result.json"],
    "preferred": "paper",
    "fallback": "patent",
    "confidence": "high",
    "reason_codes": ["algorithm_or_mathematical_mechanism"],
    "source_progress": {
      "paper": "not_started",
      "patent": "not_started",
      "web": "not_started"
    },
    "remaining_feature_ids": ["F7", "F8"],
    "completion_reason": null
  }
}
```

若 provider gap 起源于 modern v2 `novelty_search` / `common_knowledge_evidence`，
`source_files` 必须指向 selected 原 v2 Screen，或指向完整验证的 selected Compare 且其
`d_result_file` 回指该 Screen。原 v2 Search attempt 的 `input_files` 必须包含 current
selected Feature；原 query 的 `basis_feature_ids` 必须属于 route target，并由后续 v4
闭合证据覆盖。所有 v2 兄弟 Screen 和 required Fetch/Compare queues 均须 selected 并闭合，
历史 artifact 不改写。

`confidence` 只允许 `high` / `medium` / `low`。`reason_codes` 使用以下短值：`algorithm_or_mathematical_mechanism`、`scientific_measurement_or_relation`、`device_structure_or_relationship`、`manufacturing_or_process`、`engineering_control_or_integration`、`mixed_or_uncertain_default`。

route 启动后写 `status: "running"`；每个 patent/paper gap round 必须记录对应 `gap_route_id`，
contract-6 的来源进度使用 `not_started` / `running` / `completed` / `failed` / `blocked` /
`not_needed`，并额外包含 `web`。`remaining_feature_ids` 由协调者在已完成 Fetch/Compare
后维护，只表示当前冻结 `target_feature_ids` 的明确剩余子集；缺失时保持原目标，不从
Search/Screen 泛推已覆盖。

若优先来源完整覆盖，route 写 `status: "completed"`、
`completion_reason: "covered_by_preferred_source"`，后备来源和 web 写 `not_needed`，
并将剩余集合清空。若优先来源无候选、失败、达上限，或 Fetch/Compare 后仍未确认目标
缺口，必须启动后备来源。两来源受控结束后，若 `remaining_feature_ids` 非空，按
[web-search-fallback.md](web-search-fallback.md) 启动一次最后 WebSearch；不能以
`completion_reason: "both_sources_terminated"` 跳过它。若第二来源已覆盖全部目标，
可写 `completion_reason: "both_sources_terminated"`、`web: "not_needed"`、
`remaining_feature_ids: []`。WebSearch 终止后 route 才能写
`completion_reason: "all_sources_terminated"`；用户明确跳过时才可写
`user_instruction_skip_search`。

现有预算不因 route 数量膨胀：全案专利 gap 最多 2 轮、论文 gap 最多 2 轮；协调者优先合并同来源 route。任一来源失败只终止该来源，不得阻止切换后备来源。每个 novelty goal 或 gap route 最多一个 WebSearch round；WebSearch 的 typed failure 也必须进入 route 终态并在报告中披露。所有 route 及其已启动候选的 Fetch/Compare 完成前不得启动 `judge`。

### 当前 modern EPO v2 novelty/common round（Search/Screen v2）

新建 `novelty_search` / `common_knowledge_evidence` 的 marker-2 round 使用直接 EPO 与
`epo_candidate_policy: "screen_batches_320_v1"`。Search 只负责从 selected claim-only
Feature 和本轮反馈形成 semantic handoff，并把每次真实 `mcp__epo__search_patents`
调用的 `evidence_schema_version: 3` raw 写入当前 attempt 的 `evidence/`；Search 不写
`workflow_state.json`、official `result.json`、attempt/round counters，也不自行重试或执行
assembler。semantic handoff 只包含 query purpose、basis feature IDs、term groups、CQL
和可选 `start_position` 等语义字段；`query_id`、accepted/total、hash、raw path、窗口
计数、provider 状态和候选列表均由 assembler 从已登记 raw 派生。

Search 返回 raw 路径和 semantic handoff 后，coordinator 必须先核对当前 running attempt
并逐一登记实际 raw `artifact_files`，在同一次 expected-revision state transaction 中
写入由 raw 推导的 `provider_calls_used`、`completed_substantive_rounds`，以及真实的
`EPO_EMPTY_ARGUMENT_EOF` runtime failure（如有）。local-invalid/no-upstream 诊断不创建
伪造 EPO raw，也不增加 provider 次数。随后 coordinator 依次运行：

派发时必须使用 `prepare_agent_dispatch.py` 返回的完整 envelope；任务消息和后续 assembler
调用都要原样携带该 attempt 登记的绝对 `semantic_handoff_file`、Feature/task-info 指针及
反馈文件列表。coordinator 不得只传 attempt/output/input 三个旧字段，也不得按约定文件名
自行重拼路径。

```sh
python3 scripts/assemble_search_v2_result.py --mode draft \
  --task "{workspace_root}" --task-key "{task_key}" --attempt-id "{attempt_id}" \
  --plan "{absolute_semantic_handoff}" \
  --output "{absolute_attempt_dir}/result.preflight.json"
python3 scripts/validate_workflow_contract.py --task "{workspace_root}" \
  --search-attempt-draft "{absolute_attempt_dir}/result.preflight.json"
python3 scripts/assemble_search_v2_result.py --mode publish \
  --task "{workspace_root}" --task-key "{task_key}" --attempt-id "{attempt_id}" \
  --output "{absolute_attempt_dir}/result.preflight.json"
```

该 helper 只接受同一 running/unselected attempt、selected Feature/task_info、authoritative
round marker 和 state 已登记的当前 raw；它机械生成 v2 `search_queries`、`epo_results`、
`api_calls.epo_search`、runtime receipt 和候选身份，并在既有 Search publisher 的锁内
以 no-clobber 安装 official `result.json`。publish 后 coordinator 才运行整体 validator，
登记 official bytes 的真实 SHA、完成 attempt/task 状态和 selected pointer。已有身份匹配
且通过校验的 completed result 直接复用其 immutable bytes，不重新调用 EPO 或重新组装。
无 marker 的历史 v2 仍按其原有只读合同读取，不迁移、不回填。

### 当前直接 EPO gap round（Search/Screen v4）

当前 contract-5 的 patent `gap_search` 使用直接 EPO v4。协调者只能在 `workflow_state.json` 中登记并选择 `retrieval_contract_version: 4` 的 round：`current_patent_gap_round_id` 必须指向唯一 `round_NNN` entry，entry 的 `source` 为 `patent`、`search_goal` 为 `gap_search`，并反向绑定本轮 selected `search_task_key` / 有序 `screen_task_keys`（旧策略保留单数指针）。Search 只提供当前 attempt 的工具生成 EPO raw evidence 和独立 semantic handoff；协调者完成 ledger 原子事务后执行 `scripts/assemble_search_v4_draft.py` 及其专用 preflight/publish 门，Search 不执行这些机械命令。selected Search 必须由上述 assembler 从 semantic handoff 和当前 attempt 的 EPO raw evidence 生成；selected Screen 必须使用 `.codex/result-templates/screen-v4-epo.json`。v2/v3 结果仍可读取，但不能冒充当前 v4 round。

v4 的 Search 只调用 EPO `search_patents`，每个窗口的 `output_file` 是当前 Search attempt `evidence/` 下的独立路径，单次最多 160，整轮最多 320 个去重公开号、6 次实际 provider range 请求。调用前为 `max_results>100` 预留两次请求，剩一次时传 `max_results<=100`。semantic handoff 以 `cql` 和可选 `start_position`（默认 1）选择对应 raw；assembler 从真实 `SearchOutput` 绑定 query ID、cutoff、路径、结果 rank、总数、读取位置及计数。新策略不要求额外 raw 文件哈希，公开号是候选身份和去重依据；历史哈希合同仍兼容读取。每条窗口的 `truncated` 由 `total_results > retrieved_through` 派生，整轮同 CQL 连续已读范围合并后再判断剩余未读结果。第二段失败保留首段及 `continuation_error`，合法 0 条为 completed/zero-result，typed failure 自身不贡献候选。 若后续工具调用因空参数/invalid-JSON 返回 `EPO_EMPTY_ARGUMENT_EOF`，协调者在 assembler 前把该真实失败登记到 running attempt 的 `failure`，保留 `preserved_valid_evidence: true` 和实际 `provider_calls_used`；assembler 生成本地 runtime receipt，已有 accepted raw 对应 `partial/accepted`，不虚增未发出的 EPO 请求。至少一个 accepted query 时，assembler 才将本轮 `business_round_completed` / `substantive_round_completed` 设为 true；全部 failure/zero-result 时为 false。

v4 Search 顶层不写 `patsnap_queries`、`patsnap_calls`、`enrichment_manifest` 或 `fallback_reason`。有 accepted query 才能将该业务轮计入 substantive round；无 accepted 的 EPO failure/zero-result attempt 保留 checkpoint 后由协调者按 route 规则决定是否重试或切换来源，不能伪造 fallback。

Screen v4 的候选由 `scripts/prepare_screen_batch.py` 从 selected Search 的 accepted raw 顺序提取、按公开号稳定去重并分割。Search 的 draft/publish/selection 不依赖尚未确定的 Screen 批数；协调者在 Search selected 后运行 `--task {workspace_root} --round-id {round_id} --plan`，按输出登记有序 `screen_task_keys` 和各 attempt，再逐批运行 `--task {workspace_root} --task-key {screen_task_key} --attempt-id {attempt_id}`，将返回的完整 `input_files` 同步登记到对应 attempt 与精确 running marker 后并行启动：保留 Feature/task-info/previous Compare，并必须包含 selected Search 的 `search_result_file`（`c_result_file`）及本批 `candidate_input_file`，不能因只读 Search 的紧凑元数据而省略该输入指针。每批最多 80，整轮最多四批，最后一批处理余数；每个 Screen 的候选摘要只读取本批输入，另用脚本提取 selected Search 的身份、目标、查询来源及 diagnostics，并读取指定 Feature/task info/previous Compare；不得把整轮 raw 或其他批次摘要载入上下文。候选 `candidate_key` 逐字复用 EPO raw ID，本批输入保留 raw 的 `publication_date` 及存在时的不可用状态；空摘要或 provider no record 进入 `unassessed`/unavailable exclusion，不能省略。所有批次合起来必须恰好覆盖候选并集。每批独立保留结果与 Fetch/Compare 的 `d_result_file`，协调者只汇总精简判断/队列，不再阅读全文摘要，不新增汇总 Screen agent。Screen 不调用摘要工具；`coverage_observations`、`re_search_needed` 和 canonical summary 由 Search diagnostics 与本批实际分区推导。兄弟批次未全部 selected 时不得关闭轮次；各批按原 Fetch/Compare 屏障完成后形成 `a_confirmation`。

v4 Search 的草稿必须由上述 assembler 生成，并由 EPO Search 合同规定的、当前实现已核验的专用校验/发布门完成；本节不指定未经核验的 `prepare_agent_result.py --init/--publish` 命令。发布门必须继续绑定同一 `workspace_root`、`task_key`、`attempt_id` 和 `result.preflight.json`，并在正式 `result.json` 可被选择前完成 state/attempt 身份、raw evidence、round marker 和输出哈希校验。

### M3 PatSnap canonical boundary（历史只读兼容）

本节保留历史 PatSnap v3/P002 和历史 EPO fallback 的证据契约；PatSnap 已停用，不能作为当前 v4 的前置调用或 fallback 条件。

gap route 的专利 Search v3 只有一个 canonical schema：`input_feature` 冻结 Feature 的 `task_key`、attempt `attempt_id`、`result_file` 和单次读取 SHA-256；`gap_route_id`、真实 `prior_art_cutoff_date`、`patsnap_queries` 和有序 `patsnap_calls` 必须绑定当前 workflow round。历史 completed Search v3 按自身冻结 Feature pointer 校验，只有当前 selected Search 额外核对当前 selected Feature pointer。

`patsnap_queries` 的 query scope 必须包含 route、`zh`/`en`、严格 purpose 和排序去重的目标 Feature IDs；term groups 逐值来自 Feature v3，expression source 区分中文、native English、machine translation。每个 P002 evidence 必须是 Go 已验证的 TACD query，`role=materialize` 必须对应 `request.probe=false`、同 query 最后 accepted probe 的 query/hash/cutoff，并使用独立 receipt、bytes 和 inode。

`patsnap_calls` 数组位置就是唯一调用顺序；所有中文 calls 完成后才能有英文 calls。accepted、total、cap、query hash、provider success 和 cutoff 均从一次读取的真实 P002 evidence bytes 推导，不在 Search result 重复保存。无 accepted 只允许真实双语无 accepted 或真实 HTTP/transport/provider error fallback；有 accepted 的同轮不写 EPO search fallback。历史/非 selected M3 gap 保持只读兼容；当前 selected contract-5 gap 的 accepted PatSnap 按 M4 顺序完成 publication-number handoff、EPO `get_patent_abstracts` 内部分批 ≤100、v2 enriched log 后使用 Screen v3，EPO fallback 为 EPO-only v3；novelty/common knowledge 继续 EPO-only 旧功能链。

### Provider 位置缺口的后续解除

直接 EPO v4 的历史 `unavailable_positions` 和 Screen `coverage_gap_exists=true` 保持原样；案件级状态不对历史布尔值作永久 OR。同 route 的权威 round 闭合、所有 Screen selected、全部 need_fulltext 与已启动 optional Fetch/Compare 完成后，受控 `covered_by_preferred_source` 路由可凭有效证据解除 provider 位置缺口：同路由已闭合轮次的 selected 全文 Compare 的 full/equivalent 覆盖受影响 query 的全部 `basis_feature_ids`，或后续同路由完整 accepted Search/clean Screen 覆盖这些目标。若 origin 是 modern v2 novelty/common，仍须先通过 source_files、Feature 输入、route target 和兄弟/queue 校验。必须显式设置 `remaining_feature_ids=[]`。失败、截断、未选中或未完成输入，以及单独修改状态标记，都不能解除；检索完成依据 读取 validated raw/observations/queues，不以 advisory `coverage_complete` 标签单独解除；其他独立 coverage 障碍继续保留。Judge draft/publish 与 selected workspace 使用相同当前缺口判断，不改写历史 attempt。

已完成的 route 独立保留解除效力，当前 pointer 切到另一 route 不会使旧缺口复燃。相同公开号再次进入必要全文队列时，可以复用同 route 已核验的 selected Fetch/Compare，保留其原始 `d_result_file`，无需重复全文比对。这里仅解除 direct EPO v4 的 provider 位置缺口；其他来源的缺口和 route 终止理由继续执行原有合同。
