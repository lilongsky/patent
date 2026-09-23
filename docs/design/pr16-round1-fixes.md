# PR #16 第一轮审查修复

本页把第一轮确认的 R1–R8 问题对应到实现行为和针对性回归。修复在隔离分支 `codex/coordinator-redesign`；生产目录未写入。完整结果见 [v7 验收记录](coordinator-v7-validation.md)。

| 项 | 修复与边界 | 真实回归 |
| --- | --- | --- |
| R1 Gap 路由不能推进或收口 | route 按冻结来源顺序推进；仅重新验证的 source-bound selected evidence 能增加 coverage witness。裸 PScreen `coverage_complete` 标签不能证明 F3。若当前来源留下精确 residual IDs，走下一获准来源或保留 gap；当 witness 覆盖全部 target IDs 时才设 `covered_by_ordered_source`、清空 `remaining_feature_ids` 并将后续来源标成 `not_needed`。 | `test_coordinator_v7_gap_integration.py::test_selected_gap_source_closes_and_reaches_fresh_judge_report_settlement`；`test_coordinator_v7_gap_lifecycle.py`；`test_coordinator_v7_gap_registration_policy.py` |
| R2 Paper 调用重复计费 | ledger/capture 登记与接受按已入账差额结算，同一 provider call 只记一次，恰好用满预算仍可接受。 | `test_coordinator_v7_provider_runtime.py::test_paper_one_call_registration_acceptance_and_retry_bill_once` |
| R3 specialist 正式失败无法终结 | 精确 native runtime ID/generation 终止确认后，按角色校验正式失败结果并保留原文件及哈希；失败不被选择，也不伪装成本地协调者执行。 | `test_coordinator_v7_provider_runtime.py::test_specialist_official_fetch_failure_uses_exact_runtime_and_preserves_hash`；同文件 Paper/Web typed failure 用例 |
| R4 失败 Fetch 远程调用未计预算 | 验证的失败 acquisition 仍计入实际 provider 调用，后续尝试只获剩余额度。 | `test_coordinator_v7_provider_runtime.py::test_failed_fetch_remote_acquisition_is_charged_before_retry` |
| R5 并发授权会超预算 | 有限预算下 provider-capable attempt 串行执行，避免并发重复获批。只有 attempt 终止后仍未核实的用量余额才计入 `provider_calls_unresolved` 并保留 reserve；受检的协调者本地执行确认调用尚未开始时，才可用 `provider_calls_not_started:true` 释放。`local_parse_only` 是单独明确授权，不允许远程 OCR。 | `test_coordinator_v7_provider_runtime.py::test_native_interruption_without_ledger_keeps_unknown_authorization_reserved`、`test_local_not_started_releases_allowance_but_unknown_cancellation_retains_it`；`test_coordinator_v7_lifecycle.py::test_parallel_started_fetches_cannot_double_spend_provider_budget` |
| R6 stale Report 可被重新交付 | 交付事务重验当前 selected attempt、frozen inputs/context 和证据哈希；过期交付被拒，旧根产物保留，须先生成并选择新 Report。 | `test_coordinator_v7_round1_intake_delivery.py::test_stale_report_delivery_does_not_recreate_or_mutate_published_files` |
| R7 手工候选遗漏当前用户义务 | material 与 candidate 登记在状态写锁内按最新适用的显式 all/specified intent 推导义务；省略 actions 或 prose/hard-policy follow-up 继承当前范围，只有新显式用户意图能缩小。staging 期间新 intent 也不会漏到候选义务。 | `test_coordinator_v7_round1_intake_delivery.py` 中 prose follow-up、intent-during-staging、specified-scope 和 manual candidate 用例 |
| R8 target Fetch 丢失本地 PDF | v7 target start 要求已登记 PDF 的精确 `material_id` 与返回 `path` 配对；验证当下原件 SHA 并冻结来源，Fetch 仍核验专利身份。默认本地 PDF 仍可在预算内走允许的 OCR bridge；只有 `local_parse_only:true` 明确强制零 provider 调用并禁止 Paddle/DeepSeek 等远程 OCR，解析不足需失败。 | `test_coordinator_v7_round1_intake_delivery.py::test_target_local_pdf_dispatch_is_exact_registered_input_and_keeps_identity_validation`；`test_coordinator_v7_provider_runtime.py::test_local_target_zero_budget_requires_frozen_parse_only_and_rejects_remote_ocr` |

受控 Gap 集成还重新验收了 Judge、Report，并使 `settle(full_completion=true)` 返回 `full_complete`；这不改变真实原案仍为 `phase_result` 的结果。测试使用隔离 fixture 和受控 artifact/hash，通过真实 CLI、发布、验收和状态事务；没有 live retrieval 或 OCR 调用。完整测试数量和隔离审计见验收记录。
