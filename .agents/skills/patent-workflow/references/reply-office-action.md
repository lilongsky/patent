# 回案答复 V1

本分支处理用户明确指定的已有前次审查意见通知书，并为下一工作轮次提供答复辅助。`notice_round` 表示已有前次 OA 的材料轮次，必须由用户明确给出且为 01–99；需要一通答复后的二通辅助时，输入第一通通知书使用 `notice_round=1`。材料身份和现有 namespace 仍按该已有通知书轮次保存，例如 `oa_01_reply`、`case-document:oa_01:<role>`；目标辅助轮次是下一轮，不把一通材料改写成 `oa_02`。正常完整审查、`report.json` 和 `report.md` 不受影响。

## 输入门

协调者先在本地运行 `scripts/prepare_reply_inputs.py`，把本次收到的材料登记成不可变 manifest。示例（修改了权利要求时）如下；每个 `--input` 都是 `role=/absolute/path`，只能传本次案件的明确材料：

```sh
python3 scripts/prepare_reply_inputs.py \
  --workspace-root "<workspace_root>" \
  --application-number "<application_number>" \
  --notice-round <notice_round> \
  --input "previous_office_action=<absolute_previous_office_action>" \
  --input "applicant_statement=<absolute_applicant_statement>" \
  --input "amended_claims=<absolute_amended_claims>" \
  --input "original_publication=<absolute_original_publication>" \
  --register-state \
  --expected-revision <revision>
```

命令返回的 `manifest` 和新 `revision` 是后续 `case-document` 登记的唯一输入。首次导入必须带齐必需角色；补件或替换材料时，用相同案件、回案轮次和完整角色参数再次运行，命令会为新内容生成新 manifest，并以返回的最新 `revision` 继续。只补充缺失角色时可保留已通过的角色，但仍须传入该轮已确定的 manifest 输入集合；不得复用旧 revision。若声明本次未修改权利要求，使用 `--input "unchanged_declaration=<absolute_unchanged_declaration>"`，并同时传入 `--registered-current-claims <absolute_selected_current_claims> --registered-current-claims-sha256 <sha256>`；该文件必须是同案较早轮次已核验、selected 的权威 current_claims 或 amended_claims 正规化文件。

它只接受普通文件；PDF 必须有 `%PDF-` magic，并按 SHA-256 复制到：

`reply_rounds/oa_NN_reply/inputs/<role>/<sha256>.<ext>`。

不移动、覆盖或上传原文件。每次导入生成 `reply_rounds/oa_NN_reply/input_manifests/<manifest-sha256>.json`；state 只指向选中的 manifest 与 hash。同内容幂等复用，不同补件生成新 manifest，旧副本和旧 manifest 永不删除。`workspace_root` 必须是本仓库既有案件根并包含 `workflow_state.json`，不得只按目录名匹配。`--notice-round` 表示被读取的已有通知书材料轮次，不是下一目标轮次；申请号、前次通知书、申请人意见陈述必须明确。还必须有：

- 修改后权利要求书；或
- "本次未修改"声明加上 state 中已核验、明确指定的当前完整权利要求。

后者只可用 `--registered-current-claims` 加 `--registered-current-claims-sha256` 复用同案较早轮次 completed+selected 的权威 `current_claims` 或 `amended_claims` 正规化文件；manifest 冻结原 source role、task/attempt、result 与正规化文件哈希；任意案卷内文件或 failed/unselected 产物都不是 `case_verified`。后者缺失时停止要求上传，不能退回原始文本或从通知书重构 claims。原始申请可为公开文本，也可为原始权利要求书加说明书（附图、摘要、摘要附图可补充）；同时提供公开文本和原始分件时，以原始分件为准，实质冲突停止。

正式案件的案卷材料由该工具正常导入并复制为不可变输入；`--dry-run` 只用于本地预览输入门，不替代正式导入，也不改变案件 state。输入不全、错案、身份不符或不可读时，只请求缺失或不合格角色的精确补件；通过的材料仍不得写入现有技术集合。

若 PDF 已在本案 workspace 对应文件夹，且用户此前的重命名或说明已经明确其材料类型和案卷归属，coordinator 必须直接沿用该依据，用 `--user-identity-assertion '<role>=<JSON object>'` 登记，不得重复向用户索要确认或要求补印申请号；只有依据不足时才一次询问缺失类型/归属。对象固定包含 `basis_type`（`renamed_filename`、`prior_user_explanation` 或 `renamed_filename_and_prior_user_explanation`）、匹配角色的 `document_type`、`case_association: "same_case_workspace"` 和非空 `statement`。导入器和 start helper 会依次绑定不可变 copy/hash、角色、回案轮次、申请号以及 task/attempt；Fetch 成功结果再写 `identity_basis: "user_assertion"`、`observed_application_number: null`、`application_number_observation: "not_present"|"unreadable"` 和完整 assertion。若后来从 PDF 读到相同申请号，则按普通 observed identity 通过，已有说明仍保留为 provenance；若实际读到不同申请号，必须报告冲突并失败/阻断，不能改成 `not_present`。申请号边界比较统一使用共享 helper，原始拼写保留。

## 案卷与 fetch

`case_document` 只处理已复制的案卷角色，生成 attempt 内的正规化 Markdown，并记录源副本 task-relative path、SHA-256、申请号、通知书轮次、identity_check 和 OCR source。任务键/目录必须为 `case-document:oa_NN:<role>` / `attempts/case_document_oa_NN_<role>/...`。每次调用前只能用 `scripts/start_reply_case_document_attempt.py` 原子登记并创建目录，fetch agent 必须先 `--verify`；未登记或孤儿目录必须失败，不得由 agent 自建或追认。前次 OA 必须核验申请号+轮次；含轮次的意见陈述同样核验；使用已有用户 assertion 时，只有 PDF 实际申请号缺失/不可读才走 `user_assertion` 身份分支，实际读到相符申请号时仍走普通 observed identity；实际读到不同申请号时报告冲突并失败/阻断，不能改成 `not_present`；原始分件与 amended/current claims 的轮次字段为明确 `not_applicable`/`null`，仍核验申请号和案卷关联。selected case-document pointer 不扩展 assertion 字段。只能本地文本解析、PaddleOCR-VL，最多一次 DeepSeek fallback；禁止 WebFetch、WebSearch、EPO、Anna 或向外部服务上传案卷。

case document 绝不进入 `documents`、D1/D2、prior-art 或普通检索轮次。前次 OA 的 D1/D2 只可复用已 selected 的完整文本、由用户上传，或按精确身份走既有 `comparative_docs` fetch；普通回案不搜索新 D1/D2。

## 固定调用顺序与 revision 游标

协调者只按下面的占位符顺序执行；`<workspace_root>`、`<notice_round>`、`<role>`、`<doc_id>`、`<attempt_id>` 和 `<revision>` 代表当前任务值，不应在 skill reference 中写入正式案件值。每个会改变 `workflow_state.json` 的 helper 都返回新的 `revision`；协调者必须立即读取并把它作为下一步的 `--expected-revision`。`--verify` 只读，不能使旧 revision 继续有效。

1. 为 manifest 的每个角色完成 `case-document` 登记、Fetch、校验和选择，直到 `selected_case_documents` 中的正规化 Markdown 齐全。
2. 在 `previous_office_action` 已 selected 后运行：

   ```text
   python3 scripts/register_reply_citations.py \
     --workspace-root "<workspace_root>" \
     --round-id "oa_<notice_round>_reply" \
     --expected-revision <revision>
   ```

   只接受该命令返回的 `oa_citations_file`、`oa_citations_sha256`、快照和有序引用行。对每一行公开号登记一个独立的 `comparative_docs` Fetch attempt，传入 `input_origin: "user_publication_id"`、`batch_id: null`、`d_result_file: null`；每个 Fetch 只能选中成功且完整的 Markdown result/fulltext pointer。Fetch 的登记、runtime bind、结果选择和后续状态写入都必须使用上一步返回的最新 revision。可向 `start_fetch_attempt.py` 传入 `--reply-round-id oa_<notice_round>_reply`，使其冻结本轮 OA 正规化文本、citation table 与哈希作为身份来源；登记的引用 Fetch 固定使用 contract 6，包括根 state 为 v7 的案件。独立回案不需要根 task_info。所有引用 Fetch 完成并 selected 后才可进入下一步。
3. 启动并选择 `amendment-review:oa_<notice_round>`，随后启动并选择 `reply-review-precheck:oa_<notice_round>`。两阶段沿用各自的 `start_reply_stage_attempt.py`、`--verify`、claim anchor 和候选门；每次状态变更都刷新 revision。
4. precheck selected 且 route 需要证据重审时，运行：

   ```text
   python3 scripts/build_reply_task_info.py \
     --workspace-root "<workspace_root>" \
     --round-id "oa_<notice_round>_reply" \
     --expected-revision <revision>
   ```

   轮次 task_info 只能由该 helper 从 selected claims、claim anchor 和 amendment-review 结果构建并登记；独立回案从精确 selected 原始公开文本或说明书取得带来源的书目信息，无法核实的标题、公开号和日期保留 null，日期边界标为 blocked；不要覆盖根 `task_info.json`。使用返回的新 revision 后，按 route 依次启动 `reply-feature`、每个 citation-bound `reply-compare` 和 `reply-judge`，或仅启动 `reply-judge`；不得在 task_info 登记前启动 recheck。
5. recheck 完成并 selected 后启动并选择 `reply-review:oa_<notice_round>` final，最后启动并选择 `reply:oa_<notice_round>`。reply 只读取 selected 结构化结果；候选门通过后再运行工作流校验。每一步都把上一状态事务返回的 revision 传入下一步。

根 `feature`、根 `compare` 和根 `judge` 是可选复用资料，不是回案的启动前置条件。存在根 selected feature/compare 时，只有在 task、attempt、身份、路径、SHA-256 与本轮 citation table 完全相符时才可严格复用；缺少根 Judge 或根链不完整时，precheck 直接选择从轮次 task_info 和上述精确 Fetch artifacts 建立 `reply-feature → reply-compare → reply-judge` 的 route。不得运行新的根 Judge 来生成 OA 的 D1/D2，也不得用其他根检索文献替换或扩大 citation table 的集合。

## 可选状态分支

不提升核心合同版本，也不迁移旧案。需要写入时，在既有 `workflow_state.json` 用 `scripts/update_workflow_state.py` 原子新增可选 `reply_rounds.oa_NN_reply`。state 仅保存短 status、申请号/轮次、input manifest 指针与哈希、逐角色 `selected_case_documents` pointer、`oa_NN_task_info.json`（需证据重审时）的指针与哈希、selected evidence-recheck 及 selected amendment/precheck/final-review/reply pointers；详情在不可变 attempt JSON 和 manifest。`input_ready` 可只完成导入；从 `amendment_reviewed` 起，manifest 的每个角色必须有已选中、成功、身份通过的 case-document 正规化 Markdown。precheck 选中后使用 `reply_prechecked`；final 选中后使用 `reply_reviewed`。

所有 selection-critical 文件 pointer 必须同时登记对应的 `*_snapshot_file`，且只能指向 `.reply-snapshots/<sha256>.<suffix>` 内容寻址快照；缺字段、缺文件或 hash 不匹配均拒绝，不从旧 pathname 自动重建或回退。校验通过 descriptor-safe 的唯一正规文件读取原件和快照，要求两者 SHA-256 与字节完全一致；`input_manifest_snapshot_file`、`oa_task_info_snapshot_file` 同样受此约束。通用 JSON Patch 不得改写这些 identity/snapshot 字段、selected pointer 或 round status。

任务键固定为：

- `amendment-review:oa_NN`
- `reply-review-precheck:oa_NN`（agent 仍为 `reply-review`）
- `reply-review:oa_NN`
- `reply:oa_NN`

证据重审使用不污染根 selected 的受限 namespace。`selected_evidence_recheck` 有两种精确形状：

- `mode=judge_only`：`{mode, existing_doc_ids, judge}`。用于 `claim_change_type=unchanged` 但申请人有效意见要求重新判断前次结论，或 `exact_recomposition`；`reply-judge:oa_NN` 绑定根 selected feature/compare，重组时还绑定 amendment 的 `claim_projection`。
- `mode=full`：`{mode, existing_doc_ids, feature, compares, judge}`。使用 `reply-feature:oa_NN`、每篇 `reply-compare:oa_NN:<D>`、`reply-judge:oa_NN`。旧案缺省 `mode` 时按 full 兼容。

全部 pointer 必须是 completed+selected immutable attempt；case-document pointer 还必须绑定所选正规化 Markdown 的 `file_path` 与 `file_sha256`。轮次 task_info 必须拥有既有完整 `TASK_INFO_FIELDS`，其 canonical `claims` hash 必须等于 amendment-review 锁定的 authoritative/hypothetical claims basis；每个 recheck result 记录同一 task_info/claims hash 和依赖 pointer。普通 D1/D2 fetch/compare/judge、根 `task_info.json` 和 `report.md` 不得改写。

三个审查阶段和三类重审阶段分别在 `attempts/amendment_review_oa_NN/...`、`attempts/reply_review_precheck_oa_NN/...`、`attempts/reply_review_oa_NN/...`、`attempts/reply_feature_oa_NN/...`、`attempts/reply_compare_oa_NN_<doc_id_fs>/...`、`attempts/reply_judge_oa_NN/...` 产生 JSON；payload 只含其依赖的其他结果哈希，不含自身 `result_sha256`。`reply` 是 `report` 的受限同类例外：它返回完整 Markdown，协调者先原样写入 `attempts/reply_oa_NN/attempt_NNN/` 内的 attempt-local `output_file`，再把同一内容原子物化为根目录规范 `delivery_file`。每一项均先登记 immutable attempt / `running_tasks`，完成后协调者对实际 JSON/Markdown 文件计算一次 SHA-256，仅在 attempt 和 selected pointer 各记录该值并校验 attempt-local 文件、attempt、selected pointer 与根交付副本一致；旧 attempt 不得指向根交付文件。

**协调者交付边界**：协调者对 reply attempt 只能在 agent 返回后原子物化当前新 attempt-output 到规范根交付副本；协调者绝对不得直接 unlink、删除、清理或覆盖任何旧 attempt-local 输出。已存在根交付副本的删除/清理**仅**由 `scripts/validate_reply_candidate.py` 在验证当前 reply candidate 的轮次、outcome、路径和哈希后执行。

## 候选门（V1 必选）

结果文件和 hash 落盘后，agent 的 task/attempt 仍保持 helper 登记的 `running`。协调者只能在当前唯一 running、未 selected 的 attempt 上首次登记实际的 `result_sha256`；不得重写已有 hash，`input_files`、`artifact_files`、`claim_anchor_*` 必须由 checked helper 管理，也不得用通用 state patch 写 status、selected pointer 或 round status。随后必须运行 `python3 scripts/validate_reply_candidate.py --apply --expected-revision <revision> --task "{workspace_root}" --candidate-task-key "{task_key}" --candidate-attempt-id "{attempt_id}"`。该命令在同一锁内重验 candidate 的 output/hash/path/gate，且一次性将 attempt/task 置 completed、写 selected pointer 与合法枚举 round status、清精确 running marker；失败时 state bytes 不变，attempt 记录保留并按 recovery 合同收口，不得 selected、不得启动下游。同一业务阶段最多允许一次带脱敏字段/枚举/路径/hash 反馈的修正 attempt；第二次失败停在当前 checkpoint，不可进一步 attempt。

对 reply candidate（`task_key` 为 `reply:oa_NN`），候选门在运行主校验前先验证 attempt-local `output_file` 与根 directory `delivery_file` 的 SHA-256 一致。不一致时：保留 attempt-local 文件，移除可变根 delivery 副本，返回失败退出码，不得选择该 candidate。

不带 `--apply` 的候选门只读合成 candidate pointer/status 并运行现有 Reply V1 校验；`--apply` 必须重做相同校验并在 updater 锁内选择，不能先通过后另用 generic patch 选择。覆盖四种任务：
- `amendment-review:oa_NN`：合成 `selected_amendment_review` pointer，status 按 gate 映射（proceed/draft_only/rerun_existing_evidence→amendment_reviewed，blocked_input→blocked，blocked_full_review→awaiting_full_review），移除 precheck/final-review/reply pointers；hard gate 只能保留 failed/interrupted 的既有下游 task/attempt provenance，绝不删除 task 或 attempt 记录，且拒绝 selected/running/completed 下游记录
- `reply-review-precheck:oa_NN`：合成 `selected_reply_precheck` pointer；普通 route→`reply_prechecked`，`full_review_required`→`awaiting_full_review`
- `reply-review:oa_NN`：只能选择 final 结果，合成 `selected_reply_review` pointer，保持 amendment/precheck pointer，status 按 outcome 推断
- `reply:oa_NN`：合成 `selected_reply` pointer，保持上游 pointers，status 按 outcome 推断

无效时 nonzero 退出，错误信息脱敏（只含字段/枚举/路径/hash，不泄露业务正文）。

## 路由

1. `amendment-review` 只读取 selected case-document 正规化文本和启动 helper 返回的 `prior_review_files`，审查当前文本权威性、完整单项 claim 对照、第 33 条、清楚性、支持性、唯一假定和实质影响，并在 result 的 `case_document_files` 精确回写所消费的角色到文件 mapping。第 33 条按申请日原说明书、权利要求和附图“直接、毫无疑义”测试；清楚性按权利要求自身能否唯一确定保护范围测试；支持性按完整方案是否可从说明书充分公开中得到或合理概括测试，三者不得合并。意见书完整载有某项 claim 时，逐项比对同编号权威 claim；`statement_claim_checks` 必须携带对应完整 `statement_text`/`authority_text` 及其规范化 SHA-256，且两段文本必须命中 selected 案卷；片段和修改说明只能用于理解申请人陈述的意见，不能冒充完整 claim。实质不一致、原始分件冲突或原始申请依据不足为 `blocked_input` 且轮次 `blocked`；假定歧义/不可靠、materiality unknown、或严重问题不能形成唯一可靠假定为 `blocked_full_review` 且轮次 `awaiting_full_review`。两者均禁止 reply-review/reply/Markdown。非实质书写差异只能 `draft_only`、mixed draft，全文开头逐项列出差异和复核提示。
2. “实质影响”只决定是否需要证据重审；`claim_change_type` 再标明最小重跑边界。`exact_recomposition` 仅指把根 feature 已完整拆分、根 compare 已完整映射的既有从属限定原样组合到新权利要求，且不新增/改变特征关系；复用根 feature/compare，但必须以新组合重跑 judge。`semantic_change` 必须重跑轮次级 `feature -> compare existing D1/D2 -> judge`。`uncertain` 停止请求完整审查。均不覆盖根 `task_info.json`，不搜索新 D1/D2。
3. 第 33 条、严重清楚性或支持性问题先走独立正文路线。“唯一假定”不是法定推定；只有输入锁定的申请人意图和原始依据共同导向唯一一个最小文本时才可采用，并在 amendment result 按编号完整列出所有受影响的 `{claim_number, full_text}` 后重新评述；轮次 task_info 的同编号 claim 文本必须精确一致。negative/mixed 的 reply 在"对申请人意见的答复"前用普通文本"关于修改文本的审查"分别使用 amendment result 的第 33 条、清楚性、支持性理由并完整列出这些 claims；overcome 则以该独立段开头、随后写克服分析，不要求答复标题。不得简单退回上一版权利要求。多种同等合理假定、无法可靠理解、缺 D1/D2 完整文本或有效材料证据不足时不生成 Markdown，询问用户是否确认完整审查。
4. `reply-review` 先以 `reply-review-precheck:oa_NN` 逐点判断申请人主张的 `claim_basis`、`argument_merit`、`outcome_impact` 和 `chain_coverage`。被评估的主体是申请人主张；现有权利要求、前次 OA 和证据链只是裁判依据。权利要求未体现的限定对当前新颖性/创造性判断无直接影响，但须明确指出，并可作“即使写入”反事实覆盖检查。precheck 必须使用 `schema_version=2`，逐项产出唯一稳定 `basis_id`、`challenge_status` 和 `used_in_prior_office_action`，另以有序 `basis_ids` 固定完整集合；旧 schema 不迁移。precheck 选择 `reuse_existing_chain`、`reuse_feature_compare_rerun_judge`、`rerun_feature_compare_judge` 或 `full_review_required`；完成所需重审后，同一 agent 再以 `reply-review:oa_NN` 输出 final outcome/reply_plan。不检索、不成文。前次 OA 已用公知常识时，只有申请人明确否认其属于公知常识或要求审查员举证，才评估**该 basis** 的既有证据是否充分；申请人未提出这两类质疑时，该 basis 默认前次 OA 的公知常识成立，不得因缺少举证触发重审、补证或 mixed draft。前次 OA 未使用或无法对应的 basis 只能请求完整审查。V1 不自动搜索常识。

   ### common_knowledge 合同

   `evidence_status` 只能取 `not_used` / `presumed_established` / `sufficient` / `needs_review` / `requires_full_review`：
   - `not_used`：本轮无需公知常识证据。
   - `presumed_established`：既有 OA 已使用，且申请人既未否认其公知常识属性、也未要求举证；本轮直接沿用成立，无需举证。
   - `sufficient`：申请人提出上述质疑，但既有证据充分。
   - `needs_review`：申请人提出上述质疑，且既有证据不足，只能用于 `mixed` outcome 且至少有一个 `review_note` disposition。
   - `requires_full_review`：非既有 OA 使用的新公知常识基础，只能用于 `unassessable` outcome，等待完整审查。

   final 和经验证的 `reply-judge` 还必须逐项输出 `common_knowledge_basis_results`，每项完整记录 `{basis_id, used_in_prior_office_action, challenge_status, evidence_status, evidence_files}`。`basis_id` 必须完整、按序对应 selected precheck；`challenge_status=none` 且前次已采用时只能为 `presumed_established` 且无证据文件；`denied`、`evidence_requested`、`denied_and_evidence_requested` 仅能在对应项使用 `sufficient`/`needs_review`，其中 `sufficient` 必须有该项证据。一个 basis 的挑战不得改变其他 basis 的状态。缺少 selected precheck、路径/hash/schema/basis 集合或逐项对应不通过时 fail closed。

5. 只有用户确认，才运行完整现有工作流；该工作流照常产生 `report.md`，再把 selected evidence/judge pointer 交回本分支。协调者绝不自动触发它。

## 输出与停止

`reply` 只依 selected 结构化结果写作，不增证据、不改结论。它的三个可能的唯一输出为：

- `oa_NN_office_action_response.md`：全部否定、证据充分且无复核项。
- `oa_NN_office_action_response.draft.md`：mixed 或轻微清楚性/支持性问题。
- `oa_NN_novelty_inventiveness_overcome_analysis.md`：全部新颖性/创造性意见明确被克服。

正式答复使用普通文本 `对申请人意见的答复`、`申请人认为：`、`对此，审查员答复如下：`。申请人摘要编号和 `针对（n）` 都须按原顺序一一对应；仅包含独立主张的单项才可拆分。所有输出不得写申请人意见正确、成立或具有说服力。mixed 固定 draft，所有 review-note/克服点都在其对应位置写 `【复核注：……】`，不写"综上"；overcome 只从既有审查证据或理由不足表达。所有输出不得有首页表格、Markdown 表格、Markdown 重标题、Word 或 PDF。

每次选择或写出回复后运行 `scripts/validate_workflow_contract.py --task "{workspace_root}"`。校验不通过不得选择 reply attempt。启动 `amendment-review`、`reply-review-precheck`、`reply-review` 或 `reply` 时，先由 `scripts/start_reply_stage_attempt.py` 完整校验前置状态、selected pointers/evidence 和递增 ID，原子登记 running marker 后创建精确 attempt 目录；`claim_anchor.py` 成功后必须用同一 helper 的 `--bind-claim-anchor --expected-revision` 原子同步 attempt 与 marker metadata；每个 agent 调用前再 `--verify`，异常只能 `--interrupt`。不得手写 running marker、mkdir、追认孤立目录或删除历史 attempts。

## 全量复审后的受检交接

`awaiting_full_review` 禁止直接改 status、重建轮次 task_info 或启动下游阶段。用户确认完整审查且同案同权利要求的 contract-7 主审查完成后，协调者执行：

```text
python3 scripts/resume_reply_full_review.py \
  --workspace-root "<reply_workspace_root>" \
  --round-id "oa_<notice_round>_reply" \
  --expected-revision <revision> \
  --full-review-workspace "<exact_completed_review_workspace>" \
  --user-confirmation "<explicit_user_confirmation>"
```

入口校验完成门、必需材料义务、申请身份和当前权威 claims，再冻结原 checkpoint、完整审查 state 与所消费的 Feature/Compare/Judge/Report 文件。返回 `input_ready` 与新 revision 后，按正常顺序从新 amendment-review attempt 启动；原 selected 结果、attempt 历史和旧输出 bytes 保留；交接后的新 task_info 使用 `reply_rounds/<round_id>/full_review_task_info/<sha256>.json`，保留旧固定路径文件。新尝试将冻结的完整审查输入交给 agent。不能用该命令追认未完成审查或替代用户确认。
