# Registered external document

Use this reference for `external_document` only.

## Validate the input

Require one `external_doc_task` with `external_doc_id`, `source_type`, `fulltext_path`, `url`, and `fulltext_status`. Confirm that it corresponds to an object in the task's registered `prior_art_literature.json`.

Do not search for substitutes or related documents.

## Normalize

1. Resolve the case-relative `fulltext_path` beneath `workspace_root`. A user file must first be imported with `scripts/prepare_manual_input.py --kind external_document`; `./workspace/...`, project-relative, absolute, and escaping paths are invalid for new entries.
2. Prefer the registered local file:
   - PDF/image: extract with PaddleOCR-VL using the explicit `workspace_root` and absolute paths under that case root; if it is unavailable or returns an error, call DeepSeek OCR once with identical arguments (`mcp__DeepSeek-OCR-2__paddleocr_vl` in Claude Code; `DeepSeek-OCR-2_paddleocr_vl` in OpenCode).
   - Keep any hash-verified OCR staging, candidate, and restored artifact under the exact `workspace_root`; never use a global configured OCR root, process cwd, or a guessed sibling case.
   - Record the source, staged, candidate, and cleanup hashes/status in the fetch attempt. Never pass the worktree path to the OCR MCP or change user-level MCP configuration.
   - HTML: extract the document body and normalize to Markdown in `candidate_file`.
   - Markdown/TXT: remove obvious navigation noise and write the candidate.
3. If no local file is available, try only the exact registered URL. Do not expand into keyword or title search.
4. Verify that the candidate is readable and corresponds to the registered object, then promote it to `fulltext_output_file` only after the staged-output hash check.
5. If acquisition, parsing, identity, or readability cannot be established, return `partial` or `failed`; never fabricate content.

## Output

Use only the generated result template from the parent Skill. For a local source, set `source_path` to the exact `manual_inputs/external_document/<sha256>.<suffix>` path returned by staging and keep it in the state attempt's `input_files`; for a URL source, record the exact HTTPS URL used.

Do not decide date admissibility, evidence strength, D1/D2 status, or legal effect.
