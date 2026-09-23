---
name: fetch-document
description: Fetch and normalize exactly one target patent, v7 candidate document, proactive-amendment input, or legacy document mode using the coordinator's exact attempt and input pointers.
---

# Fetch one document

Before a new v7 candidate Fetch, read the shared [agent contract](../patent-workflow/references/agent-contract-v7.md). In every mode, read exactly the matching document reference before using a retrieval or OCR capability:

- `target_patent`: read [references/patent-fulltext.md](references/patent-fulltext.md).
- `candidate_document` with `doc_type: patent`: read [references/patent-fulltext.md](references/patent-fulltext.md).
- `candidate_document` with `doc_type: paper`: read [references/paper-doi.md](references/paper-doi.md).
- `candidate_document` with `doc_type: external`: read [references/external-document.md](references/external-document.md).
- `material_normalization`: read [Material Intake v7](../patent-workflow/references/material-intake-v7.md); this mode normalizes only the exact registered source material for `document_review`.
- Legacy `comparative_docs`: read [references/patent-fulltext.md](references/patent-fulltext.md).
- `paper_doi`: read [references/paper-doi.md](references/paper-doi.md).
- `external_document`: read [references/external-document.md](references/external-document.md).
- `review_support_document`: read [references/review-support-document.md](references/review-support-document.md).
- `case_document`: read [references/case-document.md](references/case-document.md).

For `proactive_amended_claims`, read [references/proactive-amendment.md](references/proactive-amendment.md). This local mode consumes only the staged amended-claims copy returned by `prepare_proactive_amendment_inputs.py`; it never enters `documents`, D1/D2, NPL, or any `reply_rounds` namespace. The coordinator registers and selects the attempt through the ordinary task/state contract; the result must pass `validate_fetch_result.py`.

## V7 identity and result boundary

For `candidate_document`, use only the registered candidate identity and the exact `source`, single `purpose`, material/candidate IDs, path, and tool limits in the authoritative dispatch. Do not replace an ambiguous identity, construct a URL, or infer a publication from a repository slug. An approved `material_normalization` task is not a publication Fetch: it reads one hash-bound registered material under `document_review`, preserves source provenance, and returns normalized material according to the v7 result contract. It does not establish a cited work's identity, publication date, prior-art status, or evidence eligibility.

V7 `candidate_document` results use `fetch_contract_version: 7`, `mode: "candidate_document"`, `source`, `purpose`, `doc_type`, `doc_id`, `identity_kind`, `source_candidate_id`, `identity_check`, `publication_date_status`, `publication_date_evidence`, and `fulltext_sha256`, alongside the common Fetch result fields. `identity_check` records the observed identity and its exact supporting evidence. `material_normalization` uses the common result fields plus its registered `source`, `purpose: "document_review"`, `source_material_id`, and normalized `fulltext_sha256`; it makes no publication-identity claim. `target_patent` remains the separate target-claims source mode. New candidates must not be written in the legacy `comparative_docs`, `paper_doi`, `external_document`, or `review_support_document` schemas. Let the v7 validator selected by the registered attempt contract determine the exact result template; the coordinator's `accept` action owns validation and selection. The legacy `validate_fetch_result.py --print-template` instructions below apply only to legacy modes unless the current v7 validator explicitly selects that mode.

## Historical WebSearch candidate integration

For a v7 `candidate_document` task with `doc_type: external` and retrieval provenance, the coordinator may supply a verified
`historical_trigger` alongside the exact WebSearch candidate binding. The legacy
`external_document` mode remains available only under its recorded contract.
Fetch must execute the sole registered history tool when either trigger applies;
the stable workflow contract ID is
`mcp__web_history__check_web_history`. Native Codex may expose that same tool as
the pair `namespace=mcp__web_history`, `name=check_web_history` (displayed as
`mcp__web_history.check_web_history`). Inspect the actual child tool catalog and
schema, use the exposed namespace/name exactly, and preserve the stable ID in
receipts/results. Do not require the flattened spelling or infer a tool from
configuration; these are mandatory workflow instructions, not optional result
fields:

- A new dispatch carries `history_dispatch_version: 1` and the exact trigger
  fields `page_claim_before_cutoff` (boolean or null), `high_relevance`
  (boolean), `claimed_publication_date`, `claimed_date_evidence`, and
  `relevance_basis`. The basis must contain `source`, `reason`,
  `result_file`, `result_sha256`, `candidate_id`, and non-empty `feature_ids`.
  Preserve this checked envelope; do not derive it from a snippet or replace
  it with a model assertion.

- a page claim before the cutoff selects
  `corroborate_claimed_date` over `[claimed_publication_date, cutoff)`;
- a Search/coordinator `high_relevance: true` decision selects
  `find_pre_cutoff_version` over all dates before the cutoff, even when the
  current page claims a later date.

If the page claim is null at dispatch, Fetch may activate the corroboration
branch only from its checked current-page date observation. Keep that
observation separate from selected archive publication metadata, archive
capture time, and retrieval time. If both apply, use the wider mode while
retaining the early page observation as a valid current-page fallback when no
archive body is found. A late or unknown page claim without a selected
historical body remains a lead. Fetch does not decide relevance. Pass the task's absolute `workspace_root`, the
registered attempt-local absolute `output_file` and `artifact_dir`, the exact
candidate URL, cutoff, mode, and claimed-date evidence to the tool. Do not
call any other archive or web-history tool.

For every new history dispatch, the Fetch result must explicitly contain
`current_page_publication_date` and
`current_page_publication_date_evidence`: a verified `YYYYMMDD` plus its
`{source, location, quote}` evidence object, or `null`/`null` when no
verifiable date was obtained. The evidence source must identify the current
page observation (for example `current_page`); `selected_fulltext` is valid
when the selected fulltext is also the current page. They describe only the
current page read in this acquisition.
The existing `publication_date` and `publication_date_evidence` describe the
selected body; an archive body may have different or null values. Exact-URL
success requires the two date pairs to agree and precede the cutoff. An
archive method may carry a verified current-page pair when this acquisition
also read the current page; otherwise it carries `null`/`null`. Retain
archive capture evidence separately. A null observation is ordinary evidence
absence; use the existing attempt status for acquisition failure rather than
inventing a new status.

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
