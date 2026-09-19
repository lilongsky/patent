# Retrieval recall investigation

Baseline: `runtime/codex` at `30be91a3543ed2b9fbd50e436d21d32c3c4e7404`.
All experiments and edits run in the isolated `codex/retrieval-recall` worktree.
Existing case evidence and selected pointers are read-only.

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

## Findings and implemented changes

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
- Keep the six-call budget. Start with 20 results per query and cap the union
  of accepted candidate IDs at 80 per round. Allocate the remaining capacity
  across useful hypotheses rather than sending six 80-record windows to Screen.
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

The four final formulations (report/source relation, graph/partition relation,
XML proxy and UI interface relation) were rerun with `max_results: 20`. All four
known items remained in their returned windows. The four calls returned
11 + 20 + 20 + 3 = **54** records instead of 11 + 64 + 80 + 3 = **158** with the
earlier 80-record requests. This is a reduction in screening input for these
specific queries, not a general claim about recall or an optimal universal
window size.

The production budget therefore applies to the whole handoff: default 20 per
request, no more than 80 distinct accepted raw candidate IDs per Search round,
and no more than six calls. Search reserves capacity for the required query
directions and uses the remaining budget for useful refinements. It must not
delete immutable raw records or omit returned candidates merely to pass the
limit. Duplicate IDs across queries consume one candidate slot. Screen reads
small batches of complete abstracts and emits compact judgments; limited
exploratory full-text selection is capped at two promising candidates when no
strong candidate is available. Unread windows and deferred directions are not
negative evidence and do not establish exhaustive coverage.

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

For marked v2 novelty/common rounds, Screen must classify the entire distinct
accepted raw candidate set exactly once across its six outcome partitions;
the preview is not the candidate universe. Full-text queues must refer to that
same set. v4 retains its raw ID/rank-bound handoff. v2 mechanical counts and
hashes are extracted by a local script and verified against raw evidence;
v4 uses the existing deterministic assembler.

## Reproduction

Build the EPO MCP in its Go module, load credentials through the existing local
MCP environment, and invoke `scripts/benchmark_retrieval.py --plan <plan.json>
--server-command <built-epo-binary>`. A plan contains `case_id`, `cutoff`, `query`,
`known_relevant_publication_ids` and `max_results`. The script saves the real
response, hashes and candidate IDs and can rescore cached evidence without a
second provider call. Use a fresh case ID when testing a changed adapter so a
cached response from the previous adapter is not mistaken for a new execution.

## Validation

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

These checks verify request/response handling, policy binding and existing
workflow compatibility. The complete Feature → Search → Screen → Fetch → Compare
agent workflow has not been rerun on a fresh case in this investigation, so the
prompt changes and exploratory full-text selection still need prospective
case-level measurement.
