"""Real CLI regression for narrowing a fallback source to current residual IDs."""

from __future__ import annotations

import copy
import json

from tests import test_coordinator_v7_gap_integration as GAP_INTEGRATION
from tests import test_coordinator_v7_paper_dispatch as PAPER
from tests import test_coordinator_v7_retrieval as RETRIEVAL


def test_paper_fallback_dispatches_only_remaining_feature_and_advances_to_web() -> None:
    def finish_paper_fallback(case, dispatch, origin_gap_attempt, raw_fixture):
        patent_closed = GAP_INTEGRATION._complete_gap(
            case,
            dispatch,
            origin_gap_attempt,
            raw_fixture,
            target_feature_ids=["F2", "F3"],
            covered_feature_ids=["F3"],
            residual_feature_ids=["F2"],
            finish_workflow=False,
        )
        patent_route = patent_closed["gap_source_routes"]["route_001"]
        assert patent_route["target_feature_ids"] == ["F2", "F3"]
        assert patent_route["remaining_feature_ids"] == ["F2"]
        assert patent_route["source_progress"] == {
            "patent": "completed", "paper": "running", "web": "not_started",
        }
        patent_witnesses = copy.deepcopy(patent_route["coverage_witnesses"])
        assert [item["covered_feature_ids"] for item in patent_witnesses] == [["F3"]]

        fixture = PAPER.CoordinatorV7PaperDispatchTest()
        fixture.case = case
        fixture.run_paper_then_pscreen(
            "paper_partial_fallback", need_fulltext=[], goal="gap_search",
            gap_route_id="route_001", residual_feature_ids=["F2"],
        )
        state = case.read_state()
        round_state = state["paper_rounds"]["paper_partial_fallback"]
        assert round_state["target_features"] == ["F2"]
        assert round_state["retrieval_target_feature_ids"] == ["F2"]
        paper_attempt = state["tasks"]["paper:paper_partial_fallback"]["attempts"][-1]
        paper_role_io = paper_attempt["role_io"]
        assert paper_role_io["target_features"] == ["F2"]
        assert paper_attempt["target_features"] == ["F2"]
        assert "F3" not in paper_role_io["target_features"]
        pscreen_attempt = state["tasks"]["pscreen:paper_partial_fallback"]["attempts"][-1]
        pscreen_result = json.loads((case.case / pscreen_attempt["output_file"]).read_text(encoding="utf-8"))
        assert pscreen_result["coverage_observations"]["unsearched_essential_feature_ids"] == ["F2"]
        assert "F3" not in pscreen_result["coverage_observations"]["unsearched_essential_feature_ids"]

        closed = case.run_action("intervene", {
            "kind": "close_paper_round", "round_id": "paper_partial_fallback",
            "reason": "The selected Paper/PScreen leaves only its frozen F2 target unresolved.",
        })
        assert closed["status"] == "round_closed"
        final = case.read_state()
        route = final["gap_source_routes"]["route_001"]
        assert route["target_feature_ids"] == ["F2", "F3"]
        assert route["remaining_feature_ids"] == ["F2"]
        assert route["status"] == "running"
        assert route["source_progress"] == {
            "patent": "completed", "paper": "completed", "web": "running",
        }
        assert route["coverage_witnesses"] == patent_witnesses
        assert [item["covered_feature_ids"] for item in route["coverage_witnesses"]] == [["F3"]]
        advance = [item for item in final["coordination"]["decisions"] if item.get("kind") == "advance_gap_route"][-1]
        assert advance["source"] == "paper"
        assert advance["next_source"] == "web"
        assert advance["remaining_feature_ids"] == ["F2"]
        assert final["coverage_gap_exists"] is True
        assert final["search_work_pending"] is True

    RETRIEVAL._run_v7_retrieval_scenario(
        after_gap_search=finish_paper_fallback,
        gap_target_feature_ids=["F2", "F3"],
    )
