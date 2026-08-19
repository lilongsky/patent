---
name: fetch-document
description: Fetch and normalize exactly one patent, DOI paper, or registered external evidence document for the patent-review workflow. Use only inside the fetch subagent after the coordinator has created an immutable single-document attempt with explicit input and artifact paths.
---

# Fetch one document

Read exactly one mode reference before using any acquisition tool:

- `target_patent` or `comparative_docs`: read [references/patent-fulltext.md](references/patent-fulltext.md).
- `paper_doi`: read [references/paper-doi.md](references/paper-doi.md).
- `external_document`: read [references/external-document.md](references/external-document.md).
- `case_document`: read [references/case-document.md](references/case-document.md).

Do not read references for other modes. The fetch agent's common hard constraints remain authoritative.

For every mode:

1. Process one document and one immutable attempt.
2. Record every actual source/tool attempt in order.
3. Write downloaded or extracted content to `candidate_file` first when validation is required.
4. Promote only validated, complete content to `fulltext_output_file`; never promote a candidate carrying pending-validation language.
5. Require an absolute `workspace_root`. Resolve every task-relative input and output path under it for actual tool calls, and fail closed if a path is absolute, escapes that root, or depends on the process cwd.
6. A user file outside `workspace_root` must first be imported with `scripts/prepare_manual_input.py`; agents accept only its returned task-relative `input_file` and SHA-256, never the original absolute path.
7. Never perform relevance scoring, feature comparison, or legal analysis.
8. Echo `output_file`, `candidate_file`, and `fulltext_output_file` exactly as task-relative paths; never convert them to absolute paths in result JSON.
9. Before writing status JSON, run `python3 .claude/skills/fetch-document/scripts/validate_fetch_result.py --workspace-root {workspace_root} --result-file {workspace_root}/{output_file} --mode {mode} --task-key {task_key} --attempt-id {attempt_id} --fulltext-output-file {fulltext_output_file} --print-template`. For `comparative_docs`, append exactly one `--input-origin <screen_selected|user_publication_id|user_local_pdf>` from the task; the generated template binds `task_id` to `task_info.json.publication_number` and must retain that value. Treat that generated template as the only field contract; references contain no competing schema. Legacy comparative results without `input_origin` remain read-only inputs, but a new CLI-generated result may not omit it.
10. Fill every template key, keep unavailable values as `null`, and give every `attempts` item `source` and `status`. Write with Write, then rerun the same command without `--print-template`. A nonzero exit means the attempt is incomplete: correct the JSON and rerun before reporting.
