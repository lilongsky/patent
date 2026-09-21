# Mechanical workflow optimization on PR14

The integration baseline starts at production commit `2bf7f2d` (PR14), then
merges the independently replayed workflow fixes from `933d3c2`. The merge
retains PR14's evidence-derived coverage lifecycle. Production remains read-only.

This first increment removes repeated metadata preparation and hand-written
validation commands. It does not shorten semantic analysis, change model
aliases or reasoning effort, restrict reading rounds, change retrieval scope,
or replace the existing evidence validators.

## Changes

`prepare_agent_dispatch.py` returns modern Search v2's registered semantic
handoff, Feature/task-info inputs and feedback paths as checked absolute paths,
along with the state task ID, authoritative round/goal and task-info identity
and cutoff. New v2 registrations must include the dedicated input pointers and
known document IDs; incomplete or conflicting registrations fail before dispatch.
Feedback order and legal empty lists are preserved. The coordinator passes the
receipt directly to Search and uses the same handoff path for the assembler.
Historical generic and v4 dispatch behavior is unchanged. This fixes the PR15
review finding that coordinator instructions required fields the helper omitted.

`prepare_agent_result.py --init` now reuses the input snapshots it already
checks to return `input_inventory`: exact registered paths, SHA-256 values and
byte sizes. It does not return file bodies or claim that the files fit a model
context. An agent can still read and revisit the original inputs in bounded
sections. No new context summary replaces the evidence.

For root Feature, Compare and Judge, initialization also fills deterministic
identity, path and digest fields in the existing draft template. Analytical
fields, feature matrices, quotations and conclusions remain unfilled. Only
registered input snapshots are considered; an explicit missing pointer is not
replaced by another input, ambiguous metadata remains unfilled, and Reply and
Screen templates retain their previous behavior. Compare's `a_result_file`
is its registered output, not the Feature input.

`--publish` returns the digest and byte count of the exact installed output,
including recovery of an interrupted publication acknowledgement. A published
receipt does not select an attempt. Input/selection drift, runtime binding,
schema, semantic validation and immutable output gates still apply. The
coordinator must use its existing checked state transaction for acceptance.

`check_report_draft.py` replaces the repeated inline Python validation program:

```sh
python3 scripts/check_report_draft.py --task /absolute/case \
  --report-file attempts/report/attempt_001/report.md
```

The Report agent uses this state-free mode. The coordinator adds `--with-state`
for its mandatory acceptance gate. Both invoke the same existing strict
`validate_report_markdown` API and return report/manifest hashes together with
diagnostics. The state-aware receipt includes the checked revision and state
hash. Changed report, manifest or state bytes during checking invalidate the
receipt. Neither mode writes, publishes or selects any case artifact.

The state-free check is not a substitute for coordinator acceptance: in the
real replay, rejected Report001 and Report002 pass the old state-free API but
fail its state-aware machine-history check. The wrapper preserves that exact
behavior. Full state validation, checked publication and final case acceptance
remain required. No validation cache or new stop condition was introduced.

## Context and quality constraints

Batching metadata does not mean loading every document at once. The receipt
explicitly sets `content_included=false` and `context_fit_assessed=false`;
byte counts are not token counts. Actual provider capacity, instructions,
tools, history and output/reasoning space still determine the available budget.
Agents retain multi-step reading, reasoning and source verification. Report's
single final file write does not impose a single reasoning turn. There is no
three-to-five-request limit and no change to ccLoad routes.

## Paired local validation

The reviewed CN115345132A case was copied into disposable local test roots.
The baseline helper from integration commit `fc38644` and the candidate helper
received the same registered inputs and same previously reviewed semantic
payloads. Synthetic test runtime bindings were used; no native agent or
provider was invoked. Only the new test attempt identity and Compare output
pointer differed from the original case.

All eight tasks (Feature, six Compare tasks and Judge) published identical
result bytes in both arms. Helper execution left each test state unchanged.
The original case's 220 files remained unchanged. The candidate prefilled
7 fields for Feature, 12 per Compare and 9 for Judge. Initialization receipts
were 639–1,590 bytes, with no source text included. Observed candidate helper
initialization was about 7–14 ms; this is local helper execution, not model or
end-to-end latency.

All three real report drafts were checked in both modes. Results matched the
original strict API exactly: state-aware checking still rejects the first two
reports and accepts Report003. Source files remained unchanged.

Detailed local evidence is in `.local/mechanical-replay/run002/paired-result.json`
and `.local/mechanical-replay/report-gate-equivalence.json`. The initial disposable
test caught an incorrectly mapped Compare output pointer; it was corrected
before the successful paired run. These tests establish mechanical equivalence,
not one-shot model quality or a measured end-to-end speedup. A future runtime
comparison must retain the same model route, inputs and evidence requirements.

The combined Python regression suite passed **1,270 tests, 1 skipped and 871
subtests** in 62.48 seconds. The PR14 coverage lifecycle subset passed 29 tests
and 13 subtests before implementation. Static workflow validation and diff
checks passed. All 88 production baseline files and production HEAD remained
unchanged. The full regression command was:

```sh
uv run --no-project --with pytest --with pytest-subtests --with httpx \
  --with python-dotenv --with markdownify --with warcio python -m pytest -q
```

## PR15 review follow-up

The dispatch-receipt-to-assembler integration test reproduced the missing
`semantic_handoff_file` failure before the fix. Afterward the same test creates
the semantic handoff using only receipt identity/path fields and successfully
runs the assembler CLI without state changes or official-result publication.
Feedback tests cover ordering, legal empty lists, the legacy single-Screen
alias, common-knowledge Judge input, and refusal of missing, conflicting or
unregistered pointers. Full regression: **1,273 passed, 1 skipped, 886 subtests**
in 66.07 seconds. A final targeted run after the null-Judge-pointer correction
passed **44 tests and 23 subtests**. Static workflow validation and diff checks
passed; all 88 production baseline files and production HEAD remain unchanged.
