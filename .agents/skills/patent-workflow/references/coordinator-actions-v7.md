# Coordinator Actions v7

This reference defines the state-action contract for the nine-role root-review chain. It records the usable CLI surface and the required business-role route keys; role prompts and their routed method references still define analysis methods. For a fresh case, first resolve the exact case root and initialize v7 state through [Direct Fetch bootstrap](direct-fetch-bootstrap.md). `inspect` reads an existing v7 state; it does not initialize or migrate a case.

## CLI boundary and common sequence

Use the absolute path to this checkout's `workspace/<case>/workflow_state.json`:

```sh
python3 scripts/coordinator_action.py --state "$STATE" <action> [--payload-json JSON_OBJECT | --payload-file ABS_PATH]
```

`inspect` takes no payload. Other actions accept one JSON object through either payload option. Success prints one JSON object on stdout; failures print `ERROR: ...` on stderr and return nonzero. The CLI and its checked helpers own state transactions, dispatch derivation, result validation, selection, and delivery. Do not reproduce them with direct JSON edits, directory scans, or legacy helpers.

For an existing v7 case, inspect, record the latest user intent, register exact materials/candidates, start only the necessary business roles, and pass each returned dispatch unchanged. After the assigned executor finishes, accept that exact `task_key`/`attempt_id`, then settle phase readiness. A completion message is not acceptance. New attempts in this root-review chain use `contract_version: 7`; the separately routed Reply and proactive-amendment workflows remain on their explicit contract-6 helpers until migrated and do not use this CLI for their attempts.

## Action payloads

The following table lists required fields and supported choices. Optional values are omitted unless they change the requested work.

| Action | Payload |
| --- | --- |
| `inspect` | None. Reads readiness, current intent, source order, and selected pointers. |
| `record-intent` | `instruction`; optional `scope`: `specified_materials`, `all_registered_materials`, or `new_review`; optional `requested_actions`: `resolve`, `fetch`, and/or `compare`; optional `material_ids`; optional `hard_policy` with `attempt_budget`, `provider_call_budget`, `forbidden_sources`, and/or `stop`. |
| `register-material` | Exact `source`; set `source_kind: "file"` for an exact file path, otherwise the source is treated as a reference. Optional `source_type` (`user`, `material_citation`, `retrieval`), `purposes` (`document_review`, `novelty_search`, `gap_search`, `common_knowledge_evidence`), `requested_actions`, `required_by`, `source_round_id`, `doc_type_hint`, and `override_reason`. Returns exact `material_id`, `path`, `sha256`, `media_type`, extracted `candidate_ids`, and for an identical reimport `candidate_ids_reused`, `candidate_ids_new`, and merged purposes. Use the returned path and hash as-is; do not derive a path from the ID. Reimport adds purposes without resetting verified identity, disposition, reason, or obligation status; a conflicting source identity is rejected. |
| `register-candidate` | One exact citation object: `candidate_id`, registered `material_id`, Unicode `source_span`, verbatim `quote`, `observed_identity`, `disposition` (`proceed`, `duplicate`, `irrelevant`, `out_of_scope`, `unresolved`), and a non-empty `reason`. Optional `requested_actions` and `required_by` must match the latest applicable explicit intent. Identity starts `unverified`; only a verified evidence receipt may resolve it. |
| `start` | `agent` plus the role route key(s) below. Optional `executor: {"mode":"specialist"}` or `{"mode":"coordinator"}`; default is `specialist`. `execution_id` is generated if omitted. A real native runtime ID may be supplied only if already observed; otherwise bind the returned attempt to that actual ID through `intervene/bind_runtime`. |
| `accept` | `task_key`, `attempt_id` from the registered attempt/dispatch. Validates the attempt-local official result and then updates selection. |
| `settle` | Empty payload for phase progress. Use `{"full_completion":true}` only when the user asked to complete the case; it returns a phase result with blockers unless every required obligation and completion gate passes. |
| `migrate` | Contract-6 state only: `{"reason":"..."}`. Requires schema 3 and no active attempt; preserves old attempt versions and artifact bytes. |

An explicit `record-intent.requested_actions` replaces the active action set for its stated scope. `register-material` and `register-candidate` inherit the newest applicable explicit `all_registered_materials` or `specified_materials` scope; omitted action fields and prose-only/hard-policy follow-ups do not withdraw it. Registration cannot narrow that scope with an empty payload or `override_reason`; record a newer explicit user intent first. Action arrays have set semantics, so order does not change the scope. The transaction resolves scope when it commits the registration, so an intent recorded during material staging still applies.

### `start` role route keys

The role method is defined by the corresponding `.codex/agents/<role>.toml` and references. These route keys identify the business task; they do not replace its analysis instructions.

Each JSON object below is the payload for `python3 scripts/coordinator_action.py --state "$STATE" start --payload-json '<object>'`. Replace placeholders only with IDs returned by registration/planning actions; run it after its listed dependencies are selected.

| `agent` | Minimal `start` payload and precondition |
| --- | --- |
| `fetch` | `{"agent":"fetch","mode":"target_patent"}` for online target claims; pair `material_id` and the exact returned `local_pdf_path` for a registered target PDF, optionally with `local_parse_only:true`; `{"agent":"fetch","mode":"material_normalization","material_id":"<registered material_id>","purpose":"document_review"}` for normalization; or `{"agent":"fetch","candidate_id":"<registered candidate_id>","purpose":"<registered purpose>"}` for a candidate document. |
| `feature` | `{"agent":"feature"}`; requires the selected target Fetch. Feature remains claim-only. |
| `search` | `{"agent":"search","round_id":"<registered round_id>"}`; source, goal, retrieval-contract marker, input pointers, and any gap `target_features` / `retrieval_target_feature_ids` come from that round's frozen target snapshot. For Web, pass the same optional `strategy` object used to open that round. |
| `screen` | `{"agent":"screen","round_id":"<registered round_id>","task_key":"<planned screen task_key>"}`; a selected patent Search and planned Screen batch are required. |
| `paper` | `{"agent":"paper","round_id":"<registered paper round_id>"}`; for a gap route, its `target_features` are derived from the same round's frozen residual snapshot. |
| `pscreen` | `{"agent":"pscreen","round_id":"<registered paper round_id>"}`; that round's Paper result must be selected. |
| `compare` | `{"agent":"compare","candidate_id":"<registered candidate_id>"}`; requires the candidate's verified identity, selected Fetch, hash-bound full text, and selected claim-only Feature. |
| `judge` | `{"agent":"judge"}`; selected Feature/Compare dependencies are derived and validated. |
| `report` | `{"agent":"report"}`; selected Judge and evidence dependencies are derived and frozen into dispatch. |

`start` returns the authoritative dispatch, including registered `task_key`, `attempt_id`, `attempt_dir`, `output_file`, `input_files`, and role inputs; it also returns a draft pointer where applicable. Use these exact returned values. A registered target PDF is accepted only as the exact returned `material_id` + `path` pair; its current SHA-256 is frozen in `role_io.local_pdf_source` and `selected_inputs`, with source provenance preserved. `local_pdf_source` alone does not mean zero provider calls: only explicit `local_parse_only:true` freezes a local-only rule, permits a zero-call budget, and forbids remote OCR; otherwise the registered PDF may use the approved OCR bridge under the recorded budget but may not be replaced by online full text. Provider-capable attempts are serialized when a finite provider budget applies; `start` does not launch a second provider-capable attempt while one is running. `inspect` reports `{limit, verified_calls_used, unresolved_reservations, remaining, provider_attempt_running}`, where remaining is `limit - verified_calls_used - unresolved_reservations`; dispatch `role_io.provider_calls_remaining` freezes that available call allowance. `provider_calls_accounted` records verified calls on an attempt, while `provider_calls_unresolved` reserves authorized calls whose actual use is not yet known. An unresolved reservation is not free capacity. Search retains provider receipts and its routed assembler. Feature, Screen, Compare, and Judge use the returned preflight template. Fetch, Paper, and PScreen retain their role-specific result and raw-evidence formats. Paper dispatch includes `log_dir`, `known_paper_ids`, `known_dois`, `prior_art_cutoff_date`, `paper_call_ledger_version: 1`, and `paper_call_capture_version: 1`; a gap round also names `previous_h_result_file`, `previous_a_result_files`, `target_features`, `base_docs`, and `previous_a_confirmation`. PScreen's `g_result_file` / `paper_result_file` and `known_dois` bind only to the current round's selected Paper result, not a global or older round. For Report, `dispatch.role_io.selected_inputs` is the selected path/hash allowlist, `dispatch.role_io.selected_evidence_results` binds selected result records, and `dispatch.role_io.report_context` is `{summary, sha256}` over current intent, materials, candidates, obligations, maintenance, and evidence revision. Report may not read workflow state or scan for evidence. The frozen context is checked against current state during acceptance and delivery; changes after dispatch or selection make Report stale and require a fresh report attempt. `accept` strictly validates Report before selecting it and only then publishes root delivery files.

### `intervene` kinds

All kinds require a concise `reason` except `bind_runtime`. An intervention records or carries out one explicit exception; it does not bypass hard policy or evidence checks.

| `kind` | Required fields and effect |
| --- | --- |
| `bind_runtime` | `task_key`, `attempt_id`, real native `runtime_task_id`. Binds the observed runtime; it does not start one. |
| `open_round` | `round_id`, `source` (`patent` or `paper`), `search_goal` (`novelty_search`, `gap_search`, `common_knowledge_evidence`); optional `gap_route_id` and source-specific retrieval marker. Checks user policy and recorded defaults, then registers the authoritative round. For a gap route, it must be the next authorized source; before opening it, the action revalidates the active route and freezes that moment's `remaining_feature_ids` into this round's `target_features` and `retrieval_target_feature_ids`. The route's original `target_feature_ids`, prior valid witnesses, and history remain unchanged. The source may resume a policy-blocked route only after the blocking policy is explicitly cleared. Web uses `open_web_round`, not this action. |
| `register_gap_route` | `gap_route_id`, exact selected `source_result_file`, and `reason`. For selected v7 Compare, `target_feature_ids` is required and must be an explicit subset of selected Feature IDs whose matrix rows are `missing` and listed in `unmatched_features`, or `partial` and listed in `partially_matched_features`. It records `source_evidence.evidence_kind: "compare_feature_selection"` and freezes exactly those selected IDs; other unmatched/partial rows do not become route targets automatically. The Compare schema remains unchanged. Direct-user Compare with a null source round is valid, including a legacy `comparative_docs` Fetch only when the existing v7 Compare adapter normalized its `user_provided` source. For Screen/PScreen, optional `target_feature_ids` defaults only to gap IDs explicitly named by that selected result. Optional `supersedes_route_id` explicitly replaces a current unsuperseded contract-7 route using the current selected source result; the predecessor history must validate and have no active source round/task/runtime marker or outstanding Fetch/Compare obligations. The new target set must include every predecessor target; the action stores the selected task/attempt/result path/hash and target set in its registration decision, links the routes, and starts the replacement with empty witnesses and all replacement targets unresolved. The predecessor's route, witnesses, rounds, and results remain in history with `status: "superseded"`, `status_before_superseded`, `superseded_by_route_id`, and `supersession_reason`; each completed source round is frozen in `archived_source_receipts` with its selected task, attempt, result file, and SHA-256. Its previous coverage is not reused by the new route. After a validated successor covers the predecessor target set, only residual Feature work from an archived attempt that remains selected and passes its historical evidence checks can be resolved through the route chain; independent blockers and required Fetch/Compare obligations remain active. Optional `confidence` is `high`, `medium`, or `low` (default `low`); optional nonempty `reason_codes` uses `algorithm_or_mathematical_mechanism`, `scientific_measurement_or_relation`, `device_structure_or_relationship`, `manufacturing_or_process`, `engineering_control_or_integration`, or `mixed_or_uncertain_default` (default). Freezes the selected evidence, target features, and effective source order. A reasoned `adjust_default.source_order` takes precedence; otherwise a resolved legacy patent/paper priority may be inherited. |
| `plan_screen_batches` | `round_id`; plans batches from the currently selected patent Search result. The returned `screen_task_keys` are the inputs to Screen `start`. |
| `record_retrieval_artifacts` | `task_key`, `attempt_id`, `artifacts: [{path, sha256}, ...]`, `reason`. Registers exact Search raw receipts under that attempt and updates verified call/round counters before assembly. |
| `close_round` | Successful closure uses `round_id`, `reason`; it requires selected Search queries and planned Screen batches complete without unavailable/unknown required work, and every queued full text has selected Fetch+Compare. A novelty round also needs its no-residual coverage gate; a registered gap route may carry exact residual Feature IDs from this round's frozen target snapshot to the next authorized source after the current source's query and evidence queue are complete. Residual IDs outside the round snapshot are rejected, not filtered out. The route's earlier validated witnesses remain intact. The route transition is recorded in the same close transaction. An explicit failed Patent gap-source closure additionally requires `source_status: "failed"` and `terminal_receipt: {task_key, attempt_id, failure_signature}`; use this only after that latest Search attempt was terminalized by `end_local_execution` or exact `terminate_runtime`. It verifies the no-output failure signature, registered raw EPO hashes/provider ledger, local-ending evidence or native runtime/recovery binding, no active marker, no planned Screen, and no pending Fetch/Compare queue. One terminalized failure alone does not close the source. The action atomically marks the round, loop, and Patent source failed and routes to the next allowed frozen source, retaining verified usage and unknown budget reserve. |
| `record_paper_artifacts` | `task_key`, `attempt_id`, `reason`. Reads that running v7 Paper attempt's completed result, validates its nonempty `evidence_manifest` paths/hashes and ledger/capture against the attempt, then registers those exact artifacts and derives provider-call count from its `api_calls`. Call before accepting Paper. |
| `close_paper_round` | `round_id`, `reason`; closes only after the round's selected Paper and PScreen finish, required query positions are handled without unavailable/unknown evidence, and every `need_fulltext` item is backed by selected Fetch and Compare. A novelty round must pass its no-residual and complete-coverage gate. For an active gap route, this Paper round's target snapshot is the route's revalidated `remaining_feature_ids` at open time. It may close with the exact residual subset still unresolved in that snapshot and advance to the next authorized source; residual IDs outside the snapshot are rejected, not silently dropped. Earlier route witnesses remain intact. The selected Compare feature matrix, not PScreen coverage labels alone, proves new coverage. If residual IDs remain, this closes the Paper source and leaves the overall gap route open; if the route's original targets are all covered by validated witnesses, normal route completion applies. Identifier matching uses declared PScreen `doc_id`/DOI/URL/source URL/title plus the registered candidate identity; a v7 Fetch must be hash-bound to that round's selected PScreen result. It does not join by filename or inferred alias. The route transition is recorded in the same close transaction. |
| `open_web_round` | `source: "web"`, `round_id` (`web_round_NNN`), `search_goal` (`novelty_search` or `gap_search`), non-empty `reason`; gap rounds also require `gap_route_id`. Optional `target_feature_ids` must exactly match the currently selected Feature's target IDs; optional `strategy` is an object used by the Search attempt. Registers Web retrieval marker 1 and freezes the current `source_order`, selected Feature, task info, cutoff, and Web dispatch inputs. The attempt remains contract 7. |
| `record_web_artifacts` | `task_key`, `attempt_id`, `artifacts: [{path, sha256}, ...]`, `reason`. Registers the exact attempt-local Web receipts returned by the dispatch. |
| `close_web_round` | `round_id`, `reason`; closes after an accepted successful attempt or a typed failed attempt has been terminalized. For a registered gap route, closure advances the next source or terminates the route in the same checked state transition. A successful selected Web candidate must be bound to its exact result path/hash before a retrieved URL can start Fetch. A failed/blocked Web round can be retried only under a fresh round ID, a non-empty strategy distinct from prior attempt strategies, and the recorded round/retry/provider budgets; the failed round and receipts remain immutable. |
| `adjust_default` | `field` (`retry_limit`, `round_limit`, `source_order`), `value`, `reason`. Records a default-policy change. |
| `resolve_identity` | `candidate_id`, `verification` with `status: "verified"`, typed `resolved_identity`, exact `evidence_path`, and matching `evidence_sha256`. Resolves only the cited candidate. |
| `candidate_disposition` | `candidate_id`, `disposition`, `reason`. Disposition alone does not fulfill an explicit Fetch/Compare obligation. |
| `explain_obligation` | `obligation_id`, `reason`. An explicit-all Fetch/Compare obligation remains blocked until the requested action is done or a hard boundary is recorded. |
| `reopen_selection` | `task_key`, `reason`; requires no running marker for that selected task. |
| `terminate_runtime` | `task_key`, `attempt_id`, exact `runtime_task_id`, `runtime_generation`, and `reason`; optional `terminal_status` (`failed` or `interrupted`, default `interrupted`) and typed `failure_code`. Call only after the native runtime is independently confirmed terminated. `interrupted` is only for no official output; `failed` with an official result requires its role validator and is retained without selection. |
| `end_local_execution` | `task_key`, `attempt_id`, required `failure_code` and `reason`; optional `terminal_status` (`failed` by default, or `interrupted`), paired `evidence_path`/`evidence_sha256`, and boolean `provider_calls_not_started`. `interrupted` is only for no official output. For a failed attempt with official output, exact bytes/hash must pass its role validator and remain unselected. It cannot terminalize a successful official result as failure or skip `accept`. `provider_calls_not_started: true` is accepted only for a coordinator execution with no native binding, no official output, zero accounted calls, and no registered provider evidence; otherwise unverified authorized allowance remains reserved in `provider_calls_unresolved`. Paper's `failed_mcp_unavailable` route is limited to a registered running v7 coordinator Paper attempt and a G result whose status and error code match; it checks task/case/round/goal and frozen input bindings, ledger/capture version 1, attempt-local evidence-manifest path/hash, empty ledger/receipts, and zero API/candidate counters. It records official and raw hashes, marks the Paper attempt/round/loop failed, clears the running marker, and selects nothing. A successful G result cannot use this route. |
| `maintenance` | `reason`; optional `task_key` and `scope` (defaults to `local`). Records an engineering item while allowing unrelated work to continue. |
| `resolve_maintenance` | `maintenance_index`, validation `evidence_path`, matching `evidence_sha256`, `reason`. Closes that recorded maintenance item. |
| `deliver_report` | Optional `task_key` (defaults to `report`); `reason`. Delivers only a currently valid selected Report whose frozen context still matches current state. Re-delivery is byte-identical and rejects a conflicting root file. |

Gap routes freeze one effective patent/paper/Web source order. Explicit `adjust_default.source_order` wins over a legacy global patent/paper priority; without an explicit v7 adjustment, a resolved legacy priority may supply that subsequence. Registration checks every source: forbidden sources are marked `blocked` with a skip reason, while a stop or exhausted attempt/provider budget records a `policy_block` for later resumption after explicit policy changes. A matching `open_round` or `open_web_round` resumes the next authorized source; close actions perform the ordered transition in the same state transaction, so there is no separate advance action. Each completed source can add a `coverage_witnesses` entry containing the covered target IDs and exact selected evidence pointers (task, attempt, result path, and SHA-256); these witnesses are revalidated against current selected results, and changed hashes or selections invalidate a witness and block route progress/completion. Patent witnesses bind the accepted Search and Screen outputs; covered IDs may come from the selected Screen `coverage_observations.covered_feature_ids` and selected Compare feature matrices after required queues close. Paper and Web coverage require source-round-bound selected Fetch+Compare feature matrices; bare `coverage_complete` or PScreen coverage labels are not proof. When the witnesses cover every target ID, the route records `completion_reason: "covered_by_ordered_source"`, sets `remaining_feature_ids` to `[]`, and marks later sources `not_needed`. Otherwise, closure advances to the next authorized source with exact residual IDs, or records `all_sources_terminated` and keeps the unresolved gap in phase readiness if every source is terminal. That terminal-with-gap state retains any valid partial witnesses but does not claim full coverage.

If a later explicit re-review changes the selected origin of a previously completed or active route, the old route's selected pointers and witnesses become stale and continue to block completion until a checked replacement is registered. Pass `supersedes_route_id` to `register_gap_route` with the current selected source result and an explicit reason. The replacement must retain all predecessor target IDs, bind to the current selected task/attempt and exact hash, and start with no witnesses and all its targets unresolved. The predecessor keeps its previous status, route history, and evidence under `status: "superseded"`; its witnesses and completed source receipts are retained in `archived_source_receipts` for audit but never count toward the replacement. The completion validator treats a predecessor as historical only when its contract-7 successor link and registration decision validate; otherwise stale evidence remains a blocker.

There is no state-only `cancel` intervention. To stop new work, record the user's stop in `record-intent` with `hard_policy.stop: true`. To cancel an already running native task, use its real runtime control, confirm termination, then call `terminate_runtime` with the observed runtime ID and generation; the state action does not cancel the process. Use `end_local_execution` only for an actual local coordinator execution. It can record an interruption with no official output; report `provider_calls_not_started: true` only when its zero-start conditions are proven. Otherwise the unverified remainder stays reserved and reduces the budget available to other attempts. Never claim a process ended based only on a missing output file. A v7 Web service failure with no candidates is a failed Web receipt and can close that round; a zero-call count is accepted only when the exact receipt proves the local missing-credential condition. Retry only as a new immutable round with a changed strategy and within the recorded limits.

## Minimal command examples

The following sequence assumes bootstrap has initialized a new v7 case. Replace `STATE` with that case's absolute `workflow_state.json`. Copy IDs and exact dispatch fields from each command's returned JSON; angle-bracket values below are explanatory placeholders, not literal JSON.

```sh
STATE="/absolute/path/to/this-checkout/workspace/example/workflow_state.json"

python3 scripts/coordinator_action.py --state "$STATE" inspect
python3 scripts/coordinator_action.py --state "$STATE" record-intent --payload-json '{"instruction":"Review the supplied patent citation","scope":"all_registered_materials","requested_actions":["fetch","compare"]}'
python3 scripts/coordinator_action.py --state "$STATE" register-material --payload-json '{"source":"CN115034454A","source_kind":"reference","source_type":"user","purposes":["document_review"],"requested_actions":["fetch","compare"],"required_by":"user_explicit_all"}'
python3 scripts/coordinator_action.py --state "$STATE" start --payload-json '{"agent":"fetch","candidate_id":"<candidate_id from register-material>","purpose":"document_review","executor":{"mode":"coordinator"}}'
# Execute using the exact returned dispatch, then accept its registered task/attempt IDs.
python3 scripts/coordinator_action.py --state "$STATE" accept --payload-json '{"task_key":"<task_key from dispatch>","attempt_id":"<attempt_id from dispatch>"}'
python3 scripts/coordinator_action.py --state "$STATE" settle
```

For a user-supplied local PDF of the case target, import that exact file first, then copy the returned material ID and staged path into `start`. The coordinator will recheck the PDF bytes and dispatch hashes; Fetch must still verify the target publication number, application number, and title from the document. `local_parse_only:true` is an explicit no-network/no-remote-OCR policy and requires local parsing to suffice. If omitted, local PDF acquisition remains provider-capable and must fit the actual provider budget.

```sh
TARGET_PDF="/absolute/path/to/the-user-supplied-target.pdf"
MATERIAL_PAYLOAD=$(python3 -c 'import json,sys; print(json.dumps({"source":sys.argv[1],"source_kind":"file","source_type":"user","purposes":["document_review"]}))' "$TARGET_PDF")
MATERIAL_RECEIPT=$(python3 scripts/coordinator_action.py --state "$STATE" register-material --payload-json "$MATERIAL_PAYLOAD")
MATERIAL_ID=$(printf '%s' "$MATERIAL_RECEIPT" | python3 -c 'import json,sys; print(json.load(sys.stdin)["material_id"])')
LOCAL_PDF_PATH=$(printf '%s' "$MATERIAL_RECEIPT" | python3 -c 'import json,sys; print(json.load(sys.stdin)["path"])')
TARGET_FETCH=$(python3 -c 'import json,sys; print(json.dumps({"agent":"fetch","mode":"target_patent","material_id":sys.argv[1],"local_pdf_path":sys.argv[2],"local_parse_only":True,"executor":{"mode":"coordinator"}}))' "$MATERIAL_ID" "$LOCAL_PDF_PATH")
python3 scripts/coordinator_action.py --state "$STATE" start --payload-json "$TARGET_FETCH"
```

For a selected result with an explicit gap, record the source order, register the exact result pointer, and open the first authorized route source. When the selected source is Compare, choose and pass the exact missing/partial Feature IDs that should receive follow-up; an ordinary Compare result does not create a global gap on its own.

```sh
python3 scripts/coordinator_action.py --state "$STATE" intervene --payload-json '{"kind":"adjust_default","field":"source_order","value":["patent","paper","web"],"reason":"Start this specific coverage gap with the patent search path, then retain paper and web as ordered fallbacks."}'
python3 scripts/coordinator_action.py --state "$STATE" intervene --payload-json '{"kind":"register_gap_route","gap_route_id":"gap_001","source_result_file":"<exact selected Screen/PScreen/Compare output_file>","target_feature_ids":["F3"],"reason":"Select F3 for follow-up because this exact source leaves it unresolved."}'
python3 scripts/coordinator_action.py --state "$STATE" intervene --payload-json '{"kind":"open_round","round_id":"gap_patent_01","source":"patent","search_goal":"gap_search","gap_route_id":"gap_001","reason":"Run the first source authorized by the registered gap route."}'
python3 scripts/coordinator_action.py --state "$STATE" start --payload-json '{"agent":"search","round_id":"gap_patent_01","executor":{"mode":"coordinator"}}'
# After an explicit re-review selected a new Compare result, register a fresh route linked to the stale route.
python3 scripts/coordinator_action.py --state "$STATE" intervene --payload-json '{"kind":"register_gap_route","gap_route_id":"gap_002","source_result_file":"<new selected Compare output_file>","target_feature_ids":["F3"],"supersedes_route_id":"gap_001","reason":"The new selected Compare needs a fresh route and fresh coverage for F3."}'
python3 scripts/coordinator_action.py --state "$STATE" intervene --payload-json '{"kind":"open_round","round_id":"gap_patent_02","source":"patent","search_goal":"gap_search","gap_route_id":"gap_002","reason":"Search the replacement route from its newly selected Compare evidence."}'
```

The Web adapter is independent of the legacy contract-6 fallback fields. Its retrieval marker is 1 while its attempt is contract 7; it freezes the recorded source order and does not remove required patent or paper coverage. The order can include Web first when the coordinator records that default change with a reason:

```sh
python3 scripts/coordinator_action.py --state "$STATE" intervene --payload-json '{"kind":"adjust_default","field":"source_order","value":["web","patent","paper"],"reason":"A bounded public-web lead check is the best first probe for this specific question; normal patent and paper coverage remains required."}'
python3 scripts/coordinator_action.py --state "$STATE" intervene --payload-json '{"kind":"open_web_round","source":"web","round_id":"web_round_001","search_goal":"novelty_search","reason":"Run the recorded Web-first probe against the selected claim-only target."}'
python3 scripts/coordinator_action.py --state "$STATE" start --payload-json '{"agent":"search","round_id":"web_round_001"}'
```

After the Search executor returns, register only the exact receipt paths and hashes in the returned dispatch, then use `accept` for success or `end_local_execution` for a validated typed failure before `close_web_round`. Only a local missing-`MINIMAX_API_KEY` receipt with its matching raw/official bytes and registered hash permits an omitted provider-call count to mean zero; all other query receipts require an explicit actual count.

The same `start` entry accepts each business role's minimal registered route payload from the table above. For example, after `plan_screen_batches`, pass one returned `screen_task_key`; after a round's Paper result is selected, start PScreen with that round ID. Feature, Judge, and Report need only their `agent` field because their dependencies are derived from selected state.

Three source-provenance entry paths use the same registered candidate and Fetch interface:

```sh
# Direct user-provided publication ID (the returned candidate has provenance=user).
python3 scripts/coordinator_action.py --state "$STATE" register-material --payload-json '{"source":"CN115034454A","source_kind":"reference","source_type":"user","purposes":["document_review"],"requested_actions":["fetch","compare"]}'
python3 scripts/coordinator_action.py --state "$STATE" start --payload-json '{"agent":"fetch","candidate_id":"<candidate_id>","purpose":"document_review"}'

# Citation in one exact user-supplied file (the extracted citation has provenance=material_citation).
python3 scripts/coordinator_action.py --state "$STATE" register-material --payload-json '{"source":"/absolute/path/to/user-supplied-report.md","source_kind":"file","source_type":"user","purposes":["document_review"],"requested_actions":["fetch","compare"]}'
python3 scripts/coordinator_action.py --state "$STATE" start --payload-json '{"agent":"fetch","candidate_id":"<candidate_id from exact-file registration>","purpose":"document_review"}'

# Candidate URL from an accepted Web round; retrieval provenance is bound to that exact round.
python3 scripts/coordinator_action.py --state "$STATE" register-material --payload-json '{"source":"https://example.org/paper","source_kind":"reference","source_type":"retrieval","source_round_id":"web_round_001","doc_type_hint":"external","purposes":["novelty_search"],"requested_actions":["fetch"]}'
python3 scripts/coordinator_action.py --state "$STATE" start --payload-json '{"agent":"fetch","candidate_id":"<candidate_id from retrieval registration>","purpose":"novelty_search","doc_type":"external"}'
```

The retrieval example runs only after the referenced Search/Web result is successfully selected. For Web, `close_web_round` records its selected result path/hash; a failed or unselected Web attempt cannot supply a retrieval candidate. A material's multiple `purposes` are recorded at registration, while each Fetch attempt uses one purpose.

Resolve a single ambiguous candidate only from a real, hash-verified identity receipt:

```json
{
  "kind": "resolve_identity",
  "candidate_id": "<registered candidate_id>",
  "reason": "The exact publication identity is confirmed by the cited official record.",
  "verification": {
    "status": "verified",
    "resolved_identity": {"kind": "publication_number", "value": "CN115034454A"},
    "evidence_path": "evidence/identity-record.html",
    "evidence_sha256": "<sha256 of those exact bytes>",
    "source": "official publication page"
  }
}
```

Record a user stop separately from an already running runtime. The stop blocks new attempts; after the native runtime has actually been cancelled and confirmed ended, use its exact binding to terminalize that attempt:

```sh
python3 scripts/coordinator_action.py --state "$STATE" record-intent --payload-json '{"instruction":"Stop further work","scope":"new_review","hard_policy":{"stop":true}}'
python3 scripts/coordinator_action.py --state "$STATE" intervene --payload-json '{"kind":"terminate_runtime","task_key":"<task_key>","attempt_id":"<attempt_id>","runtime_task_id":"<real native ID>","runtime_generation":1,"reason":"Native cancellation was confirmed."}'
```

Terminalizing a failed no-output Search attempt does not itself hand off a Patent gap source. For the latest failed Search on an active v7 Patent gap round, after the checks in the `close_round` table pass, explicitly close that source with its recorded failure signature:

```sh
python3 scripts/coordinator_action.py --state "$STATE" intervene --payload-json '{"kind":"close_round","round_id":"gap_patent_01","source_status":"failed","terminal_receipt":{"task_key":"search:gap_patent_01","attempt_id":"attempt_001","failure_signature":"<recorded failure signature>"},"reason":"The latest Search attempt ended without an official result; hand off this source under the frozen route order."}'
```

For explicit migration, first inspect the contract-6 state and resolve all active attempts. Migration is a top-level action (not an `intervene` kind):

```sh
python3 scripts/coordinator_action.py --state "$STATE" migrate --payload-json '{"reason":"Explicitly moving this quiescent case to the v7 action contract."}'
```

The migration keeps historical attempt versions and bytes unchanged. Never manually change a version field.

## Evidence and completion boundaries

Material provenance (`user`, `material_citation`, `retrieval`) and analytical purpose (`document_review`, `novelty_search`, `gap_search`, `common_knowledge_evidence`) are separate. One exact imported material may serve multiple purposes. A direct identifier or citation can start the requested Fetch/Compare work but never creates a Search receipt, Screen, PScreen, or WebSearch result. Preserve each citation's material ID, exact source span, and original quote while resolving its publication identity independently. Ordinary “may refer to” instructions permit autonomous relevance selection; explicit “all” requires per-item disposition and every explicitly requested action. Disposition does not settle a requested Fetch/Compare.

User budgets, forbidden sources, stop instructions, provider technical limits, exact evidence paths and hashes, publication identity/date checks, and claim-only scope are hard constraints. Retry/round/source-order defaults can be adjusted with a reason. Do not repeat the same failed input under the same ineffective strategy. A full-text change makes dependent Judge and Report stale; late results remain attached to their original attempt and cannot replace a newer selection. `settle` distinguishes required user work from evidence readiness and must not claim full completion while a required obligation is open.

For recovery identity, see [Attempt recovery](attempt-recovery.md); for v7 patent Search/Screen procedures, see [Patent rounds](patent-rounds.md); for exact source/citation handling, see [Material Intake v7](material-intake-v7.md). These references define their applicable version boundary and route v7 state changes back through this action interface.
