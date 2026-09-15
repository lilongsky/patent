# Registered external document

Use this reference for `external_document` only.

## Validate the input

Require one `external_doc_task` with `external_doc_id`, `source_type`, `fulltext_path`, `url`, and `fulltext_status`. Confirm that it corresponds to an object in the task's registered `prior_art_literature.json`.

Do not search for substitutes or related documents.

## Normalize

1. Resolve the case-relative `fulltext_path` beneath `workspace_root`. A user file must first be imported with `scripts/prepare_manual_input.py --kind external_document`; any pointer not resolved beneath the explicit `workspace_root` (including project-relative, absolute, or escaping paths) is invalid for new entries.
2. Prefer the registered local file:
   - PDF/image: run `python3 .agents/skills/fetch-document/scripts/ocr_cli_bridge.py --workspace-root "{workspace_root}" --input-file "{input_file}" --output-file "{candidate_file}" --file-type "{file_type}"`. The bridge passes absolute paths under that case root, invokes `mcp__PaddleOCR-VL__paddleocr_vl` first, and invokes `mcp__DeepSeek-OCR-2__paddleocr_vl` at most once only after a provider/tool/protocol failure or timeout with no candidate. Do not call either MCP directly or use `tool_search`.
   - Keep any hash-verified OCR staging, candidate, and restored artifact under the exact `workspace_root`; never use a global configured OCR root, process cwd, or a guessed sibling case.
   - Copy the bridge's `attempts` entries unchanged into the fetch attempt (`source` retains the exact MCP provenance), alongside source, staged, candidate, and cleanup hashes/status. Never pass the worktree path to the OCR MCP or change user-level MCP configuration.
   - HTML: extract the document body and normalize to Markdown in `candidate_file`.
   - Markdown/TXT: remove obvious navigation noise and write the candidate.
3. If no local file is available, try only the exact registered URL. Do not expand into keyword or title search.
   For a contract-6 WebSearch candidate, the coordinator supplies the exact URL
   and a `web_search_binding`; use that URL byte-for-byte. HTTP and HTTPS are
   both valid for this explicit WebSearch path. The binding must contain exactly
   `result_file`, `result_sha256`, `round_id`, `candidate_id`, and `url`, and must
   point to the selected accepted WebSearch result.
4. Verify that the candidate is readable and corresponds to the registered object, then promote it to `fulltext_output_file` only after the staged-output hash check.
   A Web-bound success must also record `identity_check` with exactly
   `status`, `expected_title`, `observed_title`, `title_match`,
   `evidence_location`, and `evidence_quote`; the quote must contain the
   observed title and occur in the fetched fulltext. Record `publication_date`
   as `YYYYMMDD` and `publication_date_evidence` with exactly `source`,
   `location`, and `quote`; use `source: "selected_fulltext"`, require the date
   to precede the case cutoff, and require the quote containing that date to
   occur verbatim in the fetched fulltext. Candidate snippet/title/date fields
   do not prove identity or publication date.
5. If acquisition, parsing, identity, or readability cannot be established, return `partial` or `failed`; never fabricate content.

## Output

Use only the generated result template from the parent Skill. For a local source, set `source_path` to the exact `manual_inputs/external_document/<sha256>.<suffix>` path returned by staging and keep it in the state attempt's `input_files`; for a URL source, record the exact HTTPS URL used.

Do not decide date admissibility, evidence strength, D1/D2 status, or legal effect.

## Contract-6 WebSearch candidate path

The WebSearch result remains a candidate-only provenance record. The only legal
workflow bridge is an exact URL `external_document` Fetch bound to the selected
Web result. Use `source_type: "web_search"`, `external_doc_id: "web_<slug>"`,
`doc_id: "NPL:web_<slug>"`, and task key `fetch_NPL_web_<slug>`. After the
identity, publication-date, and complete-text checks above pass, coordinator may
select this Fetch for root Compare, which uses `doc_type: "external_document"`
and the existing NPL namespace. Never promote a snippet or candidate metadata
directly to Compare or evidence.
