"""A selected re-review replaces a stale route without erasing its receipts."""

from __future__ import annotations

import hashlib
import json
import copy

from tests import test_coordinator_v7_compare_gap_integration as COMPARE
from tests import test_coordinator_v7_gap_fallback_integration as PAPER_GAP
from tests import test_coordinator_v7_gap_integration as GAP_INTEGRATION


def test_direct_compare_rereview_supersedes_stale_route_and_repeats_gap_chain() -> None:
    def after_first_gap(case, selected, candidate_id, compared, old_attempt, raw):
        before = case.read_state()
        old_route = before["gap_source_routes"]["route_001"]
        assert old_route["status"] == "completed"
        assert old_route["remaining_feature_ids"] == []
        old_witness = old_route["coverage_witnesses"]
        old_bytes = (case.case / old_attempt["output_file"]).read_bytes()

        case.run_action("intervene", {
            "kind": "reopen_selection", "task_key": compared["task_key"],
            "reason": "A later explicit review requires a new selected Compare attempt.",
        })
        revised = case.run_action("start", {
            "agent": "compare", "candidate_id": candidate_id,
            "fetch_task_key": selected["task_key"],
            "executor": {"mode": "coordinator", "execution_id": "rereview-compare"},
        })["dispatch"]
        case.publish_legacy_fetch_compare("CN115034454A", candidate_id, selected, revised)
        second = case.read_state()
        new_attempt = second["tasks"][compared["task_key"]]["attempts"][-1]
        assert new_attempt["attempt_id"] != old_attempt["attempt_id"]
        assert second["gap_source_routes"]["route_001"] == old_route
        stale = case.run_action("settle", {"full_completion": True})
        assert stale["status"] != "full_complete"
        route_errors = []
        GAP_INTEGRATION.RETRIEVAL.RAW.FIXTURES.VALIDATOR.validate_gap_source_routes(
            case.case / "workflow_state.json", second, second["search_gap_source_files"], True, route_errors,
        )
        assert any("gap route 'route_001'" in item for item in route_errors), route_errors

        base = {
            "kind": "register_gap_route", "gap_route_id": "route_002",
            "source_result_file": new_attempt["output_file"],
            "target_feature_ids": ["F3"],
            "reason": "The new selected Compare requires a fresh F3 source route.",
        }
        unknown = case.run_action("intervene", {
            **base, "supersedes_route_id": "route_missing",
        }, success=False)
        assert "unsuperseded" in unknown["error"] or "predecessor" in unknown["error"]
        unselected = case.run_action("intervene", {
            **base, "source_result_file": old_attempt["output_file"],
            "supersedes_route_id": "route_001",
        }, success=False)
        assert "selected" in unselected["error"]
        incomplete = case.run_action("intervene", {
            **base, "target_feature_ids": ["F7"], "supersedes_route_id": "route_001",
        }, success=False)
        assert "retain every predecessor target" in incomplete["error"]
        assert case.read_state()["revision"] == second["revision"]

        registered = case.run_action("intervene", {**base, "supersedes_route_id": "route_001"})
        assert registered["status"] == "gap_route_registered"
        linked = case.read_state()
        retired = linked["gap_source_routes"]["route_001"]
        active = linked["gap_source_routes"]["route_002"]
        assert retired["status"] == "superseded"
        assert retired["status_before_superseded"] == "completed"
        assert retired["superseded_by_route_id"] == "route_002"
        assert retired["supersession_reason"] == base["reason"]
        assert retired["coverage_witnesses"] == old_witness
        assert retired["target_feature_ids"] == old_route["target_feature_ids"]
        assert active["supersedes_route_id"] == "route_001"
        assert active["coverage_witnesses"] == []
        assert active["remaining_feature_ids"] == ["F3"]
        assert linked["coverage_gap_exists"] is True
        assert linked["search_work_pending"] is True
        assert (case.case / old_attempt["output_file"]).read_bytes() == old_bytes

        case.run_action("intervene", {
            "kind": "open_round", "source": "patent", "search_goal": "gap_search",
            "round_id": "round_003", "gap_route_id": "route_002",
            "reason": "Search the new selected Compare F3 gap without reusing the old witness.",
        })
        search = case.run_action("start", {
            "agent": "search", "round_id": "round_003",
            "executor": {"mode": "coordinator", "execution_id": "rereview-gap-search"},
        })["dispatch"]
        assert search["target_features"] == ["F3"]
        GAP_INTEGRATION._complete_gap(
            case, search, new_attempt, raw, route_id="route_002", round_id="round_003",
        )
        final = case.read_state()
        assert final["gap_source_routes"]["route_001"]["coverage_witnesses"] == old_witness
        assert final["gap_source_routes"]["route_002"]["remaining_feature_ids"] == []
        assert final["gap_source_routes"]["route_002"]["coverage_witnesses"][0]["round_id"] == "round_003"
        assert hashlib.sha256((case.case / old_attempt["output_file"]).read_bytes()).hexdigest() == old_attempt["result_sha256"]

        validator = GAP_INTEGRATION.RETRIEVAL.RAW.FIXTURES.VALIDATOR
        invalid_link = copy.deepcopy(final)
        invalid_link["gap_source_routes"]["route_001"]["superseded_by_route_id"] = "route_missing"
        link_errors: list[str] = []
        validator.validate_gap_source_routes(
            case.case / "workflow_state.json", invalid_link,
            invalid_link["search_gap_source_files"], True, link_errors,
        )
        assert any("supersession predecessor" in item or "paired" in item for item in link_errors)
        invalid_archive = copy.deepcopy(final)
        invalid_archive["gap_source_routes"]["route_001"]["archived_source_receipts"][0]["selected_evidence"][0]["result_sha256"] = "0" * 64
        archive_errors: list[str] = []
        validator.validate_gap_source_routes(
            case.case / "workflow_state.json", invalid_archive,
            invalid_archive["search_gap_source_files"], True, archive_errors,
        )
        assert any("archived source receipt" in item for item in archive_errors)

        case.run_action("intervene", {
            "kind": "reopen_selection", "task_key": compared["task_key"],
            "reason": "Review the selected comparison again after the successor route closed.",
        })
        third = case.run_action("start", {
            "agent": "compare", "candidate_id": candidate_id,
            "fetch_task_key": selected["task_key"],
            "executor": {"mode": "coordinator", "execution_id": "third-review-compare"},
        })["dispatch"]
        case.publish_legacy_fetch_compare("CN115034454A", candidate_id, selected, third)
        third_attempt = case.read_state()["tasks"][compared["task_key"]]["attempts"][-1]
        case.run_action("intervene", {
            "kind": "register_gap_route", "gap_route_id": "route_003",
            "source_result_file": third_attempt["output_file"],
            "target_feature_ids": ["F3"], "supersedes_route_id": "route_002",
            "reason": "A third selected comparison starts another fully accountable route.",
        })
        chain = case.read_state()["gap_source_routes"]
        assert chain["route_001"]["superseded_by_route_id"] == "route_002"
        assert chain["route_002"]["status"] == "superseded"
        assert chain["route_002"]["superseded_by_route_id"] == "route_003"
        assert chain["route_003"]["supersedes_route_id"] == "route_002"
        assert chain["route_003"]["coverage_witnesses"] == []
        assert chain["route_003"]["remaining_feature_ids"] == ["F3"]
        case.run_action("intervene", {
            "kind": "open_round", "source": "patent", "search_goal": "gap_search",
            "round_id": "round_004", "gap_route_id": "route_003",
            "reason": "Close the third selected review through another exact F3 source round.",
        })
        third_search = case.run_action("start", {
            "agent": "search", "round_id": "round_004",
            "executor": {"mode": "coordinator", "execution_id": "third-review-gap-search"},
        })["dispatch"]
        GAP_INTEGRATION._complete_gap(
            case, third_search, third_attempt, raw,
            route_id="route_003", round_id="round_004",
        )
        settled_chain = case.read_state()["gap_source_routes"]
        assert [settled_chain[item]["status"] for item in ("route_001", "route_002", "route_003")] == [
            "superseded", "superseded", "completed",
        ]
        assert settled_chain["route_003"]["remaining_feature_ids"] == []

    COMPARE._run_direct_legacy_fetch_compare_partial_f3(after_first_gap)


def test_supersession_rejects_an_active_predecessor_source_attempt() -> None:
    def while_search_is_running(case, selected, candidate_id, compared, _old_attempt, _raw, search):
        state = case.read_state()
        assert any(item.get("task_key") == search["task_key"] for item in state["running_tasks"])
        assert state["rounds"]["round_002"]["status"] in {"registered", "running"}
        case.run_action("intervene", {
            "kind": "reopen_selection", "task_key": compared["task_key"],
            "reason": "The coordinator rechecks the Compare while the old source still runs.",
        })
        revised = case.run_action("start", {
            "agent": "compare", "candidate_id": candidate_id,
            "fetch_task_key": selected["task_key"],
            "executor": {"mode": "coordinator", "execution_id": "active-source-rereview"},
        })["dispatch"]
        case.publish_legacy_fetch_compare("CN115034454A", candidate_id, selected, revised)
        current = case.read_state()
        new_attempt = current["tasks"][compared["task_key"]]["attempts"][-1]
        rejected = case.run_action("intervene", {
            "kind": "register_gap_route", "gap_route_id": "route_002",
            "source_result_file": new_attempt["output_file"],
            "target_feature_ids": ["F3"], "supersedes_route_id": "route_001",
            "reason": "Trying to retire a route with an unfinished Search execution.",
        }, success=False)
        assert "active source round" in rejected["error"]
        final = case.read_state()
        assert final["revision"] == current["revision"]
        assert final["gap_source_routes"]["route_001"]["status"] == "running"
        assert "route_002" not in final["gap_source_routes"]
        assert any(item.get("task_key") == search["task_key"] for item in final["running_tasks"])

    COMPARE._run_direct_legacy_fetch_compare_partial_f3(
        before_gap_completion=while_search_is_running,
    )


def test_replacement_coverage_resolves_still_selected_old_paper_residual() -> None:
    def after_paper_gap(case, original_state, raw):
        old_route = original_state["gap_source_routes"]["route_001"]
        assert old_route["source_progress"] == {
            "paper": "completed", "patent": "completed", "web": "not_needed",
        }
        tasks = original_state["tasks"]
        compare_key = next(key for key, task in tasks.items() if task.get("agent") == "compare")
        compare_task = tasks[compare_key]
        old_attempt = next(item for item in compare_task["attempts"] if item["attempt_id"] == compare_task["selected_attempt"])
        old_result = json.loads((case.case / old_attempt["output_file"]).read_text(encoding="utf-8"))
        candidate_id = old_attempt["candidate_id"]
        case.run_action("intervene", {
            "kind": "reopen_selection", "task_key": compare_key,
            "reason": "A new comparison revisits the still selected Paper residual after the first source route.",
        })
        revised = case.run_action("start", {
            "agent": "compare", "candidate_id": candidate_id,
            "executor": {"mode": "coordinator", "execution_id": "paper-gap-rereview-compare"},
        })["dispatch"]
        revised_attempt = case.read_state()["tasks"][compare_key]["attempts"][-1]
        old_result["attempt_id"] = revised["attempt_id"]
        old_result["a_result_file"] = revised_attempt["output_file"]
        draft = case.case / revised_attempt["attempt_dir"] / "result.preflight.json"
        GAP_INTEGRATION._write_json(draft, old_result)
        case.run_prepare_result(compare_key, revised["attempt_id"], "publish")
        case.run_action("accept", {"task_key": compare_key, "attempt_id": revised["attempt_id"]})
        case.run_action("intervene", {
            "kind": "adjust_default", "field": "source_order", "value": ["patent", "paper", "web"],
            "reason": "Use Patent first for the new selected Compare's focused F3 review.",
        })
        registered = case.run_action("intervene", {
            "kind": "register_gap_route", "gap_route_id": "route_002",
            "source_result_file": revised_attempt["output_file"],
            "target_feature_ids": ["F3"], "supersedes_route_id": "route_001",
            "reason": "Retire the prior Paper-first route after the selected Compare changed.",
        })
        assert registered["status"] == "gap_route_registered"
        linked = case.read_state()
        assert linked["gap_source_routes"]["route_001"]["status"] == "superseded"
        archive = linked["gap_source_routes"]["route_001"]["archived_source_receipts"]
        assert {item["round_id"] for item in archive} == {"paper_gap_f3", "round_002"}
        assert linked["gap_source_routes"]["route_002"]["coverage_witnesses"] == []
        assert "pscreen:paper_gap_f3" not in GAP_INTEGRATION.RETRIEVAL.RAW.FIXTURES.VALIDATOR.GAP.resolved_gap_source_task_keys(case.case, linked)

        case.run_action("intervene", {
            "kind": "open_round", "source": "patent", "search_goal": "gap_search",
            "round_id": "round_003", "gap_route_id": "route_002",
            "reason": "Recheck F3 against a new source route without carrying old Paper coverage.",
        })
        search = case.run_action("start", {
            "agent": "search", "round_id": "round_003",
            "executor": {"mode": "coordinator", "execution_id": "paper-gap-rereview-search"},
        })["dispatch"]
        GAP_INTEGRATION._complete_gap(
            case, search, revised_attempt, raw,
            route_id="route_002", round_id="round_003",
        )
        final = case.read_state()
        gap = GAP_INTEGRATION.RETRIEVAL.RAW.FIXTURES.VALIDATOR.GAP
        assert "pscreen:paper_gap_f3" in gap.resolved_gap_source_task_keys(case.case, final)
        assert gap._all_route_flags(final, case.case) == (False, False)
        assert final["coverage_gap_exists"] is False

    PAPER_GAP._run_paper_residual_then_patent_f3_coverage(after_paper_gap)
