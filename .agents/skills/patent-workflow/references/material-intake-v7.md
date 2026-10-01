# Material Intake v7

This reference governs exact user-supplied documents and citations extracted from them. It keeps the source material, cited publication identity, and requested analytical purpose separate. Workflow state and all registrations use the v7 coordinator-action interface.

## Import the exact source

The case root is selected from the target and existing workflow context, never from the parent directory of an imported file. Import only an exact path the user supplied or an exact pointer already registered for this task. Preserve the original source. Do not scan sibling files, parent directories, attachment folders, or another case.

Register each material with a content-addressed `material_id` equal to its source SHA-256 and its observed `source_type`. Preserve the exact staged path, byte count, media type, and original name when available. `purposes` may contain several uses for the same material:

- `document_review`
- `novelty_search`
- `gap_search`
- `common_knowledge_evidence`

A purpose records why the material may be used; it does not make the material evidence or identify a publication. If one candidate is fetched for more than one purpose, each Fetch attempt records its own single purpose.

PDF imports retain exact source bytes, path, and hash. Do not invent extracted text, references, or OCR output at registration time. For Markdown, text, and HTML, conservatively extract explicit patent identifiers, DOI strings, and URLs. A numbered References entry may be retained as one exact candidate citation line. Retain the original character offsets as half-open positions, line and column coordinates, and the verbatim excerpt so a reviewer can return to the source precisely.

An accepted `material_normalization` attempt records a completed, hash-bound normalized artifact beside the original material receipt. Deterministic citation leads found in that exact artifact may be registered with `source_artifact.kind: "material_normalization"`, its exact path and SHA-256, and a source span/quote bound to those bytes. Such leads remain unverified and do not establish identity, publication date, exhaustive extraction, or evidence eligibility. The coordinator keeps a material-level `review` obligation open so each lead can be checked and resolved before Fetch/Compare. If no citation is extractable, the same obligation points the coordinator to inspect the exact artifact and register a candidate if appropriate. A later normalization attempt preserves prior receipts and candidate bindings; an identical normalized hash reuses the existing source occurrence, while different bytes create a distinct artifact-bound occurrence. A narrowed explicit action scope is applied to the accepted extraction, including an explicit empty action set; it does not revive withdrawn Fetch/Compare work.

`register-material` returns the authoritative `material_id`, staged `path`, `sha256`, and `media_type`. Later actions must use those returned values verbatim; do not calculate a storage path from an ID or substitute the original input path for the staged path. For a target local PDF, `start` additionally binds that exact registered PDF to `local_pdf_source` and its source provenance.

## Disposition and user scope

For ordinary “可以参考” instructions, choose useful cited items autonomously and record a reasoned disposition for evaluated items. A material may be irrelevant or duplicate; preserve that decision instead of silently discarding it.

When the user says all supplied items must be handled, create an obligation and disposition for each item. Apply every specifically requested operation to each identifiable in-scope item. If the user requested Fetch and Compare for all items, marking an item irrelevant or merely recording its citation is not a substitute for those requested operations. If an identity is unresolved, block only that item's dependent work and continue independent obligations. Never mark an unresolved citation as resolved to make the case complete.

For registrations under the latest explicit `all_registered_materials` or applicable `specified_materials` intent, the coordinator inherits that intent's action set and `required_by` for both imported citations and manually registered candidates. A prose or hard-policy follow-up does not withdraw those actions. `register-material` or `register-candidate` cannot narrow an active user scope with `requested_actions: []` or an `override_reason`; record a newer explicit user intent first. Action arrays are sets, so changing their order is not a scope change. Registration computes inheritance inside the checked state transaction, including when the intent changes while a large material is staged. An explicit `record-intent.requested_actions` replaces the prior applicable action set; omission carries it forward.

For report citations, inspect only the exact report imported or explicitly selected for this task. Extract each cited item with its source material ID, exact source span, verbatim quote, and observed identity. Do not read the report's siblings or infer a citation from an unprovided source.

## Resolve the cited publication

Record a citation candidate with `candidate_id`, `material_id`, `source_span`, `quote`, and `observed_identity`. Give every item an explicit `disposition` from `proceed`, `duplicate`, `irrelevant`, `out_of_scope`, or `unresolved`, with a reason. Keep `identity_resolution.status` as `unverified`, `verified`, or `rejected` until the identity is supported.

- A supplied publication identifier can go directly to Fetch as that exact requested identity. Preserve its publication kind code; do not substitute a family member or infer identity from a file name.
- A paper title can be resolved using bibliographic metadata. A DOI is not required when the title and metadata establish the work.
- Resolve a URL from that exact URL and the returned page. Do not construct a URL from a title, repository name, domain, or expected pattern.
- Preserve an ambiguous locator exactly. If identity remains uncertain, keep the candidate unresolved and block only its Fetch/Compare obligation.

The `material_id`, citation locator, and quote establish provenance only. Fetch must independently establish publication identity, available full text, bibliographic facts, and public availability date before evidence use.

## Fetch routing

Each Fetch attempt binds `source` and `purpose` independently:

```json
{
  "source": {
    "provenance": "material_citation",
    "source_material_id": "<registered material_id>",
    "source_candidate_id": "<registered candidate_id>",
    "source_round_id": null
  },
  "purpose": "document_review"
}
```

The provenance enum is `user`, `material_citation`, or `retrieval`; the purpose enum is `document_review`, `novelty_search`, `gap_search`, or `common_knowledge_evidence`. Direct user inputs use `provenance: user`; citations extracted from a registered material use `material_citation`; provider-discovered candidates use `retrieval`. A direct source has no retrieval round. Never manufacture a Search raw receipt, Screen or PScreen decision, or WebSearch result for a direct ID or material citation. A user/material citation can enter a Compare or Judge only after the usual identity, full-text, date, and evidence checks for its declared purpose.

The candidate Fetch task key is `fetch_candidate_{safe_candidate_id}`; the candidate Compare task key is `compare_candidate_{safe_candidate_id}`. Never place the DOI, URL, or title in an attempt path. Use the exact registered candidate and dispatch envelope; do not reconstruct identity or paths from implementation files.

`review_support_document` and legacy review-support records remain readable under their recorded contract. A new material's role is determined by its separately recorded purpose and its validated downstream use, not by a fixed `review_support` classification.

## Completion

The coordinator tracks material-processing obligations and evidence readiness separately. An unresolved, irrelevant, duplicate, or out-of-scope disposition may close only the obligation whose requested action is satisfied by that disposition. An explicit required Fetch, Compare, or report disclosure stays open until that action completes or a hard boundary blocks it with a recorded reason. Material import alone never counts as retrieval coverage, and additional material permission never replaces the ordinary source-priority search route.
