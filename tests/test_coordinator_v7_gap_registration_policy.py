"""Gap route registration freezes current source policy through the real CLI."""

from __future__ import annotations

import copy
import importlib.util
from contextlib import contextmanager

import pytest

from tests import test_coordinator_v7_paper_dispatch as PAPER


@contextmanager
def _case():
    fixture = PAPER.CoordinatorV7PaperDispatchTest()
    fixture.setUp()
    try:
        yield fixture
    finally:
        fixture.tearDown()


def _register(fixture, route_id: str, source_file: str):
    return fixture.case.run_action("intervene", {
        "kind": "register_gap_route", "gap_route_id": route_id,
        "source_result_file": source_file, "target_feature_ids": ["F3"],
        "reason": "the selected prior PScreen result exposes an F3 gap",
    })


def _hard(fixture, policy):
    fixture.case.run_action("record-intent", {
        "scope": "new_review", "instruction": "Apply the recorded source limit to this review.",
        "hard_policy": policy,
    })


def test_explicit_default_order_beats_opposite_legacy_priority_and_stays_frozen():
    with _case() as fixture:
        case = fixture.case
        case.run_action("intervene", {
            "kind": "adjust_default", "field": "source_order",
            "value": ["paper", "patent", "web"], "reason": "establish the prior paper-first choice",
        })
        fixture.open_paper_round("earlier_paper_round", "novelty_search")
        assert case.read_state()["search_source_priority"]["preferred"] == "paper"
        case.run_action("intervene", {
            "kind": "adjust_default", "field": "source_order",
            "value": ["patent", "paper", "web"], "reason": "choose patent first for the new gap route",
        })
        source = fixture.seed_selected_gap_source()
        _register(fixture, "ordered_gap", source)
        state = case.read_state()
        route = state["gap_source_routes"]["ordered_gap"]
        assert route["source_order"] == ["patent", "paper", "web"]
        assert (route["preferred"], route["fallback"]) == ("patent", "paper")
        assert route["source_progress"] == {
            "patent": "running", "paper": "not_started", "web": "not_started",
        }
        assert state["search_source_priority"]["preferred"] == "paper"
        assert case.run_action("inspect")["status"] == "ready"

        # A later default change cannot rewrite this route's frozen authority.
        case.run_action("intervene", {
            "kind": "adjust_default", "field": "source_order",
            "value": ["web", "paper", "patent"], "reason": "use web first only for later routes",
        })
        assert case.read_state()["gap_source_routes"]["ordered_gap"] == route
        opened = case.run_action("intervene", {
            "kind": "open_round", "source": "patent", "search_goal": "gap_search",
            "round_id": "ordered_patent_round", "gap_route_id": "ordered_gap",
            "reason": "continue the route's frozen patent-first order",
        })
        assert opened["status"] == "round_opened"
        assert case.read_state()["rounds"]["ordered_patent_round"]["source_order"] == route["source_order"]

        # The low-confidence global-priority gate remains for old routes only.
        spec = importlib.util.spec_from_file_location(
            "gap_registration_validator", case.checkout / "scripts/validate_workflow_contract.py",
        )
        assert spec and spec.loader
        validator = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(validator)
        legacy = copy.deepcopy(case.read_state())
        legacy["gap_source_routes"]["ordered_gap"].pop("source_order")
        errors = []
        validator.validate_gap_source_routes(
            case.state_path, legacy, legacy["search_gap_source_files"], False, errors,
        )
        assert any("low confidence must use search_source_priority" in item for item in errors)


def test_forbidden_first_source_advances_to_next_allowed_source():
    with _case() as fixture:
        _hard(fixture, {"forbidden_sources": ["patent"]})
        source = fixture.seed_selected_gap_source()
        _register(fixture, "paper_fallback_gap", source)
        state = fixture.case.read_state()
        route = state["gap_source_routes"]["paper_fallback_gap"]
        assert route["source_order"] == ["patent", "paper", "web"]
        assert route["source_progress"] == {
            "patent": "blocked", "paper": "running", "web": "not_started",
        }
        assert route["source_skip_reasons"] == {"patent": "user hard policy forbids patent"}
        assert route["remaining_feature_ids"] == ["F3"]
        assert state["coverage_gap_exists"] is True
        assert state["search_work_pending"] is True
        fixture.open_paper_round("fallback_paper_round", "gap_search", gap_route_id="paper_fallback_gap")


def test_all_forbidden_sources_keep_residual_gap_and_other_route_pending():
    with _case() as fixture:
        source = fixture.seed_selected_gap_source()
        _register(fixture, "active_gap", source)
        _hard(fixture, {"forbidden_sources": ["patent", "paper", "web"]})
        _register(fixture, "blocked_gap", source)
        state = fixture.case.read_state()
        route = state["gap_source_routes"]["blocked_gap"]
        assert route["status"] == "completed"
        assert route["completion_reason"] == "all_sources_terminated"
        assert route["source_progress"] == {
            "patent": "blocked", "paper": "blocked", "web": "blocked",
        }
        assert set(route["source_skip_reasons"]) == {"patent", "paper", "web"}
        assert route["coverage_witnesses"] == []
        assert route["remaining_feature_ids"] == ["F3"]
        assert state["coverage_gap_exists"] is True
        assert state["search_work_pending"] is True  # active_gap is still pending

    with _case() as fixture:
        _hard(fixture, {"forbidden_sources": ["patent", "paper", "web"]})
        source = fixture.seed_selected_gap_source()
        _register(fixture, "only_blocked_gap", source)
        state = fixture.case.read_state()
        assert state["gap_source_routes"]["only_blocked_gap"]["remaining_feature_ids"] == ["F3"]
        assert state["coverage_gap_exists"] is True
        assert state["search_work_pending"] is False


@pytest.mark.parametrize("hard_policy", [{"provider_call_budget": 0}, {"stop": True}])
def test_budget_or_stop_block_retains_pending_gap_without_coverage(hard_policy):
    with _case() as fixture:
        _hard(fixture, hard_policy)
        source = fixture.seed_selected_gap_source()
        _register(fixture, "policy_blocked_gap", source)
        state = fixture.case.read_state()
        route = state["gap_source_routes"]["policy_blocked_gap"]
        assert route["status"] == "running"
        assert route["source_progress"] == {
            "patent": "blocked", "paper": "not_started", "web": "not_started",
        }
        assert route["policy_block"]["source"] == "patent"
        assert route["remaining_feature_ids"] == ["F3"]
        assert route["coverage_witnesses"] == []
        assert state["coverage_gap_exists"] is True
        assert state["search_work_pending"] is True
