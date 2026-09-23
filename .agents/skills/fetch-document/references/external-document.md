# Registered external document

## V7 `candidate_document` with `doc_type: external`

Use only the registered candidate and its exact resolved URL or supplied hash-bound source file. Preserve `source` provenance and the assigned single purpose. For a URL, resolve that exact URL and inspect its returned content; never construct or guess a URL from a title, repository name, owner, or domain. If a candidate is only a repository slug or other unresolved mention, do only the registered identity-resolution step; do not invent a URL, publication, or result. For local material, use only the dispatch's registered path and hash. Keep identity verification, complete readable text, and public availability date as separate checks. A page title, snippet, provider `published_at`, retrieval date, or repository name is not proof of publication identity or date. Report the source and any uncertainty faithfully; only a fully verified document can proceed to Compare.

The v7 result keeps `mode: "candidate_document"`, `doc_type: "external"`, `fetch_contract_version: 7`, and the exact source/purpose/identity fields assigned by dispatch. A v7 candidate is not automatically NPL or prior art; the declared purpose and later Compare/Judge steps determine its use.

## Legacy `external_document` mode

Everything below this heading describes the recorded legacy `external_document` result contract, including its `external_doc_id`, `doc_task`, and WebSearch binding. Do not translate those legacy fields into a new v7 result.

## Validate the input

Require one `external_doc_task` with `external_doc_id`, `source_type`, `fulltext_path`, `url`, and `fulltext_status`. Confirm that it corresponds to an object in the task's registered `prior_art_literature.json`.

Do not search for substitutes or related documents.

## Normalize

1. Resolve the case-relative `fulltext_path` beneath `workspace_root`. A user file must first be imported with `scripts/prepare_manual_input.py --kind external_document`; any pointer not resolved beneath the explicit `workspace_root` (including project-relative, absolute, or escaping paths) is invalid for new entries.
2. Prefer the registered local file:
   - PDF/image: run `python3 .agents/skills/fetch-document/scripts/ocr_cli_bridge.py --workspace-root "{workspace_root}" --input-file "{input_file}" --output-file "{candidate_file}" --file-type "{file_type}"`. The bridge passes absolute paths under that case root, invokes `mcp__PaddleOCR-VL__paddleocr_vl` first, and invokes `mcp__DeepSeek-OCR-2__paddleocr_vl` at most once only after a provider/tool/protocol failure or timeout with no candidate. Do not call either MCP directly or use `tool_search`.
   - Keep any hash-verified OCR staging, candidate, and restored artifact under the exact `workspace_root`; never use a global configured OCR root, process cwd, or a guessed sibling case.
   - Preserve the bridge's exact success summary as `ocr_bridge` in the Fetch result: its canonical fields are `status`, `provider`, `fallback_used`, `input_file`, `output_file`, `file_type`, `char_count`, and `attempts`. Copy the `attempts` entries unchanged (`source` retains the exact MCP provenance), and record computed SHA-256 values for the archived input, bridge candidate, and formal Markdown in the attempt artifact manifest. Never pass the worktree path to the OCR MCP or change user-level MCP configuration.
   - HTML: extract the document body and normalize to Markdown in `candidate_file`.
   - Markdown/TXT: remove obvious navigation noise and write the candidate.
3. If no local file is available, try only the exact registered URL. Do not expand into keyword or title search.
   For a contract-6 WebSearch candidate, the coordinator supplies the exact URL
   and a `web_search_binding`; use that URL byte-for-byte. HTTP and HTTPS are
   both valid for this explicit WebSearch path. The binding must contain exactly
   `result_file`, `result_sha256`, `round_id`, `candidate_id`, and `url`, and must
   point to the selected accepted WebSearch result.
4. When the coordinator supplies `historical_trigger`, call the only registered
   archive tool exactly once for this attempt:

   ```text
   mcp__web_history__check_web_history({
     "url": "<web_search_binding.url>",
     "prior_art_cutoff_date": "<task_info.json.prior_art_cutoff_date>",
     "mode": "corroborate_claimed_date" | "find_pre_cutoff_version",
     "claimed_publication_date": "<YYYYMMDD or YYYY-MM-DD; omit when unknown>",
     "claimed_date_evidence": <coordinator hint or null>,
     "workspace_root": "<absolute case workspace>",
     "output_file": "<absolute attempt-local web_history/result.json>",
     "artifact_dir": "<absolute attempt-local web_history directory>"
   })
   ```

   The MCP schema exposes `claimed_publication_date` as an optional string.
   When the checked trigger has no date, omit this key rather than sending an
   empty string; the service keeps empty-string compatibility only for the
   wider `find_pre_cutoff_version` mode, while corroboration still requires a
   valid non-empty date.

   New dispatches carry `history_dispatch_version: 1`; the trigger is
   machine-checked and includes `page_claim_before_cutoff` (boolean or null),
   `high_relevance` (boolean), nullable claimed-date fields, and the exact
   `relevance_basis` object. Preserve it as supplied. If the current-page
   publication observation is not known at dispatch, leave the trigger's
   page-claim/date fields null and let the checked post-Fetch projection
   decide whether corroboration applies. That observation is separate from
   selected archive publication metadata, archive capture time, and retrieval
   time. An early verified current-page observation upgrades the trigger
   regardless of `high_relevance`; `high_relevance: true` still selects the
   wider pre-cutoff query.

   A page claim before cutoff requires `corroborate_claimed_date`; a
   `high_relevance: true` Search/coordinator trigger requires
   `find_pre_cutoff_version`, including when the current page claims a later
   date. If both apply, use the wider mode. Missing archives still permit the
   exact current page to be evaluated and cited when its verified page claim
   is before cutoff; only a late/unknown claim with no historical body stays a
   lead. Never treat a self-declared archive status as success without the
   returned receipt and raw/content artifacts.

   On the receipt, copy exactly `web_history_contract_version: 1` and
   `archive_evidence: {result_file, result_sha256, selected_snapshot_id}`
   into the generated Fetch template. For `archive_snapshot_pdf_ocr`, also
   preserve the exact `ocr_bridge` summary described above. Use
   `archive_snapshot` for an HTML/text
   body and `archive_snapshot_pdf_ocr` for a PDF body. For HTML, the formal
   Fetch Markdown must hash to the receipt's `markdown_sha256` (a text
   `content_sha256` is allowed for a text capture); never equate it to raw
   HTML bytes. For PDF, keep the archived PDF content hash bound to the OCR
   bridge input/staged copy and the bridge candidate/output hash bound to the
   formal Markdown. Preserve the bridge's task-relative input/output paths and
   attempts in the Fetch artifact chain; the validator computes and checks the
   corresponding file hashes from the registered artifacts.

5. Verify that the candidate is readable and corresponds to the registered object, then promote it to `fulltext_output_file` only after the staged-output hash check. Every Web-bound success must record `identity_check` with exactly `status`, `expected_title`, `observed_title`, `title_match`, `evidence_location`, and `evidence_quote`; the quote must contain the observed title and occur in the fetched fulltext. Candidate snippet/title/date fields do not prove identity or publication date. Every new history dispatch must also explicitly record `current_page_publication_date` and `current_page_publication_date_evidence`; use a verified `YYYYMMDD` plus the exact `{source, location, quote}` evidence for the current-page observation, or `null`/`null` when no verifiable current-page date was obtained. `source: "selected_fulltext"` is valid when the selected fulltext is also the current page; an archive observation should identify the current-page source instead of pointing at selected archive text.
   For a current exact-URL method (`exact_url` or `exact_url_pdf_ocr`), also
   record `publication_date` as `YYYYMMDD` and `publication_date_evidence`
   with exactly `source`, `location`, and `quote`; use
   `source: "selected_fulltext"`, require the date to precede the case cutoff,
   and require the quote containing that date to occur verbatim in the fetched
   fulltext. The `current_page_*` pair describes only the current page read in
   this acquisition. A historical archive method (`archive_snapshot` or
   `archive_snapshot_pdf_ocr`) may carry that verified current-page pair when
   the acquisition also read the current page; if it did not, use
   `null`/`null`. The selected body's `publication_date` and
   `publication_date_evidence` may be different or both `null`. Archive
   capture timestamp is separate temporal evidence and must never be copied
   into either publication-date field. A historical body may have a different
   title or no publication metadata; preserve those nullable fields and let
   Judge assess temporal admissibility from the page observation and archive
   capture evidence.
6. If acquisition, parsing, identity, or readability cannot be established, return `partial` or `failed`; never fabricate content.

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
