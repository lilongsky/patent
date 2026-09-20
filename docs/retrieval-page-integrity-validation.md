# EPO page coverage and Screen input validation

This follow-up starts from `runtime/codex` merge `4d0bc62` and fixes
deterministically reproduced page-coverage and Screen ranking defects. It does not change retrieval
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

Independent review also identified a limitation in equating parsed publication
count with provider positions. OPS can withhold a record while preserving its
position. The corrected parser distinguishes usable publications from these
explicitly unavailable positions; it does not treat arbitrary missing IDs as
valid placeholders.

The [official OPS reference guide](https://link.epo.org/web/searching-for-patents/data/en-ops-v3.2-documentation-version-1.3.20.pdf)
describes provider ranges and response `ops:range` metadata on page 61. The
implementation keeps provider positions separate from the unique candidate
count. Table 11 on page 23 places `status` on `exchange-document`; pages 58–59
describe the `invalid result` status and explain why unavailable records retain
their positions. Recognition requires that exact status on the element in the
exchange namespace. Unavailable positions are recorded separately in
`unavailable_positions` and never assigned invented publication numbers.

The official material does not include a complete unavailable-record XML
example. Placeholder tests are synthetic combinations of the documented
element, status and position contract, not captured production responses. They
make no claim about undocumented child content or the prevalence of withheld
records in real searches.

Availability and range coverage are separate facts. `retrieved_through` counts
validated provider positions, `results` contains only usable publication
identities, and `unavailable_positions` identifies positions with the explicit
provider status. A completed range can therefore remain an evidence gap. The
v4 assembler preserves available candidates as `partial / accepted` when the
window also contains unavailable positions. An entirely unavailable window is
`unavailable_results`, not `zero_results` or `over_limit`. A genuine failed
continuation remains partial and does not advance the cursor.

Modern v2 and v4 both bind the positions to Search query diagnostics and the
compact diagnostics in each Screen batch input. Modern v2 cannot use its
summary-only compatibility path to omit a known availability gap. Screen must
retain `coverage_gap_exists=true` and cannot declare `coverage_complete=true`
when its selected Search has these unavailable positions. This leaves the
existing candidate partitions and 80-document batch size unchanged.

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

Final result: **1135 passed, 1 skipped, 796 subtests passed** in 43.04 seconds.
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

The unavailable-record probe also ran the pre-fix `8df4925` Go module in an
isolated diagnostic directory. The exact same synthetic status contract
produced these before/after results:

| Provider response; total 130 | Before: retained / through | After: retained / through | Unavailable positions | After v4 query status / outcome |
| --- | --- | --- | --- | --- |
| Initial 99 usable + 1 unavailable; then 30 usable | 0 / 0 (failed) | 129 / 130 | 100 | partial / accepted |
| Initial 100 usable; then 29 usable + 1 unavailable | 100 / 100 (partial) | 129 / 130 | 130 | partial / accepted |
| 130 unavailable positions, no usable publications | 0 / 0 (failed) | 0 / 130 | 1–130 | completed / unavailable_results |
| Initial 100 unavailable; then an empty page | — | 0 / 100 | 1–100 | partial / unavailable_results |

For the last row, the aggregate Search outcome is `partial_failure`, retaining
the genuine continuation failure. Unknown-status initial and continuation
controls still fail or preserve only the previous valid page. All ten
handler-to-assembler-to-draft-CLI scenarios pass, including the four original
cases above, the four unavailable cases, and both unknown-status controls.
The raw position arrays, canonical query arrays and query diagnostics agree;
unavailable slots never appear as candidate publications.

A successful draft CLI exit validates the recorded outcome; it does not turn
a provider failure into a successful search. No live patent case was rerun.

Local acceptance receipts are retained under
`.local/diagnostics/page-integrity/`: `python-suite-run2.log`, `go-suite.log`,
`handler.log`, `receipt.json`, the per-scenario draft logs and `verify_chain.py`.
The tracked Go and Python regression tests cover the corrected boundaries;
the local probe records the additional cross-language acceptance run.

The before/after unavailable-record receipts are under
`.local/diagnostics/placeholder-baseline/` and
`.local/diagnostics/placeholder-integrity/`. The latter contains the actual
handler probe, `verify_chain.py`, ten-scenario `receipt.json`, raw-output plan,
per-scenario CLI logs, `python-suite-final.log`, `chain-final.log`, and the Go/build logs.
The final uncached Go suite passed in 2.509 seconds. Modern v2 integration
coverage proves that falsely declaring complete coverage is rejected, corrected
gap flags pass through draft and selected validation, stale batch diagnostics
are rejected, and summary-only Search output cannot hide unavailable slots.
