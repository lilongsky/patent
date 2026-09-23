# Patent full text

## V7 `candidate_document` patent mode

Use this route for a v7 prior-art candidate with `doc_type: "patent"`. Read only the registered candidate identity and the exact source, purpose, inputs, and paths supplied by dispatch. Preserve the original publication number and kind code; do not substitute a family member, sibling publication, or inferred document. For a material citation, keep its source material/candidate IDs, span, and quote as provenance. A direct ID or material citation does not imply a Search receipt or screening decision. Normal retrieval coverage still proceeds where required by the user's task.

Acquire the exact publication's complete readable text from an allowed public source or an explicitly registered local full-text material. Verify the publication identity against the document itself or authoritative metadata, preserve observed bibliographic data, and record the public availability date only when supported by the source. A provider success, title-only match, candidate snippet, or OCR bridge success is not by itself a verified full text. Keep publication date distinct from filing/priority dates and retrieval time. If identity, completeness, or date remains uncertain, return an accurately scoped partial/unverified outcome and do not promote the text for Compare. The v7 result uses `mode: "candidate_document"`, `fetch_contract_version: 7`, and the exact identity/source/purpose fields from dispatch; `accept` applies the Fetch validator.

## Target patent mode

`target_patent` remains the separate source for the case's own claims. Follow the target identity and local-public-PDF checks below, and do not treat it as a prior-art candidate.

## Legacy `comparative_docs` mode

The `comparative_docs` fields, task names, and result schema below apply only to legacy attempts recorded in that mode. They do not define a new v7 candidate attempt.

## Validate the input

- `target_patent`: 既有入口接受一个 `doc_id` 且等于 `publication_number`；申请号入口只接受一个 `application_number`，不得把它当 `doc_id`。fetch 先在同一 immutable attempt 内调用 helper 的 `--application-number`，只接受唯一 `CN...A` 候选，再打开其 Google Patents 页并将标准化 `applicationNumber` 与请求申请号精确比对。已知 `publication_number` 但也有预期申请号时，调用 `--publication-number {doc_id} --expected-application-number {application_number}`，不做 discovery 但仍必须通过同一页身份核验。任务明确传入 task-relative `local_pdf_path` 时，改走下述本地精确公开件分支：不得联网，必须从该 PDF 同时核验公开号、申请号和标题。成功后 result 的 `doc_id` 才是该 resolved A 公开号，并记录 `requested_application_number`、`resolved_publication_number`、`observed_application_number` 和 `application_identity_status`；无预期申请号的旧公开号入口写 `not_requested`。零命中、多候选、页面缺失/不符或发现不可用时 fail closed、`file_path: null`，不得转入 WebSearch、WIPO、Espacenet 或 EPO，也不得猜公开号。
- `comparative_docs`: accept one `doc_task` with `doc_id`, `doc_type: "patent"`, `source_round_id`, `search_goal`, and exactly one `input_origin`. `screen_selected` requires non-empty `d_result_file` and `batch_id`; `user_publication_id` requires both to be `null` and fetches the exact supplied publication online; `user_local_pdf` requires task-relative `local_pdf_path` and both pointers to be `null`. For every new comparative result, `task_id` is the target case's `task_info.json.publication_number`; `doc_id` is the comparative patent.
- Reject non-patent comparative tasks as `skipped` with `error: "non_patent_search_disabled"`.
- Never scan a directory or fall back to a fixed `d_result.json`.

## Acquire in order

This reference is authoritative for source order. A delegation message may supply structured inputs but must not override or reorder these acquisition steps.

### User-provided local patent PDF

If a `target_patent.local_pdf_path` is present, or a comparative `doc_task` has `input_origin: "user_local_pdf"` and `local_pdf_path`:

1. Require the content-addressed task-relative path returned by `scripts/prepare_manual_input.py --kind patent_pdf`; resolve it beneath `workspace_root`, verify its SHA-256 and expected publication number from the extracted text.
2. Use the existing local PDF text parser first; only if it cannot produce complete readable text, call PaddleOCR-VL, then exactly one DeepSeek-OCR-2 fallback as described below.
3. For `target_patent`, also require the extracted document to show the supplied expected application number and title. On complete, readable, identity-matched text, set `method: "public_pdf"`; use one successful `local_public_pdf` attempt with `source_copy_path`, `source_copy_sha256`, `observed_publication_number`, `expected_title`, and `observed_title`, plus only `pypdf` and actual OCR attempts. For `comparative_docs`, retain `method: "local_pdf_ocr"`; use one successful `local_pdf` attempt with the staged `source_copy_path`, its filename SHA-256 as `source_copy_sha256`, and `observed_publication_number`, plus only actual `paddleocr_vl` / `deepseek_ocr_2` attempts.
4. Never call Google Patents, WebSearch/WebFetch, or EPO in this attempt. If the local file is invalid, incomplete, or identity-mismatched, fail closed; an online retry requires a new attempt without `local_pdf_path`.

### Online patent acquisition

For a target without `local_pdf_path`, or a comparative task with `input_origin: "screen_selected"` / `"user_publication_id"`:

1. First run the Skill's deterministic standard-library helper once. For an existing public number: `python3 .agents/skills/fetch-document/scripts/fetch_google_patent.py --publication-number {doc_id} --candidate-file {candidate_file} --fulltext-output-file {fulltext_output_file} --pdf-output-file {attempt_dir}/downloads/{doc_id}.pdf --metadata-file {attempt_dir}/google_patents_metadata.json`; append `--expected-application-number {application_number}` when the task supplies a required application identity. For an application number: replace `--publication-number {doc_id}` with `--application-number {application_number}`; only its unique, page-verified resolved A may proceed.
   The helper downloads `https://patents.google.com/patent/{doc_id}/en`, verifies identity, locates and validates the real PDF, and writes it atomically. It promotes HTML text only as fallback when PDF acquisition fails and the page sections are complete.
2. 仅读取 metadata sidecar，不读取 HTML candidate 或正式全文。将其 `attempts` 和 metadata 复制到 result draft。若 `pdf_downloaded` 为 true，对 `pdf_output_file` 调用 PaddleOCR-VL，并在校验后用 OCR candidate 替换 fallback artifact。
3. If both PDF and complete HTML fallback fail, use `/zh` only if English is unavailable, then try `/patent/{doc_id}/pdf`.
4. Validate every downloaded payload as PDF; never pass an HTML error page to OCR.
5. The source order still places WebSearch for the exact query `"{doc_id} patent pdf full text"`, followed by WIPO, Espacenet, or a national patent office, only after the Google page, direct PDF, and patentimages fail or are incomplete. This is a coordinator-owned handoff under the existing workflow eligibility gates: Fetch cannot invoke WebSearch, WIPO, Espacenet, or national-office tools, and must not create a target WebSearch round to bypass Feature or round preconditions. A legal exact source or a staged task-relative local PDF must be registered before a new immutable Fetch attempt can continue.
6. Only after public sources fail, call EPO `get_patent_fulltext`. Do not use EPO early merely because the document is not a US patent. Never call EPO fulltext for a CN publication number; OPS fulltext rejects the CN country code.
7. For PDF/image content, run the Fetch OCR bridge exactly once with the task-relative source and candidate paths:

   ```sh
   python3 .agents/skills/fetch-document/scripts/ocr_cli_bridge.py \
     --workspace-root "{workspace_root}" \
     --input-file "{input_file}" \
     --output-file "{candidate_file}" \
     --file-type "{file_type}"
   ```

   Set `file_type` to `pdf` for the downloaded/staged PDF and `image` for an image. The bridge
   passes absolute paths to the configured MCP server and first invokes the
   `mcp__PaddleOCR-VL__paddleocr_vl` backend; only a provider/tool/protocol failure or timeout
   with no candidate invokes `mcp__DeepSeek-OCR-2__paddleocr_vl` once. Copy the bridge's `attempts`
   entries unchanged into the result OCR attempts (`source` is the exact MCP provenance). Do not call either MCP directly or use `tool_search`.
   Preserve claims, abstract, description, readable formulas, and locations of formula gaps.
   Validate readability and completeness, then atomically promote to `fulltext_output_file`.
8. Never replace a bridge/provider failure with a local `python -m paddleocr`, package installation,
   or model download. If both OCR providers fail, including if both OCR MCPs fail, fail closed rather than
   retrying indefinitely.

Every online-acquisition result must show the actual Google Patents attempt, including failures.

### Unavailable public-source handoff

The Fetch role has no WebSearch, WIPO, Espacenet, or national-office tool. When the ordered Google/direct-PDF/patentimages attempts have actually failed or are incomplete and no coordinator-supplied registered exact source or staged local PDF is available, Fetch records each actual attempt and returns the declared `partial` or `failed` result with `file_path: null`. It must not invoke an unavailable tool, use the history check as a substitute, fabricate a provider failure, claim that an uncalled source was exhausted, overwrite or retry the current attempt, or silently create a replacement attempt. The coordinator preserves the failed attempt and may resume only through a legal new immutable attempt after registering the exact source or local PDF; the existing identity, completeness, provenance, and hash gates remain unchanged.

## Completeness gate

- Do not summarize, paraphrase, or rewrite claims or description. Normalize formatting only; preserve the complete available text.
- A page-derived artifact must contain the complete abstract, every claim, and the complete description/embodiments available from the source. A short `Technical Field` / `Background` / `Summary` reconstruction is not the full description.
- If WebFetch or another tool returns only excerpts, do not invent or compress the omitted text. Continue to PDF/OCR or EPO; if no complete source succeeds, return `partial` with `file_path: null`.
- The formal artifact must not contain `validation pending`, TODO, candidate, draft, or similar pending-validation language.
- Set `char_count` to the Unicode character count of the final artifact, not byte length or an estimate.
- `file_path` must exactly equal the task's relative `fulltext_output_file` string.
- `method` must be one of `local_pdf_ocr`, `google_patents_html`, `google_patents_pdf`, `public_pdf`, `epo_mcp`, or `existing_file`; do not invent variants such as `google_patents_web`.

## Bibliographic rules

- Return only verified `publication_date`, `filing_date`, and `priority_dates`, formatted `YYYYMMDD`; use `null`/`[]` when unavailable.
- Do not infer dates from specification prose.
- For `target_patent`, the coordinator creates `task_info.json` and selects `prior_art_cutoff_date`.
- Compute `has_formula` from the normalized text and `formula_count` as the number of `$$` pairs.

## Output facts

Use only the generated result template from the parent Skill. For `target_patent`, set `batch_id` to `null`. For `comparative_docs`, copy `input_origin`, `batch_id`, `source_round_id`, `search_goal`, and `d_result_file` from `doc_task`; preserve null pointers for `user_publication_id` and `user_local_pdf`. Keep the template-provided case `task_id` unchanged and write the candidate publication only as `doc_id`; never create a batch aggregate or global latest file.
