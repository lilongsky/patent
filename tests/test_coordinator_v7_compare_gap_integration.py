"""Real CLI gap routes selected explicitly from contract-7 Compare evidence."""

from __future__ import annotations

import hashlib
import json

from tests import test_coordinator_v7_gap_integration as GAP_INTEGRATION
from tests import test_coordinator_v7_retrieval as RETRIEVAL


def _register_compare_route(case, task_key: str, attempt: dict, *, route_id: str):
    return case.run_action("intervene", {
        "kind": "register_gap_route", "gap_route_id": route_id,
        "source_result_file": attempt["output_file"], "target_feature_ids": ["F3"],
        "reason": "The coordinator selects the disclosed Compare F3 gap for a focused source search.",
    })


def test_retrieval_compare_missing_f3_routes_to_patent_and_full_settlement() -> None:
    def from_selected_compare(case, compared, compare_attempt, raw_fixture):
        state = case.read_state()
        task_key = compared["task_key"]
        assert state["tasks"][task_key]["selected_attempt"] == compared["attempt_id"]
        result_path = case.case / compare_attempt["output_file"]
        result_bytes = result_path.read_bytes()
        result = json.loads(result_bytes)
        assert set(result["unmatched_features"]) >= {"F1", "F2", "F3"}
        assert result["source"]["source_round_id"] == "round_001"
        request = {
            "kind": "register_gap_route", "gap_route_id": "route_001",
            "source_result_file": compare_attempt["output_file"],
            "reason": "A coordinator must choose an explicit Compare gap feature.",
        }
        missing_targets = case.run_action("intervene", request, success=False)
        assert "explicit target_feature_ids" in missing_targets["error"]
        unrelated = case.run_action("intervene", {**request, "target_feature_ids": ["F999"]}, success=False)
        assert "selected Feature IDs" in unrelated["error"]

        result_path.write_bytes(result_bytes + b" ")
        stale_result = case.run_action("intervene", {**request, "target_feature_ids": ["F3"]}, success=False)
        assert "changed bytes" in stale_result["error"]
        result_path.write_bytes(result_bytes)
        frozen = next(item for item in compare_attempt["selected_inputs"] if item.get("kind") == "comparative_fulltext")
        frozen_path = case.case / frozen["path"]
        frozen_bytes = frozen_path.read_bytes()
        frozen_path.write_bytes(frozen_bytes + b"\n")
        stale_input = case.run_action("intervene", {**request, "target_feature_ids": ["F3"]}, success=False)
        assert "frozen" in stale_input["error"] or "hash" in stale_input["error"] or "changed" in stale_input["error"]
        frozen_path.write_bytes(frozen_bytes)
        assert case.read_state()["revision"] == state["revision"]

        registered = _register_compare_route(case, task_key, compare_attempt, route_id="route_001")
        assert registered["target_feature_ids"] == ["F3"]
        route = case.read_state()["gap_source_routes"]["route_001"]
        assert route["target_feature_ids"] == ["F3"]
        assert route["origin_gap_feature_ids"] == ["F3"]
        evidence = route["source_evidence"][0]
        assert evidence["evidence_kind"] == "compare_feature_selection"
        assert evidence["task_key"] == task_key and evidence["attempt_id"] == compared["attempt_id"]
        assert evidence["result_file"] == compare_attempt["output_file"]
        assert evidence["result_sha256"] == hashlib.sha256(result_bytes).hexdigest()
        assert evidence["source_round_id"] == "round_001"
        assert evidence["selected_feature_ids"] == ["F3"]
        assert "F1" in result["unmatched_features"] and "F1" not in route["target_feature_ids"]

        case.run_action("intervene", {
            "kind": "open_round", "source": "patent", "search_goal": "gap_search",
            "round_id": "round_002", "gap_route_id": "route_001",
            "reason": "Retrieve selected F3 evidence from the Compare gap.",
        })
        dispatch = case.run_action("start", {
            "agent": "search", "round_id": "round_002",
            "executor": {"mode": "coordinator", "execution_id": "compare-gap-v4-search"},
        })["dispatch"]
        assert dispatch["gap_route_id"] == "route_001"
        assert dispatch["target_features"] == ["F3"]
        GAP_INTEGRATION._complete_gap(case, dispatch, compare_attempt, raw_fixture)
        final = case.read_state()
        assert final["gap_source_routes"]["route_001"]["status"] == "completed"
        assert final["gap_source_routes"]["route_001"]["remaining_feature_ids"] == []

    RETRIEVAL._run_v7_retrieval_scenario(after_novelty_completion=from_selected_compare)


def _run_direct_legacy_fetch_compare_partial_f3(
    after_gap_completion=None, *, before_gap_completion=None,
) -> None:
    case = RETRIEVAL.ACCEPTANCE.CoordinatorV7AcceptanceTest()
    case.setUp()
    raw = RETRIEVAL.RAW.SearchV2AssemblyTests()
    raw.setUp()
    try:
        doc_id = "CN115034454A"
        selected = case.install_legacy_selected_review_basis()[doc_id]
        original_bytes = {
            path: (case.case / path).read_bytes()
            for path in (selected["result_file"], selected["fulltext_file"])
        }
        old_fetch = case.read_state()["tasks"][selected["task_key"]]["attempts"][0]
        assert old_fetch["contract_version"] == 6
        assert old_fetch["mode"] == "comparative_docs"
        assert old_fetch["source_round_id"] == old_fetch["search_goal"] == "user_provided"
        assert old_fetch["input_origin"] == "user_publication_id"

        registered = case.run_action("register-material", {
            "source": doc_id, "source_kind": "reference", "source_type": "user",
            "purposes": ["document_review"],
        })
        candidate_id = registered["candidate_ids"][0]
        case.run_action("intervene", {
            "kind": "resolve_identity", "candidate_id": candidate_id,
            "reason": "The already selected legacy Fetch verifies this user publication's identity and date.",
            "verification": {
                "status": "verified", "resolved_identity": {"kind": "publication_number", "value": doc_id},
                "publication_date_status": "verified",
                "publication_date": selected["fetch_result"]["publication_date"],
                "evidence_path": selected["result_file"],
                "evidence_sha256": hashlib.sha256(original_bytes[selected["result_file"]]).hexdigest(),
                "source": "already selected legacy Fetch receipt", "observed_at": "2026-09-23T00:00:00Z",
            },
        })
        compared = case.start_compare_from_selected_fetch(doc_id, candidate_id, selected["task_key"])["dispatch"]
        case.publish_legacy_fetch_compare(doc_id, candidate_id, selected, compared)
        state = case.read_state()
        compare_attempt = state["tasks"][compared["task_key"]]["attempts"][-1]
        compare_result = json.loads((case.case / compare_attempt["output_file"]).read_text(encoding="utf-8"))
        assert compare_attempt["contract_version"] == 7
        assert compare_attempt["role_io"]["source"]["source_round_id"] is None
        assert compare_result["source"] == {
            "provenance": "user", "source_material_id": None,
            "source_candidate_id": candidate_id, "source_round_id": None,
        }
        assert compare_result["source_round_id"] is None
        assert compare_result["purpose"] == "document_review"
        assert "F3" in compare_result["partially_matched_features"]
        assert next(row for row in compare_result["feature_matrix"] if row["feature_id"] == "F3")["match_status"] == "partial"
        assert state["gap_source_routes"] == {}
        assert state["coverage_gap_exists"] is False

        case.publish_selected_judge(execution_id="direct-compare-judge-before-gap")
        case.complete_selected_report()
        route_registered = _register_compare_route(case, compared["task_key"], compare_attempt, route_id="route_001")
        assert route_registered["target_feature_ids"] == ["F3"]
        route = case.read_state()["gap_source_routes"]["route_001"]
        evidence = route["source_evidence"][0]
        assert evidence["evidence_kind"] == "compare_feature_selection"
        assert evidence["source_round_id"] is None
        assert evidence["selected_feature_ids"] == ["F3"]
        assert evidence["task_key"] == compared["task_key"]
        assert evidence["result_sha256"] == compare_attempt["result_sha256"]

        case.run_action("intervene", {
            "kind": "open_round", "source": "patent", "search_goal": "gap_search",
            "round_id": "round_002", "gap_route_id": "route_001",
            "reason": "Search the selected direct Compare F3 partial gap.",
        })
        search = case.run_action("start", {
            "agent": "search", "round_id": "round_002",
            "executor": {"mode": "coordinator", "execution_id": "direct-compare-gap-search"},
        })["dispatch"]
        assert search["target_features"] == ["F3"]
        if before_gap_completion is not None:
            before_gap_completion(case, selected, candidate_id, compared, compare_attempt, raw, search)
            return
        GAP_INTEGRATION._complete_gap(case, search, compare_attempt, raw)
        final = case.read_state()
        assert final["gap_source_routes"]["route_001"]["status"] == "completed"
        if after_gap_completion is not None:
            after_gap_completion(case, selected, candidate_id, compared, compare_attempt, raw)
        for path, data in original_bytes.items():
            assert (case.case / path).read_bytes() == data
    finally:
        raw.tearDown()
        case.tearDown()


def test_direct_legacy_fetch_compare_partial_f3_routes_to_full_settlement() -> None:
    _run_direct_legacy_fetch_compare_partial_f3()
