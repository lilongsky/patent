# Legacy review-support document

This reference describes the old `review_support_document` classification only. In v7, use registered materials with a purpose such as `document_review`; purpose does not establish publication identity, prior-art status, or evidence eligibility. Use `material_normalization` only for the exact hash-bound source registered for that task. A material citation intended for novelty, gap, or common-knowledge work follows `candidate_document` identity, full-text, date, Compare, and Judge checks instead of this legacy mode.

Use this reference for `review_support_document` only.

## Classification boundary

Require exactly one `review_support_task` containing `support_doc_id`, `title`, `source_path`, `source_sha256`, and `classification: "review_support"`. This mode is only for a user-provided file that helps understand terminology, technical background, search focus, user assertions, or review issues but is not asserted as prior art.

It is not a patent, NPL, D1/D2, common-knowledge evidence, a `prior_art_literature.json` object, or a reply `case_document`. If the task or file is presented for one of those roles, return `DOCUMENT_CLASSIFICATION_MISMATCH`; do not silently promote or reclassify it.

## Normalize locally

1. Require `task_key: "fetch_support_{support_doc_id}"` and an attempt-local `candidate_file` / `fulltext_output_file`. `support_doc_id` is a lowercase slug matching `[a-z0-9][a-z0-9-]{0,63}` and never uses an `NPL:` prefix.
2. Resolve `source_path` only from the exact `manual_inputs/review_support_document/<source_sha256>.<suffix>` path returned by `scripts/prepare_manual_input.py --kind review_support_document`. Verify the path, bytes, and SHA-256 beneath the explicit `workspace_root` before reading.
3. Do not call WebFetch, WebSearch, EPO, or Anna and do not search for substitutes. Normalize the supplied file only:
   - PDF: extract embedded text where reliable; otherwise run `python3 .agents/skills/fetch-document/scripts/ocr_cli_bridge.py --workspace-root "{workspace_root}" --input-file "{input_file}" --output-file "{candidate_file}" --file-type "pdf"`.
   - Image: run the same bridge command with `--file-type "image"`.
   - The bridge invokes `mcp__PaddleOCR-VL__paddleocr_vl` first and uses
     `mcp__DeepSeek-OCR-2__paddleocr_vl` at most once only after a provider/tool/protocol failure
     or timeout with no candidate. Copy the bridge's `attempts` entries unchanged (`source`
     retains the exact MCP provenance). Do not call either MCP directly or use `tool_search`.
   - HTML, Markdown, or text: remove obvious navigation noise and preserve headings, tables, labels, and user-authored statements.
4. Write normalized Markdown to `candidate_file`, check readability and source fidelity, and promote it to `fulltext_output_file` only after validation. Do not add factual claims, publication dates, prior-art status, feature matches, or legal conclusions.

## Output and use

Use only the generated result template. Set `source_type: "user_provided"`, `classification: "review_support"`, and echo the staged `source_path` / `source_sha256`. A successful `file_path` must be the attempt-local Markdown artifact.

The coordinator registers the selected result under `workflow_state.review_support_documents`, never under `documents`. Downstream agents receive the selected Markdown only through explicit `review_support_files` pointers. This Fetch result never enters Compare and cannot by itself prove disclosure, date admissibility, D1/D2 status, common knowledge, or a legal conclusion.
