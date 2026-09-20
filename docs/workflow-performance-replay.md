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
- A read-only final acceptance helper rejects a case with only a completed-looking phase/report while required work, bindings, or evidence gates remain incomplete.

- The initial null cutoff conflicted with the task-info builder; fresh state now leaves it unset until selected target derivation. New states use the authoritative coverage field, and the validator retains the same gap gates with legacy compatibility.
- v3 Feature forbids the old paper-routing field, but coordinator guidance still awaited it. Source order now follows the user instruction or claim-only technical signals; paper/gap fallback gates remain in force.
- Fetch guidance referenced tools absent from its role. The fallback now explicitly hands actual failures to coordinator recovery with registered exact sources or local PDF, without inventing unavailable-tool calls.
- Feature hashing/anchor instructions are explicit, and coordinator handoff omits target fulltext from ordinary Feature inputs. The current replay predates these prompt fixes; it read a bibliographic header during diagnostics. Independent review of all 28 feature quotes and multilingual retrieval fields found no header-derived legal feature.

## Evidence and comparison limits

The preserved PR12 CN115345132A replay spans 29 native sessions and 9.64 hours. Nine native `search_patents` calls had a combined recorded tool round-trip of about 20.3 seconds. These are native tool-call observations, not a count of successful upstream HTTP transactions. Coordinator and specialist wall spans overlap and include reasoning, diagnosis, interrupted sessions and gaps; their sums must not be presented as end-to-end processing time.

One first-round Fetch ended at `2026-09-20T10:15:44.868Z`; its Compare began at `2026-09-20T14:09:56.635Z`, an observed gap of 3h54m11.767s. The available logs do not establish OS sleep or a provider wait as its cause.

Read-only full validation of the preserved PR12 workspace took 0.174 seconds, with zero hard errors and five existing advisories. This does not support weakening validation as a performance measure.

The fresh complete replay started at `2026-09-20T16:29:44Z`, case root `workspace/full_replay_20260921_CN115345132A`. It starts at target acquisition and has no inherited Feature, Screen, Compare or Judge judgments or old two-round cap. A transparent local relay records request start, headers, first chunk and completion; an offline test confirmed identical request/response bodies and no authentication-header recording.

The fresh online target acquisition encountered HTTP503 at the base Google Patents URLs, then succeeded through an exact-publication query URL and its linked Google storage PDF. Fetch performed OCR and identified all 11 claims. A historical original public PDF was also staged as a fallback (SHA-256 `50b5c9c18f316e0830699b0c24e14423f7b843ecb0106171e458496eff586132`), but was not dispatched or selected. Network retries remain part of the measured time. The run also exposed a null cutoff initialization field that prevented `build_task_info`; the coordinator repaired its unset field through the state helper before starting Feature.

## Evidence locations

- `.local/supervision.md`: active checkpoint and process/recovery ownership.
- `.local/runtime-readonly-baseline.json`: 88 production state/environment hashes.
- `.local/config-audit.md`, `.local/runtime-isolation.md`: configuration findings and checks.
- `.local/latency-analysis.md` and `.json`: source-linked historical timeline.
- `.local/capture9-command-baseline.json`, `.local/relay-volume-baseline.json`: historical coordination overhead.
- `.local/full-replay/`: live prompt, request/response captures, event log, process identities, initialization timing and staged-public-source provenance.
- `scripts/analyze_workflow_timing.py`: read-only native JSONL analyzer.
- `.local/initializer-benchmark.json`: one synthetic local initializer/validator measurement with no provider call.
- `.local/full-replay/independent-feature-review.json`: hash-bound review of the published Feature.
- `.local/production-preservation-check.json`: all 88 baseline files unchanged at the recorded checkpoint.

## Implementation validation

Independent final Python suite: **1174 passed, 1 skipped, 799 subtests passed**, 42.60 seconds. EPO Go suite also passed; EPO Go implementation was unchanged afterwards. The fresh-worktree fixture and launcher assertion failures found in the first runs were repaired and included in this final pass.

## Final acceptance

Pending. Required final checks include successful selected target/Feature/Judge/Report, all required retrieval and document work terminal, immutable selected input/artifact hashes, strict report validation and identical root delivery, actual evidence/verification execution, stage timings, condition-aware comparisons, and unchanged production state. A local test pass or native CLI exit code alone is insufficient.
