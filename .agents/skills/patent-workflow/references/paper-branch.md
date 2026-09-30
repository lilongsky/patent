# Paper Branch

## v7 lifecycle boundary

The paper-search and screening methods below remain the business method for paper work. For the nine-role v7 root-review chain, the coordinator registers paper rounds and starts `paper` / `pscreen` through [Coordinator Actions v7](coordinator-actions-v7.md); use the returned role inputs and named dispatch pointers, including the per-round prior results and current Paper-to-PScreen binding. The v7 Paper dispatch supplies `log_dir`, `known_paper_ids`, `known_dois`, `prior_art_cutoff_date`, `paper_call_ledger_version: 1`, and `paper_call_capture_version: 1`. Register only the attempt-local ledger, capture, and evidence manifest through `record_paper_artifacts`. Close through `close_paper_round` only after selected Paper/PScreen coverage and selected Fetch+Compare for every `need_fulltext` item; match explicit PScreen identity fields to the registered candidate, and require the v7 Fetch source hash to bind to that round's selected PScreen result. A coordinator-mode `failed_mcp_unavailable` result can be terminalized only through the separately validated `end_local_execution` path described in the action reference.

Any legacy `--ops-json`, direct state transaction, manually fixed round count, or request for separate user permission before changing a default applies only to the legacy workflow path described by that instruction. In v7, the coordinator may adjust a default round/retry/source-order policy with a recorded reason; explicit user budgets, forbidden sources, stop instructions, provider limits, and evidence validators remain binding. Do not use legacy helpers to create or close a v7 Paper round.

V7 Paper rounds support only `novelty_search` and `gap_search`;
`open_round` rejects Paper `common_knowledge_evidence` before writing state.
For a Paper execution that actually failed or was cancelled before producing
an official result, terminalize that exact execution, then use
`close_paper_round` with `source_status: "failed"` and the exact terminal
receipt defined in Coordinator Actions v7. This closes the ordinary or gap
source without inventing Paper/PScreen output, selecting a failure, refunding
unknown calls, or changing the terminal attempt. An active gap source advances
with its unresolved targets and earlier coverage witnesses intact. Official
`failed_mcp_unavailable` output still uses its validated zero-call ledger and
capture terminalization path. A later Paper round may omit a nonexistent
previous H only after a prior no-output failed/abandoned round is closed and
has no selected Paper/PScreen result or active work; existing selected history
continues to bind the next round.

A later validated `failed_mcp_unavailable` result may update the loop pointer
after that earlier source is terminal and has no live Paper/PScreen execution.
Its earlier round, immutable attempt evidence, and unknown call reservation
remain intact. A completed Paper selection cannot be reopened under a terminal
source round; register a new Paper round. PScreen re-review remains available
through its independent checked selection-reopen path.

In v7 a coordinator executing a Paper or Fetch task uses the delegated role's method, tool capability actually present in its runtime, exact dispatch inputs, result schema, and acceptance gate. The legacy restrictions below against coordinator-side AMiner fallback, OCR, identity verification, or writing an F result apply to the legacy coordinator workflow; they do not remove the coordinator's authorized role takeover. A coordinator must still use the registered v7 attempt and may not fetch, normalize, or publish evidence outside that role route.

The state field names, hand-written attempt registration, and legacy `paper_doc_task` / `NPL:` chain below describe contract-6 execution. A v7 paper candidate proceeds through the returned Paper/PScreen dispatch and registered `candidate_document` Fetch route; paper identity can be resolved through bibliographic metadata, and DOI is not a universal v7 prerequisite. Do not copy legacy state updates into a v7 case.

论文 novelty 分支是否先执行由 `workflow_state.search_source_priority` 决定，不由 `feature.paper_search_recommended` 直接启停。论文 gap 分支则由当前 `gap_source_routes[gap_route_id]` 决定：route 的 `preferred="paper"` 时论文先行，`fallback="paper"` 时该 route 的专利来源受控终止后仍有缺口才启动论文。当前 v3 Feature 不输出 `paper_search_recommended`；整体来源顺序由 coordinator 按 `workflow-state.md` 的用户指示及 claim-only 来源信号解析。旧结果的 false 仅保留为历史建议，绝不表示禁用论文或决定 gap 顺序。

论文分支不复用 `search/screen`；逻辑轮次登记在 state 的 `paper_rounds`，物理输出统一写入各自 `attempt_dir`。

## 元数据筛选循环

`paper -> pscreen -> 协调者判断是否下一轮 paper`

- `paper` 调 AMiner，输出任务指定的 `output_file` 和 attempt-specific enriched candidate log。
- 协调者必须在启动新的 Paper attempt 前，于该 state attempt 登记 `paper_call_ledger_version: 1`；该 marker 才启用逐调用 AMiner ledger。每次 MCP 调用（包括 no-data、error 和重复 query）都必须有独立有序 raw call record，使用本地 `local_call_id`，旧的已完成 attempt 无该 marker 时保持历史可读兼容。若 AMiner 在第一次调用前不可用并以 `failed_mcp_unavailable` 终止，可登记空 ledger、空 `logs.raw` 和全零 `api_calls`；其他现代终态仍需至少一条记录。该 ledger 不能证明遗漏的原生调用，完整性仍由独立 runtime transcript 对账。
- 协调者启动 `paper` 前必须先在 `paper_rounds`、`tasks` 和 `running_tasks` 登记该轮 attempt；相同 `task_key + attempt_id` 不得重复启动。
- `paper` 通过 shell/exec_command 执行 `mkdir -p` 创建任务指定的 `log_dir`，结果 JSON 仍写入任务指定路径；恢复规则统一遵守 `attempt-recovery.md`。
- 搜索结果缺摘要时，`paper` 可用免费 `/api/paper/info` 补 `abstract_slice`。
- Legacy v6: `paper` 无法调用 AMiner MCP 时，协调者不得兜底调用 AMiner；该论文轮标记 `failed_mcp_unavailable` 并停止。In v7, if the coordinator takes over the Paper role, it follows that role's actual available tools and the v7 dispatch.
- `pscreen` 不调用 AMiner，只读 enriched log 做摘要筛选。
- 元数据筛选循环只消耗搜索和元数据，不启动 Anna、`fetch` 或 `compare`。

AMiner 检索词合同：`search_papers_pro` 的每次查询围绕一个稳定术语或短概念；不要把 2--5 个彼此独立的概念直接拼成一个空格字符串，因为官方没有定义其短语、AND 或 OR 语义，且实测拼接查询可能返回 no data。多个概念需要同时命中时，优先用 QA `search_papers` 的 nested `topic_high`（内层 OR、组间 AND）；若 PRO 查询失败或过窄，可转为带关系描述的 QA query，或分别检索稳定短语后按 `paper_id`、DOI、标题去重合并。该调整只改变检索线索，不改变 Feature 或法律覆盖结论。

## Gap 触发

`search_work_pending=true` 且当前 route 的 `preferred="paper"` 时，协调者必须先创建 `paper_search_goal: "gap_search"` 的论文轮；旧 `search_gap_exists=true` 仅兼容读取。`fallback="paper"` 时，则在该 route 的专利 gap 完成、失败、达到上限或受控终止后仍有检索方向时创建。任务消息和 `paper_rounds` 记录必须包含 `gap_route_id`，并传入该 route 冻结的 `base_docs`、`target_features`、`previous_a_result_files`、`known_paper_ids` 和 `known_dois`。不得以 `confirmed_partial=false`、`paper_search_recommended=false` 或整体 `search_source_priority` 跳过。

在 contract-6 路由中，论文来源必须先按本分支合同到达终态，才能进入 contract-6 的最后 WebSearch；WebSearch
不得替代 `paper -> pscreen -> fetch -> compare`，也不得绕过被阻断的
`manual_fulltext` barrier。论文和专利来源都终止后，若协调者维护的 gap
`remaining_feature_ids` 仍非空，才按 [web-search-fallback.md](web-search-fallback.md)
为该 route 登记独立的 web progress/round。论文的 DOI identity chain 保持不变；网页
候选仍须走 exact URL Fetch 和 Compare。

## Legacy contract-6 full-text confirmation loop

`paper -> pscreen -> fetch -> compare -> paper_a_confirmation -> 下一轮 paper`

- 只有 `pscreen.need_fulltext` 中 DOI 存在的论文，才能登记 `paper_doc_task`。
- 每篇论文一个 `fetch` attempt。Legacy contract 6 的 `paper_doc_task` 只能按 DOI 调 Anna，不得用标题、作者或关键词搜索 Anna；一次调用不得包含论文列表。v7 的 registered `candidate_document` Fetch follows its own identity and source contract and does not require a DOI when metadata or an exact publication URL resolves the paper.
- Anna 下载成功不等于全文成功；必须生成任务指定的不可变 F attempt，并通过论文身份校验后才能生成同一 attempt 的正式全文 artifact。
- 论文逻辑证据 ID 固定为 `doc_id: "NPL:{external_doc_id}"`；物理路径由协调者分配，禁止把冒号拼入目录或文件名。
- `compare` 只接收 `status: success` 且 `identity_check.status: passed` 的论文，参数包含 `doc_type: scholar_paper`、`doc_id`、`external_doc_id`、`source_round_id`、selected `h_result_file`、selected `f_result_file` 和新 attempt 的 `output_file`。
- 任一论文的 F attempt 校验并选中后立即启动该篇 `compare`，不得等待同轮其余 `fetch`；其余 `fetch` 与已就绪的 `compare` 可交错并发。
- 只有 `compare` 全文确认仍有明确缺口且能指导下一轮论文检索，才创建下一轮 `paper`。
- 不设计 `pscreen -> fetch -> compare` 的局部循环；`pscreen` 不能反复直接调 `fetch` / `compare`。

## Legacy contract-6 manual-fulltext barrier

单篇 `fetch` 失败时不得立即打断用户。协调者先完成其余可自动获取论文的 `fetch -> compare` 和仍有新增价值的后续论文检索轮次；自动路径完成或受控终止后，再同时检查：

1. 论文来自 `pscreen.need_fulltext`，自动获取结果为 `failed` / `partial` 或论文身份校验未通过，且未记录 `user_declined_manual_fulltext`；
2. 不存在 running 的 `paper` / `pscreen` / 论文 `fetch` / 论文 `compare` 任务，所有成功全文均已完成 `compare`；
3. 综合所有 `compare` 结果仍有未覆盖或仅部分确认的必要特征；
4. 失败论文对应的 `high_relevance.matched_features` 与上述缺口特征至少有一个交集。

四项全部满足时，设置 `barriers.manual_fulltext.status: "blocked"`，`phase` 可显示 `awaiting_manual_fulltext`，并停止进入 `judge` 或生成报告。barrier 只保存 `external_doc_id`、人工文件 SHA-256（如有）及相关 selected `h_result`、失败 F attempt、selected compare 文件指针；标题、DOI和特征详情按指针读取，不复制进 state。

协调者一次性向用户列出待补论文的标题、DOI、自动获取失败原因和仍待确认的特征，并提示两种恢复选择：提供该论文 PDF/Markdown/TXT 的本地路径，或明确放弃该论文。收到路径后先调用 `scripts/prepare_manual_input.py --kind paper_fulltext` 复制为 case-relative 不可变输入；不得把原绝对路径交给 agent，也不得由协调者自行按标题搜索或替代 `fetch` 获取全文。

- 用户提供文件：协调者运行 staging helper，并只登记其返回的 `input_file` / `sha256` 为 `paper_doc_task.manual_fulltext_path` / `manual_fulltext_sha256`；随后分配新的 manual fetch attempt，只重跑该篇 `fetch`。协调者不得自行 OCR、身份校验或写 F 结果。身份通过后选择该 F attempt，只补跑该篇新的 compare attempt，再重新计算 barrier。每个新 SHA-256 允许一次恢复尝试，不计入 Anna 自动获取重试；同一 SHA-256 不得重复启动。
- 用户明确放弃：只在 state 把该篇 `f_status` 写为 `abandoned` 并记录 `reason: "user_declined_manual_fulltext"`；不得覆盖历史 F attempt。重新计算 barrier；没有其他待补论文时将 barrier 写为 `resolved`，报告必须披露相应证据缺口。
- manual attempt 失败时保留原文件和失败结果，barrier 继续 blocked；用户提供不同 SHA-256 时创建下一 attempt，不得复用或覆盖旧 attempt 路径。
- 若失败论文可能涉及的特征已被其他全文覆盖，或后续论文轮次仍有可执行方向，不设置人工断点。

## 终止

- `novelty_search` 论文轮最多 3 轮，`gap_search` 论文轮最多 2 轮。
- 连续 2 个完整论文轮没有新增 DOI 候选、高相关候选或全文确认的新特征时，以 `stagnation` 终止。
- `pscreen` 放行论文均已 `fetch` / `compare` 完成或 abandoned，且不存在 blocked 的 `manual_fulltext` barrier。
- `compare` 确认论文全文无法继续补足缺口。
- 受控 `termination_reason`：`coverage_confirmed` / `no_relevant_candidates` / `stagnation` / `max_rounds` / `failed_mcp_unavailable` / `manual_fulltext_abandoned` / `tool_failure`。
- `pscreen.re_search_needed` 只是建议。第二轮起必须结合上一轮 `h_result`；若上一轮发生全文比对，还必须结合 `paper_a_confirmation`。协调者不得仅凭 `re_search_needed` 创建下一轮。
