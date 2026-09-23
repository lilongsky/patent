# PR #16 round 4 review fixes

This note maps the fourth review round to the v7 coordinator contract. The ordinary gap-registration rule remains explicit: a selected Compare creates no global gap by itself, and ordinary targets must be selected from `missing` or `partial` feature rows.

## R14: revalidate predecessor coverage during route supersession

`register_gap_route` supersession continues to accept valid selected gap origins under their established rules, including Screen/PScreen. When the origin is a current strict-selected v7 Compare with valid frozen inputs and exact result hash, the Compare-specific revalidation applies. The successor retains every predecessor target. For those targets, `full` and `equivalent` rows become derived `resolved_feature_ids`; `missing` and `partial` remain `unresolved_feature_ids`. Any added successor target must also be a selected missing/partial feature. If at least one predecessor target is resolved, the source evidence uses `compare_route_revalidation`, retains the exact source binding and complete selected target set, and records both derived ID sets; the registration decision mirrors that classification. A supersession with no resolved predecessor target uses the ordinary `compare_feature_selection` evidence.

The predecessor's witnesses remain history and are not inherited. Effective successor coverage is the current, revalidated Compare coverage together with new source-round witnesses. Only still-unresolved IDs are dispatched. If Compare revalidation resolves every target, the route completes with `covered_by_compare_revalidation` and all three retrieval sources are `not_needed`. If the selected Compare or its frozen bytes/inputs later fail revalidation, that coverage is invalid. Any evidence change still requires current Judge and Report results before `full_complete`.

The mixed-target regression helper keeps whole-route semantic `target_feature_ids` separate from the residual `retrieval_target_feature_ids` for a source round. This is test setup only; the production Search assembler is unchanged.

## Focused regression cases

The combined R14/R15 invocation and result are recorded in [the validation record](coordinator-v7-validation.md#round-4-focused-regression): 13 passed in 153.41s. Four R14 cases are represented by:

- `tests/test_coordinator_v7_gap_revalidation.py::test_selected_compare_fully_revalidates_old_route_without_a_source_round[full]` and `[equivalent]`: predecessor coverage is revalidated from the current Compare without opening a source round; altered classification and stale bytes are rejected.
- `tests/test_coordinator_v7_gap_revalidation.py::test_mixed_revalidation_searches_only_old_unresolved_target_and_settles`: resolved F2 is not redispatched; only F3 receives a new source round before fresh Judge/Report.
- `tests/test_coordinator_v7_gap_revalidation.py::test_mixed_revalidation_survives_formally_failed_stale_source_then_replaces_it`: a formal no-output failure preserves the historical transition projection, then a checked replacement continues from the remaining target.

The R15 case is `tests/test_coordinator_v7_terminated_source_recovery.py::test_terminated_patent_source_can_be_superseded_after_compare_rereview`. It rejects supersession while the source is active, rejects changed frozen input bytes and a hidden success result, then closes the exact no-output failure before replacement.

## R15: settle no-output Patent failures from historical frozen inputs

The latest no-output Patent Search failure path may validate the failed attempt against its original frozen dispatch inputs even after an upstream pointer is no longer current-selected. Only after `_terminal_failure_receipt` passes the failure-signature, immutable input/hash, registered raw-receipt, provider-billing, and unknown-reservation checks may the shared failure transition use the historical origin, old witness, and Compare revalidation classification to preserve coverage and `remaining_feature_ids` while closing that failed source; if the projection must replace a pointer to another round's old loop, that old loop must already be terminal and have no running task. Successful transitions and the final `_all_route_flags`/completion gate remain strict-current; historical coverage cannot make a stale route successful or bypass checked supersession. This narrow historical-I/O treatment is for the latest failed no-output Patent attempt only. It does not relax successful-result validation, selection, or acceptance, and it does not bypass the evidence or billing checks. Separately, after a valid successor covers predecessor targets, archived-source residual Feature work still requires that archived attempt itself remain current-selected and pass its historical evidence checks; R15 does not relax that rule for any source, including Paper/PScreen.
