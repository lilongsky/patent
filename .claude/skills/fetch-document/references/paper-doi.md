# DOI paper full text

Use this reference for `paper_doi` only.

## Validate the input

Require one `paper_doc_task` with `doc_id: "NPL:{external_doc_id}"`, `external_doc_id`, DOI beginning with `10.`, `paper_id`, title, `source_round_id`, and selected `h_result_file`. Confirm that the same object appears in that result's `need_fulltext`.

If DOI is absent, write `skipped` with `error: "doi_required"`.

## Automatic acquisition

1. Call Anna `article_search` using the complete DOI as the only query.
2. Compare returned DOI, title, authors, year, and source filename with the selected paper metadata. Any explicit conflicting DOI or clearly different title is `failed` with `error_code: "anna_identity_mismatch"`; do not download.
3. If no explicit conflict exists, call `article_download` using the DOI only. Record the actual downloaded local file; download success alone is not full-text success.
4. Validate the downloaded file type. If Anna returns an HTML landing page, corrupt file, or non-paper payload, record that attempt as `partial`; then search using the exact DOI only and accept a PDF only from the publisher or an institutional/open-access repository. Do not broaden the query or accept a different DOI.
5. Extract PDF/image content by first calling PaddleOCR-VL (`mcp__PaddleOCR-VL__paddleocr_vl` in Claude Code; `PaddleOCR-VL_paddleocr_vl` in OpenCode) with the absolute downloaded path as `input_data`, the absolute `candidate_file` as `output_file`, and the matching `file_type`. If the configured OCR root differs from the task root, first use `scripts/prepare_ocr_staging.py` to stage the downloaded file by hash, pass only the staged path to OCR, restore and hash-check the candidate, then clean that one staging directory. If it is unavailable or returns an error, call DeepSeek OCR once with the identical staged arguments (`mcp__DeepSeek-OCR-2__paddleocr_vl` in Claude Code; `DeepSeek-OCR-2_paddleocr_vl` in OpenCode). Never replace failed/unavailable OCR MCP calls with a local PaddleOCR command, package installation, or model download. Clean TXT/Markdown/HTML into the same candidate path.
6. Read only enough of the candidate header to compare title, body DOI, authors, and year. Explicit mismatch is `failed` with `error_code: "fulltext_identity_mismatch"` and `file_path: null`.
7. Promote the candidate only when identity is `passed`, staging hashes/cleanup are recorded when staging was used, and the text reaches the readable threshold. Otherwise return `partial` or `failed` with identity `unverified`/`failed`.

## Manual recovery

If `manual_fulltext_path` is present:

1. Require `manual_fulltext_sha256` and `previous_f_result_file`.
2. Read the previous result, verify the local file is readable, and calculate the exact SHA-256.
3. A missing path, stale attempt, or hash mismatch fails without calling Anna.
4. Normalize into `candidate_file` and apply the same post-extraction identity check. Use `manual_identity_mismatch` for an explicit conflict.

An identity mismatch is deterministic: do not retry the same DOI automatically. Wait for a new manual file or abandonment.

## Success gate and output

Success requires all of: `status: "success"`, `identity_check.status: "passed"`, readable formal artifact, and sufficient `char_count`.

Use only the generated result template from the parent Skill. Set `method` to `annas_article_download_ocr` when Anna supplies the validated PDF, `public_open_access_pdf_ocr` when the exact-DOI publisher/repository fallback supplies it, or `manual_fulltext_ocr` for a validated manual recovery.
