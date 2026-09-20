# CN115345132A live retrieval replay

This note records the bounded, user-authorized replay for `CN115345132A` at
cutoff `20220816`. It is evidence for the selected Search, Screen, Fetch and
Compare pointers; it is not a patentability opinion or an overall recall
measurement. The replay did not disclose any known-positive publication number
to Screen. The current main-case snapshot is workflow revision 73. Round 001
is complete after both selected Compare results were confirmed. Round 002 is
also state-complete after its fresh Compare attempt-002 results were selected
and confirmed. The gap Search result is state-selected, but the captured relay
shows that its third
serialized EPO call ended with an outer HTTP 200 and an empty/incomplete final
function item (`response-0723.sse`); treat the gap Search as a provisional,
partial two-query observation rather than a clean completed query set. Its
four-candidate downstream Screen is selected; both optional Fetches and both
fresh attempt-002 Compare results are selected.

## Reproduction pointers

Main-case paths below are relative to
`workspace/replay_20260920_CN115345132A/`; independent retention paths are
relative to `workspace/screen_retention_20260920_CN115345132A/`. Repository
diagnostic paths begin with `.local/`; the original selected Compare path begins
with `../patent/workspace/`. The authoritative main-case state is
`workspace/replay_20260920_CN115345132A/workflow_state.json`; the captured
coordinator/runtime stream is
`.local/case-replay/20260920-CN115345132A/events-capture5.jsonl`; the revision-50
runtime binding continuation is captured in
`.local/case-replay/20260920-CN115345132A/events-capture7.jsonl`; the stopped
capture-8 Compare history is in
`.local/case-replay/20260920-CN115345132A/events-capture8.jsonl`, and the fresh
attempt-002 continuation is in
`.local/case-replay/20260920-CN115345132A/events-capture9.jsonl`. Read selected
pointers from state before reading a result. The live provider was not called by
this evidence task. The completed capture outputs are
`.local/case-replay/20260920-CN115345132A/replay_report_capture9.md` and
`.local/case-replay/20260920-CN115345132A/replay_metrics_capture9.json`.

The tracked paired-query plans and the replay commands are documented in
[`retrieval-recall-investigation.md`](retrieval-recall-investigation.md) and
[`retrieval-recall-results.json`](retrieval-recall-results.json). The ignored
raw EPO evidence paths below are immutable diagnostic inputs, not portable
fixtures. A separate provider-free runtime reassembly smoke receipt is under
`.local/diagnostics/search-runtime-reassembly-20260920-run2/`; it retained the
raw source/evidence and only rebased the isolated request output path. The final
workflow suite passed 1128 tests, skipped 1 and ran 793 subtests in 42.67
seconds. These are implementation checks, not additional retrieval or recall
evidence.

## Search result and query evidence

Search `attempt_004` is the selected Search result. It completed one substantive
round with three EPO provider range calls and 114 deduplicated candidates. Its
result is `attempts/search_novelty_search/attempt_004/result.json`.

| query | purpose | total / returned | provider calls | evidence |
| --- | --- | ---: | ---: | --- |
| `ta=template* AND ta=rule* AND (ta=PDF OR ta=Word) AND (ta=extract* OR ta=structur*)` | native expression proxy | 109 / 109 | 2 | `attempts/search_novelty_search/attempt_004/evidence/proxy.json` |
| `(ta=XML prox/distance<=5 ta=rule*) AND (ta=pars* OR ta=extract*) AND (ta=data prox/distance<=5 ta=object*)` | functional chain | 5 / 5 | 1 | `attempts/search_novelty_search/attempt_004/evidence/functional_chain.json` |

The first query placed `CN113761873A` at rank 10 and
`CN112632943A` at rank 18. The second query contained neither of those
publication numbers. Search attempts 001–003 remain failed history
(`native_session_not_found`, `EPO_EMPTY_ARGUMENT_EOF`, and
`native_runtime_not_found`); they are not counted as additional substantive
rounds.

The paired raw checks independently reproduce the query-level contrast. The
new proxy evidence is at
`.local/epo-probe/workspace/paired_20260920_cn115345132a_new_proxy/evidence/<sha>.json`
and returns 109 results. The accepted old XML-plus-memory evidence is at
`.local/epo-probe/workspace/paired_20260920_cn115345132a_old_xml_and_memory/evidence/<sha>.json`
and returns 19. Neither old result contains `CN113761873A` or
`CN112632943A`; the new result contains both at ranks 10 and 18. The stricter
old XML/rule-cache evidence returns zero and also contains neither. Exact
hashes and byte sizes are retained in the companion JSON. This is a bounded
query-level improvement, not an overall recall percentage.

The round-002 gap Search artifact was state-selected at revision 56 from two
preserved raw EPO query artifacts. `native_cell_proximity.json` returned 4/4
results in one provider call; `machine_xml_template.json` returned 0/0 in one
call. A semantic handoff was generated, then the third serialized EPO query
call ended with `EPO_EMPTY_ARGUMENT_EOF`: the relay capture shows no argument
deltas and an empty/incomplete final function item despite the outer HTTP 200.
The state and published Search result are marked completed, while this replay
interprets the captured query coverage as provisional because only two query
tracks have usable raw results. The state-selected Search result is
`attempts/search_gap_search_gap_route_001/attempt_001/result.json`; its
four-candidate downstream Screen is selected at revision 60. Both optional
candidates then passed Fetch and were selected. Fresh Compare attempt-002
results are selected and confirmed at revision 73. `CN113361257A` has confidence
.86, low D1 strength, no full/equivalent feature matches and nine partial
matches; `CN110705213A` has confidence .80, low D1 strength, no full/equivalent
matches and eight partial matches. Neither destroys novelty. These gap artifacts
are not added to the round-001 candidate or recall totals. The selected Compare
quote audit found all 19/19 cited passages in the selected full text: 10/10 for
`CN113361257A` and 9/9 for `CN110705213A`.

## Screen inputs and judgments

The Search candidate set was mechanically split into 80 and 34 candidates.
The selected batch input files are:

* batch 1, selected Screen `attempt_003`:
  `attempts/screen_round_001/batch_1/attempt_003/candidate_input.json`;
* batch 2, selected Screen `attempt_002`:
  `attempts/screen_round_001/batch_2/attempt_002/candidate_input.json`.

Exact byte counts and hashes are retained in the companion JSON.

The selected Screen results are valid and preserve every candidate exactly
once:

| batch | selected result | candidates | high | low | not relevant | need full text | optional full text |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | `screen_round_001/batch_1/attempt_003/result.json` | 80 | 0 | 2 | 78 | 0 | 2 |
| 2 | `screen_round_001/batch_2/attempt_002/result.json` | 34 | 0 | 2 | 32 | 0 | 2 |

Batch 1 kept `CN114842483A` (score .62) and `CN113761873A` (score .68) as
optional clues. Batch 2 kept `CN112632332A` (.62) and `CN101055578A` (.55).
The accepted Search coverage remained F1/F3/F7/F8/F11, with 15 semantic
essentials still unsearched; both selected Screen results set
`re_search_needed=true` and `novelty_stop_blocker=true`.

The selected batch 1 result places `CN112632943A` in `not_relevant` by its
publication ID alone. The prior correction draft, retained at
`attempts/screen_round_001/batch_1/attempt_002/result.preflight.json`, placed
the same candidate in `low_relevance` with score .50 and
`optional_fulltext`. That draft matched the abstract proxy features F3/F7/F8
and described missing F1/F2/F10/F11. The current result therefore loses a
known partial lead at Screen; it does not prove that the document is
irrelevant.

The selected round-002 Screen result is
`attempts/screen_round_002/batch_1/attempt_001/result.json`. It assessed all
four gap-search candidates in one published attempt: 0 high, 4 low, 0 not
relevant, 0 need-fulltext and 2 optional-fulltext. The optional candidates are
`CN113361257A` and `CN110705213A`; both were dispatched as separate bounded
Fetch tasks with `input_origin=screen_selected`, and both Fetches are selected at
the revision-66 snapshot. The other two candidates remain in the low-relevance
partition without a Fetch registration. The same attempt had one counted repair:
the initial publish path returned `repair_required` with business-validation
errors, then the corrected draft passed the validator and was published through
the normal `prepare_agent_result.py --publish` path. This is a gap-search Screen
result, not known-positive recovery evidence.

The old batch 1 correction attempt also preserved a real template defect
history: its preflight classified 3 high, 10 low and 67 not relevant, but
publishing exhausted repair because the then-current template rejected the
required `unassessed` partition. The selected attempt 003 reran the same 80
candidate slice after that repair. The coordinator's all-round exploration
limit is two optional full-text selections; it is not a rule that each Screen
may retain only two low/optional clues. The current 2-item optional partition
alone does not prove that the model misread that limit, but comparison with
the prior draft and the selected Compare below shows that the new Screen was
too aggressive for this known partial proxy.

One captured request (0283) opened the sibling batch 2 input/result while
performing a cross-batch de-duplication check, printing only an empty
intersection, counts and three not-relevant IDs. It did not print the sibling
abstracts into the model context. This is an observed extra file read and is
reported as such; it is not evidence that 34 sibling abstracts contaminated
batch 1. The current Screen contract now states that cross-batch de-duplication
belongs to the batch helper and that Screen should use only explicit
`known_doc_ids` across rounds.

## Independent retention Screen evidence

The separate retention fixture completed and selected Screen `attempt_005` at
state revision 9 with one publish and zero repairs. Its `candidates` array is
identical to main batch 1 across candidate key, title, abstract,
publication-date, rank and evidence fields; only input metadata and runtime
identity differ. The result is
`workspace/screen_retention_20260920_CN115345132A/attempts/screen_round_001/batch_1/attempt_005/result.json`.

| Screen | candidates | high | low | not relevant | need full text | optional full text |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| main selected `attempt_003` | 80 | 0 | 2 | 78 | 0 | 2 |
| independent retention `attempt_005` | 80 | 1 | 9 | 70 | 1 | 9 |

Retention kept `CN113761873A` as high relevance with `need_fulltext` and kept
`CN112632943A` as low relevance, score .50, and optional full text. This is
accepted Screen-stage evidence only: it did not dispatch Fetch or Compare and
does not change the main replay's Screen selection or its end-to-end loss
boundary. The two runs share the candidate slice, but runtime history,
continuation shape and session state differ, so this single comparison supports
a quality observation rather than a causal performance guarantee.

## Full-text downstream evidence

The current selected Screen → Fetch → Compare chain for `CN113761873A` is
complete through Compare:

* Fetch `attempt_001` succeeded from `screen_selected` batch 1. Its result and
  selected `fulltext.md` are under
  `attempts/fetch_CN113761873A/attempt_001/`.
  The English HTML attempt returned HTTP 503, the Chinese HTML identity check
  succeeded, and the PDF/OCR path succeeded.
* Compare `attempt_001` is selected at
  `attempts/compare_CN113761873A/attempt_001/result.json`. It found eight full
  matches (F2/F3/F7/F13/F22/F23/F24/F25) and one partial
  match (F11), while leaving XML caching, template-number mapping, PDF
  template/table cell coordinates, type conversion and validation features
  unshown. `novelty_destroyed=false`, `d1_candidate_strength=low`, and
  `inventive_step_concern=true`.

Fetch for `CN112632332A` also succeeded and is selected under
`attempts/fetch_CN112632332A/attempt_001/`.
Its first PDF URL returned HTML, followed by a successful verified PDF/OCR
path. The corresponding Compare attempt was registered as running at state
revision 50, then completed and was selected at revision 52. Its selected
Compare is `attempts/compare_CN112632332A/attempt_001/result.json`: confidence
.80, F2/F22 equivalent, F3/F4/F5/F6/F13/F17/F19/F23/F24/F25 partial, and the
remaining listed features unmatched. It reports
`novelty_destroyed=false`, `d1_candidate_strength=low`, and
`inventive_step_concern=true`.

The round-002 optional Fetches are also selected under
`attempts/fetch_CN113361257A/attempt_001/` and
`attempts/fetch_CN110705213A/attempt_001/`. Both formal full-text artifacts
passed Fetch validation. Fresh Compare attempt-002 instances were registered
against those selected Fetch pointers and selected/confirmed at revision 73.
The final readiness audit of requests `1012`–`1019` found each model call
limited to its five registered current inputs, its own draft/tracking files and
the allowed template; no old Compare result was read. The earlier attempt
messages (`request-0913.json` and `request-0915.json`) had read old
`CN113761873A` and `CN112632332A` Compare judgments outside the five inputs.
Those histories remain preserved and are not clean round-002 evidence:
`CN113361257A` attempt 001 is completed but unselected, while
`CN110705213A` attempt 001 is failed with its preflight and recovery record.
Only fresh attempt 002 is accepted. The round-001 full-text barrier was
confirmed at revision 52 and the round-002 full-text barrier at revision 73.

Round-002 gap Search attempt 001 remains state-selected in main revision 73 with all
six selected upstream input pointers and two preserved raw EPO query artifacts.
The actual dispatch consumed the ordered batch-1/batch-2 Screen results and both
Compare results plus the confirmed `previous_a_confirmation` (the captured
`request-0691.json` and its continuation requests record these inputs). The
third serialized EPO call is malformed/incomplete in the relay capture, so the
Search is retained as a provisional two-query result. Its four-candidate Screen
is selected, both optional Fetches are selected, and fresh Compare attempt 002
is selected and confirmed for each document; round 002 is complete. Round 001
remains complete after Compare confirmation.

## Known-positive origin and loss boundary

The known-positive origin is the original case's selected Fetch/Compare chain,
not a label injected into the replay Screen. The original selected Compare is
`../patent/workspace/CN115345132A/attempts/compare_CN112632943A/attempt_003/result.json`
(`source_round_id=round_006`). It
reports confidence .8, `feature_found=true`, `novelty_destroyed=false` and
`d1_candidate_strength=low`. It fully matches F2/F25/F26/F28, partially
matches F1/F4/F8/F14/F18/F20/F23/F24/F27/F29, and leaves F3, template-number
mapping, PDF-template/table-cell coordinate/type/checking and related storage
features missing. The Compare explanation is therefore a partial technical
overlap, not a claim that the document anticipates the target.

In the replay, the same publication was present at rank 18 in Search and in
the frozen batch 1 input, but the selected Screen classified it as not
relevant. It consequently received no Fetch or Compare. The replay has not
demonstrated end-to-end recovery of this known positive: it was screened out
before Fetch even though both selected Compare paths completed for other
candidates.

## Context-cost observation

The transparent relay evidence is under
`.local/diagnostics/live-search-capture-20260920/records.jsonl` with matching
`request-*.json` and `response-*.sse` files. Filtering to `model=patent.screen`
and the initial dispatch path and attempt identity gives the following
completed-response observations. The selected `attempt_003` and independent
retention `attempt_005` rows are separate from the historical `attempt_002`
repair rows; none is a clean abstract-only Screen context estimate.

| dispatch | observed records | completed usage records | incomplete | peak `input_tokens` | cumulative input tokens |
| --- | ---: | ---: | --- | ---: | ---: |
| batch 1, selected `attempt_003` | 40 | 39 | request 0281 had no `response.completed` | 122,031 (request 0303; cached 121,713) | 3,157,940 |
| batch 1, historical repair `attempt_002` | 29 | 29 | none | 104,791 (request 0194; cached 102,513) | 2,340,623 |
| batch 2, historical repair `attempt_002` | 58 | 56 | requests 0163 and 0201 had no `response.completed` | 134,678 (request 0231; cached 133,873) | 5,352,332 |
| independent retention `attempt_005` | 25 | 25 | none | 96,572 (request 0687; cached 95,601) | 1,613,269 |

The peak is the useful context-size proxy. Cumulative input is reported
separately as cumulative billed input, including cached tokens where available;
it must not be interpreted as one context window. The selected `attempt_003`
row is the normal replay observation requested for the 80-candidate batch. The
retention row is a single accepted Screen-stage observation on the same 80
ordered candidates; it used 1,420,967 cached input tokens cumulatively. The
historical `attempt_002` rows include template-fault diagnosis and repair and
must not be used as the normal Screen cost. Candidate payload sizes are
recorded in the companion JSON, so debugging and validator calls must not be
attributed to the pure 80- or 34-abstract payload.

The replay also crossed a local sleep/DarkWake interval. Wall-clock delay in
that interval is not attributed to EPO, model, or workflow code without a
matching request/result event.

## Acceptance and limits

The replay supports two concrete downstream increments: the revised proxy
query added `CN113761873A` at rank 10 over the old 0/19 XML baselines, and that
candidate survived Screen, Fetch and Compare with eight full plus one partial
feature matches; `CN112632332A` also completed the selected Screen, Fetch and
Compare path with two equivalent and ten partial feature matches. It also shows
a real Screen false-negative risk for the known partial `CN112632943A` path.
The independent retention Screen kept that same publication as low/optional
and retained `CN113761873A` as high/need-fulltext on the same 80 candidates;
this is accepted Screen-stage evidence only. It does not establish overall
recall, precision, exhaustive coverage, or successful known-positive
end-to-end recovery.

Future retention validation should preserve low/optional candidates when the
abstract has a claim-linked technical subchain or meaningful proxy, even when
the abstract does not state every narrow feature. The coordinator should apply
the two-item exploration cap after collecting per-candidate Screen judgments.
The independent retention result is accepted only at the Screen stage; it has
no Fetch/Compare continuation. Main round-002 gap Search has a state-selected
but provisional two-query Search artifact; its third serialized EPO call was
malformed/incomplete in the relay capture. That historical selected artifact is
retained unchanged. A separate provider-free raw reassembly smoke using the
prospective runtime fix published a partial/accepted four-candidate result from
two provider-call receipts while preserving the source raw evidence; it does
not rewrite the historical selected Search. The four-candidate Screen and both
optional Fetches, and both fresh Compare attempt-002 results are selected and
confirmed at revision 73. The earlier Compare attempt boundary violation is a
separate workflow-quality finding retained in the audit trail; it does not
alter the selected Fetches or the historical Search/Screen artifacts. The
bounded stages are complete, while additional search coverage remains pending
(`search_work_pending=true`, `coverage_gap_exists=true`); this replay does not
establish exhaustive coverage or an overall recall percentage.
