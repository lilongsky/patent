"""Selected Compare revalidation can discharge old targets without inherited witnesses."""

from __future__ import annotations

import copy
import hashlib
import json
import pytest

from tests import test_coordinator_v7_compare_gap_integration as COMPARE
from tests import test_coordinator_v7_gap_integration as GAP_INTEGRATION
from tests import test_coordinator_v7_retrieval as RETRIEVAL


def _reselect_compare(case, selected, candidate_id, compared, old_attempt, *, resolved_ids, execution_id, equivalent_ids=()):
    case.run_action("intervene", {
        "kind": "reopen_selection", "task_key": compared["task_key"],
        "reason": "Controlled new review of the selected source's exact Feature matrix.",
    })
    revised = case.run_action("start", {
        "agent": "compare", "candidate_id": candidate_id,
        "fetch_task_key": selected["task_key"],
        "executor": {"mode": "coordinator", "execution_id": execution_id},
    })["dispatch"]
    attempt = case.read_state()["tasks"][compared["task_key"]]["attempts"][-1]
    result = json.loads((case.case / old_attempt["output_file"]).read_text(encoding="utf-8"))
    result.update(attempt_id=revised["attempt_id"], a_result_file=attempt["output_file"])
    for feature_id in resolved_ids:
        row = next(item for item in result["feature_matrix"] if item["feature_id"] == feature_id)
        prior = row["match_status"]
        assert prior in {"missing", "partial"}
        status = "equivalent" if feature_id in equivalent_ids else "full"
        row.update(match_status=status, reason="Controlled synthetic re-review: this Feature is now disclosed.")
        if prior == "missing":
            fulltext = (case.case / result["selected_fulltext_file"]).read_text(encoding="utf-8")
            quote = next(line.strip() for line in fulltext.splitlines() if "This source" in line)
            row.update(evidence_type="direct_quote", evidence_quote=quote,
                       disclosure_location="selected fulltext body", evidence_ref_feature_id=None)
        result["unmatched_features" if prior == "missing" else "partially_matched_features"].remove(feature_id)
        result["equivalent_features" if status == "equivalent" else "matched_features"].append(feature_id)
        for claim in result["claim_results"]:
            source = "unmatched_feature_ids" if prior == "missing" else "partially_matched_feature_ids"
            if feature_id in claim[source]:
                claim[source].remove(feature_id)
                claim["equivalent_feature_ids" if status == "equivalent" else "matched_feature_ids"].append(feature_id)
    draft = case.case / attempt["attempt_dir"] / "result.preflight.json"
    GAP_INTEGRATION._write_json(draft, result)
    case.run_prepare_result(compared["task_key"], revised["attempt_id"], "publish")
    accepted = case.run_action("accept", {"task_key": compared["task_key"], "attempt_id": revised["attempt_id"]})
    assert accepted["status"] == "accepted"
    return case.read_state()["tasks"][compared["task_key"]]["attempts"][-1]


@pytest.mark.parametrize("resolution_status", ["full", "equivalent"])
def test_selected_compare_fully_revalidates_old_route_without_a_source_round(resolution_status: str) -> None:
    def after_first_gap(case, selected, candidate_id, compared, old_attempt, _raw):
        original_bytes = (case.case / old_attempt["output_file"]).read_bytes()
        old_witness = copy.deepcopy(case.read_state()["gap_source_routes"]["route_001"]["coverage_witnesses"])
        revised = _reselect_compare(
            case, selected, candidate_id, compared, old_attempt,
            resolved_ids=["F2", "F3"], execution_id=f"revalidation-{resolution_status}-compare",
            equivalent_ids=["F3"] if resolution_status == "equivalent" else [],
        )
        base = {
            "kind": "register_gap_route", "gap_route_id": "route_002",
            "source_result_file": revised["output_file"], "target_feature_ids": ["F3"],
            "reason": "The newly selected Compare fully discloses the predecessor's F3 gap.",
        }
        ordinary = case.run_action("intervene", base, success=False)
        assert "missing or partial" in ordinary["error"]
        extra_full = case.run_action("intervene", {
            **base, "target_feature_ids": ["F2", "F3"], "supersedes_route_id": "route_001",
        }, success=False)
        assert "classification" in extra_full["error"] or "old resolved" in extra_full["error"]
        result_path = case.case / revised["output_file"]
        result_bytes = result_path.read_bytes()
        result_path.write_bytes(result_bytes + b" ")
        stale = case.run_action("intervene", {**base, "supersedes_route_id": "route_001"}, success=False)
        assert "changed bytes" in stale["error"]
        result_path.write_bytes(result_bytes)

        registered = case.run_action("intervene", {**base, "supersedes_route_id": "route_001"})
        assert registered["status"] == "gap_route_registered"
        state = case.read_state()
        predecessor, route = state["gap_source_routes"]["route_001"], state["gap_source_routes"]["route_002"]
        assert predecessor["status"] == "superseded"
        assert predecessor["coverage_witnesses"] == old_witness
        assert route["target_feature_ids"] == ["F3"]
        assert route["remaining_feature_ids"] == []
        assert route["coverage_witnesses"] == []
        assert route["status"] == "completed"
        assert route["completion_reason"] == "covered_by_compare_revalidation"
        assert route["source_progress"] == {"patent": "not_needed", "paper": "not_needed", "web": "not_needed"}
        evidence = route["source_evidence"][0]
        assert evidence["evidence_kind"] == "compare_route_revalidation"
        assert evidence["selected_feature_ids"] == evidence["resolved_feature_ids"] == ["F3"]
        assert evidence["unresolved_feature_ids"] == []
        decision = [item for item in state["coordination"]["decisions"] if item.get("gap_route_id") == "route_002"][-1]
        assert decision["resolved_feature_ids"] == ["F3"] and decision["unresolved_feature_ids"] == []
        assert state["coverage_gap_exists"] is False and state["search_work_pending"] is False
        assert (case.case / old_attempt["output_file"]).read_bytes() == original_bytes

        validator = RETRIEVAL.RAW.FIXTURES.VALIDATOR
        tampered = copy.deepcopy(state)
        tampered["gap_source_routes"]["route_002"]["source_evidence"][0]["resolved_feature_ids"] = []
        issues: list[str] = []
        validator.validate_gap_source_routes(case.state_path, tampered, tampered["search_gap_source_files"], True, issues)
        assert any("classification" in issue or "revalidation" in issue for issue in issues), issues
        bad_decision = copy.deepcopy(state)
        decision = [item for item in bad_decision["coordination"]["decisions"] if item.get("gap_route_id") == "route_002"][-1]
        decision["resolved_feature_ids"] = []
        issues = []
        validator.validate_gap_source_routes(case.state_path, bad_decision, bad_decision["search_gap_source_files"], True, issues)
        assert any("paired decision" in issue for issue in issues), issues

        case.run_action("intervene", {"kind": "reopen_selection", "task_key": "report", "reason": "Refresh the report after Compare revalidation."})
        case.run_action("intervene", {"kind": "reopen_selection", "task_key": "judge", "reason": "Judge the current revalidated comparison."})
        case.publish_selected_judge(execution_id="revalidation-full-judge")
        case.complete_selected_report()
        settlement = case.run_action("settle", {"full_completion": True})
        assert settlement["status"] == "full_complete", settlement
        assert hashlib.sha256((case.case / old_attempt["output_file"]).read_bytes()).hexdigest() == old_attempt["result_sha256"]
        case.run_action("intervene", {
            "kind": "reopen_selection", "task_key": compared["task_key"],
            "reason": "The revalidation source is no longer the current selected Compare.",
        })
        stale_state = case.read_state()
        stale_issues: list[str] = []
        validator.validate_gap_source_routes(
            case.state_path, stale_state, stale_state["search_gap_source_files"], True, stale_issues,
        )
        assert any("gap route 'route_002'" in issue for issue in stale_issues), stale_issues
        stale_settlement = case.run_action("settle", {"full_completion": True})
        assert stale_settlement["status"] != "full_complete"

    COMPARE._run_direct_legacy_fetch_compare_partial_f3(after_first_gap)


def _run_mixed_revalidation(after_new_search) -> None:
    def after_old_search(case, old_search, screen_origin, raw):
        partial = GAP_INTEGRATION._complete_gap(
            case, old_search, screen_origin, raw,
            target_feature_ids=["F2", "F3"], covered_feature_ids=["F3"],
            residual_feature_ids=["F2"], finish_workflow=False,
        )
        old_route = partial["gap_source_routes"]["route_001"]
        assert old_route["target_feature_ids"] == ["F2", "F3"]
        assert old_route["remaining_feature_ids"] == ["F2"]
        selected_compare = [
            (key, task, next(item for item in task["attempts"] if item["attempt_id"] == task["selected_attempt"]))
            for key, task in partial["tasks"].items()
            if task.get("agent") == "compare" and isinstance(task.get("selected_attempt"), str)
            and any(item.get("contract_version") == 7 and item.get("role_io", {}).get("source", {}).get("source_round_id") == "round_001"
                    for item in task.get("attempts", []))
        ]
        assert len(selected_compare) == 1
        compare_key, _compare_task, first_compare = selected_compare[0]
        candidate_id = first_compare["candidate_id"]
        fetch_key = first_compare["source_fetch_task_key"]
        revised = _reselect_compare(
            case, {"task_key": fetch_key}, candidate_id,
            {"task_key": compare_key}, first_compare,
            resolved_ids=["F2"], execution_id="revalidation-mixed-compare",
        )
        request = {
            "kind": "register_gap_route", "gap_route_id": "route_002",
            "supersedes_route_id": "route_001", "source_result_file": revised["output_file"],
            "target_feature_ids": ["F2", "F3"],
            "reason": "Current Compare resolves predecessor F2 while F3 still requires a source.",
        }
        registered = case.run_action("intervene", request)
        assert registered["target_feature_ids"] == ["F2", "F3"]
        state = case.read_state()
        route = state["gap_source_routes"]["route_002"]
        assert route["target_feature_ids"] == ["F2", "F3"]
        assert route["remaining_feature_ids"] == ["F3"]
        assert route["coverage_witnesses"] == []
        assert route["source_evidence"][0]["resolved_feature_ids"] == ["F2"]
        assert route["source_evidence"][0]["unresolved_feature_ids"] == ["F3"]
        assert state["gap_source_routes"]["route_001"]["coverage_witnesses"] == old_route["coverage_witnesses"]
        assert state["coverage_gap_exists"] is True and state["search_work_pending"] is True
        case.run_action("intervene", {
            "kind": "open_round", "source": "patent", "search_goal": "gap_search",
            "round_id": "round_003", "gap_route_id": "route_002",
            "reason": "Search only the successor's unresolved F3 Feature.",
        })
        search = case.run_action("start", {
            "agent": "search", "round_id": "round_003",
            "executor": {"mode": "coordinator", "execution_id": "revalidation-mixed-search"},
        })["dispatch"]
        assert search["target_features"] == ["F3"]
        after_new_search(case, raw, revised, search)

    RETRIEVAL._run_v7_retrieval_scenario(
        after_gap_search=after_old_search, gap_target_feature_ids=["F2", "F3"],
    )


def test_mixed_revalidation_searches_only_old_unresolved_target_and_settles() -> None:
    def finish(case, raw, revised, search):
        final = GAP_INTEGRATION._complete_gap(
            case, search, revised, raw, route_id="route_002", round_id="round_003",
            route_target_feature_ids=["F2", "F3"],
        )
        route = final["gap_source_routes"]["route_002"]
        assert route["status"] == "completed" and route["remaining_feature_ids"] == []
        assert [item["covered_feature_ids"] for item in route["coverage_witnesses"]] == [["F3"]]
        assert route["source_evidence"][0]["resolved_feature_ids"] == ["F2"]

    _run_mixed_revalidation(finish)


def test_mixed_revalidation_survives_formally_failed_stale_source_then_replaces_it() -> None:
    def finish(case, raw, revised, search):
        tasks = case.read_state()["tasks"]
        compare_key = next(
            key for key, task in tasks.items()
            if task.get("agent") == "compare" and task.get("selected_attempt") == revised["attempt_id"]
        )
        latest = _reselect_compare(
            case, {"task_key": revised["source_fetch_task_key"]}, revised["candidate_id"],
            {"task_key": compare_key}, revised,
            resolved_ids=[], execution_id="revalidation-stale-source-compare",
        )
        before = case.read_state()
        used_calls = before["provider_calls_used"]
        case.run_action("intervene", {
            "kind": "end_local_execution", "task_key": search["task_key"],
            "attempt_id": search["attempt_id"], "terminal_status": "failed",
            "failure_code": "SUPERSEDED_INPUT", "provider_calls_not_started": True,
            "reason": "The local Search stopped before EPO use after its Compare input changed.",
        })
        ended = case.read_state()
        failed = ended["tasks"][search["task_key"]]["attempts"][-1]
        assert failed["status"] == "failed" and not (case.case / failed["output_file"]).exists()
        assert not any(marker.get("task_key") == search["task_key"] for marker in ended["running_tasks"])
        assert ended["provider_calls_used"] == used_calls
        closed = case.run_action("intervene", {
            "kind": "close_round", "round_id": "round_003", "source_status": "failed",
            "terminal_receipt": {
                "task_key": search["task_key"], "attempt_id": search["attempt_id"],
                "failure_signature": failed["failure_signature"],
            },
            "reason": "Close only the exact formally terminated no-output Patent source.",
        })
        assert closed["status"] == "round_closed"
        terminal = case.read_state()
        route = terminal["gap_source_routes"]["route_002"]
        assert route["source_evidence"][0]["resolved_feature_ids"] == ["F2"]
        assert route["remaining_feature_ids"] == ["F3"]
        assert route["source_progress"]["patent"] == "failed"
        assert terminal["rounds"]["round_003"]["status"] == "failed"
        assert terminal["provider_calls_used"] == used_calls
        assert terminal["tasks"][search["task_key"]]["attempts"][-1]["failure_signature"] == failed["failure_signature"]

        case.run_action("intervene", {
            "kind": "register_gap_route", "gap_route_id": "route_003",
            "supersedes_route_id": "route_002", "source_result_file": latest["output_file"],
            "target_feature_ids": ["F2", "F3"],
            "reason": "Replace the ended stale source while retaining both predecessor targets.",
        })
        replacement = case.read_state()["gap_source_routes"]
        assert replacement["route_002"]["status"] == "superseded"
        assert replacement["route_003"]["remaining_feature_ids"] == ["F3"]
        assert replacement["route_003"]["coverage_witnesses"] == []
        case.run_action("intervene", {
            "kind": "open_round", "source": "patent", "search_goal": "gap_search",
            "round_id": "round_004", "gap_route_id": "route_003",
            "reason": "Search F3 under the newly selected Compare after the failed source closed.",
        })
        replacement_search = case.run_action("start", {
            "agent": "search", "round_id": "round_004",
            "executor": {"mode": "coordinator", "execution_id": "revalidation-postfailure-search"},
        })["dispatch"]
        assert replacement_search["target_features"] == ["F3"]
        final = GAP_INTEGRATION._complete_gap(
            case, replacement_search, latest, raw, route_id="route_003", round_id="round_004",
            route_target_feature_ids=["F2", "F3"],
        )
        assert final["gap_source_routes"]["route_003"]["remaining_feature_ids"] == []
        assert final["tasks"][search["task_key"]]["attempts"][-1]["failure_signature"] == failed["failure_signature"]

    _run_mixed_revalidation(finish)
