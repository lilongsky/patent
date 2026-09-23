"""Real CLI proof that a Paper residual can be covered by the next patent source."""

from __future__ import annotations

import copy
import json

from tests import test_coordinator_v7_gap_integration as INTEGRATION
from tests import test_coordinator_v7_paper_dispatch as PAPER
from tests import test_coordinator_v7_retrieval as RETRIEVAL


def _run_paper_residual_then_patent_f3_coverage(after_full_gap=None) -> None:
    def prefer_paper(case, _origin_gap_attempt):
        case.run_action("intervene", {
            "kind": "adjust_default", "field": "source_order",
            "value": ["paper", "patent", "web"],
            "reason": "Use Paper first, then the Patent fallback for the F3 gap.",
        })

    def close_paper_with_f3_residual(case, route, _origin_gap_attempt):
        assert route["gap_route_id"] == "route_001"
        registered = case.read_state()["gap_source_routes"]["route_001"]
        assert registered["source_order"] == ["paper", "patent", "web"]
        assert registered["source_progress"] == {
            "paper": "running", "patent": "not_started", "web": "not_started",
        }
        fixture = PAPER.CoordinatorV7PaperDispatchTest()
        fixture.case = case
        fixture.run_paper_then_pscreen(
            "paper_gap_f3", need_fulltext=[], goal="gap_search",
            gap_route_id="route_001", residual_feature_ids=["F3"],
        )
        closed = case.run_action("intervene", {
            "kind": "close_paper_round", "round_id": "paper_gap_f3",
            "reason": "The selected Paper and PScreen leave F3 uncovered; continue to Patent.",
        })
        assert closed["status"] == "round_closed"
        state = case.read_state()
        route_state = state["gap_source_routes"]["route_001"]
        assert state["paper_rounds"]["paper_gap_f3"]["status"] == "completed"
        assert route_state["remaining_feature_ids"] == ["F3"]
        assert route_state["source_progress"]["paper"] == "completed"
        assert route_state["source_progress"]["patent"] == "running"
        assert route_state["coverage_witnesses"] == []
        assert state["coverage_gap_exists"] is True
        assert state["search_work_pending"] is True

    def complete_patent_and_check(case, dispatch, origin_gap_attempt, raw_fixture):
        INTEGRATION._complete_gap(
            case, dispatch, origin_gap_attempt, raw_fixture,
            expected_source_progress={
                "paper": "completed", "patent": "completed", "web": "not_needed",
            },
        )
        state = case.read_state()
        route = state["gap_source_routes"]["route_001"]
        assert route["status"] == "completed"
        assert route["remaining_feature_ids"] == []
        assert route["coverage_witnesses"][0]["source"] == "patent"
        assert state["tasks"]["judge"]["selected_attempt"] == "attempt_002"
        assert state["tasks"]["report"]["selected_attempt"] == "attempt_002"

        # A stale witness must stop suppressing the earlier Paper residual.
        # This mutates only an in-memory copy, never the case state or files.
        gap = RETRIEVAL.RAW.FIXTURES.VALIDATOR.GAP
        resolved = gap.resolved_gap_source_task_keys(case.case, state)
        assert "screen:round_001" in resolved
        assert "pscreen:paper_gap_f3" in resolved

        def still_has_paper_gap(candidate):
            assert "pscreen:paper_gap_f3" not in gap.resolved_gap_source_task_keys(case.case, candidate)
            assert gap._all_route_flags(candidate, case.case)[0] is True
            errors: list[str] = []
            assert RETRIEVAL.RAW.FIXTURES.VALIDATOR._derive_effective_coverage_gap(case.case, candidate, errors) is True
            assert any("coverage_gap_exists=false contradicts" in error for error in errors)

        stale = copy.deepcopy(state)
        stale_witness = stale["gap_source_routes"]["route_001"]["coverage_witnesses"][0]
        stale_witness["selected_evidence"][0]["result_sha256"] = "0" * 64
        still_has_paper_gap(stale)

        incomplete = copy.deepcopy(state)
        incomplete["gap_source_routes"]["route_001"]["remaining_feature_ids"] = ["F3"]
        still_has_paper_gap(incomplete)

        other_route = copy.deepcopy(state)
        other_route["paper_rounds"]["paper_gap_f3"]["gap_route_id"] = "route_other"
        still_has_paper_gap(other_route)

        # Advisory retry/completion flags accompany this explicit F3 residual;
        # an independent stop or opaque narrowing blocker must still survive.
        pscreen_attempt = state["tasks"]["pscreen:paper_gap_f3"]["attempts"][-1]
        pscreen = json.loads((case.case / pscreen_attempt["output_file"]).read_text(encoding="utf-8"))
        assert pscreen["re_search_needed"] is True and pscreen["coverage_complete"] is False
        assert gap._result_residual_is_resolvable(pscreen, is_origin=False) == {"F3"}
        uncovered = copy.deepcopy(pscreen)
        uncovered["coverage_observations"]["unsearched_essential_feature_ids"] = ["F3", "F4"]
        assert gap._result_residual_is_resolvable(uncovered, is_origin=False) == {"F3", "F4"}
        assert not gap._result_residual_is_resolvable(uncovered, is_origin=False) <= {"F3"}
        stopped = copy.deepcopy(pscreen)
        stopped["novelty_stop_blocker"] = True
        assert gap._result_residual_is_resolvable(stopped, is_origin=False) == set()
        narrowed = copy.deepcopy(pscreen)
        narrowed["coverage_observations"]["narrowing_terms_required_by_all_accepted_queries"] = ["opaque term"]
        assert gap._result_residual_is_resolvable(narrowed, is_origin=False) == set()
        assert case.read_state() == state
        if after_full_gap is not None:
            after_full_gap(case, state, raw_fixture)

    RETRIEVAL._run_v7_retrieval_scenario(
        complete_patent_and_check,
        before_gap_route=prefer_paper,
        after_gap_route=close_paper_with_f3_residual,
    )


def test_paper_residual_then_patent_f3_coverage_reaches_full_settlement() -> None:
    _run_paper_residual_then_patent_f3_coverage()
