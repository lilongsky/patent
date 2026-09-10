# Case document

此模式只正规化已由 `prepare_reply_inputs.py` 复制的回案案卷材料。`notice_round` 表示已有前次 OA 材料的轮次，不是下一目标工作轮次；需要一通答复后的二通辅助时，第一通通知书使用 `notice_round=1`，并继续使用 `oa_01_reply` 与 `case-document:oa_01:<role>` namespace。任务必须精确给出 `case_document_role`、`source_copy_path`、`source_copy_sha256`、`application_number`、`reply_round_id`、`notice_round`、`task_key`、`attempt_id`、`attempt_dir`、`candidate_file` 和 `fulltext_output_file`。任务键固定为 `case-document:oa_NN:<role>`，attempt 目录固定为 `attempts/case_document_oa_NN_<role>/<attempt_id>`；两者不得进入 D1/D2 命名空间。协调者必须先成功运行 `scripts/start_reply_case_document_attempt.py` 的 start 命令，agent 在任何读写前必须运行同一 helper 的 `--verify` 命令；agent 绝不得自行 mkdir、复用或选择 attempt 目录。

若 PDF 已在本案 workspace 对应文件夹，且用户此前通过重命名文件或说明文字明确了材料类型和本案归属，coordinator 必须直接沿用该已有依据并在导入时传入 `--user-identity-assertion`；不得重复向用户索要确认或要求其补印申请号。只有既有依据不足以确定类型或归属时，才一次询问缺失信息。对象只能包含 `basis_type`（`renamed_filename`、`prior_user_explanation` 或 `renamed_filename_and_prior_user_explanation`）、与角色完全相同的 `document_type`、`case_association: "same_case_workspace"` 和非空 `statement`；例如：

```sh
python3 scripts/prepare_reply_inputs.py \
  --workspace-root "{workspace_root}" --application-number "{application_number}" --notice-round {notice_round} \
  --user-identity-assertion 'previous_office_action={"basis_type":"prior_user_explanation","document_type":"previous_office_action","case_association":"same_case_workspace","statement":"用户此前已说明该 PDF 是本案前次通知书。"}'
```

导入器把该说明绑定到不可变 PDF 副本、SHA-256、角色、回案轮次和申请号；start helper 再绑定 `task_key`、`attempt_id`、`attempt_dir`。这条路径只适用于 staged PDF。成功结果必须在 `identity_check` 中写 `identity_basis: "user_assertion"`、`observed_application_number: null`、`application_number_observation: "not_present"` 或 `"unreadable"`，并逐字回写完整的 attempt-bound assertion。若 PDF 实际读到与本案相符的申请号，继续使用普通 observed identity 通过即可，导入时的说明仍作为来源记录，不要求结果重复该 assertion。若实际读到不同申请号，必须报告身份冲突并保持失败/阻断，绝不能把它改记为 `not_present`。申请号比较使用共享标准化 helper（保留原始拼写，比较时处理 NFKC、CN 前缀和末尾 A 后缀）。

1. 先运行 `python3 scripts/start_reply_case_document_attempt.py --state "{workspace_root}/workflow_state.json" --notice-round {notice_round} --role "{case_document_role}" --attempt-id "{attempt_id}" --verify`。若非 0，报告 `CASE_DOCUMENT_ATTEMPT_UNREGISTERED` 并停止，不得创建目录或写 candidate/result；若通过，再核验 source copy 位于 `reply_rounds/oa_NN_reply/inputs/<role>/<sha256>.*`，以及 SHA-256、PDF magic、申请号和案卷关联。`previous_office_action` 必须在 `identity_check` 中核验申请号和通知书轮次；确实载有轮次的 `applicant_statement` 也如此。若使用已有用户 assertion，按上面的 `user_assertion` 字段记录缺失/不可读的实际观察，并核对 attempt-bound assertion；不得把导入说明改写成 PDF 的 observed number。原始 claims/说明书/附图/摘要及 amended/current claims 的 `notice_round_applicability` 必须为 `not_applicable`，`expected_notice_round` 与 `observed_notice_round` 均为 `null`，不得把案卷所在轮次伪装成文档自身记载。身份不能通过即 `partial` / `failed`，不得猜。
2. 仅做本地文本提取或本地 PDF 解析；无法读取时运行：
   `python3 .agents/skills/fetch-document/scripts/ocr_cli_bridge.py --workspace-root "{workspace_root}" --input-file "{input_file}" --output-file "{candidate_file}" --file-type "{file_type}"`。
   bridge 将任务消息的绝对 `workspace_root`、输入和候选传给 MCP；先调用
   `mcp__PaddleOCR-VL__paddleocr_vl`，只有 provider/tool/protocol failure 或 timeout 且
   candidate 尚未生成时最多一次 `mcp__DeepSeek-OCR-2__paddleocr_vl`。模型不得直接调用 OCR MCP 或
   `tool_search`，并把输入、候选和 staging 限制在该案件根。`attempts[].source` 只能是
   `local_text`、`local_pdf`、`pypdf`、`paddleocr_vl`、`deepseek_ocr_2`；将 bridge 的
   `attempts` 原样复制到结果 OCR attempts，使用其 `source` 精确 MCP provenance。
3. 不得调用 WebFetch、WebSearch、EPO、Anna，且不得把本材料登记为 `documents`、D1/D2 或 prior art。不要检索、筛选、比对或判断法律结论。
4. 将正规化 Markdown 先写 candidate，验证通过后写任务指定的 `fulltext_output_file`。成功结果的 `method` 使用 `local_text`、`local_pdf_text`、`local_pdf_ocr` 或 `existing_file`，并填写 `ocr_source` 与 passed `identity_check`（包含 `notice_round_applicability`）。若使用 `user_assertion`，result 必须逐字带上该完整 attempt-bound assertion；selected pointer 仍只记录 `{task_key, attempt_id, result_file, result_sha256, file_path, file_sha256}`，不复制 assertion。协调者只能把 completed+selected result 的这些字段放入同一轮 `selected_case_documents[role]`；amendment-review 只可消费该 pointer 绑定的 `file_path`。
5. 用生成模板写不可变 result JSON，再运行：

```sh
python3 .agents/skills/fetch-document/scripts/validate_fetch_result.py \
  --workspace-root {workspace_root} --result-file {workspace_root}/{output_file} \
  --mode case_document --task-key {task_key} --attempt-id {attempt_id} \
  --fulltext-output-file {fulltext_output_file}
```
