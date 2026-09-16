---
name: fetch-document
description: Fetch and normalize exactly one patent, DOI paper, registered external evidence document, or user-provided review support document for the patent-review workflow. Use only inside the fetch subagent after the coordinator has created an immutable single-document attempt with explicit input and artifact paths.
---

# Fetch one document

在使用任何获取工具前，准确读取一个 mode reference：

- `target_patent` or `comparative_docs`: read [references/patent-fulltext.md](references/patent-fulltext.md).
- `paper_doi`: read [references/paper-doi.md](references/paper-doi.md).
- `external_document`: read [references/external-document.md](references/external-document.md).
- `review_support_document`: read [references/review-support-document.md](references/review-support-document.md).
- `case_document`: read [references/case-document.md](references/case-document.md).

For `proactive_amended_claims`, read [references/proactive-amendment.md](references/proactive-amendment.md). This local mode consumes only the staged amended-claims copy returned by `prepare_proactive_amendment_inputs.py`; it never enters `documents`, D1/D2, NPL, or any `reply_rounds` namespace. The coordinator registers and selects the attempt through the ordinary task/state contract; the result must pass `validate_fetch_result.py`.

## Historical WebSearch candidate integration

For an `external_document` task, the coordinator may supply a verified
`historical_trigger` alongside the exact contract-6 `web_search_binding`.
Fetch must execute the sole registered history tool,
`mcp__web_history__check_web_history`, when either trigger applies; these are
mandatory workflow instructions, not optional result fields:

- a page claim before the cutoff selects
  `corroborate_claimed_date` over `[claimed_publication_date, cutoff)`;
- a Search/coordinator `high_relevance: true` decision selects
  `find_pre_cutoff_version` over all dates before the cutoff, even when the
  current page claims a later date.

If both apply, use the wider historical mode while retaining the early page
claim as a valid current-page fallback when no archive body is found. A late
or unknown page claim without a selected historical body remains a lead. Fetch
does not decide relevance. Pass the task's absolute `workspace_root`, the
registered attempt-local absolute `output_file` and `artifact_dir`, the exact
candidate URL, cutoff, mode, and claimed-date evidence to the tool. Do not
call any other archive or web-history tool.

Do not read references for other modes. The fetch agent's common hard constraints remain authoritative.

## OCR bridge for PDF and image inputs

所有需要 OCR 的 Fetch mode 必须调用以下受控 CLI；模型不得直接调用
`mcp__PaddleOCR-VL__paddleocr_vl`、`mcp__DeepSeek-OCR-2__paddleocr_vl`，也不得使用
`tool_search` 发现或调用 OCR 工具：

```sh
python3 .agents/skills/fetch-document/scripts/ocr_cli_bridge.py \
  --workspace-root "{workspace_root}" \
  --input-file "{input_file}" \
  --output-file "{candidate_file}" \
  --file-type "{file_type}"
```

`workspace_root` 必须是任务消息给出的绝对案件根；`input_file` 和 `output_file`
必须是 task-relative 路径，且 `file_type` 必须与输入后缀匹配（`pdf` 或 `image`）。
bridge 在启动 provider 前完成路径、workflow state、symlink 和不可变输出检查，随后
从本仓库 `.codex/config.toml` 读取两个 OCR server 命令，以 stdio JSON-RPC 调用
`paddleocr_vl`。它先调用 `mcp__PaddleOCR-VL__paddleocr_vl`，只有 provider/tool/protocol
failure 或 timeout 且 candidate 尚未生成时才最多调用一次
`mcp__DeepSeek-OCR-2__paddleocr_vl`。stdout 只有紧凑 JSON summary/provenance，绝不
包含 OCR 正文；bridge 不写 result JSON、正式全文、workflow state 或 Compare artifact。

Fetch 必须将 bridge 返回的 `attempts` 原样复制到结果合同的 OCR attempts；每项使用
`source` 键，值为精确 MCP provenance，并继续由本 mode 完成 candidate 可读性/完整性/身份核验，再按本合同 promotion 到
`fulltext_output_file`。bridge 成功不等于 Fetch 成功全文。

For every mode:

1. Process one document and one immutable attempt.
2. Record every actual source/tool attempt in order.
3. 需要校验时，先将下载或提取内容写入 `candidate_file`。
4. Promote only validated, complete content to `fulltext_output_file`; never promote a candidate carrying pending-validation language.
5. Require an absolute `workspace_root`. Resolve every task-relative input and output path under it for actual tool calls, and fail closed if a path is absolute, escapes that root, or depends on the process cwd.
6. A user file outside `workspace_root` must first be imported with `scripts/prepare_manual_input.py`; agents accept only its returned task-relative `input_file` and SHA-256, never the original absolute path.
7. Never perform relevance scoring, feature comparison, or legal analysis.
8. Echo `output_file`, `candidate_file`, and `fulltext_output_file` exactly as task-relative paths; never convert them to absolute paths in result JSON.
9. Before writing status JSON, run `python3 .agents/skills/fetch-document/scripts/validate_fetch_result.py --workspace-root {workspace_root} --result-file {workspace_root}/{output_file} --mode {mode} --task-key {task_key} --attempt-id {attempt_id} --fulltext-output-file {fulltext_output_file} --print-template`. For `comparative_docs`, append exactly one `--input-origin <screen_selected|user_publication_id|user_local_pdf>` from the task; the generated template binds `task_id` to `task_info.json.publication_number` and must retain that value. Treat that generated template as the only field contract; references contain no competing schema. Legacy comparative results without `input_origin` remain read-only inputs, but a new CLI-generated result may not omit it.
10. 填写模板全部字段，不可用值保持为 `null`，每个 `attempts` 项都提供 `source` 和 `status`。写入模板后，再运行一次不带 `--print-template` 的相同命令。非零退出表示 attempt 未完成：修正 JSON 后重新运行，再报告结果。
