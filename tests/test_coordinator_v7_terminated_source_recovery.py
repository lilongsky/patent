"""A formally terminated no-output Search keeps its historical input receipt."""

from __future__ import annotations

import hashlib

from tests import test_coordinator_v7_compare_gap_integration as COMPARE
from tests import test_coordinator_v7_gap_integration as GAP_INTEGRATION


def test_terminated_patent_source_can_be_superseded_after_compare_rereview() -> None:
    def recover(case, selected, candidate_id, compared, old_compare, raw, old_search):
        original_bytes = {
            path: (case.case / path).read_bytes()
            for path in (selected["result_file"], selected["fulltext_file"])
        }
        before = case.read_state()
        route = before["gap_source_routes"]["route_001"]
        search_task = before["tasks"][old_search["task_key"]]
        search_attempt = next(
            item for item in search_task["attempts"]
            if item["attempt_id"] == old_search["attempt_id"]
        )
        compare_binding = next(
            item for item in search_attempt["selected_inputs"]
            if item.get("task_key") == compared["task_key"]
            and item.get("attempt_id") == old_compare["attempt_id"]
            and item.get("path") == old_compare["output_file"]
        )
        frozen_compare_path = case.case / compare_binding["path"]
        frozen_compare_bytes = frozen_compare_path.read_bytes()
        assert hashlib.sha256(frozen_compare_bytes).hexdigest() == compare_binding["sha256"]

        replacement_request = {
            "kind": "register_gap_route", "gap_route_id": "route_002",
            "supersedes_route_id": "route_001",
            "source_result_file": old_compare["output_file"],
            "target_feature_ids": ["F3"],
            "reason": "Replace the route only after its active source is formally closed.",
        }
        active_replacement = case.run_action(
            "intervene", replacement_request, success=False,
        )
        assert "active source round" in active_replacement["error"]
        assert case.read_state()["revision"] == before["revision"]

        case.run_action("intervene", {
            "kind": "reopen_selection", "task_key": compared["task_key"],
            "reason": "Re-review the selected Compare while the old local Search is still active.",
        })
        revised = case.run_action("start", {
            "agent": "compare", "candidate_id": candidate_id,
            "fetch_task_key": selected["task_key"],
            "executor": {"mode": "coordinator", "execution_id": "r15-rereview-compare"},
        })["dispatch"]
        case.publish_legacy_fetch_compare("CN115034454A", candidate_id, selected, revised)
        rerereview_state = case.read_state()
        new_compare = rerereview_state["tasks"][compared["task_key"]]["attempts"][-1]
        assert rerereview_state["tasks"][compared["task_key"]]["selected_attempt"] == new_compare["attempt_id"]
        assert new_compare["attempt_id"] != old_compare["attempt_id"]

        case.run_action("intervene", {
            "kind": "end_local_execution", "task_key": old_search["task_key"],
            "attempt_id": old_search["attempt_id"], "terminal_status": "failed",
            "failure_code": "SUPERSEDED_INPUT", "provider_calls_not_started": True,
            "reason": "The old local Search ended before provider use after its Compare input was reselected.",
        })
        ended = case.read_state()
        failed_search = ended["tasks"][old_search["task_key"]]["attempts"][-1]
        assert failed_search["status"] == "failed"
        assert failed_search["execution_ended"]["provider_calls_not_started"] is True
        assert not any(item.get("task_key") == old_search["task_key"] for item in ended["running_tasks"])

        close_request = {
            "kind": "close_round", "round_id": "round_002", "source_status": "failed",
            "terminal_receipt": {
                "task_key": old_search["task_key"],
                "attempt_id": old_search["attempt_id"],
                "failure_signature": failed_search["failure_signature"],
            },
            "reason": "Close the exact, formally terminated no-output Patent source.",
        }
        frozen_compare_path.write_bytes(frozen_compare_bytes + b" ")
        changed_input = case.run_action("intervene", close_request, success=False)
        assert "historical frozen inputs" in changed_input["error"] or "changed bytes" in changed_input["error"]
        assert case.read_state()["revision"] == ended["revision"]
        frozen_compare_path.write_bytes(frozen_compare_bytes)

        output_path = case.case / failed_search["output_file"]
        assert not output_path.exists()
        output_path.write_text('{"status":"completed"}\n', encoding="utf-8")
        hidden_success = case.run_action("intervene", close_request, success=False)
        assert "official Search result" in hidden_success["error"]
        assert case.read_state()["revision"] == ended["revision"]
        output_path.unlink()

        closed = case.run_action("intervene", close_request)
        assert closed["status"] == "round_closed"
        assert closed["source_status"] == "failed"
        assert case.read_state()["rounds"]["round_002"]["status"] == "failed"
        assert case.read_state()["tasks"][old_search["task_key"]]["attempts"][-1]["failure_signature"] == failed_search["failure_signature"]

        registered = case.run_action("intervene", {
            **replacement_request,
            "source_result_file": new_compare["output_file"],
        })
        assert registered["status"] == "gap_route_registered"
        replaced = case.read_state()
        assert replaced["gap_source_routes"]["route_001"]["status"] == "superseded"
        assert replaced["gap_source_routes"]["route_002"]["remaining_feature_ids"] == ["F3"]

        case.run_action("intervene", {
            "kind": "open_round", "source": "patent", "search_goal": "gap_search",
            "round_id": "round_003", "gap_route_id": "route_002",
            "reason": "Search the replacement route with its current F3 target.",
        })
        new_search = case.run_action("start", {
            "agent": "search", "round_id": "round_003",
            "executor": {"mode": "coordinator", "execution_id": "r15-replacement-search"},
        })["dispatch"]
        assert new_search["target_features"] == ["F3"]
        final = GAP_INTEGRATION._complete_gap(
            case, new_search, new_compare, raw,
            route_id="route_002", round_id="round_003",
        )
        assert final["gap_source_routes"]["route_002"]["remaining_feature_ids"] == []
        assert final["gap_source_routes"]["route_002"]["status"] == "completed"
        assert final["tasks"][compared["task_key"]]["selected_attempt"] == new_compare["attempt_id"]
        for path, data in original_bytes.items():
            assert (case.case / path).read_bytes() == data

    COMPARE._run_direct_legacy_fetch_compare_partial_f3(before_gap_completion=recover)
