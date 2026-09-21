# Coverage-gap lifecycle validation

This report documents the local validation of the provider-position coverage-gap
lifecycle added after merge base `7e1f50d` (PR 13). The fixture is synthetic and
complete from Search through Screen, Fetch, Compare and Judge registration. It
does not replay a production case, call a live provider, or change any real
publication-number evidence.

The fixture uses a small claim-only feature (`F1`) and synthetic publication
identifiers such as `EP456A1` and `EP789A1`. The raw Search evidence is written
by the test fixture and passed through the real Search v4 assembler, selected
Screen registration, exact Fetch/Compare input binding, and Judge
preflight/publish helpers. The test therefore exercises the registration and
selection contracts while keeping provider behavior local.

## Behavior under test

The historical first Search can contain a valid accepted candidate window and
an explicit provider-position gap. In the single-batch fixture, the first raw
query returns `EP456A1` while reporting a second unavailable position; the
second query is a valid zero-result track. The selected Screen carries
`coverage_gap_exists=true`. A selected full-text Fetch and Compare can provide
useful evidence for the returned document, but that evidence does not silently
rewrite the historical Search/Screen availability fact.

The fix derives the effective gap from the selected workspace rather than
trusting a route flag or a mutable Screen boolean. A provider-position gap can
be resolved only when all of the following are true:

- the contract-v4 gap route is completed with
  `completion_reason=covered_by_preferred_source` and explicit
  `remaining_feature_ids=[]`;
- the authoritative round is `a_confirmed` or `completed`, every selected
  Screen batch is complete, and the Search/Screen pointers pass their existing
  bindings;
- every `need_fulltext` item and every optional Fetch that was actually started
  has a completed selected Fetch and selected Compare;
- the selected full-text Compare records full or equivalent coverage for every
  feature ID that belongs to the affected unavailable query, or a later clean
  accepted Search and Screen on the same route covers those query targets.

Closed routes retain their own validated resolution when the current pointer
moves. Within a route, a newly required candidate may reuse a selected Compare
for the same publication while retaining its original source pointer; old
unselected Fetch attempts do not create new queue obligations.

Other coverage obstacles remain active. A failed, running, unselected, partial
or cross-route result cannot close the gap. Editing `coverage_gap_exists` or
`coverage_complete` alone cannot close it, and an ordinary missing/partial
Compare does not create a new provider-position gap by itself.

The same effective-gap decision is now used for Judge draft validation, Judge
publish, and selected-workspace validation. While the selected gap remains,
Judge may produce only a provisional, indeterminate, or
insufficient-coverage result; a deterministic legal conclusion is rejected.
After a valid same-route closure, the selected Judge draft and normal publish
path are accepted. The original Search/Screen attempts remain immutable
throughout both transitions.

## Synthetic lifecycle coverage

The lifecycle suite covers these transitions:

| Scenario | Evidence exercised | Expected gate |
| --- | --- | --- |
| Search → Screen → Fetch → Compare | Accepted v4 Search with an unavailable position, selected Screen, exact full-text chain and Compare | The historical gap remains until an authorized route closure |
| Judge before and after closure | Same selected chain, then a clean same-route Search/Screen and contract-v6 route closure | Deterministic Judge draft/publish is blocked before closure and accepted after it |
| Compare selection barrier | Selected Compare changed to unselected, running or failed | Each state blocks lifecycle validation |
| Boolean-only Screen edit | Historical Search gap retained while Screen booleans are edited | Validator rejects the edit and preserves the gap |
| Two Screen batches and later round | A 130-result fixture is materialized as 80 + 50, followed by a clean same-route round | Both batch pointers and the later authoritative round are required |
| Both batches before closure | A 130-candidate gap with two selected Screen batches and one full-text path | Closure is allowed only after the required batch/Compare chain is complete |
| Uncompleted later sibling | A second Screen sibling is registered but remains running/unselected | The route cannot close around an incomplete sibling |
| Required Fetch/Compare selection | Selected Fetch or Compare is removed after a later round is prepared | Either missing selected stage blocks closure |

The single-round full-Compare path is tested independently of the later clean
Search path. For the clean Search path, the historical Compare is a valid
`missing` result, so it cannot accidentally provide the resolution witness.
A real assembled continuation-failure fixture remains partial/accepted with
three provider calls and does not clear that gap. Provisional Judge publishing
also succeeds while deterministic publishing remains blocked.

## Preserved retrieval policy

The change keeps the existing retrieval design. It does not alter the original
publication-number workflows, candidate budget, or call ceiling:

- the selected `screen_batches_320_v1` policy starts at 160 candidates;
- a concrete retrieval rationale is required for expansion up to 320 distinct
  publication IDs;
- every Screen batch contains at most 80 candidates, including the synthetic
  80 + 50 two-batch fixture;
- a Search attempt remains bounded by the existing six EPO provider calls.

The test's local raw evidence does not represent a provider benchmark and does
not justify a recall or performance percentage.

## First review baseline comparison and regression results

The same final fourteen lifecycle tests were run against an archived checkout of
merge base `7e1f50d` and the repair. The base produced **7 passed / 7 failed**;
the repair produced **14 passed**. The failures on the base were assertions,
not import errors or incomplete-fixture exceptions:

- a complete same-round full-text Compare could not release the historical gap;
- a real 130-candidate, two-Screen gap could not be released;
- a clean later same-route Search could not release the historical gap;
- switching to another route reintroduced an already resolved historical gap;
- rediscovering the same publication could not reuse its selected Compare to close
  the required queue;
- Judge draft/publish accepted a deterministic result while coverage was blocked;
- the effective-gap helper trusted edited Screen booleans instead of the selected
  Search availability diagnostics (the older whole-workspace Screen validator
  already rejected those booleans).

First-delivery full-suite validation, including both original lifecycle files
and the updated role instructions, passed: **1149 passed, 1 skipped, 801 subtests passed**,
50.71 seconds. An earlier existing-suite run also passed 1135 tests and 796
subtests; the final command below excludes nothing. The fourteen focused
lifecycle tests passed separately with five subtests.

EPO Go tests passed uncached (`go test -count=1 ./...`, 2.579 seconds), and
`go build ./...` passed. This retains the existing partial-page, unavailable
placeholder, and Screen ranking-overflow coverage. The role contract unittest
suite also passed all 180 tests after the Coordinator/Judge instructions changed.

```sh
uv run --no-project --with pytest --with requests --with httpx \
  --with markdownify --with warcio python -m pytest tests -q
uv run --no-project --with pytest python -m pytest \
  tests/test_coverage_gap_lifecycle.py tests/test_coverage_gap_route_reuse.py -q
```

For the baseline comparison, archive `7e1f50d` into a separate directory, copy
only these two new test files into its `tests/`, then run
`python3 -m unittest tests.test_coverage_gap_lifecycle tests.test_coverage_gap_route_reuse -q`.
The baseline result is seven assertion failures out of fourteen tests, with
no import errors or test setup errors.

The source of the lifecycle evidence is
[`tests/test_coverage_gap_lifecycle.py`](../tests/test_coverage_gap_lifecycle.py)
and [`tests/test_coverage_gap_route_reuse.py`](../tests/test_coverage_gap_route_reuse.py).
The implementation and contract references are
`scripts/validate_workflow_contract.py`,
`.agents/skills/patent-workflow/references/patent-rounds.md`, and
`docs/retrieval-screen-flow.md`. This proves the specific workflow improvement;
it does not measure production patent recall or provider performance.

## Second review: modern v2 origins and clean-witness gates

The second review extends the same selected-workspace gate to a provider gap
that originated in a selected modern v2 `novelty_search` or
`common_knowledge_evidence` round. A later v4 route must name the selected v2
Screen in `source_files`, or name a fully validated selected Compare whose
`d_result_file` points back to that Screen. The v2 Search attempt must include
the current selected Feature path in `input_files`; each origin query's
`basis_feature_ids` must be within the route target, and the v4 closure must
provide the required coverage evidence. All v2 sibling Screens and required
Fetch/Compare queues must be selected and closed. Historical v2 artifacts are
not rewritten.

For the P2 clean witness, `coverage_complete` is advisory. The gate relies on
validated raw Search evidence, Screen observations, and queue closure. The
direction-only fields `re_search_needed` and `gap_features_for_search` do not
by themselves upgrade a material coverage gap; `novelty_stop_blocker` remains
an independent quality/termination barrier. The independent
`search_work_pending` barrier remains unchanged.

The final second-review full suite passed **1164 tests, 1 skipped, 809
subtests**, in 59.39 seconds, including the role instructions and all original
page-integrity and lifecycle regressions. No Go source or tests changed in this
revision; the uncached Go result and build recorded above still cover that code.

The added tests exercise both origin pointers (selected v2 Screen and selected
Compare pointing back to it), clean Search resolution when Compare is genuinely
`missing`, unchanged historical v2 bytes, unrelated sources, incomplete target
coverage, missing Feature input binding, unselected siblings and required queues.
The v2 fixture's three expression tracks all have actual accepted raw evidence;
the unavailable position is retained only in its affected query.

The advisory fixture uses a full `validation_contract` profile and ledger counts
derived from its selected Search results and registered attempts. With the older
Compare genuinely `missing`, missing/false/wrong-type `coverage_complete` labels
all pass real Judge init, `no_prior_art` draft, publish, selection and whole-case
validation. Direction-only suggestions do not create a material gap; actual
unsearched, ungrounded and continuation-failure evidence still blocks closure.
`novelty_stop_blocker` retains its separate quality/termination role.

Against the archived first PR head `c5c5550`, the exact new v2-origin suite ran
10 tests and failed three assertions (the positive closure/publish cases). The
new advisory suite ran five tests and failed seven assertions, including label
subtests. These are expected behavior failures, not setup/import errors. The
repair passes all 15 added tests, including eight advisory subtests.

```sh
python3 -m unittest tests.test_coverage_gap_v2_origin \
  tests.test_coverage_gap_advisory -q
uv run --no-project --with pytest --with requests --with httpx \
  --with markdownify --with warcio python -m pytest tests -q
```

For independent reproduction, archive `c5c5550` separately and copy only
`tests/test_coverage_gap_v2_origin.py` and `tests/test_coverage_gap_advisory.py`
from this revision into its `tests/` before running the first command. The
original two lifecycle files are already present at that baseline.
