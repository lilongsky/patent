# Web history MCP implementation

## Workspace and dependency

- Workspace: `/Users/longskyli/Desktop/Codex/patent-web-history`
- Branch: `codex/web-history-evidence`
- Base dependency: completed MiniMax commit `20c4c9c` from `codex/minimax-websearch-fallback`; the coordinator fast-forwarded this worktree before integration edits began. The dependency reports 899 passing tests and 669 passing subtests.
- The coordinator owns planning, delegation, review and acceptance; luna max workers own implementation and tests.

## Agreed behavior

1. A page claiming publication before the selected patent cutoff invokes archive corroboration over `[claimed publication date, cutoff)`. Missing archives do not prevent content comparison/citation; Judge assesses the page's recorded date basis.
2. A highly relevant page, even with a later current publication date, invokes historical lookup over all dates before cutoff. Without pre-cutoff historical content it remains a lead. Search/coordinator supplies relevance reasoning and target feature references; Fetch and the MCP do not decide technical relevance.
3. When both reasons apply, use the second, wider range while retaining the first reason's permission to evaluate/cite the current page if archives are missing. Query scope and current-page fallback eligibility are independent: a verified page claim before cutoff permits fallback even in the wider mode; a late/unknown page without an older archived body remains a lead. Use selected `task_info.json.prior_art_cutoff_date`, default `Asia/Shanghai`, and the exclusive local midnight boundary converted to UTC. Do not conflate capture time, page-claimed date and retrieval time.
4. Wayback first; Common Crawl only if no usable historical content. Query up to 12 overlapping CC collections, newest first, and try at most 3 distinct-content captures per provider. Preserve limits and failures as coverage facts, never as proof no older page exists.
5. Support raw HTML/text and direct PDF. Preserve raw bytes and provenance; normalize HTML to Markdown, and use the existing Fetch OCR bridge for PDFs. Missing dynamic content and truncated captures are explicit.

## Frozen integration interface (v1)

Server registration: `web_history`; sole public tool: `mcp__web_history__check_web_history`.

Tool input:

- Required: `url`, `prior_art_cutoff_date` (`YYYYMMDD`), `mode` (`corroborate_claimed_date` or `find_pre_cutoff_version`), absolute `workspace_root`, absolute immutable `output_file`, absolute `artifact_dir` within the same registered attempt.
- Optional: `cutoff_timezone` (default `Asia/Shanghai`), `claimed_publication_date` (required in corroboration mode), `claimed_date_evidence` (caller-supplied page quote/source pointer, retained as a hint), `resume_from` (prior task-relative result pointer plus SHA-256).
- Query and artifact paths must remain bound to the explicit caller/case workspace. The service does not find cases by scanning directories or reading global client config.

Receipt fields: `schema_version: 1`, `tool`, `query`, `archive_status`, `provider_results`, `snapshots`, `selected_snapshot`, `coverage`, `artifacts`, `next_cursor`.

- `query` preserves URL, mode, claimed date/evidence, cutoff and timezone. Canonical dates use `YYYYMMDD`; accepted ISO date input is normalized. `query.derived_utc_bounds` has `start_utc` (UTC ISO or null for the wider mode) and `end_utc_exclusive` (UTC ISO); optional local-display fields do not change these authoritative bounds. Validators recompute the bounds with `zoneinfo`.
- `archive_status`: `found_content`, `index_only`, `no_match`, `incomplete`, `error`.
- `selected_snapshot` is null unless validated historical content was retrieved. Each snapshot has `snapshot_id`, `provider` (`wayback` or `common_crawl`), `original_url`, `timestamp` (14 digits), `captured_at` (UTC ISO), `archive_url` (nullable for CC), `mime_type`, `http_status`, `locator` (object with provider-specific actual replay/index/range identity), `raw_file`, `raw_sha256`, `content_file`, `content_sha256`, and optional `markdown_file`/`markdown_sha256`. File pointers in receipts are case-relative. Preserve indexed and actual retrieval identity/times and discrepancies.
- `coverage` has `cc_batch_limit: 12`, `cc_batches_queried`, `complete`, `stop_reason`, and provider capture-attempt counts. `no_match` means only the successfully searched scope. Time-sliced continuation retains the original query and cumulative collection/capture budget. A cap that leaves eligible collections/captures unsearched is a terminal limited result, not permission to reset the budget. Exhausting all available eligible collections (including exactly 12) is distinct from truncating a larger collection list at 12.
- Raw index responses, HTTP metadata, raw replay/WARC/ARC bytes and decoded content are immutable artifacts with hashes. The MCP return includes the receipt path and its SHA-256 without printing full bodies.

Fetch integration adds `web_history_contract_version: 1` and `archive_evidence` containing `result_file`, `result_sha256`, `selected_snapshot_id` (nullable). Keep existing `web_search_binding` exact and unchanged. New historical Fetch methods: `archive_snapshot`, `archive_snapshot_pdf_ocr`; current-page fallback keeps existing exact-URL methods. Archive capture time is not copied into `publication_date`. Nullable historical publication metadata must be accepted when archive provenance provides the temporal basis.

The workflow validator binds the receipt to the exact candidate URL, selected cutoff and selected content hashes. Compare uses the selected version's actual text. For HTML, bind Fetch's selected Markdown to the service markdown artifact, not to the raw HTML payload hash. For PDF, verify the archive PDF through the existing OCR input/staged/output hash chain rather than equating PDF and Markdown bytes. Judge/Report distinguish archive capture evidence, page-claimed dates and unconfirmed temporal basis. Historical title differences alone do not invalidate an archive whose captured identity is verified. Prior Fetch contracts remain readable.

## Ownership

- `history_service`: new `mcp_servers_mac/web_history/` only; provider adapters, protocol, artifacts, continuation, parsing and service dependency manifest. Propose necessary shared-file edits to the integration worker.
- `history_integration`: launcher/config/role/skill/template/validator and workflow edits; integration documentation. Wait for the coordinator's base-ready notice before editing existing files.
- `history_tests`: new service and workflow acceptance tests, regression execution and test reports. Do not modify production implementation.
- Coordinator: this plan, development coordination records, dependency fast-forward, interface decisions, code review, acceptance and final git delivery.

## Acceptance

Cover both user scenarios, before/same/after cutoff including UTC crossing, source identity and replay time drift, WARC/ARC range and timestamp verification, 12-collection continuation budget, 3-capture limits, empty vs failure responses, unreadable/truncated/PDF handling, immutable artifacts and tampered hashes, current-page fallback without archives, historical Fetch/Compare quotes, role exposure and historical contract compatibility. Run focused tests then the required repository regression suite. Use small public URLs for live read-only smoke tests; no real patent case is adjudicated by smoke tests.

## Reference design

The starting reference is [Mearman/mcp-wayback-machine](https://github.com/Mearman/mcp-wayback-machine). This implementation uses date-bounded CDX queries and verifies the actual replay timestamp and source identity, because a closest-snapshot response alone does not establish that the page predates the selected cutoff. Common Crawl supplies a second source when Wayback provides no usable body. Both providers feed the same immutable receipt contract for the existing Fetch/Compare/Judge workflow.

## Acceptance results

- The full repository test run passed: **929 tests and 669 subtests**, including 30 new history service and workflow acceptance tests. The full log is retained locally at `workspace/web-history-development/attempts/history_tests/attempt_001/full_pytest.log`.
- The actual registered launcher completed MCP initialization and exposed only `check_web_history` with the declared isolated dependencies.
- `python3 scripts/validate_workflow_contract.py` returned `workflow contract: OK`, and `git diff --check` passed.
- A real Wayback query retrieved an `example.com` capture at `20231230151802` with one body attempt.
- A separate Common Crawl smoke used real collection/index/range requests and retrieved `CC-MAIN-2024-51`, capture `20241214183829`, with one 1,223-byte HTTP 206 range. That smoke substituted an empty Wayback index to exercise Common Crawl independently; automatic fallback is covered by deterministic tests.
- Live receipts, raw artifacts and hashes remain under `workspace/web-history-development/attempts/history_service/attempt_001/`. These development outputs are ignored by Git.

The new checkout starts with `./scripts/start_patent_codex.sh`. Its local runtime environment file is ignored and has mode `0600`; no global client configuration was changed.

## Closure follow-up (in progress)

The user authorized closing the gaps found in the subsequent integration audit. The starting commit is `44fb52e`, including MiniMax PR #10 and its review fixes; that baseline passed 944 tests and 688 subtests.

Required outcomes:

1. New Web candidate Fetch dispatches carry a machine-checked historical-query decision. Required queries and their URL/cutoff/mode cannot disappear through omitted optional result fields. Existing completed cases remain readable.
2. Compare, Judge and Report consume history metadata derived from selected Fetch receipts. Their formal validation/publication paths reject missing or altered required evidence and temporal/coverage disclosures.
3. The generic Fetch validator reuses the history validator when validating a history-enabled result; missing required context fails explicitly.
4. Keep the native history MCP available to Fetch in the actual runtime. Codex 0.154 does not apply role-level MCP overrides: two specialist probes and the role-loader source established that a project-disabled server cannot be enabled by Fetch. Use project-level registration and Fetch-only workflow instructions/dispatch validation. MCP visibility is shared; do not claim runtime isolation of the coordinator or other specialists. Do not add an independent bridge or modify Codex to simulate unsupported role isolation.
5. Remove conflicting instructions about nullable publication dates on archived bodies. Keep page publication dates, archive capture timestamps and retrieval times separate.
6. Run focused positive/negative acceptance through the real dispatch/Fetch/Compare/Judge/Report scripts, then the full regression suite. Perform an isolated real-input acceptance run after selecting the public patent or user-supplied case; distinguish real provider/model execution from deterministic fixture tests.

Ownership: `history_closure_core` owns shared business contracts and validators; `history_closure_runtime` owns runtime configuration and role/skill prose; `history_closure_tests` owns independent tests. The coordinator owns this plan, interface decisions, supervision, acceptance and git delivery. Development results use new immutable attempt directories beneath `workspace/web-history-development`.

Closure acceptance distinguishes three types of evidence:

- Deterministic integration: real project helpers and MCP service with controlled provider responses, including `prepare_agent_result.py --init/--publish` and Report publication. This verifies interfaces and rejection behavior; it is not a model-run patent review.
- Runtime capability: the actual patent launcher and a real Fetch specialist must expose the intended tool. TOML parsing or an MCP handshake alone is insufficient.
- Independent case: provisionally use public patent `CN110192206A` (priority `20170523`) in a new case root. Keep provider requests, actual model sessions, selected attempts and any runtime blockers explicit. Never represent fixture-written conclusions as actual specialist output.

Required negative cases include omitted new dispatch decisions, a missing or forged receipt, altered URL/cutoff/mode, altered raw/body hashes, removed or changed Compare/Judge metadata, and omitted Report temporal/coverage disclosure. Compatibility cases include an unknown current-page date before Fetch, an explicit low-relevance decision, ordinary paper Fetch, completed legacy contract-6 attempts, and a verified early current page with no archive body.

### Closure verification

- Final regression: **956 tests and 688 subtests passed**. The retained log is `workspace/web-history-development/attempts/history_closure_tests/attempt_001/full_pytest_final.log` (SHA-256 `ee845f6a610db573958580760e85f0a85bf4766785fdbd2d48b9cb6ea025e965`). Earlier failed runs remain available in that attempt directory.
- Focused acceptance: **21 tests passed**, including actual Compare and Judge initialization/publication, Report manifest generation and Markdown validation, altered or missing history metadata, and an ordinary Judge with an empty history collection.
- MiniMax/history/fallback specialization: **78 tests and 29 subtests passed**. Static workflow checks: **227 tests and 247 subtests passed**. The standalone workflow validator also returned `workflow contract: OK`.
- The runtime probe reached the native service using invocation-local `--approve-for-me`. The default non-interactive `approval_policy = "never"` rejected the call before service execution. Project-level MCP visibility is shared; Fetch-only use is a workflow rule, not runtime tool isolation.
- A separate real-input run for `CN110192206A` uses `workspace/web-history-live-acceptance-CN110192206A`; its runtime logs and final acceptance status are recorded separately under `workspace/web-history-development/attempts/history_closure_livecase/attempt_001`. A deterministic test pass does not establish that this real case completed.
