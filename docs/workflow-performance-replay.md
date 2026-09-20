# Workflow performance and full-case replay

Status: **in progress; full-case acceptance has not passed yet**.

Base: merged PR12, `4d0bc627d6b8ecb9c56f23514191486504b21c35`.
Development/replay checkout: `/Users/longskyli/Desktop/Codex/patent-workflow-performance`, branch `codex/workflow-performance`.
Production checkout `/Users/longskyli/Desktop/Codex/patent` is read-only throughout this work.

## Confirmed bottlenecks and fixes

- The old worktree launcher reused the production CLI home. The new worktree launch projects current role paths and the complete current coordinator contract into a checkout-local CLI home. The primary checkout keeps its existing session/resume behavior.
- Recovery guidance retained an obsolete restart instruction and report-publication order. These now agree with the current immutable-attempt and attempt-local report contracts.
- Historical two-Compare recovery executed 97 shell commands, including 9 coordinator-contract reads and 8 full-workflow validations. Repeated unchanged contract loading is avoidable; required semantic validation is retained.
- New-case initialization has no dedicated checked helper. The live replay spent 18 coordinator responses (247.08 seconds of measured response duration) and 38 shell commands before its initial state and dispatch preflight were ready. The new checked initializer creates only a fresh ordinary CN A state. In one synthetic local benchmark, initialization took 37.409 ms and the real validator 156.160 ms (193.569 ms total), with zero provider calls. These operation boundaries differ from the observed model-driven bootstrap; this is not an end-to-end speedup estimate.
- Fetch dispatch omitted required artifact paths, causing the specialist to search scripts and control contracts to reconstruct them. The dispatch helper now returns the complete registered target Fetch envelope, including task identity and attempt-local candidate/fulltext paths, while preserving legacy targets and other source jurisdictions.
- The same omission later caused a comparative Fetch to fail before acquisition. Comparative patent dispatch now includes the registered `doc_task` and both artifact paths, with result identity taken from the registered `task_info.json` rather than the workflow's optional case label. A subsequent recovery exposed a source-origin conflict: document history retained the earlier Screen origin while the new attempt used a local PDF. Dispatch now derives its source envelope from the current registered task/attempt and preserves document history as audit data.
- A normally returned patent Fetch failure could not pass runtime terminalization because its immutable `result.json` existed. The explicit terminalization gate now accepts a validated failed patent result after checking the exact runtime tuple, unselected state, result identity and hash. It preserves the bytes and records failure; successful or partial evidence cannot use this path.
- A read-only final acceptance helper rejects a case with only a completed-looking phase/report while required work, bindings, or evidence gates remain incomplete.
- A later negative test exposed a completion gap: terminal-looking agent tasks could hide an active retrieval round or document Fetch/Compare stage. The completion helper now checks those separate state containers and requires an acquired fulltext to have a terminal comparison outcome. Optional sources that were never started remain optional.

- The initial null cutoff conflicted with the task-info builder; fresh state now leaves it unset until selected target derivation. New states use the authoritative coverage field, and the validator retains the same gap gates with legacy compatibility.
- v3 Feature forbids the old paper-routing field, but coordinator guidance still awaited it. Source order now follows the user instruction or claim-only technical signals; paper/gap fallback gates remain in force.
- Fetch fallback guidance referenced acquisition services outside its available tools. It now explicitly hands actual failures to coordinator recovery with registered exact sources or local PDF, without inventing unavailable-tool calls. Separately, all 95 observed Fetch requests hid the registered EPO/Annas namespaces behind `tool_search`, which the Fetch contract forbids using. The model policy had omitted `patent.fetch`; adding only `supports_search_tool=false` makes these tools directly visible. A matched real-CLI probe against a local mock endpoint and mock MCP servers reproduced both configurations: direct EPO/Annas tools appeared only with the corrected metadata, with zero business-provider calls and zero mock `tools/call` requests. Models, provider route and permissions were unchanged; the active replay was not restarted to apply this fix.
- Feature hashing/anchor instructions are explicit, and coordinator handoff omits target fulltext from ordinary Feature inputs. The current replay predates these prompt fixes; it read a bibliographic header during diagnostics. Independent review of all 28 feature quotes and multilingual retrieval fields found no header-derived legal feature.

## Evidence and comparison limits

The preserved PR12 CN115345132A replay spans 29 native sessions and 9.64 hours. Nine native `search_patents` calls had a combined recorded tool round-trip of about 20.3 seconds. These are native tool-call observations, not a count of successful upstream HTTP transactions. Coordinator and specialist wall spans overlap and include reasoning, diagnosis, interrupted sessions and gaps; their sums must not be presented as end-to-end processing time.

One first-round Fetch ended at `2026-09-20T10:15:44.868Z`; its Compare began at `2026-09-20T14:09:56.635Z`, an observed gap of 3h54m11.767s. The available logs do not establish OS sleep or a provider wait as its cause.

Read-only full validation of the preserved PR12 workspace took 0.174 seconds, with zero hard errors and five existing advisories. This does not support weakening validation as a performance measure.

The fresh complete replay started at `2026-09-20T16:29:44Z`, case root `workspace/full_replay_20260921_CN115345132A`. It starts at target acquisition and has no inherited Feature, Screen, Compare or Judge judgments or old two-round cap. A transparent local relay records request start, headers, first chunk and completion; an offline test confirmed identical request/response bodies and no authentication-header recording.

The fresh online target acquisition encountered HTTP503 at the base Google Patents URLs, then succeeded through an exact-publication query URL and its linked Google storage PDF. Fetch performed OCR and identified all 11 claims. A historical original public PDF was also staged as a fallback (SHA-256 `50b5c9c18f316e0830699b0c24e14423f7b843ecb0106171e458496eff586132`), but was not dispatched or selected. Network retries remain part of the measured time. The run also exposed a null cutoff initialization field that prevented `build_task_info`; the coordinator repaired its unset field through the state helper before starting Feature.

The first live Search round made three valid EPO tool calls, returning 0, 6 and 0 candidates in a combined 6.618 seconds of native tool round-trip time. A fourth empty-argument call failed locally before an upstream EPO request; it remains recorded as a runtime failure and is excluded from the provider-call count. The stage spent roughly 13 minutes overall, including model inspection of fixtures/validator code and manual assembly of the result. A mechanical v2 result assembler is now integrated and independently tested, including two 160-result windows and cross-window deduplication; it was not used for this round. It derives identifiers, counts and provenance from registered raw outputs while retaining model responsibility for query semantics. Screen classified all six candidates as low relevance and chose two exploratory fulltext acquisitions, without treating abstract evidence as a legal conclusion.

At `2026-09-20T17:21:42Z`, the original CLI exited after a stream interruption, a 502 upstream EOF and a 400 requiring reasoning text to be passed back. Two Fetch attempts had been registered but had no runtime IDs or artifacts. After confirming that the original processes had exited, the supervisor resumed the same native session at `17:25:05Z` using the supported `exec resume` command. The next turn returned normally and reconciled the existing attempts. No selected upstream result, attempt identity, model alias or provider route was replaced. Original logs and separate recovery logs are retained under `.local/full-replay/`.

Implementation changes arrived during this replay, and recovery loads current coordinator guidance. Its final elapsed time will therefore describe a mixed-version diagnostic replay, not a controlled before/after performance comparison.

The first comparative Fetch attempts then returned failure: one lacked dispatch paths and made no acquisition call; the other encountered three Google HTTP503 responses and an absent role tool. Both child sessions finished. The supervisor paused the root model's unsuccessful state-repair loop while fixing and testing the terminalization mismatch, then resumed the same session at `17:39:19Z`. The root successfully preserved and closed both failed attempts at revisions 20 and 21. Exact-publication web pages supplied two original PDF download links; both PDF downloads returned HTTP200 and were preserved outside the business workspace with URL/hash provenance for checked registration by the native coordinator. They are fresh public source inputs, not inherited case judgments or accepted fulltext results.

The two fresh comparative PDF acquisitions and comparisons are now selected. Independent review bound both PDF identities, result/fulltext hashes and comparison inputs. The Korean fulltext matches the original PDF text extraction exactly; only generic processor and memory features were fully matched. The Chinese OCR fulltext contains large figure-table transcriptions, including an unreliable OCR-only date. Original PDF pages were visually checked, and these table values are excluded from legal evidence. All eight Chinese comparison quotes are locatable claim or narrative text and remain partial matches; none uses the suspicious table date. Neither comparison concludes that novelty is destroyed. A second retrieval round is running to address the remaining technical gaps. These completed comparisons are not full-case acceptance.

A separate review task reported two PR12 defects under repair: an empty EPO continuation XML page could advance `retrieved_through`, and an extra Screen ranking could raise `IndexError`. This work does not duplicate those fixes. The current 0/6/0 retrieval has no multi-page call; future pagination acceptance must check returned records and incorporate the independently delivered repair.

## Evidence locations

- `.local/supervision.md`: active checkpoint and process/recovery ownership.
- `.local/runtime-readonly-baseline.json`: 88 production state/environment hashes.
- `.local/config-audit.md`, `.local/runtime-isolation.md`: configuration findings and checks.
- `.local/latency-analysis.md` and `.json`: source-linked historical timeline.
- `.local/capture9-command-baseline.json`, `.local/relay-volume-baseline.json`: historical coordination overhead.
- `.local/full-replay/`: live prompt, request/response captures, event log, process identities, initialization timing and staged-public-source provenance.
- `scripts/analyze_workflow_timing.py`: read-only native JSONL analyzer.
- `.local/diagnostics/fetch-tool-projection-audit.json`, `fetch-model-policy-mcp-probe.json`: captured tool visibility and controlled native-CLI projection comparison.
- `.local/diagnostics/context-compaction-audit.json`: observed context reductions and separate stream/reasoning compatibility errors.
- `.local/initializer-benchmark.json`: one synthetic local initializer/validator measurement with no provider call.
- `.local/full-replay/independent-feature-review.json`: hash-bound review of the published Feature.
- `.local/full-replay/independent-screen-review.json`: candidate identity reconciliation and review of the Screen evidence limits.
- `.local/full-replay/public-sources/provenance.json`: freshly downloaded comparative PDF sources; registration and Fetch validation remain separate gates.
- `.local/full-replay/independent-kr-fetch-review.json`, `independent-kr-compare-review.json`, `independent-cn-compare-review.json`: selected comparative source, hash, quote and evidence-limit reviews.
- `.local/production-preservation-check.json`: all 88 baseline files unchanged at the recorded checkpoint.

## Implementation validation

At commit `586f464`, the independent Python suite had **1174 passed, 1 skipped, 799 subtests passed**, 42.60 seconds. After Search assembler integration, comparative dispatch and failure terminalization fixes, the independent full suite passed **1197 tests, 1 skipped, 830 subtests**, 45.07 seconds (`.local/independent-final-python-tests-pass3.log`). EPO Go suite also passed earlier; EPO Go implementation was unchanged afterwards. The Fetch model-policy fix passed seven independent policy/startup tests and a captured real-CLI, zero-provider comparison using identical mock MCP registrations. The current live session still uses the catalog loaded before that fix; live-case uptake has not been claimed.

## Final acceptance

Pending. Required final checks include successful selected target/Feature/Judge/Report, all required retrieval and document work terminal, immutable selected input/artifact hashes, strict report validation and identical root delivery, actual evidence/verification execution, stage timings, condition-aware comparisons, and unchanged production state. A local test pass or native CLI exit code alone is insufficient.
