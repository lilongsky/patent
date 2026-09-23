"""Exercise recorded coordinator defaults through the real case and CLI."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("v7_policy_acceptance_fixture", ROOT / "tests" / "test_coordinator_v7_acceptance.py")
assert SPEC and SPEC.loader
FIXTURE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(FIXTURE)


def test_recorded_round_limit_and_source_order_drive_real_search_dispatch() -> None:
    case = FIXTURE.CoordinatorV7AcceptanceTest()
    case.setUp()
    try:
        case.install_legacy_selected_review_basis()
        for number in range(1, 4):
            case.run_action("intervene", {
                "kind": "open_round", "source": "patent", "search_goal": "novelty_search",
                "round_id": f"round_{number:03d}", "reason": "distinct bounded retrieval round",
            })
        fourth = case.run_action("intervene", {
            "kind": "open_round", "source": "patent", "search_goal": "novelty_search",
            "round_id": "round_004", "reason": "new query strategy",
        }, success=False)
        assert "round limit reached" in fourth["error"]
        case.run_action("intervene", {
            "kind": "adjust_default", "field": "round_limit", "value": 4,
            "reason": "one additional distinct query remains necessary",
        })
        case.run_action("intervene", {
            "kind": "adjust_default", "field": "source_order", "value": ["paper", "patent", "web"],
            "reason": "paper metadata is now the best starting source",
        })
        case.run_action("intervene", {
            "kind": "open_round", "source": "patent", "search_goal": "novelty_search",
            "round_id": "round_004", "reason": "complete the recorded fourth query",
        })
        started = case.run_action("start", {
            "agent": "search", "round_id": "round_004",
            "executor": {"mode": "coordinator"},
        })
        dispatch = started["dispatch"]
        assert dispatch["source_order"] == ["paper", "patent", "web"]
        assert dispatch["source_priority_index"] == 1
        assert dispatch["feature_result_file"]
        state = case.read_state()
        assert state["rounds"]["round_004"]["source_order"] == ["paper", "patent", "web"]
        assert any(item["kind"] == "adjust_default" and item["reason"] == "one additional distinct query remains necessary"
                   for item in state["coordination"]["decisions"])
    finally:
        case.tearDown()
