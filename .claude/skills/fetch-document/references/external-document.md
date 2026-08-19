# Registered external document

Use this reference for `external_document` only.

## Validate the input

Require one `external_doc_task` with `external_doc_id`, `source_type`, `fulltext_path`, `url`, and `fulltext_status`. Confirm that it corresponds to an object in the task's registered `prior_art_literature.json`.

Do not search for substitutes or related documents.

## Normalize

1. Resolve relative `fulltext_path` from the task directory. Resolve `./workspace/...` from `{project_path}`.
2. Prefer the registered local file:
   - PDF/image: extract with PaddleOCR-VL into `candidate_file`; if it is unavailable or returns an error, call DeepSeek OCR once with identical arguments (`mcp__DeepSeek-OCR-2__paddleocr_vl` in Claude Code; `DeepSeek-OCR-2_paddleocr_vl` in OpenCode).
   - When the configured OCR workspace root differs from `workspace_root`, use `scripts/prepare_ocr_staging.py` to stage a hash-verified copy under that root; pass only the staged absolute paths to OCR, restore the candidate into the attempt, then clean the isolated staging directory.
   - Record the source, staged, candidate, and cleanup hashes/status in the fetch attempt. Never pass the worktree path to the OCR MCP or change user-level MCP configuration.
   - HTML: extract the document body and normalize to Markdown in `candidate_file`.
   - Markdown/TXT: remove obvious navigation noise and write the candidate.
3. If no local file is available, try only the exact registered URL. Do not expand into keyword or title search.
4. Verify that the candidate is readable and corresponds to the registered object, then promote it to `fulltext_output_file` only after the staged-output hash check.
5. If acquisition, parsing, identity, or readability cannot be established, return `partial` or `failed`; never fabricate content.

## Output

Use only the generated result template from the parent Skill. Set `source_path` to the actual registered local path or exact registered URL used.

Do not decide date admissibility, evidence strength, D1/D2 status, or legal effect.
