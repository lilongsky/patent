"""Controlled EPO receipt replay through v7 Search and Screen helpers."""

from __future__ import annotations

import importlib.util
import hashlib
import json
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _fixture(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tests" / filename)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ACCEPTANCE = _fixture("v7_retrieval_acceptance", "test_coordinator_v7_acceptance.py")
RAW = _fixture("v7_retrieval_raw", "test_assemble_search_v2_result.py")


def _run_v7_retrieval_scenario(
    after_gap_search=None, *, before_gap_route=None, after_gap_route=None,
    after_novelty_completion=None, gap_target_feature_ids=None,
) -> None:
    case = ACCEPTANCE.CoordinatorV7AcceptanceTest()
    case.setUp()
    raw = RAW.SearchV2AssemblyTests()
    raw.setUp()
    try:
        case.install_legacy_selected_review_basis()
        case.run_action("intervene", {
            "kind": "open_round", "source": "patent", "search_goal": "novelty_search",
            "round_id": "round_001", "reason": "controlled EPO novelty coverage",
        })
        search = case.run_action("start", {
            "agent": "search", "round_id": "round_001",
            "executor": {"mode": "coordinator", "execution_id": "retrieval-search-001"},
        })["dispatch"]
        assert search["feature_result_file"]
        assert search["task_info_file"]
        assert search["semantic_handoff_file"]
        assert search["prior_art_cutoff_date"]
        task_key, attempt_id = search["task_key"], search["attempt_id"]
        attempt = case.read_state()["tasks"][task_key]["attempts"][0]
        plan = raw._plan()
        plan["task_id"] = ACCEPTANCE.PUBLICATION
        plan["search_queries"]["epo"][0]["term_groups"][0]["terms"] = ["acquiring"]
        plan["search_queries"]["epo"][0]["cql"] = "acquiring"
        plan["search_queries"]["epo"][1]["term_groups"][0]["terms"] = ["load"]
        plan["search_queries"]["epo"][1]["term_groups"][1]["terms"] = ["statistics"]
        plan["search_queries"]["epo"][1]["cql"] = "load AND statistics"
        plan["search_queries"]["epo"][2]["term_groups"][0]["terms"] = ["load"]
        plan["search_queries"]["epo"][2]["term_groups"][1]["terms"] = ["carbon"]
        plan["search_queries"]["epo"][2]["cql"] = "load AND carbon"
        plan_path = case.case / attempt["semantic_handoff_file"]
        plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        cql_by_id = {
            "q_machine": "acquiring",
            "q_native": "load AND statistics",
            "q_functional": "load AND carbon",
        }
        artifact_receipts = []
        for query_id, purpose, _cql, total, candidates, provider_calls in raw.raw_specs:
            relative = f"{attempt['attempt_dir']}/evidence/{query_id}.json"
            target = case.case / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            raw_result = raw._raw(query_id, cql_by_id[query_id], total, candidates, provider_calls)
            raw_result["request"]["cutoff"] = search["prior_art_cutoff_date"]
            raw_result["request"]["output_path"] = str(target)
            raw_bytes = (json.dumps(raw_result, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            target.write_bytes(raw_bytes)
            artifact_receipts.append({"path": relative, "sha256": hashlib.sha256(raw_bytes).hexdigest()})
        registered = case.run_action("intervene", {
            "kind": "record_retrieval_artifacts", "task_key": task_key, "attempt_id": attempt_id,
            "artifacts": artifact_receipts, "reason": "register exactly the controlled EPO raw responses before assembly",
        })
        assert registered["provider_calls_used"] == 3
        assert registered["completed_substantive_rounds"] == 1
        draft = case.case / attempt["attempt_dir"] / "result.preflight.json"
        assembled = subprocess.run([
            "python3", str(case.checkout / "scripts" / "assemble_search_v2_result.py"),
            "--mode", "draft", "--task", str(case.case), "--task-key", task_key,
            "--attempt-id", attempt_id, "--plan", str(plan_path), "--output", str(draft),
        ], capture_output=True, text=True, check=False)
        assert assembled.returncode == 0, assembled.stdout + assembled.stderr
        assert case.run_action("accept", {"task_key": task_key, "attempt_id": attempt_id})["status"] == "accepted"
        planned = case.run_action("intervene", {
            "kind": "plan_screen_batches", "round_id": "round_001",
            "reason": "selected Search has six unique source-bound candidates",
        })
        assert planned["batch_count"] == 1
        screen = case.run_action("start", {
            "agent": "screen", "round_id": "round_001",
            "task_key": planned["screen_task_keys"][0],
            "executor": {"mode": "coordinator", "execution_id": "retrieval-screen-001"},
        })["dispatch"]
        assert screen["candidate_count"] == 6
        assert screen["candidate_input_file"]
        candidate = json.loads(Path(screen["candidate_input_file"]).read_text(encoding="utf-8"))
        assert candidate["candidate_count"] == 6
        assert candidate["candidates"][0]["candidate_key"] == "CN100001A"
        screen_result = RAW.FIXTURES.valid_screen_result()
        screen_result.update({
            "task_id": ACCEPTANCE.PUBLICATION,
            "task_key": screen["task_key"], "attempt_id": screen["attempt_id"],
            "round_id": "round_001", "target_features": ["F1", "F2", "F3"],
            "re_search_suggestion": {
                "reason": "No additional query is needed after the accepted EPO tracks.",
                "keyword_adjustment": "Keep the accepted terms.",
                "proximity_adjustment": "Keep the accepted proximity window.",
                "goal_specific_adjustment": "Novelty coverage is complete.",
            },
            "unassessed": [],
        })
        screen_result["coverage_observations"]["covered_feature_ids"] = ["F1", "F2", "F3"]
        screen_result["high_relevance"] = [{
            "doc_id": "CN100001A", "doc_type": "patent", "title": "Candidate CN100001A",
            "relevance_score": 0.85, "matched_features": ["F1", "F2", "F3"],
            "unmatched_features": [], "matched_target_features": ["F1", "F2", "F3"],
            "technical_field_match": True, "technical_problem_match": True,
            "technical_solution_match": True, "target_feature_signal": True,
            "independent_evidence_eligible": True,
            "reason": "All three claim features appear in the accepted EPO candidate.",
        }]
        screen_result["not_relevant"] = [{"doc_id": key} for key in (
            "CN100002A", "CN100003A", "CN100004A", "CN100005A", "CN100006A",
        )]
        screen_result["new_candidate_doc_ids"] = [
            "CN100001A", "CN100002A", "CN100003A", "CN100004A", "CN100005A", "CN100006A",
        ]
        screen_result["need_fulltext"] = [{
            "doc_id": "CN100001A", "doc_type": "patent",
            "source_round_id": "round_001", "search_goal": "novelty_search",
            "d_result_file": attempt["output_file"],
        }]
        screen_attempt = case.read_state()["tasks"][screen["task_key"]]["attempts"][0]
        screen_draft = case.case / screen_attempt["attempt_dir"] / "result.preflight.json"
        screen_draft.write_text(json.dumps(screen_result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        published = subprocess.run([
            "python3", str(case.checkout / "scripts" / "prepare_agent_result.py"),
            "--task", str(case.case), "--task-key", screen["task_key"],
            "--attempt-id", screen["attempt_id"], "--publish",
        ], capture_output=True, text=True, check=False)
        assert published.returncode == 0, published.stdout + published.stderr
        assert case.run_action("accept", {"task_key": screen["task_key"], "attempt_id": screen["attempt_id"]})["status"] == "accepted"

        missing_round = case.run_action("register-material", {
            "source": "CN199999A", "source_kind": "reference", "source_type": "retrieval",
            "source_round_id": "round_missing", "purposes": ["novelty_search"],
        })["candidate_ids"][0]
        refused_round = case.run_action("start", {
            "agent": "fetch", "candidate_id": missing_round, "purpose": "novelty_search",
            "executor": {"mode": "coordinator", "execution_id": "missing-retrieval-round"},
        }, success=False)
        assert "real patent or paper round" in refused_round["error"]
        unrelated = case.run_action("register-material", {
            "source": "CN199998A", "source_kind": "reference", "source_type": "retrieval",
            "source_round_id": "round_001", "purposes": ["novelty_search"],
        })["candidate_ids"][0]
        refused_identity = case.run_action("start", {
            "agent": "fetch", "candidate_id": unrelated, "purpose": "novelty_search",
            "executor": {"mode": "coordinator", "execution_id": "missing-screen-identity"},
        }, success=False)
        assert "must match exactly one selected Screen/PScreen" in refused_identity["error"]

        registered = case.run_action("register-material", {
            "source": "CN100001A", "source_kind": "reference",
            "source_type": "retrieval", "source_round_id": "round_001",
            "purposes": ["novelty_search"], "requested_actions": ["fetch", "compare"],
            "required_by": "coordinator_judgment",
        })
        candidate_id = registered["candidate_ids"][0]
        fetched = case.run_action("start", {
            "agent": "fetch", "candidate_id": candidate_id, "purpose": "novelty_search",
            "executor": {"mode": "coordinator", "execution_id": "retrieval-fetch-001"},
        })["dispatch"]
        selected_source = [item for item in fetched["selected_inputs"] if item.get("kind") == "screen"]
        assert len(selected_source) == 1 and selected_source[0]["path"] == screen_attempt["output_file"]
        assert selected_source[0]["sha256"] == hashlib.sha256((case.case / screen_attempt["output_file"]).read_bytes()).hexdigest()
        assert fetched["source_result_file"] == screen_attempt["output_file"]
        fetch_attempt = case.read_state()["tasks"][fetched["task_key"]]["attempts"][0]
        raw_relative = f"{fetch_attempt['attempt_dir']}/source-publication.md"
        raw_bytes = (
            "# CN100001A controlled publication\n\n"
            "Publication date: 2021-06-15\n\n"
            "This source concerns a distinct technical problem and does not establish the case claim features.\n"
        ).encode("utf-8")
        (case.case / raw_relative).write_bytes(raw_bytes)
        (case.case / fetch_attempt["fulltext_output_file"]).write_bytes(raw_bytes)
        raw_sha = hashlib.sha256(raw_bytes).hexdigest()
        fetch_result = {
            "task_key": fetched["task_key"], "attempt_id": fetched["attempt_id"],
            "task_id": ACCEPTANCE.PUBLICATION, "mode": "candidate_document",
            "status": "success", "method": "existing_file",
            "file_path": fetch_attempt["fulltext_output_file"],
            "char_count": len(raw_bytes.decode("utf-8")),
            "attempts": [{"source": "existing_file", "status": "success", "raw_evidence_path": raw_relative, "raw_evidence_sha256": raw_sha}],
            "error_code": None, "error": None, "fetch_contract_version": 7,
            "source": fetch_attempt["source"], "purpose": "novelty_search",
            "doc_type": "patent", "doc_id": "CN100001A", "identity_kind": "publication_number",
            "identity_check": {"status": "verified", "observed_identity": {"kind": "publication_number", "value": "CN100001A"},
                               "evidence": {"path": raw_relative, "sha256": raw_sha, "locator": "publication heading"}},
            "publication_date_status": "verified", "publication_date": "20210615",
            "publication_date_evidence": {"path": raw_relative, "sha256": raw_sha, "locator": "Publication date line"},
            "fulltext_sha256": raw_sha,
        }
        (case.case / fetch_attempt["output_file"]).write_text(json.dumps(fetch_result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        assert case.run_action("accept", {"task_key": fetched["task_key"], "attempt_id": fetched["attempt_id"]})["status"] == "accepted"
        case.run_action("intervene", {
            "kind": "resolve_identity", "candidate_id": candidate_id,
            "reason": "the selected Fetch receipt confirms the retrieved publication and its date",
            "verification": {
                "status": "verified", "resolved_identity": {"kind": "publication_number", "value": "CN100001A"},
                "publication_date_status": "verified", "publication_date": "20210615",
                "evidence_path": fetch_attempt["output_file"],
                "evidence_sha256": hashlib.sha256((case.case / fetch_attempt["output_file"]).read_bytes()).hexdigest(),
                "source": "selected candidate-document Fetch receipt", "observed_at": "2026-09-23T00:00:00Z",
            },
        })

        compared = case.run_action("start", {
            "agent": "compare", "candidate_id": candidate_id,
            "executor": {"mode": "coordinator", "execution_id": "retrieval-compare-001"},
        })["dispatch"]
        compare_attempt = case.read_state()["tasks"][compared["task_key"]]["attempts"][0]
        donor = json.loads((case.case / "attempts/compare_CN115034454A/attempt_001/result.preflight.json").read_text(encoding="utf-8"))
        info = json.loads((case.case / "task_info.json").read_text(encoding="utf-8"))
        feature = json.loads((case.case / "attempts/feature/attempt_001/result.json").read_text(encoding="utf-8"))
        for row in donor["feature_matrix"]:
            row.update(match_status="missing", evidence_type="none", evidence_quote="", disclosure_location="",
                       evidence_ref_feature_id=None, reason="The controlled publication does not disclose this claim feature.")
        donor.update({
            "task_id": ACCEPTANCE.PUBLICATION, "task_key": compared["task_key"], "attempt_id": compared["attempt_id"],
            "task_info_file": "task_info.json", "task_info_sha256": hashlib.sha256((case.case / "task_info.json").read_bytes()).hexdigest(),
            "claims_sha256": hashlib.sha256(json.dumps(info["claims"], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest(),
            "feature_result_file": "attempts/feature/attempt_001/result.json",
            "feature_result_sha256": hashlib.sha256((case.case / "attempts/feature/attempt_001/result.json").read_bytes()).hexdigest(),
            "doc_id": "CN100001A", "a_result_file": compare_attempt["output_file"],
            "source_round_id": "round_001", "search_goal": "novelty_search", "d_result_file": None, "h_result_file": None,
            "doc_type": "patent", "external_doc_id": None,
            "source": fetch_result["source"], "purpose": "novelty_search",
            "selected_fulltext_file": fetch_attempt["fulltext_output_file"], "selected_fulltext_sha256": raw_sha,
            "feature_found": False, "quote_from_text": "This source concerns a distinct technical problem",
            "reasoning": "The selected fulltext does not establish the necessary claim features.",
            "matched_features": [], "equivalent_features": [], "partially_matched_features": [],
            "unmatched_features": [item["id"] for item in feature["atomic_features"]],
            "claim_results": [{"claim_number": item["claim_number"], "necessary_feature_ids": list(item["necessary_feature_ids"]),
                               "matched_feature_ids": [], "equivalent_feature_ids": [], "partially_matched_feature_ids": [],
                               "unmatched_feature_ids": list(item["necessary_feature_ids"])} for item in feature["claim_feature_sets"]],
            "distinguishing_features_if_d1": [], "novelty_destroyed": False, "inventive_step_concern": False,
            "inventive_step_reason": "No selected disclosure supports an inventive-step rejection.",
        })
        compare_draft = case.case / compare_attempt["attempt_dir"] / "result.preflight.json"
        compare_draft.write_text(json.dumps(donor, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        case.run_prepare_result(compared["task_key"], compared["attempt_id"], "publish")
        assert case.run_action("accept", {"task_key": compared["task_key"], "attempt_id": compared["attempt_id"]})["status"] == "accepted"
        closed = case.run_action("intervene", {
            "kind": "close_round", "round_id": "round_001",
            "reason": "all selected EPO Screen fulltext queues have selected Fetch and Compare results",
        })
        assert closed["status"] == "round_closed"
        case.publish_selected_judge()
        case.complete_selected_report()
        settlement = case.run_action("settle", {"full_completion": True})
        assert settlement["status"] == "full_complete", json.dumps(settlement, ensure_ascii=False, indent=2)
        if after_novelty_completion is not None:
            after_novelty_completion(case, compared, compare_attempt, raw)
            return
        case.run_action("record-intent", {
            "scope": "new_review", "instruction": "Recheck the material scope before delivering another report.",
        })
        stale_context = case.run_action("inspect")
        assert stale_context["evidence_conclusion_ready"] is False
        assert any(item.startswith("stale_report_context:") for item in stale_context["blockers"])
        assert case.run_action("settle", {"full_completion": True})["status"] == "phase_result"

        # A later, source-bound Screen assessment can expose a real feature
        # gap.  The gap route and the next Search round are registered through
        # the v7 CLI, not by hand-editing the round's frozen inputs.
        case.run_action("intervene", {
            "kind": "reopen_selection", "task_key": screen["task_key"],
            "reason": "the accepted search candidates need a narrower feature-gap assessment",
        })
        gap_screen = case.run_action("start", {
            "agent": "screen", "round_id": "round_001", "task_key": screen["task_key"],
            "executor": {"mode": "coordinator", "execution_id": "retrieval-screen-gap-002"},
        })["dispatch"]
        gap_attempt = case.read_state()["tasks"][gap_screen["task_key"]]["attempts"][-1]
        gap_result = json.loads(json.dumps(screen_result))
        gap_result["attempt_id"] = gap_screen["attempt_id"]
        gap_targets = list(gap_target_feature_ids) if gap_target_feature_ids is not None else ["F3"]
        known_features = list(screen_result["coverage_observations"]["covered_feature_ids"])
        assert gap_targets and len(gap_targets) == len(set(gap_targets))
        assert set(gap_targets) <= set(known_features)
        gap_matched_features = [feature_id for feature_id in known_features if feature_id not in set(gap_targets)]
        gap_result["high_relevance"][0]["matched_features"] = gap_matched_features
        gap_result["high_relevance"][0]["matched_target_features"] = gap_matched_features
        gap_result["high_relevance"][0]["unmatched_features"] = gap_targets
        gap_result["coverage_observations"]["covered_feature_ids"] = gap_matched_features
        gap_result["coverage_observations"]["gap_features_for_search"] = gap_targets
        gap_result["re_search_needed"] = True
        gap_result["novelty_stop_blocker"] = True
        gap_result["summary"] = "Further search is recommended for undisclosed features."
        (case.case / gap_attempt["attempt_dir"] / "result.preflight.json").write_text(
            json.dumps(gap_result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )
        case.run_prepare_result(gap_screen["task_key"], gap_screen["attempt_id"], "publish")
        assert case.run_action("accept", {"task_key": gap_screen["task_key"], "attempt_id": gap_screen["attempt_id"]})["status"] == "accepted"
        if before_gap_route is not None:
            before_gap_route(case, gap_attempt)
        route = case.run_action("intervene", {
            "kind": "register_gap_route", "gap_route_id": "route_001",
            "source_result_file": gap_attempt["output_file"],
            "target_feature_ids": gap_targets,
            "reason": "selected Screen records F3 as undisclosed by accepted EPO candidates",
        })
        assert route["target_feature_ids"] == gap_targets
        if after_gap_route is not None:
            after_gap_route(case, route, gap_attempt)
        case.run_action("intervene", {
            "kind": "open_round", "source": "patent", "search_goal": "gap_search",
            "round_id": "round_002", "gap_route_id": "route_001",
            "reason": "search the selected undisclosed F3 feature with existing comparisons excluded",
        })
        gap_search = case.run_action("start", {
            "agent": "search", "round_id": "round_002",
            "executor": {"mode": "coordinator", "execution_id": "retrieval-gap-search-002"},
        })["dispatch"]
        assert gap_search["retrieval_contract_version"] == 4
        assert gap_search["gap_route_id"] == "route_001"
        assert gap_search["target_features"] == gap_targets
        assert "CN100001A" in gap_search["base_docs"]
        assert "CN100001A" in gap_search["exclude_doc_ids"]
        assert str(case.case / compare_attempt["output_file"]) in gap_search["previous_a_result_files"]
        assert str(case.case / gap_attempt["output_file"]) in gap_search["previous_d_result_files"]
        gap_state = case.read_state()
        gap_errors: list[str] = []
        validator = RAW.FIXTURES.VALIDATOR
        validator.validate_gap_source_routes(
            case.state_path, gap_state, gap_state["search_gap_source_files"], False, gap_errors,
        )
        validator._m4_current_gap_pointer(case.case, gap_state, case.state_path, False, gap_errors)
        assert validator._hard_validation_errors(gap_errors) == [], gap_errors
        if after_gap_search is not None:
            after_gap_search(case, gap_search, gap_attempt, raw)
    finally:
        raw.tearDown()
        case.tearDown()


def test_v7_search_assembler_and_screen_batch_use_registered_raw_provider_receipts() -> None:
    _run_v7_retrieval_scenario()
