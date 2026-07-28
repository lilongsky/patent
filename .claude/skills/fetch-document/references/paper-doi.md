# Paper full text

Use this reference for `paper_doi` only. The mode name is retained for compatibility and covers both DOI papers and eligible Chinese papers without a DOI.

## Validate the input

Require one `paper_doc_task` with `doc_id: "NPL:{external_doc_id}"`, `external_doc_id`, `paper_id`, title, `source_round_id`, and selected `h_result_file`. Confirm that the same object appears in that result's `need_fulltext`.

The task is eligible when either:

1. DOI begins with `10.`; or
2. DOI is null/absent and the task has `language: "zh"`, a Chinese original title, year, and at least one of authors / venue.

Do not treat a translated `title_zh` for a non-Chinese original as a Chinese paper. If DOI is absent and the second condition is not met, write `skipped` with `error_code: "doi_required_or_verified_chinese_metadata"`.

## Automatic acquisition

### DOI branch

1. Call Anna `article_search` using the complete DOI as the only query.
2. Compare returned DOI, title, authors, year, and source filename with the selected paper metadata. Any explicit conflicting DOI or clearly different title is `failed` with `error_code: "anna_identity_mismatch"`; do not download.
3. If no explicit conflict exists, call `article_download` using the DOI only. Record the actual downloaded local file; download success alone is not full-text success.
4. Validate the downloaded file type. If Anna returns an HTML landing page, corrupt file, or non-paper payload, record that attempt as `partial`; then search using the exact DOI only and accept a PDF only from the publisher or an institutional/open-access repository. Do not broaden the query or accept a different DOI.

### Chinese no-DOI branch

1. Do not call Anna. Use WebSearch with the exact quoted Chinese title plus the most discriminating available author, venue, and year metadata.
2. Inspect only results from the journal/publisher, university, institutional repository, government database, or another authoritative public source. Do not accept a search snippet, abstract-only page, scraped aggregator, similarly titled paper, or a different edition.
3. Prefer a directly downloadable public PDF. A public HTML page is acceptable only when it contains the complete article rather than metadata/abstract alone.
4. Require exact normalized Chinese-title agreement plus at least one matching secondary field among author, venue, and year. Any explicit conflict is `failed` with `error_code: "fulltext_identity_mismatch"`.
5. If no complete and identity-consistent public full text is found, return `failed` with `error_code: "no_doi_fulltext_not_found"`. Do not substitute another paper; the coordinator will decide later whether the existing manual-fulltext barrier should ask the user to intervene.

### Normalize and verify

1. Extract PDF/image content by first calling `mcp__PaddleOCR-VL__paddleocr_vl` with the absolute downloaded path as `input_data`, the absolute `candidate_file` as `output_file`, and the matching `file_type`. If it is unavailable or returns an error, call `mcp__DeepSeek-OCR-2__paddleocr_vl` once with the identical arguments. Never replace failed/unavailable OCR MCP calls with a local PaddleOCR command, package installation, or model download. Clean TXT/Markdown/complete HTML into the same candidate path.
2. Read only enough of the candidate header to compare title, DOI when applicable, authors, venue, and year. Explicit mismatch is `failed` with `error_code: "fulltext_identity_mismatch"` and `file_path: null`. For a no-DOI paper, record the actually matched secondary fields in `identity_check.matched_secondary_fields` using only `authors`, `venue`, and `year`; a field may be listed only when its selected-paper metadata is non-empty.
3. Promote the candidate only when identity is `passed` and the text reaches the readable threshold. Otherwise return `partial` or `failed` with identity `unverified`/`failed`.

## Manual recovery

If `manual_fulltext_path` is present:

1. Require `manual_fulltext_sha256` and `previous_f_result_file`.
2. Read the previous result, verify the local file is readable, and calculate the exact SHA-256.
3. A missing path, stale attempt, or hash mismatch fails without calling Anna.
4. Normalize into `candidate_file` and apply the same post-extraction identity check. Use `manual_identity_mismatch` for an explicit conflict.

An identity mismatch is deterministic: do not retry the same DOI or the same no-DOI source automatically. Wait for a new manual file or abandonment.

## Success gate and output

Success requires all of: `status: "success"`, `identity_check.status: "passed"`, readable formal artifact, and sufficient `char_count`.

Use only the generated result template from the parent Skill. Copy `paper_id`, `language`, `year`, `authors`, `venue`, `source_round_id`, and `h_result_file` from the selected `paper_doc_task`; do not infer or replace them from the downloaded candidate. Keep `doi: null` for an eligible Chinese no-DOI paper; never invent an identifier. Set `method` to `annas_article_download_ocr` when Anna supplies the validated PDF, `public_open_access_pdf_ocr` when an authoritative public PDF supplies it, `public_article_html` when an authoritative complete HTML article supplies it, or `manual_fulltext_ocr` for a validated manual recovery.
