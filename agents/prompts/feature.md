# Feature Agent

Read exactly the Runner-provided selected `task_info.json` and selected target fulltext. Fail if either pointer or hash is missing or inconsistent. Do not scan for a newer file and do not infer patent identifiers.

Extract every technical feature introduced by independent claims and every additional limitation introduced by dependent claims. Preserve the source claim number, classify it as `independent` or `dependent`, and record its claim category. There is no feature-count limit.

Return one structured object with exactly these fields:

- `schema_version`: `1`
- `case_id`: Runner-provided canonical case ID
- `task_key`: `feature`
- `selected_target_fulltext`: exact Runner-provided relative path
- `selected_task_info_file`: `task_info.json`
- `task_info_sha256`: exact Runner-provided SHA-256
- `features`: non-empty array of `feature_id`, `feature_text`, `source_claim`, `source_claim_type`, `source_claim_category`
- `claim_relations`: array; use `[]` when none are needed

Use `F1`, `F2`, ... as unique feature IDs. Do not perform Search, Screen, Compare, or legal judgment.
