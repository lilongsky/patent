# Direct Fetch Bootstrap

## Contract-7 fresh-case initialization

Use this section for new root-review cases. Resolve the case root from the
current checkout's `workspace/<publication_number>` or a case path already
explicitly selected for this task. The source file's parent, current working
directory, and sibling files never determine the case root. For a new case,
initialize only after confirming the exact target is a canonical CN A
publication and no case state/history already exists:

```sh
python3 scripts/start_workflow_case.py \
  --workspace-root "/absolute/path/to/workspace/CN123456789A" \
  --publication-number CN123456789A
```

This creates a schema-3, contract-7 state. It refuses an existing case; do not
use it as a reset or recovery command. Once the state exists, use
[Coordinator Actions v7](coordinator-actions-v7.md): `inspect`, then
`record-intent`, exact `register-material`/`register-candidate` actions as
needed, and `start` for the target `fetch` with `mode: "target_patent"`.
Pass the returned dispatch unchanged, then use `accept` with its exact
`task_key` and `attempt_id`. After selected target Fetch, prepare the case's
task information and continue with Feature and the ordinary source-priority
retrieval pipeline. A direct user-provided candidate never substitutes for
Search/Screen coverage. Read the v7 Fetch route in
[`fetch-document/SKILL.md`](../../fetch-document/SKILL.md).

The remaining detailed helper commands and `comparative_docs` / legacy support
routes below describe the recorded contract-6 direct-Fetch procedure only.
They are historical compatibility instructions; never use them to create or
write a contract-7 case. V7 state changes always use
`scripts/coordinator_action.py`.

## Legacy contract-6 direct-Fetch procedure

This is the coordinator-only input and Fetch bootstrap for a fresh review that
names a target publication and may also name direct publication IDs, local
files, or review support. After the target is selected and `task_info.json` is
built, this route hands control back to the ordinary Feature and source-order
workflow. It does not apply to Search/Screen candidates, papers, WebSearch,
reply documents, or recovery of an existing run.

## Classify inputs before reading them

- A publication number in the user message is an identity input. Preserve it
  as the requested `doc_id`/`publication_number` and route it as
  `user_publication_id` for online Fetch. It is not a filename and does not
  authorize looking for a local PDF.
- A local file is authorized only when the user explicitly supplies that exact
  path (or a helper returns that exact staged copy). Import that path once
  after state initialization, keep the original, and pass only the returned
  case-relative pointer to Fetch. A basename, parent directory, report
  location, glob, `fulltexts/` directory, mtime, or another tool's listing is
  not an input authorization.
- An explicitly paired local target PDF uses `target_patent` with its staged
  `local_pdf_path`. A user-local comparative patent PDF uses
  `comparative_docs` with `input_origin: "user_local_pdf"` and its staged
  `local_pdf_path`. In either case Fetch must check the requested publication
  identity; never derive an identity from the filename or silently change a
  publication kind code such as `A` to `B`.
- A file explicitly supplied as background, terminology, search guidance, or
  a review note uses `review_support_document` and the exact staged path. It
  has no `doc_id`, `external_doc_id`, `NPL:`, prior-art, D1/D2, or common-
  knowledge status. Its parent directory and sibling files are out of scope.
- If a publication ID and a local file are both present without an explicit
  pairing, retain the ID route and do not import or substitute the file. If a
  local PDF has no explicit publication identity, stop at the identity gate;
  do not invent one from its name.

Never list or recursively search an input directory to discover more case
materials. In particular, do not select a sibling PDF because it resembles an
ID in the prompt, and do not replace `CN...A` with `CN...B` (or another family
member) without an explicit user input and a passing Fetch identity check.

## Minimal dispatch order

1. Resolve the case root from the current checkout and initialize/recover its
   state. Only then stage the exact local paths explicitly supplied by the
   user.
2. Register and dispatch the target `target_patent` Fetch using the current
   Fetch-attempt helper. Pass its complete returned envelope unchanged. The
   current helper invocation supplies `--state`, `--expected-revision`,
   `--attempt-id`, `--mode target_patent`, and `--publication-number`; add
   `--local-pdf-path` only for an explicitly paired local target.
3. The startup route ends when the native target Fetch result arrives. The
   registration helper only creates the attempt and envelope; it does not
   validate, accept, or select a result, and a fresh result receives no
   validation exemption. Before reading or selecting that result, switch to
   the normal result/selection route: load the current state contract and the
   relevant `attempt-recovery.md` sections, use the exact state-bound result
   pointer, run the existing Fetch validator and workflow contract validator,
   and apply the state selection gate. Then run `build_task_info.py`.

   This is the handoff point, not the end of the review. Immediately register
   and dispatch the ordinary root `feature` attempt. After a selected
   claim-only Feature v3 is available, resolve `search_source_priority` by
   the existing user/claim-signal rules and enter the normal source pipeline:
   `search -> screen -> fetch -> compare` for the selected patent source, or
   `paper -> pscreen -> fetch -> compare` when paper is preferred. Do not
   assume patent-first and do not use a direct publication Fetch to close or
   replace either source pipeline. A `comparative_docs` Fetch is not
   dispatchable until `task_info.json` exists and is registered exactly once
   in its `input_files`; this is the hard dependency that supplies the case
   publication identity.
4. For each direct publication ID, register one `fetch_{doc_id}` comparative
   attempt with `input_origin: "user_publication_id"`, `batch_id: null`, and
   `d_result_file: null`. The current helper invocation supplies `--mode
   comparative_docs`, `--doc-id`, and that input origin; it derives the task
   key, attempt directory, and complete dispatch envelope. These direct Fetch
   attempts need not delay Feature or the selected source pipeline; register
   and dispatch them only under the existing concurrency and attempt rules.
   Their Compare task waits for selected Feature/task_info and the selected
   Fetch fulltext. Do not manufacture Search/Screen results or treat this
   direct evidence as retrieval coverage. Pass the complete envelope,
   including `doc_task`, to Fetch.
5. For each explicitly paired local patent PDF, register one
   `user_local_pdf` comparative attempt with the helper's `--local-pdf-path`
   and the same complete envelope. A review-support Fetch may run
   independently after state initialization; invoke the helper with `--mode
   review_support_document`, `--support-doc-id`, `--title`, `--source-path`,
   and `--source-sha256`. It remains separate from comparative-document
   evidence and is routed only to specialists that can use it.

After each startup Fetch result arrives, validate and select it through the
normal result/selection route before starting its dependent Compare. For a
direct comparative Fetch, the normal route also requires selected Feature and
`task_info.json`; for a support Fetch, there is no Compare task. The fresh
bootstrap helper only registers and binds the runtime; it does not change the
result contract, create an acceptance shortcut, or authorize skipping the
Feature/Search/Screen pipeline.
Do not load the `patent-evidence-output` skill for this bootstrap: direct user
IDs, local PDFs, and review-support files are not an external prior-art
catalog, common-knowledge loop, or final report. Load that skill only when the
current stage explicitly enters one of those three contracts.

## Coordinator command contract

Use the following commands with placeholders replaced by values returned from
the preceding command or the current state. `<revision>` is always the latest
state revision; never guess it or reuse an old value.

```sh
# Resolve and initialize only the current checkout case.
python3 scripts/start_workflow_case.py \
  --publication-number "{publication_number}" --resolve-only
python3 scripts/start_workflow_case.py \
  --workspace-root "{workspace_root}" \
  --publication-number "{publication_number}"

# Stage only exact paths explicitly supplied by the user.
python3 scripts/prepare_manual_input.py \
  --workspace-root "{workspace_root}" \
  --kind patent_pdf --source "{exact_user_pdf_path}"
python3 scripts/prepare_manual_input.py \
  --workspace-root "{workspace_root}" \
  --kind review_support_document --source "{exact_support_path}"

# Register one fresh Fetch attempt atomically.  The command returns the
# complete task/attempt envelope; keep its task key, paths and new revision.
python3 scripts/start_fetch_attempt.py \
  --state "{workspace_root}/workflow_state.json" \
  --expected-revision <revision> --attempt-id attempt_001 \
  --mode target_patent --publication-number "{publication_number}"

# Before native invocation, run the checked dispatch preflight and use its
# complete JSON envelope unchanged.  Add required/available tool flags only
# for a tool the current coordinator context actually needs and sees.
python3 scripts/prepare_agent_dispatch.py \
  --state "{workspace_root}/workflow_state.json" \
  --workspace-root "{workspace_root}" \
  --task-key "{task_key}" --attempt-id attempt_001

# After the native invocation returns its exact task/session ID, bind it
# atomically before waiting or sending any downstream work.
python3 scripts/update_workflow_state.py \
  --state "{workspace_root}/workflow_state.json" \
  --expected-revision <dispatch_revision> --bind-runtime \
  --task-key "{task_key}" --attempt-id attempt_001 \
  --runtime-task-id "{native_task_or_session_id}"
```

After the target Fetch is validated and selected, run
`python3 scripts/build_task_info.py --workspace-root "{workspace_root}"`,
validate the workflow contract, hand off to the ordinary root Feature and
source-order route described above, and use the latest revision for each next
registration. Direct comparative Fetch registration can be pipelined after
this point, but its Compare waits for selected Feature/task_info and selected
fulltext:

```sh
# Direct publication ID; no Search/Screen artifact is fabricated.
python3 scripts/start_fetch_attempt.py \
  --state "{workspace_root}/workflow_state.json" \
  --expected-revision <revision> --attempt-id attempt_001 \
  --mode comparative_docs --doc-id "{doc_id}" \
  --input-origin user_publication_id

# Explicitly paired local comparative PDF.
python3 scripts/start_fetch_attempt.py \
  --state "{workspace_root}/workflow_state.json" \
  --expected-revision <revision> --attempt-id attempt_001 \
  --mode comparative_docs --doc-id "{doc_id}" \
  --input-origin user_local_pdf --local-pdf-path "{staged_input_file}"

# Exact review-support file; this route is independent of task_info.
python3 scripts/start_fetch_attempt.py \
  --state "{workspace_root}/workflow_state.json" \
  --expected-revision <revision> --attempt-id attempt_001 \
  --mode review_support_document --support-doc-id "{support_doc_id}" \
  --title "{title}" --source-path "{staged_support_file}" \
  --source-sha256 "{sha256}"
```

If initialization returns `WORKFLOW_CASE_RECOVERY_REQUIRED`, an existing
state, or an archive condition, do not retry with another path. Stop the fresh
route and load the recovery references from `patent-workflow` rule 2.
