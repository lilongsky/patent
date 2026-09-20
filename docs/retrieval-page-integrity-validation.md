# EPO page coverage and Screen input validation

This follow-up starts from `runtime/codex` merge `4d0bc62` and fixes two
deterministically reproduced defects from PR #12. It does not change retrieval
budgets, model routing, candidate ranking, or the 80-document Screen batch size.

## Reproduced failures

* A local HTTP fixture returned 100 publications for range 1–100 and a valid
  XML search envelope with total 130 but no publications for range 101–130.
  The old handler reported 100 results with `retrieved_through=130`, no partial
  status and no continuation error. Downstream validation consequently treated
  the query as complete and untruncated.
* Adding an 81st ranking to an otherwise valid 80-document Screen input first
  recorded two validation errors, then raised `IndexError` when comparing the
  extra element with the assigned Search slice. The normal validation receipt
  was never returned.

The reproductions use temporary fixtures and local HTTP servers. They make no
live EPO requests and do not modify production cases. These are correctness
tests, not a new recall or performance benchmark.

## Corrected behavior

Only a complete, valid provider page advances the retrieval cursor. A failed
continuation preserves the previous successful page and reports `partial`
with a continuation error. An invalid initial page produces failure evidence,
not a zero-result success. Counts are checked before publication-number
deduplication so repeated publications do not falsely imply missing positions.
The response total and any supplied range metadata must be consistent with
the request and previous page.

The [official OPS reference guide](https://link.epo.org/web/searching-for-patents/data/en-ops-v3.2-documentation-version-1.3.20.pdf)
describes provider ranges and response `ops:range` metadata on page 61. The
implementation keeps provider positions separate from the unique candidate
count.

Screen ranking validation checks bounds before indexing the expected slice.
Extra or missing rankings return actionable errors through the selected-result,
draft and command-line paths; restoring the valid input returns a successful
receipt.

## Validation

Python regression command (the empty `workspace` directory is required by
existing Paper fixture setup in a fresh worktree):

```sh
mkdir -p workspace
uv run --no-project --with pytest --with requests --with httpx --with markdownify --with warcio python -m pytest tests -q
```

Result: **1129 passed, 1 skipped, 793 subtests passed** in 42.85 seconds.
The initial run's nine failures were fixture initialization errors caused by
the absent directory; no application or test behavior was changed to resolve
them. The Screen regression exercises the real JSON CLI: overlong and missing
rankings exit 1 with actionable errors; restored valid input exits 0 with
`valid=true` and no hard errors.

The EPO module passes `go test ./...`, and `scripts/build_epo_mcp.sh` builds the
checkout-local binary. Go regression cases cover empty, short and overlong
continuations, malformed responses, mismatched ranges and changed totals,
initial failure evidence, missing publication identifiers, duplicate provider
positions, valid zero results and echoed/clamped final ranges.

A separate local HTTP probe invoked the actual Go handler with registered
temporary fixture roots and saved its raw output directly. Those outputs were
then passed unchanged to the v4 assembler and the actual
`validate_workflow_contract.py --search-attempt-draft` command. Semantic CQL
was taken from the emitted request; no result counts or statuses were patched.

| Fixture response | Retained unique publications | Retrieved through | Provider calls | Draft query status / outcome | Truncated | Draft CLI exit |
| --- | ---: | ---: | ---: | --- | --- | ---: |
| 100 records, then empty page; total 130 | 100 | 100 | 2 | partial / accepted | true | 0 |
| 130 valid positions including one repeated PN | 129 | 130 | 2 | completed / accepted | false | 0 |
| First page contains 50 of the required 100 records | 0 | 0 | 1 | failed / provider_failure | false | 0 |
| Valid zero-result XML | 0 | 0 | 1 | completed / zero_results | false | 0 |

A successful draft CLI exit validates the recorded outcome; it does not turn
a provider failure into a successful search. No live patent case was rerun.

Local acceptance receipts are retained under
`.local/diagnostics/page-integrity/`: `python-suite-run2.log`, `go-suite.log`,
`handler.log`, `receipt.json`, the per-scenario draft logs and `verify_chain.py`.
The tracked Go and Python regression tests cover the corrected boundaries;
the local probe records the additional cross-language acceptance run.
