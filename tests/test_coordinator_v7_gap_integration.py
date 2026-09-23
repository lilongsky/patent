"""Real coordinator CLI progression from a selected gap to final settlement."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

from tests import test_coordinator_v7_retrieval as RETRIEVAL


def _write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _cli(*args):
    completed = subprocess.run(args, capture_output=True, text=True, check=False)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    return completed


def _complete_gap(
    case, dispatch, _origin_gap_attempt, raw_fixture, *,
    expected_source_progress=None, route_id="route_001", round_id="round_002",
    target_feature_ids=None, covered_feature_ids=None, residual_feature_ids=None,
    finish_workflow=True, route_target_feature_ids=None,
):
    state = case.read_state()
    attempt = state["tasks"][dispatch["task_key"]]["attempts"][-1]
    feature = json.loads((case.case / "attempts/feature/attempt_001/result.json").read_text(encoding="utf-8"))
    targets = target_feature_ids if target_feature_ids is not None else ["F3"]
    covered = covered_feature_ids if covered_feature_ids is not None else ["F3"]
    residual = residual_feature_ids if residual_feature_ids is not None else []
    assert dispatch["target_features"] == targets
    queries = []
    raw_queries = []
    for feature_id in targets:
        item = next(value for value in feature["atomic_features"] if value["id"] == feature_id)
        for track, purpose, field in (
            ("machine", "machine_translation_proximity", "translation_variants_en"),
            ("native", "native_expression_proximity", "synonyms_en"),
        ):
            term = item[field][0]
            cql = f'ta="{term}"'
            queries.append({
                "purpose": purpose, "basis_feature_ids": [feature_id],
                "term_groups": [{"terms": [term], "source": f"{feature_id}.{field}"}],
                "mandatory_terms_not_in_feature": [], "cql": cql,
            })
            raw_queries.append((f"epo_gap_{track}_{feature_id.lower()}", cql,
                                ["CN100007A"] if feature_id == "F3" and track == "native" else []))
    semantic = {
        "gap_route_id": route_id,
        "target_feature_ids": route_target_feature_ids if route_target_feature_ids is not None else targets,
        "retrieval_target_feature_ids": targets,
        "search_queries": {"epo": queries},
    }
    semantic_path = case.case / attempt["semantic_handoff_file"]
    _write_json(semantic_path, semantic)
    receipts = []
    for query_id, cql, candidate_ids in raw_queries:
        raw_rel = f"{attempt['attempt_dir']}/evidence/{query_id}.json"
        raw_path = case.case / raw_rel
        raw = raw_fixture._raw(query_id, cql, len(candidate_ids), candidate_ids, 1)
        raw["request"].update(cutoff=dispatch["prior_art_cutoff_date"], output_path=str(raw_path))
        if candidate_ids:
            raw["results"][0]["abstract"] = (
                "The method acquires first-level block carbon emission data according to a time scale."
            )
        _write_json(raw_path, raw)
        receipts.append({"path": raw_rel, "sha256": hashlib.sha256(raw_path.read_bytes()).hexdigest()})
    recorded = case.run_action("intervene", {
        "kind": "record_retrieval_artifacts", "task_key": dispatch["task_key"],
        "attempt_id": dispatch["attempt_id"],
        "artifacts": receipts,
        "reason": "bind controlled EPO SearchOutputs to the frozen gap query tracks",
    })
    assert recorded["provider_calls_used"] == len(raw_queries)
    draft = case.case / attempt["attempt_dir"] / "result.preflight.json"
    _cli(
        "python3", str(case.checkout / "scripts/assemble_search_v4_draft.py"),
        "--task", str(case.case), "--attempt-dir", str(case.case / attempt["attempt_dir"]),
        "--feature", str(case.case / "attempts/feature/attempt_001/result.json"),
        "--semantic", str(semantic_path), "--task-key", dispatch["task_key"],
        "--attempt-id", dispatch["attempt_id"], "--output", str(draft),
    )
    _cli(
        "python3", str(case.checkout / "scripts/validate_workflow_contract.py"),
        "--task", str(case.case), "--publish-search-attempt-draft", str(draft),
    )
    accepted = case.run_action("accept", {"task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"]})
    assert accepted["status"] == "accepted"
    planned = case.run_action("intervene", {
        "kind": "plan_screen_batches", "round_id": round_id,
        "reason": "screen the source-bound F3 candidate from the accepted gap Search",
    })
    assert planned["screen_task_keys"] == [f"screen:{round_id}"]
    screen = case.run_action("start", {
        "agent": "screen", "round_id": round_id, "task_key": planned["screen_task_keys"][0],
        "executor": {"mode": "coordinator", "execution_id": f"gap-screen-{round_id}"},
    })["dispatch"]
    assert screen["candidate_count"] == 1
    candidate_input = json.loads(Path(screen["candidate_input_file"]).read_text(encoding="utf-8"))
    assert [item["candidate_key"] for item in candidate_input["candidates"]] == ["CN100007A"]
    search_attempt = case.read_state()["tasks"][dispatch["task_key"]]["attempts"][-1]
    search_result_file = search_attempt["output_file"]
    search_sha = hashlib.sha256((case.case / search_result_file).read_bytes()).hexdigest()
    screen_result = RETRIEVAL.RAW.FIXTURES.valid_screen_result()
    screen_result.update({
        "retrieval_contract_version": 4,
        "task_id": RETRIEVAL.ACCEPTANCE.PUBLICATION,
        "task_key": screen["task_key"], "attempt_id": screen["attempt_id"],
        "round_id": round_id, "search_goal": "gap_search", "target_features": targets,
        "input_search": {
            "task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"],
            "result_file": search_result_file, "sha256": search_sha,
        },
        "candidate_rankings": candidate_input["candidate_rankings"],
        "is_valid_round": True, "has_actionable_candidates": True,
        "coverage_complete": not residual, "coverage_gap_exists": bool(residual),
        "search_gap_exists": bool(residual),
        "re_search_needed": bool(residual), "novelty_stop_blocker": False,
        "coverage_observations": {
            "machine_translation_track_attempted": True,
            "machine_translation_track_accepted": False,
            "native_expression_track_attempted": True,
            "native_expression_track_accepted": True,
            "functional_chain_track_attempted": False,
            "functional_chain_track_accepted": False,
            "claim_scope_recall_query_present": False,
            "narrowing_terms_required_by_all_accepted_queries": [],
            "covered_feature_ids": covered,
            "unsearched_essential_feature_ids": residual,
            "gap_features_for_search": residual,
            "ungrounded_covered_feature_ids": [],
        },
        "high_relevance": [{
            "doc_id": "CN100007A", "doc_type": "patent", "title": "Title CN100007A",
            "relevance_score": 0.85, "matched_features": covered,
            "unmatched_features": residual, "technical_field_match": True,
            "reason": "The registered EPO abstract describes the time-scale acquisition in F3.",
        }],
        "low_relevance": [], "not_relevant": [], "duplicate_doc_ids": [],
        "excluded_results": [], "new_candidate_doc_ids": ["CN100007A"],
        "need_fulltext": [], "optional_fulltext": [], "unassessed": [],
        "summary": (
            "Further search is recommended for undisclosed features." if residual
            else "No further search direction is required for this selected gap round."
        ),
    })
    if residual:
        screen_result["re_search_suggestion"] = {
            "reason": "The selected source does not cover " + ", ".join(residual) + ".",
            "keyword_adjustment": "Search the remaining frozen Feature IDs in the next authorized source.",
            "proximity_adjustment": "Preserve claim relationships in the next source query.",
            "goal_specific_adjustment": "Continue only the route's remaining gap features.",
        }
    screen_attempt = case.read_state()["tasks"][screen["task_key"]]["attempts"][-1]
    draft_path = case.case / screen_attempt["attempt_dir"] / "result.preflight.json"
    _write_json(draft_path, screen_result)
    screen_errors = RETRIEVAL.RAW.FIXTURES.VALIDATOR.validate_screen_attempt_draft(case.case, draft_path)
    assert not screen_errors, screen_errors
    case.run_prepare_result(screen["task_key"], screen["attempt_id"], "publish")
    selected = case.run_action("accept", {"task_key": screen["task_key"], "attempt_id": screen["attempt_id"]})
    assert selected["status"] == "accepted"
    closed = case.run_action("intervene", {
        "kind": "close_round", "round_id": round_id,
        "reason": "the selected v4 Screen covers F3 and has no required fulltext queue",
    })
    assert closed["status"] == "round_closed"
    closed_state = case.read_state()
    route = closed_state["gap_source_routes"][route_id]
    assert route["status"] == ("running" if residual else "completed")
    assert route["completion_reason"] == (None if residual else "covered_by_ordered_source")
    assert route["remaining_feature_ids"] == residual
    assert route["source_progress"] == (expected_source_progress or {
        "patent": "completed", "paper": "running" if residual else "not_needed",
        "web": "not_started" if residual else "not_needed",
    })
    assert closed_state["coverage_gap_exists"] is bool(residual)
    assert closed_state["search_work_pending"] is bool(residual)
    selected_screen = closed_state["tasks"][screen["task_key"]]["attempts"][-1]
    assert route["coverage_witnesses"] == [{
        "source": "patent", "round_id": round_id, "covered_feature_ids": covered,
        "selected_evidence": [
            {
                "task_key": screen["task_key"], "attempt_id": screen["attempt_id"],
                "result_file": selected_screen["output_file"],
                "result_sha256": selected_screen["result_sha256"],
            },
            {
                "task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"],
                "result_file": search_result_file, "result_sha256": search_sha,
            },
        ],
    }]

    if not finish_workflow:
        return closed_state

    case.run_action("intervene", {
        "kind": "reopen_selection", "task_key": "report",
        "reason": "a selected gap Search and Screen changed the report evidence basis",
    })
    case.run_action("intervene", {
        "kind": "reopen_selection", "task_key": "judge",
        "reason": "rejudge after the route's selected F3 patent source closed the gap",
    })
    case.publish_selected_judge(execution_id=f"gap-judge-{round_id}")
    case.complete_selected_report()
    settlement = case.run_action("settle", {"full_completion": True})
    assert settlement["status"] == "full_complete", json.dumps(settlement, ensure_ascii=False, indent=2)
    return case.read_state()


def test_selected_gap_source_closes_and_reaches_fresh_judge_report_settlement():
    RETRIEVAL._run_v7_retrieval_scenario(_complete_gap)
