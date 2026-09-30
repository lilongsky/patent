"""Next-step projection and real dispatch checks for new-review recovery."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _module(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


V7 = _module("newcase_readiness_v7", "scripts/workflow_v7.py")
FIXTURE = _module("newcase_readiness_fixture", "tests/test_coordinator_v7_acceptance.py")
PAPER = _module("newcase_readiness_paper_fixture", "tests/test_coordinator_v7_paper_dispatch.py")


def _task(agent: str, status: str = "completed") -> dict:
    return {
        "agent": agent, "status": status,
        "selected_attempt": "attempt_001" if status == "completed" else None,
        "attempts": [{"attempt_id": "attempt_001", "status": status}],
    }


def _state() -> dict:
    return {
        "coordination": V7.initial_coordination(),
        "tasks": {"target_patent": _task("fetch"), "feature": _task("feature")},
        "running_tasks": [], "rounds": {}, "paper_rounds": {},
        "attempts_used": 2, "provider_calls_used": 0,
    }


def _patent(state: dict, round_id: str = "novelty_001", *, goal: str = "novelty_search") -> str:
    key = f"search:{round_id}"
    state["rounds"][round_id] = {
        "source": "patent", "search_goal": goal, "status": "registered", "search_task_key": key,
    }
    return key


def _paper(state: dict, round_id: str = "paper_001", *, status: str = "registered") -> str:
    key = f"paper:{round_id}"
    state["paper_rounds"][round_id] = {
        "source": "paper", "search_goal": "novelty_search", "status": status,
        "paper_task_key": key, "pscreen_task_key": f"pscreen:{round_id}",
    }
    return key


def test_feature_selection_requests_first_allowed_source_round() -> None:
    state = _state()
    assert V7.readiness(state)["ready"] == ["open_round:patent:novelty_search"]
    state["coordination"]["policy"]["defaults"]["source_order"] = ["paper", "patent", "web"]
    assert V7.readiness(state)["ready"] == ["open_round:paper:novelty_search"]
    state["coordination"]["policy"]["hard"]["forbidden_sources"] = ["paper"]
    assert V7.readiness(state)["ready"] == ["open_round:patent:novelty_search"]
    state["coordination"]["policy"]["hard"]["forbidden_sources"] = ["paper", "patent"]
    assert V7.readiness(state)["ready"] == ["review:web_source:novelty_search"]


def test_retrieval_start_waits_for_feature_selection() -> None:
    state = _state()
    state["tasks"]["feature"] = _task("feature", "running")
    _patent(state)
    _paper(state)
    result = V7.readiness(state)
    assert result["ready"] == []
    assert result["status"] == "waiting"


def test_selected_search_requires_result_review_then_only_unselected_screen_batches() -> None:
    state = _state()
    search_key = _patent(state)
    assert V7.readiness(state)["ready"] == ["start:search:novelty_001"]
    state["tasks"][search_key] = _task("search")
    # Both zero-hit and nonempty selected results require reading the exact
    # output before choosing no_candidates closure or Screen batch planning.
    assert V7.readiness(state)["ready"] == ["review:selected_search:novelty_001"]
    first, second = "screen:novelty_001:batch_01", "screen:novelty_001:batch_02"
    state["rounds"]["novelty_001"]["screen_task_keys"] = [first, second]
    state["tasks"][first] = _task("screen")
    assert V7.readiness(state)["ready"] == [f"start:screen:{second}"]
    state["tasks"][second] = _task("screen")
    assert V7.readiness(state)["ready"] == ["review:round_closure:patent:novelty_001"]
    state["rounds"]["novelty_001"]["status"] = "completed"
    assert V7.readiness(state)["ready"] == []


@pytest.mark.parametrize("status", ["failed", "interrupted"])
def test_terminal_failure_never_recommends_unchanged_search_retry(status: str) -> None:
    state = _state()
    key = _patent(state)
    state["tasks"][key] = _task("search", status)
    state["tasks"][key]["attempts"][0]["failure_signature"] = "existing-failure"
    assert V7.readiness(state)["ready"] == [f"review:failed_attempt:{key}/attempt_001"]


def test_unbound_running_attempt_is_waiting_even_without_running_marker() -> None:
    state = _state()
    key = _patent(state)
    state["tasks"][key] = _task("search", "running")
    result = V7.readiness(state)
    assert result["status"] == "waiting"
    assert result["ready"] == []
    assert result["waiting"] == [f"runtime:{key}/attempt_001"]


def test_paper_and_pscreen_have_distinct_selected_dependencies() -> None:
    state = _state()
    key = _paper(state)
    assert V7.readiness(state)["ready"] == ["start:paper:paper_001"]
    state["tasks"][key] = _task("paper")
    assert V7.readiness(state)["ready"] == ["start:pscreen:paper_001"]
    state["tasks"]["pscreen:paper_001"] = _task("pscreen", "running")
    assert V7.readiness(state)["ready"] == []
    state["tasks"]["pscreen:paper_001"] = _task("pscreen")
    assert V7.readiness(state)["ready"] == ["review:round_closure:paper:paper_001"]
    state["paper_rounds"]["paper_001"]["status"] = "failed"
    assert V7.readiness(state)["ready"] == ["review:retrieval_plan:novelty_search"]


def test_paper_never_offers_unsupported_common_knowledge_goal() -> None:
    state = _state()
    _paper(state)
    state["paper_rounds"]["paper_001"]["search_goal"] = "common_knowledge_evidence"
    assert "start:paper:paper_001" not in V7.readiness(state)["ready"]


@pytest.mark.parametrize("status", ["failed", "abandoned"])
def test_closed_paper_failure_without_output_is_not_a_history_dependency(status: str) -> None:
    state = _state()
    key = _paper(state, status=status)
    state["tasks"][key] = _task("paper", "failed")
    _paper(state, "paper_002")
    assert V7.readiness(state)["ready"] == ["start:paper:paper_002"]
    # A selected result remains a real dependency even if its round status is
    # terminal. An unclosed earlier round without output also blocks a start.
    state["paper_rounds"]["paper_001"]["status"] = "registered"
    assert "review:paper_history:paper_002" in V7.readiness(state)["ready"]
    assert "start:paper:paper_002" not in V7.readiness(state)["ready"]


def test_closed_failures_and_no_candidates_request_a_new_retrieval_plan() -> None:
    state = _state()
    _patent(state)
    _paper(state, status="failed")
    state["rounds"]["novelty_001"].update(status="completed", no_candidates_receipt={"search_task_key": "search:novelty_001"})
    assert V7.readiness(state)["ready"] == ["review:retrieval_plan:novelty_search"]
    state["rounds"]["novelty_001"]["status"] = "failed"
    assert V7.readiness(state)["ready"] == ["review:retrieval_plan:novelty_search"]
    state["tasks"]["judge"] = _task("judge")
    assert "review:retrieval_plan:novelty_search" not in V7.readiness(state)["ready"]


def test_accepted_paper_history_and_active_pscreen_are_not_skipped() -> None:
    state = _state()
    key = _paper(state, status="failed")
    earlier = list(state["paper_rounds"].items())
    state["tasks"][key] = _task("paper")
    assert V7._paper_previous_round(state, earlier, None) == "paper_001"
    state["tasks"][key] = _task("paper", "failed")
    state["tasks"]["pscreen:paper_001"] = _task("pscreen", "running")
    assert V7._paper_previous_round(state, earlier, None) == "paper_001"
    with pytest.raises(ValueError, match="earlier registered Paper round"):
        V7._paper_previous_round(state, earlier, "unregistered")


def test_gap_start_respects_frozen_order_and_common_knowledge_requires_judge() -> None:
    state = _state()
    _patent(state, goal="gap_search")
    state["rounds"]["novelty_001"]["gap_route_id"] = "gap_001"
    route = {
        "status": "running", "source_order": ["paper", "patent", "web"],
        "source_progress": {"paper": "running", "patent": "not_started", "web": "not_started"},
    }
    state["gap_source_routes"] = {"gap_001": route}
    assert "start:search:novelty_001" not in V7.readiness(state)["ready"]
    route["source_progress"].update(paper="failed", patent="running")
    assert "start:search:novelty_001" in V7.readiness(state)["ready"]
    state["rounds"]["novelty_001"]["search_goal"] = "common_knowledge_evidence"
    assert "start:search:novelty_001" not in V7.readiness(state)["ready"]
    state["tasks"]["judge"] = _task("judge")
    assert "start:search:novelty_001" in V7.readiness(state)["ready"]


def test_stop_attempt_and_provider_limits_remove_start_hints() -> None:
    state = _state()
    key = _patent(state)
    hard = state["coordination"]["policy"]["hard"]
    hard["stop"] = True
    result = V7.readiness(state)
    assert result["ready"] == []
    assert "user_stop" in result["blockers"]
    hard["stop"] = False
    hard["forbidden_sources"] = ["patent"]
    assert V7.readiness(state)["ready"] == []
    hard["forbidden_sources"] = []
    hard["attempt_budget"] = state["attempts_used"]
    assert V7.readiness(state)["ready"] == []
    hard["attempt_budget"] = None
    hard["provider_call_budget"] = 1
    state["tasks"]["other_fetch"] = _task("fetch", "failed")
    state["tasks"]["other_fetch"]["attempts"][0]["provider_calls_unresolved"] = 1
    assert V7.readiness(state)["ready"] == []
    state["tasks"]["other_fetch"] = _task("fetch", "running")
    assert V7.readiness(state)["ready"] == []
    # A nonprovider Screen batch can continue under the same finite budget.
    state["tasks"][key] = _task("search")
    state["rounds"]["novelty_001"]["screen_task_keys"] = ["screen:novelty_001"]
    assert V7.readiness(state)["ready"] == ["start:screen:screen:novelty_001"]


def test_required_material_obligations_remain_separate_from_evidence() -> None:
    state = _state()
    state["coordination"]["obligations"]["obl_missing_resolve"] = {
        "status": "blocked", "action": "resolve", "required_by": "user_explicit_all", "reason": "unresolved identity",
    }
    result = V7.readiness(state)
    assert result["ready"] == ["open_round:patent:novelty_search"]
    assert result["user_tasks_fulfilled"] is False
    assert result["required_obligations"] == ["obl_missing_resolve"]
    assert "obligation:obl_missing_resolve:unresolved identity" in result["blockers"]


def test_inspect_recommended_search_can_start_and_failed_search_requires_review() -> None:
    case = FIXTURE.CoordinatorV7AcceptanceTest()
    case.setUp()
    try:
        case.install_legacy_selected_review_basis()
        assert "open_round:patent:novelty_search" in case.run_action("inspect")["ready"]
        case.run_action("intervene", {
            "kind": "open_round", "source": "patent", "search_goal": "novelty_search",
            "round_id": "novelty_001", "reason": "follow the projected retrieval entry",
        })
        assert "start:search:novelty_001" in case.run_action("inspect")["ready"]
        request = {"agent": "search", "round_id": "novelty_001", "executor": {"mode": "coordinator"}}
        dispatch = case.run_action("start", request)["dispatch"]
        assert "start:search:novelty_001" not in case.run_action("inspect")["ready"]
        case.run_action("intervene", {
            "kind": "end_local_execution", "task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"],
            "terminal_status": "failed", "failure_code": "MCP_UNAVAILABLE",
            "provider_calls_not_started": True, "reason": "controlled execution ended before any provider call",
        })
        result = case.run_action("inspect")
        assert f"review:failed_attempt:{dispatch['task_key']}/{dispatch['attempt_id']}" in result["ready"]
        assert "start:search:novelty_001" not in result["ready"]
        assert "same input, same failure, same strategy" in case.run_action("start", request, success=False)["error"]
    finally:
        case.tearDown()


def test_paper_success_recommends_and_dispatches_pscreen() -> None:
    fixture = PAPER.CoordinatorV7PaperDispatchTest()
    fixture.setUp()
    try:
        fixture.open_paper_round("paper_001", "novelty_search")
        assert "start:paper:paper_001" in fixture.case.run_action("inspect")["ready"]
        fixture.seed_selected_paper("paper_001", "novelty_search", [{"paper_id": "CONTROLLED", "doi": "10.1000/control"}])
        state = fixture.case.read_state()
        state["paper_rounds"]["paper_001"]["status"] = "registered"
        fixture.case.write_state(state)
        assert "start:pscreen:paper_001" in fixture.case.run_action("inspect")["ready"]
        dispatch = fixture.case.run_action("start", {
            "agent": "pscreen", "round_id": "paper_001", "executor": {"mode": "coordinator"},
        })["dispatch"]
        assert dispatch["task_key"] == "pscreen:paper_001"
        assert dispatch["role_io"]["g_result_file"] == state["tasks"]["paper:paper_001"]["attempts"][0]["output_file"]
    finally:
        fixture.tearDown()


def test_closed_paper_failure_allows_new_round_without_missing_previous_h() -> None:
    case = FIXTURE.CoordinatorV7AcceptanceTest()
    case.setUp()
    try:
        case.install_legacy_selected_review_basis()
        case.run_action("intervene", {
            "kind": "open_round", "source": "paper", "search_goal": "novelty_search",
            "round_id": "paper_001", "reason": "controlled first Paper attempt",
        })
        dispatch = case.run_action("start", {
            "agent": "paper", "round_id": "paper_001", "executor": {"mode": "coordinator"},
        })["dispatch"]
        case.run_action("intervene", {
            "kind": "end_local_execution", "task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"],
            "terminal_status": "failed", "failure_code": "MCP_UNAVAILABLE", "provider_calls_not_started": True,
            "reason": "controlled Paper failure before output or provider calls",
        })
        failed = case.read_state()["tasks"][dispatch["task_key"]]["attempts"][0]
        case.run_action("intervene", {
            "kind": "open_round", "source": "paper", "search_goal": "novelty_search",
            "round_id": "paper_002", "reason": "prepare a distinct plan while retaining the failed first round",
        })
        second_request = {
            "agent": "paper", "round_id": "paper_002", "executor": {"mode": "coordinator"},
            "strategy": {"query_plan": "distinct subsequent strategy"},
        }
        assert "review:paper_history:paper_002" in case.run_action("inspect")["ready"]
        rejected = case.run_action("start", second_request, success=False)
        assert "previous selected H result" in rejected["error"]
        case.run_action("intervene", {
            "kind": "close_paper_round", "round_id": "paper_001", "source_status": "failed",
            "terminal_receipt": {
                "task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"],
                "failure_signature": failed["failure_signature"],
            }, "reason": "preserve failure and permit a distinct subsequent Paper plan",
        })
        assert "start:paper:paper_002" in case.run_action("inspect")["ready"]
        second = case.run_action("start", second_request)["dispatch"]
        assert "previous_h_result_file" not in second["role_io"]
        assert all(item.get("task_key") != dispatch["task_key"] for item in second["selected_inputs"])
        assert case.read_state()["tasks"][dispatch["task_key"]]["attempts"][0] == failed
    finally:
        case.tearDown()
