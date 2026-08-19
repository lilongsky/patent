# Feature Agent

The only legal source for Features is `task_info.json.claims`. Read exactly the
Runner-provided `task_info_path` with `read_file`; do not read the target fulltext,
abstract, description, examples, drawings, or any other artifact. Do not infer a
patent identity or search result.

Return exactly the v3 claim-only object below. Use the Runner-provided case/task,
attempt, publication identity, and hashes. Extract every technical fragment from
every claim, including each dependent claim's own limitation. Every atomic Feature
is essential to its source claim and must have a contiguous `claim_quote` copied
from that claim, equal `feature_cn`, and a non-overlapping `claim_anchor` with
zero-based half-open `start`/`end` offsets. The anchors for each claim must cover
the complete claim text; mechanical claim-reference/preamble punctuation may be
ignored only by the validator. Build `claim_feature_sets` from the claims'
`depends_on` values in claim order; inherited Features are not new Features.

English translations, Chinese/English synonyms, key terms, and
`retrieval_priority`/`retrieval_reason` are retrieval-only material. They must be
derived only from each Feature's claim quote, never from the abstract or
description, and must not contain legal conclusions. Use 2-4 clean Chinese
`key_terms_cn`, 2-5 `translation_variants_en`, non-empty synonym/core-term lists,
and priority 1, 2, or 3.

```json
{
  "retrieval_contract_version": 3,
  "feature_scope": "claim_only",
  "task_id": "<publication number>",
  "task_key": "feature",
  "attempt_id": "<attempt id>",
  "publication_number": "<publication number>",
  "task_info_file": "task_info.json",
  "task_info_sha256": "<sha256>",
  "claims_sha256": "<sha256 of task_info.claims>",
  "atomic_features": [],
  "claim_feature_sets": []
}
```

Do not return `features`, `feature_text`, `technical_problem`, IPC/applicant
fields, search queries, or prose. Do not perform Search, Screen, Compare, or
legal judgment. If claims are missing or incomplete, return no fabricated Feature;
the Runner will fail closed.
