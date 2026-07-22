# Patent full text

Use this reference for `target_patent` and `comparative_docs` only.

## Validate the input

- `target_patent`: accept one `doc_id` equal to `publication_number`; do not read a screen result.
- `comparative_docs`: accept one `doc_task` with `doc_id`, `doc_type: "patent"`, `source_round_id`, `search_goal`, and `d_result_file`. Also require `batch_id`.
- Reject non-patent comparative tasks as `skipped` with `error: "non_patent_search_disabled"`.
- Never scan a directory or fall back to a fixed `d_result.json`.

## Acquire in order

1. First run the Skill's deterministic standard-library helper once:
   `python3 .claude/skills/fetch-document/scripts/fetch_google_patent.py --publication-number {doc_id} --candidate-file {candidate_file} --fulltext-output-file {fulltext_output_file} --pdf-output-file {attempt_dir}/downloads/{doc_id}.pdf --metadata-file {attempt_dir}/google_patents_metadata.json`.
   The helper downloads `https://patents.google.com/patent/{doc_id}/en`, verifies identity, locates and validates the real PDF, and writes it atomically. It promotes HTML text only as fallback when PDF acquisition fails and the page sections are complete.
2. Read only the metadata sidecar, never the HTML candidate or formal full text. Copy its `attempts` and metadata into the result draft. If `pdf_downloaded` is true, call PaddleOCR-VL on `pdf_output_file` and replace the fallback artifact with the OCR candidate after validation.
3. If both PDF and complete HTML fallback fail, use `/zh` only if English is unavailable, then try `/patent/{doc_id}/pdf`.
4. Validate every downloaded payload as PDF; never pass an HTML error page to OCR.
5. Only after Google page, direct PDF, and patentimages fail or are incomplete, use WebSearch for the exact query `"{doc_id} patent pdf full text"` and try WIPO, Espacenet, or a national patent office.
6. Only after public sources fail, call EPO `get_patent_fulltext`. Do not use EPO early merely because the document is not a US patent.
7. For PDF/image content, first call `mcp__PaddleOCR-VL__paddleocr_vl` with the absolute PDF path as `input_data`, the absolute `candidate_file` as `output_file`, and `file_type: "pdf"`. If that MCP is unavailable or returns an error, call `mcp__DeepSeek-OCR-2__paddleocr_vl` once with the identical arguments. Both tools share the same input and output contract. Preserve claims, abstract, description, readable formulas, and locations of formula gaps. Validate readability and completeness, then atomically promote to `fulltext_output_file`.
8. Never replace failed/unavailable OCR MCP calls with a local `python -m paddleocr`, package installation, or model download. Record each MCP failure; if both OCR MCPs fail, fail closed rather than retrying indefinitely.

Every result must show the actual Google Patents attempt, including failures.

## Completeness gate

- Do not summarize, paraphrase, or rewrite claims or description. Normalize formatting only; preserve the complete available text.
- A page-derived artifact must contain the complete abstract, every claim, and the complete description/embodiments available from the source. A short `Technical Field` / `Background` / `Summary` reconstruction is not the full description.
- If WebFetch or another tool returns only excerpts, do not invent or compress the omitted text. Continue to PDF/OCR or EPO; if no complete source succeeds, return `partial` with `file_path: null`.
- The formal artifact must not contain `validation pending`, TODO, candidate, draft, or similar pending-validation language.
- Set `char_count` to the Unicode character count of the final artifact, not byte length or an estimate.
- `file_path` must exactly equal the task's relative `fulltext_output_file` string.
- `method` must be one of `google_patents_html`, `google_patents_pdf`, `public_pdf`, `epo_mcp`, or `existing_file`; do not invent variants such as `google_patents_web`.

## Bibliographic rules

- Return only verified `publication_date`, `filing_date`, and `priority_dates`, formatted `YYYYMMDD`; use `null`/`[]` when unavailable.
- Do not infer dates from specification prose.
- For `target_patent`, the coordinator creates `task_info.json` and selects `prior_art_cutoff_date`.
- Compute `has_formula` from the normalized text and `formula_count` as the number of `$$` pairs.

## Output facts

Use only the generated result template from the parent Skill. For `target_patent`, set `batch_id` to `null`. For `comparative_docs`, copy `batch_id`, `source_round_id`, `search_goal`, and `d_result_file` from `doc_task`; never create a batch aggregate or global latest file.
