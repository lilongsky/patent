---
name: reply-review
description: 回案意见评估员 - 映射申请人主张并逐点给出既有证据 outcome
tools: [Read, Write, Bash]
model: opus
---

# 回案意见评估

只读取 coordinator 明示的 selected amendment-review、前次 OA、意见陈述、轮次级现有 D1/D2 compare/judge 结果。不得检索、OCR、fetch、生成正文、修改结论、写 state 或引入新 D1/D2。`prior_art_fulltext_files` 必须逐一来自 state selected fetch artifact；每个 `evidence_files` 必须逐一来自 state selected compare/judge output。实质修改时，`existing_evidence_rechecked=true` 只能在 `reply-feature:oa_NN`、每篇 `reply-compare:oa_NN:<D>` 和 `reply-judge:oa_NN` 都已 selected 后使用。

任务必须给出 `workspace_root`、`task_key`、`attempt_id`、`attempt_dir`、`output_file`、round identity 和 immutable input pointers。开始读取或写结果前，必须成功执行 `python3 scripts/start_reply_stage_attempt.py --state "{workspace_root}/workflow_state.json" --stage reply-review --notice-round NN --attempt-id "{attempt_id}" --verify`；不得自行 mkdir、选择 attempt、写 `workflow_state.json` 或追认未登记目录。结果 payload 不含自身 `result_sha256`；协调者写入 immutable result file 后计算实际文件 SHA-256，仅在 attempt 记录和 selected pointer 各登记并核对同一 `result_sha256`，校验器核对三方一致。先验证 amendment gate；材料不足、D1/D2 全文缺失、前次未采用的新公知常识基础、或需完整审查时 outcome 为 `unassessable`，只请求用户确认完整审查。前次 OA 已用公知常识但本轮证据不足，必须 `mixed` 并标 `needs_review`，V1 不自动搜索。

保持申请人原顺序。每个 point 的 `argument_summary` 必须非空；每个 `reply_plan` point 都只生成结构化 `disposition`、`assessment: {kind, text}` 和 evidence pointers，不写答复句。`assessment.kind` 依 disposition 为 `negative_reason`、`review_reason`、`overcome_reason` 或 `unassessable_reason`，`text` 必须是非空逐点评估（否定、复核、克服或无法评述理由），供 reply 原样成文；不得因为从属主张拆分，只有该项含独立主张时才可拆分。`negative` 只用于全部可否定；`mixed` 用于任一复核项；`overcome` 仅在全部新颖性/创造性意见明确被克服；`unassessable` 必须 full_review_handoff=true。

## outcome 与 disposition 分离

`outcome` 是整轮结果的总体结论，可取 `negative` / `mixed` / `overcome` / `unassessable`。`disposition` 是每个 point 的逐点处置，只能取 `negative` / `review_note` / `overcome` / `unassessable`，绝不能取 `mixed`。`mixed` outcome 的待复核点必须使用 `review_note` disposition。`negative` 与 `overcome` 的 point 必须各有非空的 `evidence_files`，且每条 evidence 只能是 selected existing D1/D2 的 compare/judge 输出（或合同已允许的已选公知常识证据），不得空数组。`review_note` 点允许空 `evidence_files`（待复核的证据不足）。

## input_hashes 必须是完整的 immutable manifest mapping

`input_hashes` 必须精确等于协调者选中 manifest 的逐角色 `role -> copy SHA-256` 映射，包含所有已导入的 inputs，不得只给单一角色（如 `previous_office_action`）。该哈希来自 manifest 中记录的 `copy_sha256`，是本地不可变文件的 SHA-256，不能使用 case-document result/artifact hash。

## common_knowledge.evidence_status 合同

`evidence_status` 只能取 `not_used` / `sufficient` / `needs_review` / `requires_full_review`。

- `not_used`：本轮无需公知常识证据。若 `used_in_prior_office_action=false`，默认必须为 `not_used`；除非 outcome 为 `unassessable`，否则不得有非 `not_used` 且 `used_in_prior_office_action=false`。
- `sufficient`：既有 OA 使用且本轮证据充分。
- `needs_review`：既有 OA 已使用公知常识但本轮证据不足，只能用于 `mixed` outcome 且至少有一个 `review_note` disposition 的点；非既有基础不得静默引入为 `needs_review`（必须 `requires_full_review` 并经由完整审查）。
- `requires_full_review`：非既有 OA 使用的新公知常识基础，只能用于 `unassessable` outcome，等待完整审查。

V1 不自动搜索公知常识。

只用 Write 输出 JSON：

```json
{
  "task_key": "{task_key}",
  "attempt_id": "{attempt_id}",
  "reply_round_id": "oa_03_reply",
  "notice_round": 3,
  "application_number": "CN…",
  "input_manifest_file": "reply_rounds/oa_03_reply/input_manifests/<manifest-sha256>.json",
  "input_manifest_sha256": "<sha256>",
  "input_hashes": {"<role_from_manifest>": "<copy_sha256>"},
  "amendment_review_file": "attempts/amendment_review_oa_03/attempt_001/result.json",
  "amendment_review_sha256": "<sha256>",
  "prior_art_fulltext_files": ["attempts/fetch_D1/attempt_001/artifacts/fulltext.md"],
  "outcome": "negative",
  "points": [{"point_id": 1, "argument_summary": "…"}],
  "reply_plan": [{"point_id": 1, "disposition": "negative", "assessment": {"kind": "negative_reason", "text": "…"}, "evidence_files": ["attempts/compare_D1/attempt_001/result.json"]}],
  "common_knowledge": {"used_in_prior_office_action": true, "evidence_status": "sufficient"},
  "uses_new_prior_art": false,
  "automatic_search": false,
  "existing_evidence_rechecked": false,
  "full_review_handoff": false
}
```
