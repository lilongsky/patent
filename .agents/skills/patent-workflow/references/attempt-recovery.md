# Attempt Recovery Contract

## Contract 7 executor-aware recovery

For a contract-7 case, inspect the case with `coordinator_action.py inspect` first. Every v7 running marker must preserve the attempt's exact `contract_version: 7` and `executor` object. `task.agent` remains the business role; `executor.mode` records whether a specialist or the coordinator performed that role.

A specialist attempt needs its real native `runtime_task_id` and `runtime_generation`. A coordinator running locally may have only its unique `executor.execution_id`; that ID is an audit identity and must never be treated as a native runtime ID. An interrupted local-coordinator attempt has no native session to resume. Preserve its directory and outputs, then start a new v7 attempt with a fresh execution ID. Do not resume or bind a fabricated native runtime.

A coordinator attempt that was bound to a real native session retains that exact runtime tuple. Reuse the same attempt only when the original session is confirmed able to continue and the checked recovery checkpoint says the attempt is recoverable. A terminal, cancelled, or unavailable session requires a new attempt. Sequential business-role attempts in the same still-live coordinator session receive new attempt IDs and monotonically increasing `runtime_generation`; they are not a takeover of a still-running attempt. A takeover after termination uses a new attempt. Never change the coordinator alias to impersonate the delegated role.

The read-only `recovery_checkpoint.py` reports v7 executor identity and distinguishes a local coordinator execution from a real runtime binding. It does not reactivate attempts or select outputs. Follow the v7 state-action path in [Coordinator Actions v7](coordinator-actions-v7.md) for writes and acceptance.

A v7 specialist registration may remain `running` if native launch fails before creating an execution. First inspect the exact attempt and confirm from the native launch result and coordinator runtime ledger that no execution was created and no provider call started. An absent runtime ID alone is insufficient: if an execution exists but its ID was lost, reconcile and bind that real execution instead. Only after confirming both facts, use `intervene` with `kind: "end_prelaunch_execution"`, the exact `task_key`, `attempt_id`, `executor.execution_id` as `execution_id`, a non-empty `failure_code` and `reason`, and both `runtime_not_started: true` and `provider_calls_not_started: true`. Optional `evidence_path` and `evidence_sha256` must be supplied together; keep this coordinator-owned launch-error evidence outside the registered attempt directory so provider raw/log files cannot be exempted as launch evidence.

The checked transaction accepts only an unselected, running contract-7 root-review specialist and its exact marker. It rejects any native binding, official result or result hash, registered raw/artifacts, nonzero or unknown provider use/reservation, and acquisition evidence present in that exact attempt directory. Known mutable preflight drafts, a registered Search semantic handoff, hash-bound inputs, and empty registered acquisition directories are preserved; their presence does not itself establish a provider call. No sibling attempt or case is searched. The transaction leaves all files untouched, saves the original marker as `recovery_marker`, records a protected `prelaunch_failure` receipt and `failure_signature`, atomically sets task/attempt to `interrupted`, and removes that marker. It does not assert a native session ended or create a runtime ID. The assertions are the coordinator's observed launch facts; the helper verifies their consistency with stored state and files without querying the native service.

After this checked pre-launch interruption, start an explicit new attempt with a fresh execution ID. The ordinary same-input failure retry rule has a narrow exception for this revalidated receipt because the assigned business work never started; normal provider/runtime failures still require a changed plan. A later terminal attempt may change the task's status without changing this historical receipt. Revalidation still requires the old attempt's exact proof, an unselected task, and no current running attempt or marker. Never resume or reuse the interrupted attempt or invent a native binding. If provider evidence, a result, accounting changes, or changed preserved files appear on the pre-launch attempt later, the receipt no longer permits this exception; reconcile that evidence through its real execution and result path. Coordinator-local terminalization, already-bound native recovery, and Reply/proactive contract-6 paths retain their existing separate rules.

Final case acceptance keeps interrupted history unchanged. For contract 7, checked pre-launch history may be resolved by a later strictly validated successful selected attempt of the same business task, or by the same source task's explicit checked failure closure. A source closure must retain its exact close decision and latest terminal receipt; this also covers a checked local or native source cancellation. An earlier pre-launch registration may be resolved by a later failed attempt's closure only when the task, round, and attempt order agree and both proofs revalidate. The existing formal Paper `failed_mcp_unavailable` path closes its source automatically: a later exact latest failure of the same Paper task/round can resolve pure pre-launch history only after its official result, registered capture/ledger hashes, historical frozen inputs, local/native terminal signature, zero-call settlement, and failed source effects are revalidated. It creates no synthetic close decision and never counts as successful retrieval or coverage. A later terminal Paper round may replace the current loop pointer without changing the old automatic closure proof; current source loops and selected delivery retain their own strict gates. Completion rechecks original recovery identity, result/raw absence, accounting, preserved draft bytes, and historical frozen input hashes. Unresolved or unproven interruption, changed evidence, and current live work continue to block completion. This read-only historical check does not authorize retry or closure of a selected task, change old statuses, or waive any selected-result, delivery, obligation, or source gate.

## Legacy attempt recovery

Everything below this heading describes recorded contract-6 execution paths and the separately routed Reply/proactive contracts. Do not use its legacy state helpers, operations, fixed attempt steps, or native-runtime requirements for a v7 root-review action. For v7, use the executor-aware rules above and the `coordinator_action.py` interface in [Coordinator Actions v7](coordinator-actions-v7.md); do not rewrite old attempts as v7.

WebSearch 的合法失败结果也需要显式终态入口。协调者确认原 native runtime 已结束后，可对未选中的 bound running attempt 使用 `--terminalize-runtime --terminal-status failed --allow-existing-invalid-output`。该例外只接受既有 WebSearch validator 验证通过、与 task/attempt/round 和不可变 receipt 精确绑定的 `status=failed`、`outcome=service_failure`、无候选结果。helper 保留 result/receipt 字节、登记实际结果 SHA、保存原 running marker 并清除该 marker；不选择、不重试、不推断运行时状态，也不自动改变来源进度或调用计数。协调者随后通过受检事务登记 round 和来源终态。失败的本地 MCP 调用与 provider HTTP 请求分别计数；缺少 API key 而未发出请求时 provider 调用为零，绝不能记为零命中检索。

Web Fetch 的失败收束与证据接受分开处理。对于已确认 native runtime 结束、未选中的 bound running `external_document` / `web_search` Fetch，协调者先用 metadata-only 受检事务登记实际 `result.json` SHA 和真实 artifact 指针，再使用同一 `--terminalize-runtime --terminal-status failed --allow-existing-invalid-output` 入口。helper 核对精确 task/attempt、路径、runtime 和已登记 SHA：既有 Fetch validator 验证通过的 `status=failed` 可按真实失败收束；`status=unverified` / `partial` 只有在原 validator 重现 hard errors 时才能作为校验拒绝记为 failed，并保存机器生成的拒绝原因。成功结果、selected attempt 或身份/路径/SHA 不匹配不适用。原 result、receipt、全文字节及 recovery marker 均保留；这不是 manual accept，不产生 selected pointer，不重试或增加检索计数，也不把抓取失败、归档不完整或当前页面自报日期当作不存在现有技术或截止日前公开的证据。文献、来源和队列状态随后由协调者按实际失败情况单独收束。

新 profile 的 state、round 和 search/paper/screen/pscreen attempt 必须记录 `provider_calls_used`、`attempts_used`、`completed_substantive_rounds`；格式或 schema 失败只增加尝试计数，不增加业务轮。

每个新的 agent invocation 只创建并绑定一个不可变 attempt。唯一的恢复例外是 runtime 已确认终止、checkpoint 指示可恢复且 attempt 状态为 `interrupted`：协调者用原 runtime tuple 原子恢复同一 attempt；恢复 marker 后，若尚无正式 output，才通过原生现有会话发送继续/续接指令，让原 session 继续执行；已有正式 output 时直接交原 validator/candidate gate，不唤醒 agent；不新启动第二个 agent，也不创建替代 attempt。逻辑任务与物理执行分离：

若一个 attempt 仅完成了预登记、从未获得 native runtime、没有正式结果或 artifact，且同一 task 已由后续合法 attempt selected，协调者可在明确的用户授权下使用专用 `--supersede-prelaunch` 事务将其从 `interrupted` 收束为 `superseded`。该事务只允许记录 successor、原因和授权，保留原 attempt 字段、recovery marker 与文件字节；它不复制或生成结果，也不允许带 runtime 绑定、哈希、artifact 或正式输出的 attempt 进入该路径。普通 JSON Patch 不得模拟此状态转换。

- `task_key`：稳定逻辑任务 ID；单篇文献任务使用下表中的文件系统安全格式。
- `attempt_id`：同一 `task_key` 下递增的 `attempt_001`、`attempt_002`。
- `workspace_root`：当前案件的绝对案件根路径；只在 agent invocation 中传递，不写入 state。所有相对输入/输出指针必须相对此根解析，禁止相对进程 cwd 解析。
- `attempt_dir`：协调者分配的工作目录，固定为 `attempts/{task_key_fs}/{attempt_id}/`；agent 不得自行拼接 `task_key` 为路径。
- `output_file`：本 attempt 的唯一结果文件；除旧 profile 兼容记录外必须是位于 `attempt_dir` 的 JSON。新 profile 的 `report` 也必须写 attempt-local `report.md`，同目录保留 `report.json` 和 evidence manifest，校验通过后才原子发布根 `report.md`/`report.json`；根文件不是 attempt draft。
- 新 profile 的 `report` agent 直接用一次 Write 写入上述 attempt-local `report.md`，最终只返回 compact 路径/完成状态；协调者不得从通知正文搬运 Markdown，也不得让 agent 写根 delivery 或 `report.json`。
- `artifact_files`：本 attempt 产生的全文、检索日志或候选文件指针。

## Agent JSON 模板预检与发布

root `feature`、`screen`、`compare`、`judge` 由协调者先用既有 checked helper/原子 state 流程登记精确的 `running` task、`attempt`、`running_tasks` marker、`input_files` 和 runtime pair；root 不使用 Reply stage 的外部 verify。agent 在该登记完成后先运行：

```sh
python3 scripts/prepare_agent_result.py --task "{workspace_root}" --task-key "{task_key}" --attempt-id "{attempt_id}" --init
```

`--init` 依据 `.codex/result-templates/catalog.json` 的 authoritative selector 选出唯一模板，并对已登记 task/attempt 身份、唯一 running marker、`input_files` 和 runtime pair 做等价精确验证；若 root `attempt_dir` 尚不存在，只安全创建 `workspace_root/{attempt_dir}` 这一登记路径，不创建或替换 task/attempt、marker 或 runtime 绑定。agent 不手工 `mkdir`，也不得用路径猜测代替 helper 返回/固定的 draft。

回案重审的 `reply-feature`、`reply-compare`、`reply-judge` 仍由 `start_reply_stage_attempt.py` 创建其精确 `attempt_dir`；该 helper 的 `--verify` 只适用于 Reply stage。对这些 task，`prepare_agent_result.py --init` 必须在同一 task/session、`task_key` 和 `attempt_id` 内部复用 `verify_attempt`，不得把 Reply helper 泛化为 root 前置 helper、另造目录或由 agent 手工 `mkdir`。root 与 Reply agent 都只能编辑该 helper 返回/固定的同一 attempt-local `result.preflight.json`，必须完整替换 `__REQUIRED__` 等占位值，不得另造 schema、不得直接写 `output_file`，并随后用同一 `workspace_root`、`task_key`、`attempt_id` 运行：

```sh
python3 scripts/prepare_agent_result.py --task "{workspace_root}" --task-key "{task_key}" --attempt-id "{attempt_id}" --publish
```

只有返回 `status=published` 才算成功；正式 `output_file` 只能在 publish 成功后出现，且 bytes 必须等于通过校验的草稿。agent 不调用旧业务 validator，也不手工 `mv`/`cp`/覆盖 `result.json`。Compare 的 `python3 scripts/validate_workflow_contract.py --publish-compare-attempt-draft ...` 只作为旧 profile 兼容 CLI 保留，正常流程不得使用。

`result.preflight.json` 与 `result.preflight.state.json` 是 attempt-local 可变非证据文件：永远不得登记到 `input_files` 或 `artifact_files`，不能计算为 selected result，不能进入 `evidence_manifest`、snapshot、下游选择，也不得扫描它们选结果。root selection 仍由协调者在正式 output 发布后完成；reply selection/round status 仍由 `validate_reply_candidate.py --apply` 完成，prepare helper 不写这些字段。

预检返回 `repair_required` 时保持同一 task/session + 同一 attempt，按 `code`/`pointer` 修复同一个 `result.preflight.json` 后再 publish；相同 SHA 重试不耗修复额度，也不创建新 attempt。修复计数规则是：首次无效发布只记 baseline SHA、不计修复；之后最多 3 个内容变化且此前未见 SHA，重复 SHA 不计；第 3 个新 SHA 仍无效即 `repair_exhausted`。收到 `repair_exhausted` 或 `fatal` 立即停止并上报，不得新建 attempt 规避额度；只有 runtime 按现有对账规则终止时才进入中断恢复。

runtime 已按现有对账规则确认终止后，若正式输出已存在且属于 Screen 全文队列误指向本 attempt 的 `result.preflight.json`、Paper 返回 `failed_mcp_unavailable`，或 Fetch 已返回与本 task/attempt 精确绑定的 `web_history_service_failure`（`external_document`/`web_search` 且没有成功全文或归档回执），协调者可用 `update_workflow_state.py --terminalize-runtime --terminal-status failed --allow-existing-invalid-output`，同时传入精确 state、revision、task、attempt、runtime ID 和 generation。该命令也支持一个窄的 Report 失败草稿例外：只接受 `task_key=report`、`agent=report`、未选中的 bound running attempt；attempt 必须已经登记 `result_sha256`，实际 attempt-local `report.md` 字节必须匹配，且现有 `validate_report_markdown(..., strict=True)` 必须重现至少一个错误。若该 running Report attempt 尚无 hash，协调者可先用现有 `--ops-json` 只添加实际 `report.md` SHA；该前置事务不得改变 status、selected_attempt 或 running marker。终止命令只将未选中的 running attempt 记为 failed、保存完整 `recovery_marker` 并清除 running marker，保留输出原始字节；不接受成功结果，不执行 manual accept，也不改变重试额度。其余已有输出仍按正常结果校验和恢复流程处理。

Report 失败草稿不能通过 `--resume-interrupted` 或同一 session 继续验收。原生 resume 复用 runtime tuple 只证明执行连续性；若 resumed turn 继承 parent 的 `patent.coordinator` 等非 `patent.report` 模型别名，不能证明 Report 角色正确。旧 attempt 按上一段窄入口失败后，协调者保留旧 `report.md`/`report.json`，以旧 attempt 的 `report.json` 作为 `prepare_report_manifest.py --base-manifest` 的只读来源，创建下一个 attempt，使用 `patent.report` 原角色和新的 native runtime/session；新 draft 必须先通过同一个 `validate_report_markdown(..., strict=True)` API（包括“最终结论”和 `<!-- REPORT_END -->`）后，才可发布或选择。

若一个已中断的 `report` attempt 没有正式 `report.md`、没有登记 `result_sha256`，但协调者已经独立确认原生 runtime 已终止且无法安全保持 `patent.report` 角色，协调者可使用仅限 Report 的受检收束入口，而不先伪造 `running` 再终止：

```sh
python3 scripts/update_workflow_state.py \
  --state "{workspace_root}/workflow_state.json" \
  --expected-revision <revision> \
  --terminalize-interrupted-report \
  --task-key report \
  --attempt-id "{attempt_id}" \
  --runtime-task-id "{runtime_task_id}" \
  --runtime-generation <runtime_generation> \
  --report-role-failure-reason role_alias_unrecoverable
```

该入口只接受未选中的 `interrupted` Report task、精确原 runtime pair、完整且一致的 `recovery_marker`、无该 task 的 running marker、无正式输出和无登记结果 SHA。它原子地把 task/attempt 置为 `failed`，保留原 `recovery_marker`、`report.json` 和其他 artifact，并记录 `report_role_recovery_failure`。其中 `coordinator_assertion` 只是协调者提供的 runtime/角色判断记录；helper 不连接、不查询也不声称验证 native runtime。其他 task、已有输出、已有 hash 或 marker/tuple 不一致都必须拒绝；收束后才可用新 native runtime/session 和 `agent_type=report` 登记下一 attempt。

Paper 旧 ledger 的原生响应 provenance 缺陷使用独立的窄入口，不扩展上面的终态白名单：只有 native coordinator 可调用 `update_workflow_state.py --reject-paper-provenance`，并且必须显式传入同一 `state` revision、`task_key`、`attempt_id`、`runtime_task_id`、`runtime_generation`、预期 result SHA-256、绝对 native session JSONL 路径及其预期 SHA-256。入口只接受没有 `paper_call_capture_version` 的历史 `paper_call_ledger_version=1` Paper attempt；在锁内核对精确的 unselected running binding、completed result/ledger/raw 身份与哈希，然后只按该显式 session 的唯一 `session_meta.id`、`task_complete`、AMiner namespace/tool 顺序、canonical arguments hash 与 raw request 配对。至少一个完整可解析 provider JSON 必须和 raw record response 出现真实字段/值差异；缺 output、无法配对、审计叙述或只有截断输出都不能授权，唯一已配对的截断 call 可以被忽略而不阻断其他完整差异。

成功时该入口原子地将 task/attempt 置为 `failed`、保持 `selected_attempt=null`、把完整 running marker 保存为 `recovery_marker` 并移除精确 marker，同时在 attempt 内保存 `paper_provenance_rejection`（reason code、结果/native SHA、差异 call id/ordinal 与值哈希路径）。它保留原 result、ledger、raw 字节，不增加 provider/substantive 计数、不 retry、不选择或接受结果；旧 `--terminalize-runtime` 规则保持不变。

确认 runtime 终止且需要保留当前 attempt 时，终止 transaction 会把被移除的完整 running marker 原样写入 attempt 的 `recovery_marker`。`recovery_checkpoint.py` 返回的 `interrupted_attempts` 是后续动作指示；恢复入口对其中的 interrupted candidate 只依据 task/attempt 身份、原 runtime pair、受信路径和可选 tracking 判定。协调者必须用原 tuple 原子调用：

```sh
python3 scripts/update_workflow_state.py \
  --state "{workspace_root}/workflow_state.json" \
  --expected-revision <revision> \
  --resume-interrupted \
  --task-key "{task_key}" \
  --attempt-id "{attempt_id}" \
  --runtime-task-id "{runtime_task_id}" \
  --runtime-generation <runtime_generation>
```

该 helper 将 `interrupted` 恢复为 `running` 并恢复原 marker；不改变 attempt identity、draft、`repair_count`、已见 SHA、artifact 或其他 tracking。恢复 marker 后，若尚无正式 output，协调器必须通过原生现有会话发送继续/续接消息，让原 session 继续执行，不得仅恢复 state 后等待或 spawn 新 agent；已有正式 output 时直接交原 validator/candidate gate，不唤醒 agent。不存在 `result.preflight.state.json` 的 Search/Fetch/OCR attempt 也可继续，存在的 preflight draft 即使尚未完整或仍无效也保留给原 helper 修复。不能直接写 completed 或 selected，也不再调用新的 agent。真实 `failed` 或已有 selected pointer 的 attempt 不走 `--resume-interrupted`。上下文 compact、模型切换或会话重开本身不等于 runtime 终止，也不触发 terminalization。若没有 `recovery_marker`，先复用已保存的 marker 或受检旧记录（包括经核对的 tracking `init_snapshot.running_marker`），必要时才按 canonical 字段兼容重建；无法真实续接原 session 时保留原文件并创建明确的新 attempt，不能用新 runtime 冒充同 attempt 的恢复。

## 文献任务命名空间

对单篇对比文献的 `fetch` / `compare`，协调者必须区分逻辑任务 ID 和物理目录名。逻辑 `doc_id` 保留 `NPL:{external_doc_id}`；物理 `doc_id_fs` 使用确定性安全映射：普通字母数字/连字符 ID 原样保留，标准 `NPL:arXiv:YYYY.NNNNN` 把 `:` 和 `.` 映射为 `_`，其他含分隔符或下划线的 ID 使用 `~` 加原字符串 ASCII 大写十六进制编码。该分支避免冒号、点号和下划线导致的碰撞；例如 `NPL:arXiv:2211.04337` 映射为 `NPL_arXiv_2211_04337`。`attempt_dir` 使用 `task_key_fs`，不得把逻辑 ID 直接拼入路径：

| 文献类型 | `doc_id` | 逻辑 `task_key` | 物理 `task_key_fs` |
| --- | --- | --- | --- |
| 专利 fetch | `{doc_id}` | `fetch_{doc_id}` | `fetch_{doc_id_fs}` |
| 专利 compare | `{doc_id}` | `compare_{doc_id}` | `compare_{doc_id_fs}` |
| 非专利文献 fetch | `NPL:{external_doc_id}` | `fetch_NPL_{external_doc_id}` | `fetch_{doc_id_fs}` |
| 非专利文献 compare | `NPL:{external_doc_id}` | `compare_NPL_{external_doc_id}` | `compare_{doc_id_fs}` |
| 审查辅助材料 fetch | 不使用 `doc_id`；使用 `{support_doc_id}` | `fetch_support_{support_doc_id}` | `fetch_support_{support_doc_id}` |

`NPL` 只表示非专利文献。只要 `doc_type: "patent"` 或 `doc_id` 是专利公开号，`task_key`、`task_key_fs`、`attempt_dir`、`output_file` 和 artifact 路径都不得含 `NPL`。反之，非专利文献必须同时具有 `external_doc_id` 和 `NPL:{external_doc_id}` 逻辑 `doc_id`。

审查辅助材料不是“另一种非专利文献”：`support_doc_id` 只能匹配 `[a-z0-9][a-z0-9-]{0,63}`，物理目录固定为 `attempts/fetch_support_{support_doc_id}/{attempt_id}`，没有 Compare task，也不得进入 `documents`。用途改变时创建正确分类的新 attempt，不原地改写已完成 support attempt。

## 回案 V1 受限例外

`amendment-review:oa_NN`、`reply-review-precheck:oa_NN`、`reply-review:oa_NN`、`reply:oa_NN` 以及回案重审的 `reply-feature:oa_NN`、`reply-compare:oa_NN:<doc_id>`、`reply-judge:oa_NN` 也必须使用 `scripts/start_reply_stage_attempt.py`。重审 compare 启动、验证和中断时必须传 `--doc-id`。precheck 与 final 的 task agent 都是 `reply-review`，而重审 task 使用各自的 feature/compare/judge agent。该 helper 在调用 agent 前原子写入完整 `running_tasks` marker 与 state attempt、再独占创建精确 attempt 目录。agent 只可对 helper `--verify` 成功的精确目录写结果；失败恢复也只可用 helper `--interrupt`。不得手写 running marker、mkdir、删除 history 或把孤立目录追认为 attempt。

`claim_anchor.py` 成功生成 `attempts/amendment_review_oa_NN/attempt_NNN/claim_anchors.json` 后，必须用同一 `start_reply_stage_attempt.py` 的 `--bind-claim-anchor --expected-revision` 受检命令，在锁内一次同步 attempt 与 running marker；不得用通用 state patch 追加 anchor metadata。

`reply-judge:oa_NN` 启动还必须由同一 helper 将 selected `reply-review-precheck:oa_NN` 的精确 result path 登记为 judge attempt input；judge 输出和后续候选/最终校验必须再次核对该文件实际 SHA-256、`schema_version=2` 与完整 basis 集合。缺少或不一致时不得启动、选择或继续下游。

仅在已加载 `reply-office-action.md` 且 state 有对应 `reply_rounds.oa_NN_reply` 时，允许 `case-document:oa_NN:<role>` / `attempts/case_document_oa_NN_<role>/...`，以及实质修改后的 `reply-feature:oa_NN`、`reply-compare:oa_NN:<doc_id>`、`reply-judge:oa_NN` / 对应 `attempts/reply_<agent>_oa_NN.../`。这些 key 必须带 `reply_round_id`，只能消费轮次 task_info 和既有 selected D1/D2，绝不替代根任务或通用调度。`reply` attempt 的 `output_file` 必须位于 `attempts/reply_oa_NN/<attempt_id>/`；本轮固定 `reply_rounds/oa_NN_reply/` 文件名只是当前 selected 的 `delivery_file` 副本。旧 attempt/result 永远只指向自己的 attempt-local Markdown，不得指向会被后续 attempt 更新的根文件。

协调者必须在登记 `running_tasks` 前核对这组映射；任一字段不一致时报告 `DOCUMENT_NAMESPACE_MISMATCH` 并停止启动该 attempt。尚未启动的错误登记应直接改正；已经启动或完成的既往 attempt 保持不可变，不重命名、不迁移。`case-document:oa_NN:<role>` 是唯一例外：必须由 `scripts/start_reply_case_document_attempt.py` 先完整校验，再以一次 state transaction 登记 task、attempt 和 `running_tasks`，随后独占创建精确目录；协调者和 `fetch` 都不得替代该 helper 的登记或 mkdir。

## 用户授权的流程策略例外

用户对当前案件明确授权后，可以突破其点名的任意流程策略限制，包括自动重试次数、`abandoned` 后继续、阶段路由和 agent 职责边界；可以单次授权，也可以明确授权在指定 scope 内持续重试。本节优先于其他 reference 中的重试和职责策略。它不是完整重开：继续使用原 `workspace_root` 和 `task_key`，分配下一个递增 `attempt_id`，保留失败 attempt 和 selected 上游结果，不调用 `scripts/restart_task.py`。

每个例外 attempt 必须登记：

```json
{
  "user_authorized_override": {
    "authorized_by": "user",
    "scope": ["retry_limit", "agent_role"],
    "reason": "模型或执行环境已更换，继续当前 checkpoint",
    "executor": "coordinator"
  }
}
```

`scope` 只覆盖用户点名的策略，`reason` 使用短摘要，`executor` 记录实际执行者。普通职责例外不改变逻辑 task 的 agent/schema：实际执行者仍须生成该 task 合同要求的结果并通过相同 validator。

用户明确点名已有 attempt 并要求人工直接通过时，允许不启动 agent，直接把该 attempt 的无 artifact JSON 结果复制到下一个递增 attempt，只把顶层 `attempt_id` 改为新 ID。新 attempt 必须登记 `scope: ["retry_limit", "attempt_copy", "manual_accept"]`、`copied_from_attempt_id`、`copied_from_result_sha256` 和新结果的 `result_sha256`；`input_files` 必须与来源一致。该人工验收 attempt 跳过同一 task 的语义 validator，可直接标记 `completed` 并 selected，且不受普通 attempt 上限限制。

人工复制仍不能覆盖或修改旧 attempt、复制 artifact、逃逸 `workspace_root`、改动除顶层 `attempt_id` 外的结果字段，或绕过路径/身份/hash/来源核对、锁和原子 state 写入。其他用户授权也不能降低输入、结果或证据校验。

## 启动协议

每次“继续”、换模型、上下文恢复或阶段失败都必须先运行只读恢复入口：

```sh
python3 scripts/recovery_checkpoint.py \
  --workspace-root "{workspace_root}" \
  --state "{workspace_root}/workflow_state.json" \
  --trigger <continue|model-change|stage-failure>
```

入口只读取当前 root、state、running marker 和 selected pointers；三个 trigger 返回相同的 `checkpoint`。其 `status` 为 `manual_recovery_required` 时停止，不能初始化另一轮、调用 `restart_task.py` 或修改 state；若 `checkpoint.interrupted_attempts` 含可恢复项，先按原 runtime tuple 恢复并向原生现有会话发送继续指令；完成这些动作或确认不可恢复后，正常 `decision` 才表示对账 running、沿 selected 下游继续，或在同一 root 登记下一个 attempt。

启动任何已登记 agent 前，协调者先运行一次派发入口校验：

```sh
python3 scripts/prepare_agent_dispatch.py \
  --state "{workspace_root}/workflow_state.json" \
  --workspace-root "{workspace_root}" \
  --task-key "{task_key}" \
  --attempt-id "{attempt_id}"
```

该 helper 从当前 state 的唯一 running task/attempt/marker 派生 `workspace_root`、`attempt_dir`、`output_file` 和 `input_files`，并拒绝仓库根、跨 attempt 或绝对/逃逸路径，以及将 `result.preflight.json` / `result.preflight.state.json` 当作正式输出或输入。协调者只能把返回的精确路径传给 agent，不能从任务消息或进程 cwd 重新拼接路径。需要检索工具的任务还要传入重复的 `--required-tool` 与 `--available-tool`；缺少能力时 helper 返回 `status: "capability_unavailable"` 并在 `barriers.capability_unavailable[task_key]` 建立 checkpoint，原 task/attempt/marker 保持 `running`。此状态不得标记为无候选、失败或触发 `restart_task.py`；能力恢复后从同一 attempt 继续。只有返回 `status: "ready"` 才可执行下一条 invocation。

1. 协调者先在 `workflow_state.json.running_tasks` 登记 `task_key`、`agent`、`attempt_id`、输入文件、`output_file`、`attempt_dir`、`status: running`，再且只调用一次 agent；已按 `--resume-interrupted` 原子恢复的同一 attempt 不新启动第二个 agent，但恢复 running marker 后必须向原生现有会话发送继续指令。`case-document:oa_NN:<role>` 必须调用 `start_reply_case_document_attempt.py --expected-revision` 完成这一步；agent 只可在 `--verify` 成功后执行。agent invocation 一返回任务/会话 ID，必须立即运行 `scripts/update_workflow_state.py --bind-runtime --task-key ... --attempt-id ... --runtime-task-id ... --expected-revision ...`，在同一原子 transaction 将该 ID 与 `runtime_generation=1` 写入 task attempt 和 marker；agent invocation 不提供 generation。每个新 attempt 必须使用新的 native ID/session；同一 `runtime_task_id` 不得绑定到第二个 attempt。绑定成功前不得 fallback/cancel/relaunch 或启动下游。
2. 每次调用只包含一个 agent 合同允许的最小任务：一个 round、一个文献或一次 judge。`fetch` / `compare` 禁止接收文献列表。
3. 协调者必须传入绝对 `workspace_root`；agent 必须使用任务消息传入的精确输入和输出指针，并把每个相对指针解析为 `workspace_root/{relative_path}`，不得扫描目录猜测“最新”文件、相对进程 cwd 解析或回退到固定旧路径。
4. 除 root `feature` / `screen` / `compare` / `judge`（由 `prepare_agent_result.py --init` 验证登记并按登记路径安全创建 `attempt_dir`）、回案重审 `reply-feature` / `reply-compare` / `reply-judge`（由 `start_reply_stage_attempt.py` 创建，且由 `prepare_agent_result.py --init` 内部复用 `verify_attempt`）以及 `case-document` 与回案 `amendment-review` / `reply-review-precheck` / `reply-review` / `reply` 外，其他 agent 开始时才可通过 shell/exec_command 执行 `mkdir -p "{workspace_root}/{attempt_dir}"`；需要子目录时一并创建。上述例外中的 agent 均不得手工 `mkdir`。这些受限回案任务的根 attempt 目录仅能由相应 start helper 创建，agent 在 `--verify` 后只能创建任务指定的 attempt 内子文件。shell/exec_command 只用于目录创建和合同明确允许的原子移动，不得用 `cat`、重定向或脚本写 JSON。
5. 非 `report` 的 `output_file` 已存在时先读取：JSON 完整且 `task_key` / `attempt_id` 匹配则直接复用；无效或身份不匹配则报告 `output_collision`，不得覆盖。新 profile 的 attempt-local `report.md`/`report.json` 已存在时不得启动 `report` agent，先按下述中断恢复规则处理；根 delivery 只由通过 validator 的 draft 原子发布。

## 结果选择

attempt 结果不可覆盖。结果 payload 不含自身 `result_sha256`；协调者必须在显式 `workspace_root` 下校验结果最小字段和 artifact，确认结果与 artifact 均未逃逸该根目录后，才能将 attempt 写入对应 task/document 的 `attempts` 并设置 `selected_attempt`。需要选择的 JSON/Markdown 结果由协调者对实际文件计算 SHA-256；generic CLI 仅可在当前唯一 running、未 selected attempt 上首次登记该 hash，`input_files`、`artifact_files` 和 claim-anchor metadata 只能由 checked helper 同步，历史或已有 hash 不可改写。候选门随后在锁内登记 selected pointer 的相同 `result_sha256`，并核对三方一致。下游只接收 state 指向的 selected 结果文件；不得通过固定文件名、目录顺序或修改时间选择结果。

Search 的唯一继承例外是 assembler 的 `--inherit-evidence-file`：只可显式选择同一 task 更早终态 attempt 已登记的 P002 probe；每个旧 evidence path 必须先纳入当前 attempt 的 `input_files`，assembler 再自动计算 hash 并把 typed manifest 写入当前结果。不得手填 hash，materialize 仍必须发生在当前 attempt。

第一个通过校验并被协调者选中的 attempt 保持有效。可恢复的 `interrupted` attempt 经原 runtime tuple 恢复、并由协调器向原生现有会话发送继续指令后继续走原验收；只有在另一个 attempt 已先完成/selected 后才把其迟到完成登记为 `late_completed`。较晚的重复结果登记为 `superseded`，二者均不得自动替换 `selected_attempt`。

若 Search 仅因后来确认有误的 workflow validator 被登记为 `failed`，用户可明确授权 `scope: ["validator_revalidation"]`：受控 state helper 必须在锁内确认结果与 SHA-256 未变、artifact 安全可读且修复后的 Search preflight 通过，才可将同一 attempt 原子改为 `completed` 并 selected。保留原失败 `reason` 和 runtime identity；不得借此修补结果、跳过真实语义错误或复活其他 failed attempt。

## 中断恢复

恢复时逐条核对 `running_tasks`：

1. 非 `report` 的 `output_file` 存在且 JSON、身份和 artifact 通过校验：交给原业务 validator/candidate gate；只有通过后才标记 completed、选择该 attempt并移出 `running_tasks`，不得重跑。新 profile 的 attempt-local `report.md`/`report.json` 存在时，先将 attempt 标记 completed 但不 selected，再运行 task validator；根双文件原子发布且全部通过后选择该 attempt并移出 `running_tasks`，不得重跑。
2. 非 `report` 的 `output_file` 存在但 JSON 无效、字段缺失、validator 失败或 artifact 不完整：标记 failed，保留原文件，最多创建一个新路径的新纠错 attempt；不得修补旧结果。纠错 attempt 必须使用新的 native ID/session 并绑定 `runtime_generation=1`，不得 resume 原 session 或复用其 runtime ID。纠错 attempt 再失败即停止。task validator 报告 `report.md` 不是纯 Markdown 或仍是 JSON/JSONL 包装时，将原文件原子移动到未占用的 `{attempt_dir}/report.invalid.md` 并登记为 artifact。
3. 检查缺失输出、`Task cancelled`、cancel 或 fallback 前，必须先用 marker 的精确 `runtime_task_id + runtime_generation` 对账运行时；只看文件缺失不构成终态。该绑定仍是 `busy`、`running`、`retry` 或同一次调用内部 fallback 时继续等待，不得重复启动。
4. 已绑定 runtime 确认终止且没有有效结果时，先按 `interrupted_attempts` 判断：可恢复项保留原 attempt，使用原 runtime tuple 恢复为 `running`；只有原 session 无法真实续接、候选不可恢复，或真实 route failure 需要重试时，才把原 attempt 标记 `interrupted`/`failed` 并创建下一 attempt。新 attempt 必须使用新的 native ID/session、目录、输出文件和 `runtime_generation=1` 的新 runtime pair。同一次 agent invocation 内部 provider 模型切换不增加 generation；该次调用结束后不得以同一 session 或 runtime ID 启动新 attempt。
5. 旧 running 记录若两项 runtime 字段同时缺失，先查当前运行时账本和协调会话；能唯一确认既有 runtime 时先补绑定并继续对账，确认没有存活子任务后才可 interrupt。不得因为旧字段缺失直接启动替代任务。
6. 同一 `task_key + attempt_id` 永远不得启动两次；`completed`、`failed`、`late_completed`、`superseded` 或已有 selected pointer 的 attempt 不得 resume，任何重跑都必须创建下一 attempt。`interrupted` 仅在 `interrupted_attempts` 明确可恢复且原 runtime tuple 通过 `--resume-interrupted` 时沿同一 attempt 继续；否则创建下一 attempt。

除上述用户授权的 identity-only attempt copy 外，协调者不得替 agent 生成、修补或覆盖 G/H/F/A/B 结果，也不得通过 shell/exec_command 绕过受控写入的并发保护；`scripts/update_workflow_state.py` 是更新已有 state 的唯一例外。

## 兼容旧文件

固定路径下的旧结果只作为 legacy attempt 读取。通过完整校验后可登记为 `attempt_legacy_001`；不得原地补字段或覆盖。未通过校验时保留原文件并创建新 attempt。
