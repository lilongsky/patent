# Workflow State and Legacy Compatibility

## Current v7 state operations

New cases use `schema_version: 3` and top-level `contract_version: 7`. All v7 state actions, attempt registration, acceptance, selection, and completion checks go through [Coordinator Actions v7](coordinator-actions-v7.md). This reference's detailed `workflow_state.json` fields, `--ops-json` examples, and helper sequences below describe earlier state contracts and are retained for read-only compatibility and migration review; do not apply them to v7 state. Existing v6 state is inspected through its recorded contract before any explicit migration, and active attempts must be resolved before migration. Old attempt bytes and version markers are preserved.

# Legacy Workflow State Contract (contract 6 and earlier)

`workflow_state.json` 是小型任务账本，只保存阶段、轮次、整体检索来源优先级、按实际缺口形成的 `gap_source_routes`、contract 6 的独立 `web_search_loops` / `web_search_rounds`、`coverage_gap_exists`、`search_work_pending`（旧 `search_gap_exists` 仍可读）、selected attempt 文件指针、独立的 `review_support_documents`、`fetch` / `compare` 状态、running tasks、重试计数、barrier、外部输入指纹和终止原因。

Contract-6 WebSearch candidates may add history trigger metadata to the new
Fetch attempt registration: the exact candidate URL remains in
`web_search_binding`, `high_relevance` and target feature IDs remain Search /
coordinator inputs, and a verified early page claim is a Fetch fact. The
history receipt pointer is recorded only after the sole MCP call and immutable
artifact checks succeed. A selected historical body is then carried by the
Fetch result/fulltext pointer into Compare and Judge; a missing archive body
does not erase the current-page fallback permission created by a verified
early claim. Legacy attempts may omit all history fields and remain readable.

新流程必须声明 `validation_contract: {"schema_revision": "...", "build": "..."}`；同一 `contract_version` 不得静默换解释。state、round，以及真正消耗检索轮的 search/paper/screen/pscreen attempt 必须记录 `provider_calls_used`、`attempts_used`、`completed_substantive_rounds`，其中 substantive retrieval attempt 的 schema/格式失败只可记 0 业务轮。

禁止复制全文、摘要、完整检索式列表、`coverage_observations`、特征矩阵、长 reasoning 或最终报告摘要。需要业务细节时读取 state 指向的结果文件。

`screen_batches_320_v1` 的 round 使用有序 `screen_task_keys` 保存批次任务指针。下一轮 Search 的任务消息用 `previous_d_result_files` 传递上一轮每个 selected Screen 的 output pointer，并把这些路径逐个登记在新 Search attempt 的 `input_files`；不得只选一个批次或把反馈正文复制进 state。历史单 `screen_task_key` 可转为单元素数组，合法无候选且未启动 Screen 时为空数组。原 `previous_a_result_files` / `previous_a_confirmation` 的全文确认屏障保持不变。

整轮最多 2 篇的探索性全文选择由 coordinator 收齐 Screen 后从 `optional_fulltext` 中作出。选中的文献使用既有 Fetch/Compare task 和来源 `d_result_file` 留痕并计入本轮等待范围；不改写 selected Screen 的队列，不新增合并 Screen 结果。未选中的 optional 候选仍是未处理线索。

## 写入协议

1. 启动新的 agent invocation 前，协调者按 `attempt-recovery.md` 分配 `task_key` / `attempt_id` / `attempt_dir` / `output_file`，先登记任务并写为 `running`。需要该结果才能推进时，等待完成或显式记录失败/中断，不能仅因后台任务已启动就结束当前流程；可恢复的 `interrupted` attempt 由专用恢复交易沿同一 attempt 重新置为 `running`，恢复 marker 后向原生现有会话发送继续指令，不新启动第二个 agent。
2. agent 结果文件和 artifact 生成且通过该 agent 的最小字段校验后，再写为 `completed` 并设置 `selected_attempt`。
3. 结果缺失、非 `report` JSON 无效或必填字段缺失、或 `report.md` 不是有效纯 Markdown 时写为 `failed`，按重试上限重试或 `abandoned`；已确认 runtime 终止但由 checkpoint 指示可恢复的 attempt 先保留为 `interrupted` 并按 `attempt-recovery.md` 恢复，报告恢复细节同样遵守该文档。
4. 首次创建用受控写入写同目录临时文件后原子替换。已有 state 的每次状态转换必须一次调用 `python3 scripts/update_workflow_state.py --state ... --expected-revision ... --ops-json ...`，在同一受限 `add` / `replace` / `remove` patch 数组中包含全部业务字段；helper 在逐级安全打开并固定的 state 父目录 fd 上持有 `fcntl.flock`，覆盖读取、旧 `revision` 校验、patch、临时写入和原子替换全过程，并自动递增 `revision`。禁止用编辑操作或全量覆盖更新已有 state。中断恢复只允许 checkpoint 指示的专用 `--resume-interrupted`，用原 `task_key`、`attempt_id`、`runtime_task_id`、`runtime_generation` 和 `expected_revision` 原子恢复 marker；不得用普通 patch 伪造。**回案 Reply V1 的 stage task status、selected pointer 和终局 round status 是例外：generic CLI 明确拒绝它们，必须由 `validate_reply_candidate.py --apply --expected-revision ...` 在锁内重验并一次选择。**
5. 恢复时，state 与不可变 attempt 结果冲突时，以已存在且校验通过的结果文件为事实来源，并修复 state；不得原地修改 agent 结果。

`--ops-json` 使用 JSON Pointer，例如 `[{"op":"replace","path":"/tasks/search/status","value":"completed"},{"op":"remove","path":"/running_tasks/0"}]`；数组追加使用 `/-`。

## Agent JSON 预检文件与选择边界

root `feature`、`screen`、`compare`、`judge` 只能在协调者先以既有 checked helper/原子 state 流程登记的精确 `running` task、`attempt`、`running_tasks` marker、`input_files` 和 runtime pair 中运行；root 不使用 Reply stage 的外部 verify。其 `prepare_agent_result.py --init` 负责等价精确验证这些登记，并在 `workspace_root/{attempt_dir}` 缺失时安全创建且只允许创建登记路径。新分批 Screen 的目录由 coordinator 在启动前调用 `prepare_screen_batch.py` 按登记路径创建并生成候选输入，Screen 启动后的 `--init` 复用该目录；分批 helper 不写 state 或 runtime 绑定，`--plan` 不创建目录。回案重审的 `reply-feature`、`reply-compare`、`reply-judge` 仍由 `start_reply_stage_attempt.py` 创建 `attempt_dir`；其 `--verify` 只属于 Reply stage，`prepare_agent_result.py --init` 必须在同一 task/session、`task_key` 和 `attempt_id` 内部复用 `verify_attempt`，不得由 agent 手工 `mkdir`：

```sh
python3 scripts/prepare_agent_result.py --task "{workspace_root}" --task-key "{task_key}" --attempt-id "{attempt_id}" --init
```

root 与 Reply agent 只能编辑 helper 返回/固定的同一 attempt-local `result.preflight.json`，完整替换 `__REQUIRED__` 等占位值，不得另造 schema 或直接写 official `output_file`，再以同一 task/session、同一 task key 和同一 attempt 运行：

```sh
python3 scripts/prepare_agent_result.py --task "{workspace_root}" --task-key "{task_key}" --attempt-id "{attempt_id}" --publish
```

只有 `status=published` 才成功；正式 `output_file` 只有 publish 成功后才出现，且其 bytes 等于通过校验的 draft。agent 不调用旧业务 validator，也不手工 `mv`/`cp` `result.json`。`result.preflight.state.json` 是 helper 的可变 bookkeeping 文件，不是 state 账本、证据或结果；prepare helper 不创建 task/attempt 记录、不绑定 runtime、不写 `selected_attempt`、状态、running marker、selected reply pointer 或 round status。

两份 preflight 文件永远不得登记到 `input_files`/`artifact_files`，不计算为 selected result，不进入 `evidence_manifest`、snapshot 或任何下游选择，也不得扫描它们选结果；这些仍由既有 coordinator/state/candidate gate 链负责。

`repair_required` 必须在同一 task/session + 同一 attempt 中按 `code`/`pointer` 修复同一 draft 后重试；相同 SHA 不耗额度，不得用新 attempt 绕过限制。首次无效发布只记 baseline SHA、不计修复；之后最多 3 个内容变化且此前未见 SHA，重复 SHA 不计；第 3 个新 SHA 仍无效即 `repair_exhausted`。`repair_exhausted`/`fatal` 立即停止/上报，不能计为 agent invocation retry。root 正式 output 发布后，协调者仍先登记真实 SHA 再完成/selected；reply 正式 output 发布后仍先登记真实 SHA，再执行 `validate_reply_candidate.py --apply` 选择 reply。

## Schema 3 必备区域

- `schema_version`, `contract_version`, `revision`, `task_id`, `phase`
- `next_round_seq`, `next_batch_seq`, `prior_art_cutoff_date`（目标 Fetch selected 后派生）
- `external_inputs.prior_art_literature`
- `target_patent`
- `search_source_priority`, `gap_source_routes`, `coverage_gap_exists`, `search_work_pending`, `search_gap_exists`（兼容别名）, `search_gap_source_files`
- `search_loops.novelty_search/gap_search/common_knowledge_evidence`
- `paper_search_loops`
- contract 6 additionally requires `web_search_loops.novelty_search` and `web_search_rounds`; each contract-6 gap route also requires `source_progress.web`
- `rounds`, `paper_rounds`, `documents`, `review_support_documents`, `tasks`, `running_tasks`, `barriers`

`phase` 只用于人类概览，不能作为调度依据。真实状态由来源 loops、web rounds、`rounds`、`documents`、`running_tasks` 和 `barriers` 联合判断。

## 最小初始值

顶层用户消息可以只给目标公开号和材料来源。协调者先将案件根确定为当前 checkout 的 `workspace/<目标公开号>`；外部附件/参考报告路径不参与根目录选择，即使源目录也名为 `workspace/<公开号>`。普通 CN A 案件运行 `python3 scripts/start_workflow_case.py --publication-number "{publication_number}" --resolve-only` 获取绝对根；只有明确指定的案件目录或既有续接上下文才附加 `--workspace-root`，入口拒绝当前 checkout 的 `workspace` 直属目录之外的路径。此解析不创建或重置 state；续接必须保持既有根并走恢复入口，不得重新选目录。

新案直接输入遵循 exact-path 规则：用户消息中的公开号只建立
`user_publication_id` 在线 Fetch；只有用户明确给出的文件路径才可作为本地
输入。不得列出报告或 PDF 父目录、递归 `fulltexts/`、glob 兄弟文件、按
mtime 选文件，或从文件名推断/替换公开号和 kind code（例如 `A`/`B`）。
用户给出的 support 路径只建立 `review_support_document`；它和同目录的其他
文件无关。若 ID 与文件没有明确配对，保留 ID 路由并忽略该文件。

普通 CN A 新案且已解析的 `workspace_root` 为空、其父目录为当前 checkout 已存在的 `workspace`、无对应历史归档时，运行 `python3 scripts/start_workflow_case.py --workspace-root "{workspace_root}" --publication-number "{publication_number}"`。helper 独占创建初始 state，不登记 attempt、不启动模型；已有 state 或归档必须转恢复入口。初始化成功后才通过 `prepare_manual_input.py` 复制外部材料，保留源文件并登记返回的 case-relative `input_file` / `sha256`；不能先将材料放进空案件根、移走源材料以满足初始化，也不能经仓库根中转。源目录的其他旧文件不属于本案恢复状态。其他国别和回案流程不使用此限定入口，但沿用相同的根与来源区分。首次目标 Fetch 尚未 selected 时省略 `prior_art_cutoff_date`，目标成功后由 `build_task_info.py` 派生；不得写入会与派生日期冲突的空值。

- selected 目标 Fetch 的 result/fulltext pointer 落盘后，协调者必须运行 `python3 scripts/build_task_info.py --workspace-root "{workspace_root}"`。该 helper 从 selected 目标全文原子写入 `task_info.json`；`task_info.json.claims` 必须是非空完整权利要求数组，每项含 `claim_number/type/category/text`，摘要不得代替 claims。helper 或随后 `python3 scripts/validate_workflow_contract.py --task "{workspace_root}"` 失败时不得启动 Feature。普通 selected Feature 必须为 `retrieval_contract_version: 3`、`feature_scope: "claim_only"`，且逐项 `claim_quote` 已通过 task_info claims 锚定校验，才能启动新的检索和审查链；既有 v2 Feature 不改写，但恢复检索前必须新建 v3 attempt。
- 所有日期字段统一为 `YYYYMMDD` 或 `null`。
- `target_patent` 使用 `status`、`selected_f_attempt`、selected `result_file`、selected `fulltext_file`，不得另造 `f_status` / `f_result_file` 同义字段。
- `external_inputs.prior_art_literature` 初始为 `{ "status": "absent" }`。
- `search_source_priority` 初始为 `{ "status": "pending", "preferred": null, "fallback": null, "basis": null }`；selected `feature` 校验通过后，优先遵守用户明确指定的来源顺序；否则由协调者仅依据 claim-only 特征按 `patent-rounds.md` 的来源信号判断：算法内部机理、数学模型、实验测量或科学关系优先 paper，装置结构、制造工艺、工程控制链或产品应用流程优先 patent。混合或低置信度时保留已有已解析顺序；没有既有顺序则按工程默认 patent/paper，并在 `basis` 中如实记录默认依据。写 `status: "resolved"`，`basis` 归属于 user/coordinator，不要求当前 v3 Feature 输出已禁止的 `paper_search_recommended`；该字段只兼容解释历史建议，不能关闭来源。它控制 novelty search，并作为低置信 gap 路由的默认顺序；未 resolved 前不得启动检索。
- 新 profile 的 `contract_version` 为 `6`，`gap_source_routes` 初始为 `{}`。每当 selected screen/pscreen/compare 形成一组实际 `target_feature_ids`，协调者按 `patent-rounds.md` 追加一个路由；contract 6 路由的 `source_progress` 必须同时含 `paper`、`patent`、`web`，旧 contract 5 路由只按历史合同读取。已 resolved 的旧路由不得覆盖。路由只保存特征 ID、selected 依据指针、短 reason code、来源顺序和来源进度，不复制特征文本、矩阵或长 reasoning；网页来源的详细状态见 [web-search-fallback.md](web-search-fallback.md)。
- 新 profile 初始写 `coverage_gap_exists=false`、`search_work_pending=false`，并将 `search_gap_source_files` 初始化为 `[]`；旧 `search_gap_exists` 仅在迁移旧 state 时兼容读取，不作为新流程写入指令。每次选择新的 screen/pscreen/compare attempt 后重新计算；只保存支持判断的 selected 结果文件指针，不复制特征列表。
- `search_loops.novelty_search/gap_search/common_knowledge_evidence` 均显式存在，初始 `status: "not_started"`。
- `paper_search_loops.novelty_search/gap_search` 均显式存在，初始 `status: "not_started"`。
- contract 6 的 `web_search_loops.novelty_search` 显式初始为 `status: "not_started"`、`round_id: null`、`provider_status: null`、`provider_error: null`、`outcome: null`、`termination_reason: null`；`web_search_rounds` 初始为 `{}`。Novelty loop 与每个 gap route 的 web progress 独立记录。
- `rounds`、`paper_rounds`、`documents`、`review_support_documents`、`tasks` 为 `{}`，`running_tasks` 为 `[]`。

论文自动获取路径耗尽且仍需用户提供全文时，`phase` 可写 `awaiting_manual_fulltext`；真实暂停条件为 `barriers.manual_fulltext.status == "blocked"`，恢复后写 `resolved`。该 barrier 只保存待处理 `external_doc_id`、人工文件 SHA-256（如有）和结果文件指针，不复制标题、DOI、特征矩阵或长说明。

## 状态和重试

- search loop: `not_started` / `running` / `completed` / `not_needed` / `blocked`
- contract 6 WebSearch loop/route progress additionally uses `failed`; typed `provider_failure`、`transport_failure`、`service_failure` must remain distinguishable from successful `zero_results`，具体 result/receipt 枚举见 [web-search-fallback.md](web-search-fallback.md)。
- round: `registered -> c_running -> c_completed -> d_running -> d_completed -> f_running -> f_completed -> a_running -> a_confirmed -> completed`
- round 的 `f_running` / `a_running` 是汇总状态，不构成整批屏障；单篇调度以 `documents[doc_id].f_status` / `a_status` 和 selected attempt 为准，允许其他文献仍在 fetch 时启动已就绪文献的 compare。
- 异常状态：`failed` / `interrupted` / `abandoned`
- 预启动 attempt 在后续合法 attempt 已 selected 后，可在用户授权的专用事务中记为 `superseded`；这只表示无 runtime、无结果的历史登记已被取代，不是文献判断、Compare 结论或成功结果。
- document `f_status`: `not_started` / `running` / `success` / `partial` / `failed` / `awaiting_manual` / `abandoned`
- document `a_status`: `not_started` / `running` / `completed` / `failed` / `abandoned`
- `search`、`screen`、`fetch`、`compare` 各最多 2 次自动尝试；仍失败则 abandoned。用户明确授权 `retry_limit + attempt_copy + manual_accept` 时，复制出的下一个人工验收 attempt 不计入且不受该自动上限阻挡。
- `abandoned` 必须有 `reason`，不得无限恢复重试。

自动尝试和用户授权恢复分开计数：`automatic_attempts_used` 受重试上限约束；用户按 `attempt-recovery.md` 明确授权的 `user_authorized_override` attempt 不受该次数限制，可在原 checkpoint 继续且不要求归档旧 run。人工文件仍以 SHA-256 为键，每个新 SHA-256 只允许一个 manual attempt，不增加自动尝试计数。没有用户授权时不得把普通自动重试伪装成 override。

## Task 和 attempt 记录

新鲜 Fetch attempt 由 `scripts/start_fetch_attempt.py` 以
`--state`、`--expected-revision`、`--attempt-id` 和 `--mode` 受检登记，并
返回完整 dispatch envelope；协调者必须原样传给 agent。`target_patent`
使用 `--publication-number`（明确配对本地目标 PDF 时再传
`--local-pdf-path`）。`comparative_docs` 使用 `--doc-id`、
`--input-origin`，本地 PDF 再传 `--local-pdf-path`，Search/Screen 候选才
传其登记的 `--batch-id`/`--d-result-file`/round fields。`review_support_document`
使用 `--support-doc-id`、`--title`、`--source-path`、`--source-sha256`。
helper 返回的 `task_id`、模式身份、attempt/output/input/artifact 指针和
模式专属字段不可由协调者重拼。既有或恢复 attempt 才使用
`prepare_agent_dispatch.py` 只读预检；任何 helper 都不得扫描旧文件，显式
artifact 路径必须在当前 attempt 内且不能与 input/result 重叠。

`tasks[task_key]` 至少包含。以下使用单篇专利 fetch 示例；论文/NPL 必须改用 `attempt-recovery.md` 表中独立的 NPL 命名空间：

```json
{
  "agent": "fetch",
  "status": "running",
  "attempts": [
    {
      "attempt_id": "attempt_001",
      "status": "running",
      "input_origin": "screen_selected",
      "attempt_dir": "attempts/fetch_{doc_id}/attempt_001",
      "output_file": "attempts/fetch_{doc_id}/attempt_001/result.json",
      "runtime_task_id": "<agent invocation/session id>",
      "runtime_generation": 1,
      "result_sha256": "<sha256>",
      "input_files": ["attempts/screen_1/attempt_001/result.json"],
      "artifact_files": []
    }
  ],
  "selected_attempt": null
}
```

新登记的对比专利 `fetch_{doc_id}` attempt（包括 CN/EP/US/WO，排除 `fetch_NPL_...`）必须把 `input_origin` 固定为 `screen_selected`、`user_publication_id` 或 `user_local_pdf`，登记后不得增加、删除或改写；仅旧 attempt 可继续双缺失。`screen_selected` 的 `d_result_file`、`user_local_pdf` 结果中唯一 `local_pdf.source_copy_path` 都必须在该 state attempt 的 `input_files` 恰好出现一次。论文 `manual_fulltext_ocr` 的唯一 `manual_fulltext.source_copy_path` 及 task-relative `manual_inputs/external_document/...` 的外部文献 `source_path` 同样必须恰好登记一次。

## 审查辅助材料

`review_support_documents` 与 prior-art `documents` 完全分离。键为协调器分配的安全 `support_doc_id`；值只保存分类、标题和 selected Fetch pointer：`classification: "review_support"`、`task_key`、`selected_attempt`、`result_file` / `result_sha256`、`fulltext_file` / `fulltext_sha256`。对应 task 固定为 `fetch_support_{support_doc_id}`，mode 固定为 `review_support_document`，不得出现 `doc_id`、`external_doc_id` 或 `NPL:`。

每份用户文件先用 `scripts/prepare_manual_input.py --kind review_support_document` 导入；staged `source_path` 必须在 Fetch attempt 的 `input_files` 恰好出现一次。成功且 selected 后，由协调者按每份材料的用途和当前阶段决定哪些后续 specialist attempt 接收；消费者集合不是固定角色列表，可以为空、单个或多个。每个被选 attempt 将该 Markdown `fulltext_file` 登记到自己的 `input_files`，任务消息另传带 `support_doc_id`、`title`、`path`、`sha256` 的 `review_support_files`；未被选择的 attempt 不登记。它只在接收者职责内提供上下文，永远不计入检索覆盖、prior-art cutoff、D1/D2、Compare 或公知常识证据。若用途改变，保留本记录并按真实类别新建另一个 Fetch attempt。

`running_tasks` 只是当前 running attempt 的索引，每项必须包含 `task_key`、`agent`、`attempt_id`、`attempt_dir`、`output_file`、`input_files` 和 `status`。调用agent invocation 后，协调者必须把其返回的精确任务/会话标识立即用下列专用命令同时绑定到 task attempt 与 running marker：

```sh
python3 scripts/update_workflow_state.py \
  --state "{workspace_root}/workflow_state.json" \
  --expected-revision <revision> \
  --bind-runtime \
  --task-key "{task_key}" \
  --attempt-id "{attempt_id}" \
  --runtime-task-id "{native_task_or_session_id}"
```

本机 Codex agent invocation 对外只可靠提供任务/会话 ID；`runtime_generation` 是协调器记录的本地绑定代数，不得声称来自原生返回。helper 省略 `--runtime-generation` 时仅可为尚未出现过的新 native `runtime_task_id` 记录 `1`；显式 generation 也必须为 `1`。同一 `runtime_task_id` 不得绑定到第二个 attempt，纠错或重试必须启动新的 native ID/session 和新的 attempt。两处 `runtime_task_id` / `runtime_generation` 必须成对存在并完全一致；该 pair 是 immutable attempt identity，终态后也不得删除或改写。同一 attempt 的重复绑定请求只能原样重读。历史 state 中既有的 generation>1 或已复用 ID 保持有效，仅可按不可变历史读取和更新；不得以新绑定方式延续。旧记录可同时缺失两字段，但不得据此直接重启；恢复时先查运行时账本。只有结果和 artifact 通过校验后才能从 `running_tasks` 移除，attempt 历史绑定永久保留。

绑定 runtime 的 attempt 因确认终止而进入 `interrupted` 时，受检终止 helper 会把被移除的完整 `running_tasks` marker 原样暂存为该 attempt 的 `recovery_marker`，`recovery_checkpoint.py` 在 `checkpoint.interrupted_attempts` 中指示可恢复项及动作。恢复同一 attempt 必须使用原 `runtime_task_id` 与 `runtime_generation` 调用 `update_workflow_state.py --resume-interrupted`；helper 在锁内重新核对 attempt、runtime、路径和可选 preflight tracking，原子恢复 `interrupted -> running` marker 后移除该暂存字段。恢复 marker 后，协调器必须通过原生现有会话发送继续/续接消息，让原 session 继续执行，不得仅恢复 state 后等待或 spawn 新 agent。恢复只重新打开业务校验入口：已有 official output 交给原 validator/candidate gate，draft、repair counter、已见 SHA 和 artifact 继续由原 helper 管理；helper 不直接完成或 selected attempt。不存在统一 preflight tracking 的 Fetch/Search 仍可按同一 runtime tuple 续接。真实 `failed` 或已有 selected pointer 的 attempt 不走 resume；若旧 state 没有 `recovery_marker`，先复用已保存的 marker 或受检旧记录（包括经核对的 tracking `init_snapshot.running_marker`），必要时才按 canonical 字段兼容重建；无法真实续接原 session 时保留文件并明确登记后续新 attempt，不得伪造 runtime。上下文 compact、模型切换或会话重开本身不 terminalize。

原生 runtime 已确认终止但 Fetch 已正常返回失败时，`target_patent` / `comparative_docs` 的现有失败 `result.json` 也可按受检窄路径收尾。协调者必须先从同一 state/checkpoint 读取 `revision`、task/attempt、`runtime_task_id`、`runtime_generation` 和 output 指针，并确认 task 未选中、attempt 仍为 bound running、result 的 `status=failed`、`file_path=null`、`char_count=null`、身份字段与 state 一致，且现有 Fetch validator 没有 hard error；不能把 agent 的取消文字当作 runtime 已终止。确认后原样执行：

```sh
python3 scripts/update_workflow_state.py \
  --state "{workspace_root}/workflow_state.json" \
  --expected-revision <revision> \
  --terminalize-runtime \
  --task-key "{task_key}" \
  --attempt-id "{attempt_id}" \
  --runtime-task-id "{runtime_task_id}" \
  --runtime-generation <runtime_generation> \
  --terminal-status failed \
  --allow-existing-invalid-output
```

该 helper 在 state lock 内再次验证 Fetch result、task/attempt 身份和真实输出字节；通过后首次登记实际 `result_sha256`（若尚未登记），将 task/attempt 置为 `failed`、保存完整 `recovery_marker` 并移除精确 running marker，保持 `selected_attempt=null`，不改写或删除 result、不 retry、不改变 provider/attempt 计数。`success`、`partial`、`unverified`、selected、runtime tuple 或已登记 SHA 不匹配时必须拒绝；没有现有 output 时使用不带该 flag 的普通终止入口。

`documents[doc_id]` 对全文和比对分别保存 `f_attempts` / `selected_f_attempt`、`a_attempts` / `selected_a_attempt` 及其结果文件指针。下游不得根据固定文件名或 mtime 推断当前结果。

`report` 是 judge selected 后唯一的案件级 attempt。新 profile 下，协调者以 `task_key: "report"` 登记 report attempt；report agent 的 attempt-local `output_file: "<attempt_dir>/report.md"` 与同目录 `report.json`/evidence manifest 先通过 validator，再将 Markdown 和 manifest 原子发布为根 `report.md` 与根 `report.json`，并登记 `delivery_file: "report.md"`。旧 profile 的根 Markdown 例外仅为兼容读取，不得用于新流程。协调者必须传入精确 selected 指针和 compact 检索/失败论文摘要；成功后选择该案件级 attempt。不得为 report 创建 packet 或快照；generic state writer 仅在真实选择 root `feature`/`compare`/`judge` attempt 时，在锁内完成身份、SHA 和安全读取校验后绑定 `.reply-snapshots/<sha256>.json`，非 apply 或校验失败不得物化。

普通新 contract 6 案件根交付完成后，运行只读 `python3 scripts/verify_case_completion.py --task "{workspace_root}" --json`；`valid: true` 才表示 selected 全链、全部必要工作及根报告一致性通过。`phase` 仍仅为概览，不得替代这个验收或用于消除其诊断。

## 旧合同迁移

无 state 时按现有文件推断一次并创建 schema 3 / contract 6，并按本文件初始化 web loop/round 区域。迁移旧 state 时重建 round/doc/task 状态，不复制业务详情，不移动、不拆分、不覆盖历史结果文件。

已有 `schema_version: 3` 仍必须执行一次语义兼容检查。contract 4/5 的已完成、已跳过或仅供历史读取案件继续按其记录读取，不得仅因本次升级被重开或批量改写；只有案件恢复后确实要启动新的检索工作（包括新的 WebSearch round）时，才升级为 contract 6，初始化 web loop/round 区域，并为当前缺口把每个 route 的 `source_progress.web` 补入同一原子交易。没有新的检索工作时不得为历史案件补造 web round。缺失或小于 4 时仍先完成原 contract 4 迁移：

- 重新读取 C/D/A 文件计算 novelty coverage，不直接继承旧终止结论。
- `sufficient_evidence_collected` 和 `coverage_assessment_complete` 不得映射为 completed；只有满足 `patent-rounds.md` 的条件时，改写为对应受控 `termination_reason`。否则将 novelty loop 恢复为 `running`；无法自动判定时写 `status: "blocked"`、`reason: "revalidation_required"`，不得伪造终止原因。
- 旧 `gh_rounds_used` / `ghfa_rounds_used` 只作为历史计数输入，统一重建为语义化 `metadata_rounds_used` / `fulltext_rounds_used`。
- 旧 `task_info.json` 缺少初始化合同字段时，从目标 `f_result.json` 和目标正文补齐可核验字段；日期仍无法确认时保留 `null`，设置 `barriers.prior_art_cutoff.status: "blocked"`，不得猜测或启动 `search`。
- 记录 `migration_from_contract`、`migration_at`，递增 `revision`；不得修改历史 agent 结果文件。
- 固定路径旧结果逐个执行完整 agent schema 校验；通过者登记为 `attempt_legacy_001` 并设置 selected pointer，未通过者只登记 failed legacy attempt，创建新 attempt，不得补写旧文件。
- 从 selected feature 或用户明确指示解析 `search_source_priority`；无法解析时写 `status: "blocked"`、`reason: "source_priority_revalidation_required"`。
- 从 selected screen/pscreen/compare 结果分别重算 `coverage_gap_exists`、`search_work_pending` 和 `search_gap_source_files`。compare 单篇未披露是新颖性事实，不是检索覆盖失败；不得用 `confirmed_partial=false` 推导 coverage gap。
- contract 4/5 案件升级到 contract 6 时，不得为已经终止或用户明确跳过的历史 gap loop 伪造路由；只为下一次实际要调度的检索创建新路由。contract 6 新 route 的 `source_progress` 必须含 `paper`、`patent`、`web`，而旧 route 在未迁移前保持两来源历史形状。`remaining_feature_ids` 只能由协调者在已完成 Fetch/Compare 后写成冻结 `target_feature_ids` 的明确子集；缺失时保持原目标集合，不能从 Search/Screen 推断覆盖。

## 中断恢复入口

每次恢复先执行 `attempt-recovery.md` 的 running task 对账，并读取 `recovery_checkpoint.py` 返回的 `interrupted_attempts` 动作指示，再使用下表决定业务继续点。可恢复项未按原 runtime tuple resume 前不得启动任何新 agent 或 `judge`；上下文 compact 或会话重开本身不 terminalize。

已有非空 `workspace_root` 默认恢复当前 run。恢复入口不得调用 `scripts/restart_task.py`、移动或删除案件目录，或自动初始化另一轮；整案重开只能由用户在本项目外完成归档和初始化。不得在同一 state 中增加 `restart_epoch`、重跑 target Fetch 或覆盖旧 `task_info.json` 来模拟新 run。

| 存在文件 | 继续点 |
| --- | --- |
| 无 `task_info.json` 或 `claims` 缺失/不完整 | 对 selected 目标 Fetch 运行 `scripts/build_task_info.py`，通过 task contract 后再继续 |
| 无 selected `feature` result | 启动 `feature` attempt |
| 有 selected `feature`、`search_source_priority.status != resolved` | 按本文件的用户指示优先及 claim-only 来源信号规则解析整体顺序，不等待 v3 Feature 的旧路由字段 |
| 优先来源为专利、无 selected `search` result | 启动专利 `search` attempt |
| 优先来源为论文、无 selected `paper` result | 启动论文 `paper` attempt |
| 有 selected `search`、无 selected `screen` result | 启动 `screen` attempt |
| 有 selected `paper`、无 selected `pscreen` result | 启动 `pscreen` attempt |
| `screen` 后文献无 selected F attempt | 只为该 doc 启动单篇 `fetch` attempt |
| 任一 doc 的 selected F 成功但 selected compare 缺失 | 立即只为该 doc 启动单篇 `compare` attempt，不等待其余 fetch |
| selected screen/pscreen/compare 显示仍有检索方向 | 写 `search_work_pending=true`，当前 direct EPO v4（历史 v3 同样）按 Search 明确提供且已验证的 `retrieval_target_feature_ids` 解析并登记 `gap_source_routes`；缺失或非法字段由当前契约失败，不得静默回退完整 route。再启动该路由的优先来源；unavailable/unassessed 提升为 `need_fulltext` 时保持 work pending，全文成功 compare 后可清除，失败/放弃才明确写 `coverage_gap_exists=true`；只有 accepted query 未覆盖该检索子集、ungrounded/narrowing 或最终 unavailable/provider 缺证才写 coverage gap。完整必要特征和 carrier 保留为法律 provenance，不作自动检索分母。当前 round marker `4` 必须闭合 selected Search/Screen v4；marker `3` 仅用于历史 v3 兼容。 |
| 路由优先来源 `gap_search` 无候选/失败/达上限后仍有目标缺口 | 对该 route 的相同 `target_features` 启动后备来源；不得写 `not_needed`。两类来源都终止后，若 coordinator 维护的 `remaining_feature_ids` 仍非空，按 [web-search-fallback.md](web-search-fallback.md) 启动一次 WebSearch；若为空则写 `web: "not_needed"` |
| contract 6 的 patent/paper novelty loop 或 gap route 两来源均终止且仍有实际目标 | 读取 [web-search-fallback.md](web-search-fallback.md)，完成 MiniMax capability gate，登记独立 web loop/round；首次 `accepted` 后转精确 Fetch，typed failure 以失败终止，不得当作 `zero_results` |
| 论文自动获取失败，其他论文轮次结束后仍有相关缺口 | 按 `paper-branch.md` 设置 `manual_fulltext` barrier，提示用户提供本地全文或明确放弃 |
| `manual_fulltext` barrier blocked 且用户提供本地文件 | 以文件 SHA-256 创建对应论文的新 manual fetch attempt；身份通过后只创建该篇新 compare attempt，再计算 barrier |
| `compare` 全部完成、`judge` 未开始 | 校验 `judge` 前 barrier，确认 patent/paper 及已启动 WebSearch 均已按受控终态结束，且所有 WebSearch 候选的精确 Fetch/Compare 已终止；再确认 novelty 已按受控 `termination_reason` 终止后启动 `judge` |
| `judge` 请求公知常识证据 | 执行证据检索轮次后重启 `judge` |
| selected `judge` 完成但缺报告 | 协调者登记唯一案件级 `report` attempt，在该 attempt 内准备 `report.json`/evidence manifest；先运行 `prepare_report_manifest.py --follow-up-context`，再运行通常 manifest 准备命令，启动 `report` 写入 attempt-local `report.md`，通过严格草稿校验和整体合同校验后原子发布根报告 |
| report attempt 或根交付已存在 | 保留并校验现有 selected report；不得询问重开或调用 `restart_task.py`。交付失败时按 `attempt-recovery.md` 保留旧字节并登记新的 report attempt |
