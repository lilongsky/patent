# Paper Branch

论文 novelty 分支是否先执行由 `workflow_state.search_source_priority` 决定，不由 `feature.paper_search_recommended` 直接启停。论文 gap 分支则由当前 `gap_source_routes[gap_route_id]` 决定：route 的 `preferred="paper"` 时论文先行，`fallback="paper"` 时该 route 的专利来源受控终止后仍有缺口才启动论文。false 只推荐整体/novelty 专利优先，绝不表示禁用论文或决定 gap 顺序。

论文分支不复用 `search/screen`；逻辑轮次登记在 state 的 `paper_rounds`，物理输出统一写入各自 `attempt_dir`。

## 元数据筛选循环

`paper -> pscreen -> 协调者判断是否下一轮 paper`

- `paper` 调 AMiner，输出任务指定的 `output_file` 和 attempt-specific enriched candidate log。
- 协调者启动 `paper` 前必须先在 `paper_rounds`、`tasks` 和 `running_tasks` 登记该轮 attempt；相同 `task_key + attempt_id` 不得重复启动。
- `paper` 使用 Bash `mkdir -p` 创建任务指定的 `log_dir`，结果 JSON 仍用 Write 写入；恢复规则统一遵守 `attempt-recovery.md`。
- 精确特征检索优先使用 AMiner 嵌套主题组：内层同义词 OR、外层必要概念 AND；自然语言 `query` 与 `topic_*` 不得在同一次调用混用。
- 明确指定期刊/会议与年份时，`paper` 可先用免费 venue search 解析 `venue_id`，再用 `venue_ids + year` 检索；不得猜测 venue ID。
- 第二轮起可对 `pscreen` / `compare` 已确认高度相关的种子论文做向后引用扩展，每轮最多 2 个种子；不得把 citation chain 设为默认或批量展开。
- 搜索结果缺摘要时，`paper` 可用免费 `/api/paper/info` 补 `abstract_slice`。
- `paper` 必须在结果中记录各 AMiner API 调用次数和估算费用；引用关系为付费调用，venue search 与 paper info 为免费调用。
- `paper` 无法调用 AMiner MCP 时，协调者不得兜底调用 AMiner；该论文轮标记 `failed_mcp_unavailable` 并停止。
- `pscreen` 不调用 AMiner，只读 enriched log 做摘要筛选。
- 元数据筛选循环只消耗搜索和元数据，不启动 Anna、`fetch` 或 `compare`。

## Gap 触发

`search_gap_exists=true` 且当前 route 的 `preferred="paper"` 时，协调者必须先创建 `paper_search_goal: "gap_search"` 的论文轮；`fallback="paper"` 时，则在该 route 的专利 gap 完成、失败、达到上限或受控终止后仍有缺口时创建。任务消息和 `paper_rounds` 记录必须包含 `gap_route_id`，并传入该 route 冻结的 `base_docs`、`target_features`、`previous_a_result_files`、`known_paper_ids` 和 `known_dois`。G result 的 `target_features` 必须与 route 冻结集合完全相等；pscreen 必须用同一冻结集合核对 G result，不得信任扩大后的集合。G/H result 必须原样回显同一 `gap_route_id`；缺失或不一致的 attempt 不得 selected。不得以 `confirmed_partial=false`、`paper_search_recommended=false` 或整体 `search_source_priority` 跳过。

## 全文确认循环

`paper -> pscreen -> fetch -> compare -> paper_a_confirmation -> 下一轮 paper`

- `pscreen.need_fulltext` 中 DOI 存在的论文可以登记 `paper_doc_task`；中文无 DOI 论文只要具有 `language: "zh"`、AMiner `paper_id`、中文原始标题、year，以及 authors / venue 至少一项，也必须登记，不得因 DOI 缺失提前淘汰。
- 每篇论文一个 `fetch` attempt。DOI 存在时，`fetch` 只能按 DOI 调 Anna，不得用标题、作者或关键词搜索 Anna。中文无 DOI 时不得调用 Anna，应按精确中文标题加作者/期刊/年份联网检索权威公开全文；未找到时写 `no_doi_fulltext_not_found`，一次调用不得包含论文列表。
- 自动下载或联网获取成功不等于全文成功；必须生成任务指定的不可变 F attempt，并通过标题及来源元数据身份校验后才能生成同一 attempt 的正式全文 artifact。
- 论文逻辑证据 ID 固定为 `doc_id: "NPL:{external_doc_id}"`；物理路径由协调者分配，禁止把冒号拼入目录或文件名。
- `compare` 只接收 `status: success` 且 `identity_check.status: passed` 的论文，参数包含 `doc_type: scholar_paper`、`doc_id`、`external_doc_id`、`source_round_id`、selected `h_result_file`、selected `f_result_file` 和新 attempt 的 `output_file`。
- 只有 `compare` 全文确认仍有明确缺口且能指导下一轮论文检索，才创建下一轮 `paper`。
- 不设计 `pscreen -> fetch -> compare` 的局部循环；`pscreen` 不能反复直接调 `fetch` / `compare`。

## 人工全文断点

单篇 `fetch` 失败时不得立即打断用户。协调者先完成其余可自动获取论文的 `fetch -> compare` 和仍有新增价值的后续论文检索轮次；自动路径完成或受控终止后，再同时检查：

1. 论文来自 `pscreen.need_fulltext`，自动获取结果为 `failed` / `partial` / `skipped` 或论文身份校验未通过（包括中文无 DOI 联网获取失败），且未记录 `user_declined_manual_fulltext`；
2. 不存在 running 的 `paper` / `pscreen` / 论文 `fetch` / 论文 `compare` 任务，所有成功全文均已完成 `compare`；
3. 综合所有 `compare` 结果仍有未覆盖或仅部分确认的必要特征；
4. 失败论文对应的 `high_relevance.matched_features` 与上述缺口特征至少有一个交集。

四项全部满足时，设置 `barriers.manual_fulltext.status: "blocked"`，`phase` 可显示 `awaiting_manual_fulltext`，并停止进入 `judge` 或生成报告。barrier 只保存 `external_doc_id`、人工文件 SHA-256（如有）及相关 selected `h_result`、失败 F attempt、selected compare 文件指针；标题、DOI和特征详情按指针读取，不复制进 state。

协调者一次性向用户列出待补论文的标题、DOI（无则明确写“无 DOI”）、自动获取失败原因和仍待确认的特征，并提示两种恢复选择：提供该论文 PDF/Markdown 的本地路径，或明确放弃该论文。不得由协调者自行按标题搜索或替代 `fetch` 获取全文。

- 用户提供文件：协调者只校验路径可读、计算 SHA-256 并登记 `paper_doc_task.manual_fulltext_path`；随后分配新的 manual fetch attempt，只重跑该篇 `fetch`。协调者不得自行 OCR、身份校验或写 F 结果。身份通过后选择该 F attempt，只补跑该篇新的 compare attempt，再重新计算 barrier。每个新 SHA-256 允许一次恢复尝试，不计入 Anna 自动获取重试；同一 SHA-256 不得重复启动。
- 用户明确放弃：只在 state 把该篇 `f_status` 写为 `abandoned` 并记录 `reason: "user_declined_manual_fulltext"`；不得覆盖历史 F attempt。重新计算 barrier；没有其他待补论文时将 barrier 写为 `resolved`，报告必须披露相应证据缺口。
- manual attempt 失败时保留原文件和失败结果，barrier 继续 blocked；用户提供不同 SHA-256 时创建下一 attempt，不得复用或覆盖旧 attempt 路径。
- 若失败论文可能涉及的特征已被其他全文覆盖，或后续论文轮次仍有可执行方向，不设置人工断点。

## 终止

- `novelty_search` 论文轮最多 3 轮，`gap_search` 论文轮最多 2 轮。
- 连续 2 个完整论文轮没有新增可进入全文流程的候选（含符合条件的中文无 DOI 文献）、高相关候选或全文确认的新特征时，以 `stagnation` 终止。
- `pscreen` 放行论文均已 `fetch` / `compare` 完成或 abandoned，且不存在 blocked 的 `manual_fulltext` barrier。
- `compare` 确认论文全文无法继续补足缺口。
- 受控 `termination_reason`：`coverage_confirmed` / `no_relevant_candidates` / `stagnation` / `max_rounds` / `failed_mcp_unavailable` / `manual_fulltext_abandoned` / `tool_failure`。
- `pscreen.re_search_needed` 只是建议。第二轮起必须结合上一轮 `h_result`；若上一轮发生全文比对，还必须结合 `paper_a_confirmation`。协调者不得仅凭 `re_search_needed` 创建下一轮。
