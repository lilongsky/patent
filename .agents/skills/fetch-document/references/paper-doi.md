# Paper full text

## V7 `candidate_document` mode

Use this route for a v7 candidate with `doc_type: "paper"`. Accept only the registered `doc_id`, `identity_kind`, `source`, `purpose`, and exact paths from the dispatch. An observed paper title may be resolved through independent bibliographic metadata; a DOI is not required if the metadata establishes the work. When the registered identity is a DOI, verify that exact DOI. A publication URL must be resolved from that exact URL and its returned content; do not construct a URL from a title or broaden a lookup to a different work.

Use an exact registered local full-text material when the task dispatch supplies one; otherwise acquire the identified work through the enabled retrieval tools and record each actual source attempt. Check the downloaded/normalized text against the resolved title and available authors, year, and DOI. Confirm readable, sufficiently complete text, verified bibliographic facts, and the publication's public availability date. Do not infer a date from the text body or download time. A failed identity, incomplete text, or unknown date remains partial/unverified and cannot be promoted as evidence. Keep the assigned single `purpose` and its source provenance unchanged in the v7 result. The coordinator validates and selects the attempt through `accept`.

The remaining `paper_doi` procedure is for its legacy recorded contract. It requires a DOI and does not define v7 candidate inputs or output fields.

## Legacy `paper_doi` mode

## Validate the input

Require one `paper_doc_task` with `doc_id: "NPL:{external_doc_id}"`, `external_doc_id`, DOI beginning with `10.`, `paper_id`, title, `source_round_id`, and selected `h_result_file`. Confirm that the same object appears in that result's `need_fulltext`.

If DOI is absent, write `skipped` with `error: "doi_required"`.

## Automatic acquisition

1. Call Anna `article_search` using the complete DOI as the only query.
2. Compare returned DOI, title, authors, year, and source filename with the selected paper metadata. Any explicit conflicting DOI or clearly different title is `failed` with `error_code: "anna_identity_mismatch"`; do not download.
3. If no explicit conflict exists, call `article_download` using the DOI only. Record the actual downloaded local file; download success alone is not full-text success.
4. Validate the downloaded file type. If Anna returns an HTML landing page, corrupt file, or non-paper payload, record that attempt as `partial`; then search using the exact DOI only and accept a PDF only from the publisher or an institutional/open-access repository. Do not broaden the query or accept a different DOI.
5. Extract PDF/image content only through the Fetch OCR bridge, using the task-relative staged/downloaded path and candidate path:

   ```sh
   python3 .agents/skills/fetch-document/scripts/ocr_cli_bridge.py \
     --workspace-root "{workspace_root}" \
     --input-file "{input_file}" \
     --output-file "{candidate_file}" \
     --file-type "{file_type}"
   ```

   Keep OCR staging and the candidate inside this exact case root. The bridge passes absolute
   paths to the MCP server, invokes `mcp__PaddleOCR-VL__paddleocr_vl` first, and invokes
   `mcp__DeepSeek-OCR-2__paddleocr_vl` at most once only after a provider/tool/protocol failure
   or timeout with no candidate. Copy the bridge's `attempts` entries unchanged (their `source`
   values are the exact MCP provenance); do not call either MCP directly,
   use `tool_search`, or replace a failure with a local PaddleOCR command, package installation,
   or model download. Never replace failed/unavailable OCR MCP calls with a local command,
   package installation, or model download. Clean TXT/Markdown/HTML into the same candidate path.
6. 仅读取 candidate header 中足以比较 title、body DOI、authors 和 year 的内容。明确不匹配时返回 `failed`，`error_code: "fulltext_identity_mismatch"` 且 `file_path: null`。
7. Promote the candidate only when identity is `passed`, staging hashes/cleanup are recorded when staging was used, and the text reaches the readable threshold. Otherwise return `partial` or `failed` with identity `unverified`/`failed`.

## Manual recovery

If `manual_fulltext_path` is present:

1. Require `manual_fulltext_path` to be the case-relative `input_file` returned by `scripts/prepare_manual_input.py --kind paper_fulltext`, plus its `sha256` as `manual_fulltext_sha256` and `previous_f_result_file`; never accept the user's original absolute path.
2. 读取 previous result，验证本地文件可读，并计算精确 SHA-256。
3. A missing path, stale attempt, or hash mismatch fails without calling Anna.
4. Normalize into `candidate_file` and apply the same post-extraction identity check. Use `manual_identity_mismatch` for an explicit conflict.
5. Record exactly one `manual_fulltext` attempt with the staged path as `source_copy_path` and its filename digest as `source_copy_sha256`; the selected state attempt must contain the same path in `input_files`.

An identity mismatch is deterministic: do not retry the same DOI automatically. Wait for a new manual file or abandonment.

## Success gate and output

Success requires all of: `status: "success"`, `identity_check.status: "passed"`, readable formal artifact, and sufficient `char_count`.

Use only the generated result template from the parent Skill. Set `method` to `annas_article_download_ocr` when Anna supplies the validated PDF, `public_open_access_pdf_ocr` when the exact-DOI publisher/repository fallback supplies it, or `manual_fulltext_ocr` for a validated manual recovery.
