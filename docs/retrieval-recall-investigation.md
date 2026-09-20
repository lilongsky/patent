# Retrieval recall investigation

Baseline: `runtime/codex` at `30be91a3543ed2b9fbd50e436d21d32c3c4e7404`.
All experiments and edits run in the isolated `codex/retrieval-recall` worktree.
Existing case evidence and selected pointers are read-only.

## User-selected revision: parallel Screen batches

The initial default-20 / hard-round-80 proposal below was withdrawn after
review with the user. The selected replacement is `screen_batches_320_v1`:

- Start with a candidate budget of 160. Search may request more with a concrete
  retrieval rationale, up to 320 distinct publication IDs in the round. The
  coordinator owns the round budget and Screen scheduling; Screen contributes
  feedback for subsequent searches rather than independently increasing it.
  A tool request for 160 uses EPO ranges 1–100
  and 101–160 as needed; it does not send an unsupported 160-record range to EPO.
- A script deduplicates and partitions the completed Search candidate set into
  batches of at most 80: 1–80 uses one Screen, 81–160 two, 161–240 three, and
  241–320 four. Screens run in parallel and the final batch may be smaller.
- Retrieval chunks and Screen batches are different: 100 + 60 retrieved
  records become two 80-record Screen assignments after deduplication.
- Each Screen receives only its own complete abstracts and preserves its own
  downstream Fetch/Compare pointers. The coordinator combines concise results;
  no additional LLM Screen reads the abstracts again.
- Results beyond the chosen processing window remain unprocessed, not negative
  evidence. Actual EPO range requests count toward the call budget. Expansion
  finishes before Search publication and Screen dispatch, keeping each batch
  tied to a fixed candidate set.
- The new policy does not introduce raw-file hash gates. Publication numbers
  identify and deduplicate candidates; existing historical contracts remain
  readable under their recorded policies.

The recorded 20-record experiments remain observations about those specific
queries, not justification for a universal 20-record retrieval limit.

### Retrieval and scheduling authority

Search decides whether a further window or query direction has a technical
reason to be read and requests expansion within the coordinator's round budget.
The coordinator handles that request without another user approval step, while
retaining the 320-candidate and six-provider-request ceilings. A large provider
total alone is not evidence that expansion is useful. Screen reports relevance
and missing-feature leads; it does not independently allocate retrieval budget.

The sequence is Feature → Search and any justified expansion → published Search
→ script-generated batches → parallel Screens → individual Fetch/Compare paths.
For one large query, the first 160 positions require ranges 1–100 and 101–160.
Continuing to 240 uses positions 161–240; continuing to 320 uses 161–260 and
261–320. Continuation starts after the last retrieved provider position, which
can differ from the number of unique publication IDs after deduplication.

## Questions and acceptance criteria

The investigation separates provider retrieval, query acceptance, abstract
screening, and full-text verification. A larger result count is not itself a
recall improvement. Known relevant documents must retain their original source
(office-action citation or selected full-text comparison); a retrieved candidate
is not automatically a relevant positive.

1. Compare old and revised queries against the same case and cutoff. Record
   total matches, returned IDs, known-positive hits, failures, calls and elapsed
   time. Distinguish exact publication matches from any explicitly verified
   family matches.
2. Replay query acceptance over immutable responses to isolate loss caused by
   the total-hit cap from loss caused by the query itself.
3. Trace Screen candidates through `need_fulltext`, `optional_fulltext`, Fetch
   and Compare. An optional candidate that was never fetched is not a confirmed
   negative.
4. Verify AMiner's natural-language and field search against the original API
   contracts, using different query formulations appropriate to each endpoint.
5. Keep claim quotes, claim anchors, selected evidence, cutoff checks, failure
   accounting and immutable attempts intact. PatSnap remains retired; Anna is
   unavailable and is not a test dependency.

## Initial findings and first implementation

- EPO searches technical terms in title/abstract. Full-text details
  should inform a retrieval hypothesis, not become an AND list that the
  abstract must repeat.
- The previous Search v4 policy rejected an entire query when its total exceeded 80, although the
  MCP already supports returning a bounded first window. A live availability
  probe returned 5 records from 5,610 total matches. Separate the processing
  window from total matches and explicitly report incomplete windows. Preserve
  historical acceptance semantics through an explicit policy marker.
- The previous Search instructions restricted new vocabulary to Feature's precomputed fields.
  Permit documented, claim-linked retrieval expansion from available feedback
  and context without changing the legal feature set or treating a proxy as
  evidence of disclosure.
- Faithful translated and native English terms can coincide. Under the new
  marked policy, that overlap is advisory rather than a reason to invent
  terminology or reject an otherwise valid retrieval result. Source provenance
  remains required, and overlap does not demonstrate diverse retrieval coverage.
- Historical withdrawn proposal: the first implementation started with 20
  results per query and capped the accepted candidate union at 80 per round.
  That proposal remains documented as an experiment and must not be used as
  the current policy. The selected replacement starts at 160 distinct
  candidates, expands only with a retrieval rationale up to 320, and assigns
  Screen batches of at most 80.
- Screen previously graded novelty partly by feature count and left optional
  full text unprocessed by default. Promising partial/proxy matches now qualify
  for a small exploratory full-text selection without invented feature matches.
- The EPO request now wraps the complete technical query before appending the
  cutoff, making its scope explicit. A regression test covers construction;
  these experiments do not establish a historical date-filter leak.

## Recorded experiments

The case probes use the same cutoff for baseline and revised formulations.
They are exploratory known-item recovery experiments, not a blinded recall
benchmark. Queries were refined after inspecting claims, retrieval feedback
and known relevant records. Exact-publication lookup is a separate index
diagnostic and is excluded from retrieval success. Results are recorded in
[`retrieval-recall-results.json`](retrieval-recall-results.json); immutable raw
responses remain in the worktree's ignored `.local/epo-probe/` directory.

| Case | Reference item and its status | Revised query | Total / returned | Known item rank |
| --- | --- | --- | --- | --- |
| CN116127932A | OA citation CN112527848A | `ta=report* AND ta=source* AND ta=task*` | 297 / 80 | 80 |
| CN116127932A | Same OA citation, refined by a functional relation | `ta=report* AND (ta=source* prox/distance<=5 ta=associat*) AND ta=task*` | 11 / 11 | 3 |
| CN116127932A | OA citation CN112699134A | `ta=graph AND ta=database AND ta=quer* AND (ta=partition* OR ta=subdiv* OR ta=divid*)` | 64 / 64 | 16 |
| CN115345132A | Selected Compare's partially relevant CN112632943A | `ta=template* AND ta=rule* AND (ta=PDF OR ta=Word) AND (ta=extract* OR ta=structur*)` | 109 / 80 | 18 |
| CN115952774A | Selected Compare's relevant CN112395840A, with unresolved features | `(ta=main prox/distance<=3 ta=interfac*) AND (ta=edit* prox/distance<=3 ta=interfac*) AND ta=table` | 3 / 3 | 2 |

The original report/node/business proximity query returned three records and
neither OA citation. The sampled XML/cache and application-interface/form
queries returned EPO's explicit “No results found” response. The old total-hit
policy would discard the 297-hit and 109-hit windows above, including their
known relevant records. The refined 11-hit query also shows why retaining a
broad window does not eliminate the need for meaningful query refinement.

Failed exploratory queries are equally informative: report plus graph concepts
returned 3,954 total / 80 records without either OA reference; graph/query/storage
returned 1,846 / 80 without either reference; spreadsheet/binding/synchronization
returned 67 without the UI reference. More hits alone did not improve recovery.
EPO's returned order must not be treated as a guarantee of relevance ranking.

### Balancing downstream context

The revised adapter was also exercised live with the larger windows. The
report/source/task query returned 160 of 297 results using two provider range
requests. A separate continuation from position 161 returned the remaining
137 using two further requests, with no overlapping publication IDs: 297
distinct candidates overall. Passing those same raw files through the batch
script's extraction produced sizes 80 + 80 + 80 + 57. The canonical query
assembler and raw validator accepted both windows, counted four provider
requests, and cleared the aggregate unread-result marker after position 297.
The XML proxy returned all 109 results using two requests,
and the UI relation returned all three using one. Their known related items
remained at ranks 80, 18 and 2 in the initial windows. These checks establish
window retrieval and continuation behavior, not aggregate recall or the
relevance of all 297 documents. Actual Screen agent runs are not part of these
adapter probes.

The four final formulations (report/source relation, graph/partition relation,
XML proxy and UI interface relation) were rerun with `max_results: 20`. All four
known items remained in their returned windows. The four calls returned
11 + 20 + 20 + 3 = **54** records instead of 11 + 64 + 80 + 3 = **158** with the
earlier 80-record requests. This is a reduction in screening input for these
specific queries, not a general claim about recall or an optimal universal
window size.

The first implementation used default 20 per request and a hard 80-candidate
round cap. This was not sufficiently justified by the exploratory measurements.
Reading small batches consecutively in the same Screen also does not reset its
accumulated context. The user-selected revision above replaces these defaults
with an initial budget of 160 candidates, expandable to 320, and one to four
independent Screens of at most 80 candidates each. Unread windows and deferred directions remain unprocessed;
they do not establish negative evidence or exhaustive coverage.

For the XML case, the indexed abstract describes templates and structured data
exchange rules but does not mention XML. The selected comparison locates XML in
the full text and explicitly records that memory caching was not disclosed.
Requiring XML and caching in every abstract query hides that useful partial
candidate. A proxy query supplies a lead; it does not establish the missing
feature or change the comparison result.

The audit also sampled CN121054030A, CN116822468A and CN117057323A. Their workflow
contract numbers must be distinguished from selected Search/Screen versions.
They contain partial/negative full-text comparisons, not a verified set of
positive prior art. Optional full-text candidates were left unprocessed, so
they cannot be counted as confirmed negatives or evidence that retrieval was
exhaustive. These observations support limited exploratory full-text selection,
not an assumed numerical recall improvement.

## Fresh paired known-case checks

On 2026-09-20 I reran bounded EPO probes with the current
`.local/epo-probe/bin/epo-ops-mcp-parallel160` binary and
`scripts/benchmark_retrieval.py`. Every plan used `max_results=160` and the
case's recorded cutoff. The harness reports two MCP messages per probe
(`initialize` and `tools/call`); `provider_calls_used` below is the number of
EPO result-range requests. The raw paths, request hashes, evidence hashes and
plan files are recorded in [`retrieval-recall-results.json`](retrieval-recall-results.json).

The known-positive origins are fixed before judging retrieval. For CN115345132A,
CN112632943A is the selected Compare document from
`../patent/workspace/CN115345132A/attempts/compare_CN112632943A/attempt_003/result.json`
(`source_round_id=round_006`); the comparison marks it partially relevant and
leaves claim features missing. For CN115952774A, CN112395840A is the selected
Compare document from
`../patent/workspace/CN115952774A/attempts/compare_CN112395840A/attempt_001/result.json`
(`source_round_id=round_001`); it matches F1/F3/F39 but leaves the core F2/F4
limitations missing. Neither comparison is a complete novelty-destroying
disclosure. For CN116127932A, CN112527848A and CN112699134A are the two OA
citations recorded in the `gold_sources.oa` entry; they are known related
documents, not a claim that either one alone discloses every feature.

The exact paired results are:

| Case and role | Query | Total / returned | Known item result | Provider ranges |
| --- | --- | ---: | --- | ---: |
| CN115345132A baseline, strict XML/cache | `(ta=XML prox/distance<=8 ta=rule*) AND (ta=cach* prox/distance<=8 ta=memory)` | 0 / 0 | CN112632943A missing; normalized `SERVER.EntityNotFound / No results found` | 1 |
| CN115345132A baseline, accepted XML terms | `ta="XML" AND ta=rule* AND ta=memory AND ta=file` | 19 / 19 | CN112632943A missing | 1 |
| CN115345132A modified proxy | `ta=template* AND ta=rule* AND (ta=PDF OR ta=Word) AND (ta=extract* OR ta=structur*)` | 109 / 109 | CN112632943A at rank 18 | 2 |
| CN115952774A baseline, application-interface/form | `(ta="application interface" prox/distance<=8 ta=form) AND (ta=edit* prox/distance<=8 ta=form) AND (ta=submit* prox/distance<=10 ta=adjust*)` | 0 / 0 | CN112395840A missing; normalized `SERVER.EntityNotFound / No results found` | 1 |
| CN115952774A modified relation | `(ta=main prox/distance<=3 ta=interfac*) AND (ta=edit* prox/distance<=3 ta=interfac*) AND ta=table` | 3 / 3 | CN112395840A at rank 2 | 1 |

Thus the two same-case pairs move from exact known-item recovery `0/1` to
`1/1`; together they are `0/2` to `2/2`. This is a curated known-item
comparison, not an overall recall percentage. The XML proxy costs 109 abstract
candidates and two provider ranges versus 19 candidates and one range for the
old accepted XML query, while the UI relation costs only three candidates and
one range versus the old zero-result query. A query that returns zero because
the provider explicitly says “No results found” remains a successful zero-result
observation after normalization; it is not evidence that the known document
was screened and rejected.

The two OA directions were also rerun under the same harness. The
report/source relation query returned 11/11 and put CN112527848A at rank 3 in
one provider range. The graph/database/query/partition relation query returned
64/64 and put CN112699134A at rank 16 in one provider range. Their raw candidate
sets have zero overlap, so the two directions provide 75 unique abstract
candidates and recover both OA IDs in their union. The other OA ID being absent
from each directional query is expected; only the union is evaluated. The
earlier 160+137 continuation probe remains the context-cost boundary example:
297 unique candidates, four provider ranges and Screen batches of
80+80+80+57, with zero overlap between the two raw windows.

For the parent live replay, accept a known-item recovery only when the exact
publication ID appears in accepted raw Search evidence, appears once in the
frozen deduplicated Screen input, and retains its evidence pointer. If Screen
selects it for full text, Fetch and Compare must retain the same publication ID
and source provenance. The initial distinct candidate set must stay at or below
160; any expansion to 320 needs a retrieval rationale. Every frozen candidate
must be classified exactly once in a Screen batch of at most 80. Continuation
ranges and optional full-text candidates remain unknown until processed and
must not be called negatives. These checks are deliberately measurable while
preserving the no-overall-recall and partial-gold limits above.

## AMiner findings

The official [QA search contract](https://open.aminer.cn/open/docs?id=676d1eaaa1e96db72a14e337)
encodes topic groups as a JSON string: alternatives within a group use OR and
groups use AND. The old adapter only represented one flat OR group and silently
dropped middle/low groups when high was absent. The fix preserves existing flat
list semantics while accepting nested groups and forwarding middle/low
independently. Natural-language `query` still takes precedence over topic groups.

The official [field-search contract](https://open.aminer.cn/open/docs?id=66471a81d0efa2bb8d4e8c08)
does not define the Boolean meaning of whitespace-separated words. In live MCP
probes, PRO returned 148 results for `data lineage`, 10,000 for `Bayesian network`,
and no data for the concatenated string `data lineage Bayesian network`. QA
returned 118 for that string; the revised nested-topic request returned 117.
This supports using PRO for stable short concepts and QA for multi-concept
relations. It does not prove a universal AND/phrase interpretation for PRO or
that all returned papers satisfy a case's cutoff. No new AMiner endpoint is
introduced.

## Error handling and compatibility

The live zero-hit probes returned HTTP 404 with the exact EPO XML fault
`SERVER.EntityNotFound` / `No results found`. The search adapter previously
classified this as provider failure. Only that explicit search response should
be normalized to zero results; other 404s, malformed responses and service
failures remain failures. Replaying both original zero-hit queries through the
updated binary produced successful zero-result responses with the original
provider fault retained as diagnostic evidence. Existing evidence is not rewritten.

The new candidate-window policy is explicitly marked. Legacy unmarked results
keep their recorded interpretation. The returned window, total count and
truncation are derived from raw evidence; a truncated accepted query does not
mean the complete result set was screened. The six-call budget, immutable raw
evidence, claim anchors and selected-pointer validation remain in force.

For new marked v2 novelty/common rounds, each Screen must classify its assigned
distinct candidate batch exactly once across its six outcome partitions;
the preview is not the candidate universe. Full-text queues must refer to that
same batch. All batches together cover the accepted distinct candidate set. v4
retains its raw ID/rank-bound handoff. The batch script extracts candidate
counts and complete abstracts, while v4 uses the deterministic Search assembler.
The new policy binds candidates by publication number without requiring a
raw-file hash gate.

## Reproduction

Build the EPO MCP in its Go module, load credentials through the existing local
MCP environment, and invoke `scripts/benchmark_retrieval.py --plan <plan.json>
--server-command <built-epo-binary>`. A plan contains `case_id`, `cutoff`, `query`,
`known_relevant_publication_ids` and `max_results`. The script saves the real
response, hashes and candidate IDs and can rescore cached evidence without a
second provider call. Use a fresh case ID when testing a changed adapter so a
cached response from the previous adapter is not mistaken for a new execution.

The seven tracked plans used for the bounded checks are under
`docs/fixtures/retrieval-recall/`. For example, with EPO credentials supplied
through the process environment and a locally built executable:

```sh
python3 scripts/benchmark_retrieval.py \
  --plan docs/fixtures/retrieval-recall/paired_cn115345132a_new.json \
  --server-command /path/to/epo-ops-mcp
```

The other six fixture files use the same schema and are listed in the
`fresh_paired_checks.reproduction_plans` field of
[`retrieval-recall-results.json`](retrieval-recall-results.json). The recorded
`0/2` to `2/2` result is limited to these curated known-publication query
pairs; it is not an overall recall measurement and does not claim Screen or
Compare completion.

## Validation of the first implementation

- Final integrated Python suite: **1,089 passed, 1 skipped, 777 subtests passed**.
  The first run omitted the existing web-history dependencies `markdownify`
  and `warcio`; after supplying them, the complete suite passed without changes
  to the web-history implementation.
- EPO Go suite: `go test ./...` passed.
- Repository workflow contract validation, TOML parsing and `git diff --check`
  passed.
- Live checks: four known items remained in the four 20-result windows; both
  explicit EPO zero-result faults became successful zero-result responses.

Python suite command:

```sh
uv run --no-project --with pytest --with requests --with httpx \
  --with markdownify --with warcio python -m pytest tests -q
```

## Validation of the parallel-batch revision

- Complete Python suite: **1,104 passed, 1 skipped, 777 subtests passed**.
- The subsequently added production-entry integration module passed separately:
  **4 tests and 2 subtests**. It exercises two v4 Screen drafts/selected results
  at 130 and 160 candidates, two v2 batches at 81 candidates, cross-batch
  rejection, and independent Screen-to-Fetch/Compare source pointers.
- Batch helper tests cover 80, 81, 130, 160, 241 and 320 candidates; 321 is
  rejected. They also cover explicit round selection when history exists and
  the requirement that every sibling Screen be selected before closing a round.
- EPO `go test ./...`, workflow static validation, TOML parsing, and
  `git diff --check` passed. The Go tests include initial 100+60 retrieval,
  continuation from 161 with both 80 and 160 requested records, stable PN
  deduplication, and preservation of the first segment after continuation failure.
- Live adapter probes and local replay of those actual responses are recorded
  above and in `retrieval-recall-results.json`. No production Screen agent run
  or overall recall percentage is claimed.

The first integrated run exposed a legacy missing-Screen closure regression;
it was fixed before the passing complete run. A documentation marker omitted
during prompt edits was also restored and the static checks passed afterward.

These checks verify request/response handling, policy binding and existing
workflow compatibility. The complete Feature → Search → Screen → Fetch → Compare
agent workflow has not been rerun on a fresh case in this investigation, so the
prompt changes and exploratory full-text selection still need prospective
case-level measurement.
