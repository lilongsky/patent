# Web history workflow integration

This document describes the production integration of the v1 `web_history`
MCP into the patent workflow. It is intentionally separate from the provider
implementation in `mcp_servers_mac/web_history/` and from the frozen protocol
in `docs/web-history-implementation.md`.

## Trigger and ownership

Search/coordinator owns the decision that a candidate is highly relevant and
the target feature references. Fetch and the MCP only execute the archive
request they receive; they never infer technical relevance.

For each accepted WebSearch candidate, coordinator dispatches one immutable
Fetch attempt with the exact candidate URL and `web_search_binding`.

Two archive triggers are supported:

1. If Fetch verifies that the current page claims publication before the
   selected cutoff, use `mode: "corroborate_claimed_date"` and the half-open
   interval `[claimed publication date, cutoff)`. A missing archive is still a
   valid Fetch outcome for current-page comparison and citation. Judge decides
   the temporal weight from the recorded current-page observation and archive
   result.
2. If Search/coordinator marks the page highly relevant, use
   `mode: "find_pre_cutoff_version"` over all dates before the cutoff. This
   applies even when the current page claims a later publication date. A
   missing pre-cutoff body leaves a late or unknown-date page as a lead and
   cannot enter the selected Compare chain. If the page also has a verified
   early publication claim, the wider query still preserves trigger 1's
   permission to evaluate and cite the current page when no archive body is
   found.

When both triggers apply, the wider historical lookup is used. The cutoff is
`task_info.json.prior_art_cutoff_date`; the default timezone is
`Asia/Shanghai`, and the exclusive local-midnight boundary is converted to
UTC. The page-claimed date, the timestamp when the archive service captured
the page, and the Fetch retrieval time remain separate fields.

Every new Web Fetch dispatch records `history_dispatch_version: 1` and the
machine-checked trigger below. The trigger is required even when the page
claim is still unknown; in that case `page_claim_before_cutoff` is `null` and
Fetch may activate the claimed-date branch only after verifying the current
page's publication date. An early verified observation upgrades the trigger
regardless of `high_relevance`; when `high_relevance` is true, the wider
pre-cutoff query still wins. `relevance_basis` is retained as the selected
Search/coordinator evidence for the decision, including when
`high_relevance` is `false`.

```json
{
  "history_dispatch_version": 1,
  "historical_trigger": {
    "page_claim_before_cutoff": null,
    "high_relevance": true,
    "claimed_publication_date": null,
    "claimed_date_evidence": null,
    "relevance_basis": {
      "source": "search",
      "reason": "candidate matches the selected target feature",
      "result_file": "attempts/web_search_gap_f7/attempt_001/result.json",
      "result_sha256": "<sha256>",
      "candidate_id": "candidate_001",
      "feature_ids": ["F1"]
    }
  }
}
```

`page_claim_before_cutoff` may be `true`, `false`, or `null`; `high_relevance`
is boolean. `claimed_publication_date` and `claimed_date_evidence` are nullable
until the page claim is verified. `relevance_basis` is an exact object with
`source`, `reason`, `result_file`, `result_sha256`, `candidate_id`, and a
non-empty `feature_ids` array. The dispatch helper derives
`historical_query` (including `mode`, the cutoff, timezone, claimed-date
evidence, and `derived_utc_bounds`) from this trigger; a model or result file
must not invent or replace it.

## Launcher and runtime paths

Register one server named `web_history` in `.codex/config.toml` and expose only
`mcp__web_history__check_web_history`. Route it through the repository launcher
so the child receives `MCP_CALLER_WORKSPACE_ROOT`; the caller passes the case's
absolute `workspace_root`, `output_file`, and `artifact_dir` explicitly. The
runtime capability gate also accepts the explicitly known display spelling
`mcp__web_history.check_web_history` and maps it to that canonical contract ID;
the raw display name remains in the dispatch envelope for audit, while
`required_tools` and `missing_tools` stay canonical. Other dotted names are not
split generically or treated as this tool. The launcher must reject a root
outside its caller root and the service must reject
roots that are not under the case workspace area. The registered command uses
the service project's isolated runtime: `uv run --directory
mcp_servers_mac/web_history python main.py`. This keeps `httpx`, `markdownify`,
and `warcio` available without assuming they are installed in the Codex
profile's system Python, and the direct `main.py` entrypoint matches the
checkout's flat service layout.

`scripts/start_patent_codex.sh` supplies role config paths from the current
checkout at launch time. `.codex-cli/patent.config.toml` uses checkout-relative
role paths as the shared source template. For a normal checkout, the launcher
keeps the source `CODEX_HOME` and its session history, writes a checkout-specific
`patent-runtime-<hash>.config.toml` beside the source profile, and leaves the
source symlink untouched; a worktree uses its isolated runtime profile.

The project-level `web_history` server is enabled so a native Codex runtime can
start the service. Codex 0.154.0 parses role MCP tables, but its role overlay
does not apply `mcp_servers` overrides; the role loader's typed overrides omit
that table and its tests require the base MCP map to remain unchanged. The
project-level `.codex/config.toml` is therefore authoritative for MCP server
registration, including `enabled`, command, and arguments. A role TOML's
`mcp_servers` table cannot enable, disable, or retarget that server; the same
rule applies to the EPO registration used by Search. Keep project-level MCP
paths checkout-relative so a worktree does not silently launch a sibling
checkout's binary. Project registration is shared across roles in one runtime
and cannot be isolated by a role TOML. That shared registration does not prove
that every child actually receives a usable MCP handle; child capability must
be observed at runtime. This is a native runtime visibility limit, not a
coordinator-disabled state and not an invitation to add a bridge or global CLI
override. The Fetch role's prose contract and dispatch validation remain the
enforcement boundary: only Fetch may execute a coordinator-supplied history
trigger, while Search/coordinator may provide the trigger and request
parameters but must not call the history MCP. OCR continues through the
existing `ocr_cli_bridge.py`; the history service only returns immutable
archive artifacts and provenance.

The limitation is recorded against the pinned public CLI source at commit
`50d77959bf927293c4b5ddcca81d05331ae582ea`:
[`role.rs`](https://github.com/openai/codex/blob/50d77959bf927293c4b5ddcca81d05331ae582ea/codex-rs/core/src/agent/role.rs)
and
[`mcp_types.rs`](https://github.com/openai/codex/blob/50d77959bf927293c4b5ddcca81d05331ae582ea/codex-rs/config/src/mcp_types.rs).

For a bounded, non-case capability smoke, an operator may opt in to Codex's
automatic approval review for that invocation:

```sh
./scripts/start_patent_codex.sh exec --ephemeral --json --approve-for-me \
  -C /absolute/path/to/patent-web-history -
```

Pass a prompt that uses an intentionally invalid URL when the smoke must stop
before any provider request. `--approve-for-me` is invocation-local and must
not be added to the project or global config; Codex does not allow combining
it with `--sandbox`. A default non-interactive run that keeps a
non-interactive `never` approval policy can reject an MCP call before the service sees it.

The parent invocation remains the authority for approval and sandbox settings.
In Codex 0.154.0, the role overlay projects only its bounded role fields; the
legacy `never` approval and full-access sandbox settings once used in
the Fetch, Search, and other role TOMLs do not override a parent launched with
`--approve-for-me`. That parent setting is propagated to the child as
`approval_policy = "on-request"`, automatic review, and
`sandbox_mode = "workspace-write"`. The role prose and dispatch contract still
decide which role may call `web_history`; this is only the machine approval and
sandbox inheritance rule. The source order is recorded in the pinned Codex
role implementation and in the child-spawn and CLI flag sources
[`child_config.rs`](https://github.com/openai/codex/blob/50d77959bf927293c4b5ddcca81d05331ae582ea/codex-rs/core/src/agent/child_config.rs)
and
[`shared_options.rs`](https://github.com/openai/codex/blob/50d77959bf927293c4b5ddcca81d05331ae582ea/codex-rs/utils/cli/src/shared_options.rs),
all pinned to the commit cited above.

`--ephemeral` disables session persistence. If automatic review starts
Guardian in that mode, a warning such as `failed to refresh guardian trunk
rollout snapshot: Session persistence is disabled` is non-fatal: the current
review outcome is returned, but the completed review cannot be committed for
later persistent Guardian trunk or fork-history reuse. Long case runs that may
need repeated approvals should omit `--ephemeral` so that review history can be
persisted. The short invalid-URL smoke command above may keep `--ephemeral` to
avoid persisting a smoke session.

## Runtime acceptance status

The bounded runtime checks below are recorded by immutable local artifacts
(paths are relative to the repository root; SHA-256 values identify the files):

- The top-level `web_history` smoke reached the service's early URL validation
  and returned the expected invalid-URL failure before provider work:
  `workspace/web-history-development/attempts/history_closure_runtime/attempt_001/fetch-permission-probe4.jsonl`
  (`907b08fd183d6f3813534d93d44c16dbc153a9648453fe138109f6428d27fc62`).
- The full CN110192206A case stopped at revision 49 on the MiniMax capability
  blocker. No native Fetch history acquisition or downstream Judge/Report
  completion is claimed:
  `workspace/web-history-development/attempts/history_closure_livecase/attempt_001/last-message.md`
  (`9306a105d325f3f96ec6bac460b177e288e891f94229f9bd33bf01c7b5e83656`).
- In the persistent Search child, the raw `function_call.name` was
  `mcp__minimax.web_search` (the dot form, without the configured double-
  underscore namespace spelling) and the router returned `unsupported call`.
  The Fetch child emitted no function call; its model-reported tool list had no
  MCP handle, which is not a registry dump:
  `workspace/web-history-development/attempts/history_closure_native_routing_probe/attempt_001/raw-session-audit.json`
  (`4b65433f1aafc1530c331e2b4640ebcd9ce6e5fc1d4a40a5e3bbc568fba3ebf8`).
- The persistent `mcp_optional_startup_grace_ms=0` comparison produced the
  same Search rejection and Fetch capability absence, with no startup timeout
  and no production configuration write:
  `workspace/web-history-development/attempts/history_closure_native_routing_probe/attempt_002/result.json`
  (`85fcf18f437b78d45a7db4105183755bce2c95bd5cf09733e6c78fc0df7a484f`).

## Fetch result contract

The existing `web_search_binding` remains exact and unchanged:

```json
{
  "result_file": "attempts/web_search_gap_f7/attempt_001/result.json",
  "result_sha256": "<sha256>",
  "round_id": "web_round_001",
  "candidate_id": "candidate_001",
  "url": "https://example.test/page"
}
```

A history-enabled Fetch adds:

```json
{
  "web_history_contract_version": 1,
  "archive_evidence": {
    "result_file": "attempts/fetch_NPL_web_page/attempt_001/web_history/result.json",
    "result_sha256": "<sha256>",
    "selected_snapshot_id": "wayback:20200101000000:https://example.test/page"
  },
  "current_page_publication_date": null,
  "current_page_publication_date_evidence": null
}
```

`selected_snapshot_id` is nullable for `no_match`, `index_only`, or other
outcomes with no validated historical body. The result pointer and hash must
refer to the immutable receipt returned by the sole history MCP call. A
successful archive claim without a readable receipt, raw provider artifact,
and selected snapshot artifact is rejected by both Fetch preflight and the
workflow validator.

History-backed Fetch methods are `archive_snapshot` for HTML/text and
`archive_snapshot_pdf_ocr` for direct PDF. Current-page exact URL fallback
continues to use the existing exact URL methods. Historical publication
metadata may be null or differ from the current page. New history Fetches also
record `current_page_publication_date` and
`current_page_publication_date_evidence` explicitly: these identify only a
verified date observed while fetching the current page, or are both null when
no such date was obtained. Exact-URL success requires the current-page pair to
equal the selected body's existing `publication_date` pair and precede the
cutoff. An archive method may carry a verified current-page pair when the
acquisition also read the current page; otherwise it carries `null`/`null`.
Archive capture time and the selected snapshot's publication metadata remain
separate temporal facts, and archive capture time must never be copied into
either date pair.

## Validator and selected chain

The Fetch validator checks all of the following before publish:

- the candidate URL, `web_search_binding`, and NPL identity are exact;
- the history receipt query URL matches the selected candidate URL, its mode is
  one of the two registered modes, its cutoff matches the selected
  `task_info.json` cutoff, and its timezone plus derived UTC bounds are valid
  and recompute exactly; selecting that mode from the coordinator trigger is a
  dispatch instruction;
- new history Fetch results contain both `current_page_publication_date` and
  `current_page_publication_date_evidence`, either a verified date/evidence
  pair or `null`/`null`; the fields refer to this acquisition's current page,
  while `publication_date`/`publication_date_evidence` refer to the selected
  body. A null observation uses the existing Fetch attempt status and does not
  create a new failure status. Legacy and non-Web Fetch results may omit these
  history-dispatch fields.
- receipt and every selected/raw/content/normalized artifact path is inside
  the registered Fetch attempt and its SHA-256 matches;
- `selected_snapshot_id` is present only when the receipt contains a validated
  body. For HTML, the Fetch Markdown body binds to the selected snapshot's
  `markdown_file`/`markdown_sha256` (or its validated text `content_file` when
  the service returned text); the raw HTML hash remains separate. For PDF,
  Fetch preserves the exact `ocr_cli_bridge.py` success summary under
  `ocr_bridge` (`status`, `provider`, `fallback_used`, `input_file`,
  `output_file`, `file_type`, `char_count`, `attempts`). The archived PDF bytes
  bind to the bridge input/staged copy and the resulting Markdown body hash
  binds to the bridge candidate/output, so a PDF payload hash is never
  compared directly with Markdown;
- an archive receipt cannot turn `index_only`, `no_match`, `incomplete`, or
  `error` into a successful historical body;
- the selected Fetch result and body are immutable before Compare consumes
  them.

The workflow validator repeats the chain from the selected pointers rather
than trusting fields declared by Fetch: WebSearch candidate → exact Fetch
attempt → history receipt/raw artifacts → selected body → Compare. Compare
uses the selected historical body text and records its actual body hash.
Judge receives the archive pointer and distinguishes page-claimed date,
current-page date observation, selected-body publication metadata, archive
capture evidence, and unconfirmed temporal basis. Report preserves those
distinctions. A historical title difference alone is not a mismatch if the
receipt's captured identity and URL are verified.

The checked result helpers derive downstream history fields from selected
receipts. Compare initialization pre-fills `history_metadata`,
`web_history_contract_version`, and `archive_evidence`; Judge initialization
pre-fills `historical_evidence` from the selected Compare records; and the
Report manifest helper collects terminal history Fetch evidence, including
failed or incomplete archive outcomes, for disclosure. When that helper
returns `historical_evidence`, the coordinator forwards the normalized array
unchanged to Report, including failed or non-selected terminal history
attempts; if the key is absent, Report treats it as an empty array. `archive_status` is
part of the derived metadata. The metadata names the selected-body date
`selected_body_publication_date` and carries the current-page date and evidence
as separate `current_page_publication_date` and
`current_page_publication_date_evidence` fields. Consumers preserve these
fields and do not restate archive facts from memory or a model-generated
summary.

Before writing the report Markdown, the Report agent obtains the machine-derived
history section with this read-only command:

```sh
python3 scripts/prepare_report_manifest.py \
  --workspace-root "{workspace_root}" \
  --print-history-disclosure
```

This mode takes no report attempt arguments and writes only the disclosure to
stdout. The agent uses that output as the source for the report's history table,
then performs its single attempt-local Markdown Write. It does not reconstruct
dates or archive status from memory.

The same checks run for attempt preflight and final publish. A malformed,
tampered, missing, or self-declared archive result cannot pass preflight and
therefore cannot become a selected Compare, Judge, or Report input.

## Native Codex MCP exposure

In the tested patent runtime with Codex CLI 0.154.0, Web History was exposed
only through deferred discovery. The project-level `[mcp_servers.web_history]`
entry therefore includes `omit_tools_from = ["deferred"]`, which keeps the
server's direct `mcp__web_history` namespace and `check_web_history` schema
available to `patent.fetch`. The removed `tool_search` feature flags are not a
replacement for this server setting, and role-local duplicate server blocks
are unnecessary.

The bounded native verification is recorded under
`workspace/web-history-development/attempts/repair_native_history_probe/attempt_005/`:
`observer-metadata.jsonl` proves the direct namespace/schema on the Fetch wire,
and `web_history_receipt.json` records the raw service result and artifact
hashes. This diagnostic receipt is capability evidence, not formal case
evidence.

## Compatibility

Legacy Fetch results without `web_history_contract_version` remain readable.
Legacy `web_search_binding` and NPL identity rules remain unchanged. Existing
completed cases and retired PatSnap status are not migrated or rewritten.
The requirement that a new dispatch record its trigger and selected cutoff in
workflow state is a coordinator dispatch instruction; the validator enforces
the selected cutoff and the receipt fields above. All attempt directories,
input pointers, and artifacts remain case-only and immutable.
