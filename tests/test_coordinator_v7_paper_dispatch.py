"""Exercise Paper/PScreen input binding through real v7 start and dispatch CLIs."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import unittest
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "paper_dispatch_acceptance_fixture", ROOT / "tests" / "test_coordinator_v7_acceptance.py"
)
assert SPEC and SPEC.loader
FIXTURE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(FIXTURE)
GAP_SPEC = importlib.util.spec_from_file_location(
    "paper_dispatch_gap_source", ROOT / "scripts" / "workflow_v7_gap.py"
)
assert GAP_SPEC and GAP_SPEC.loader
GAP = importlib.util.module_from_spec(GAP_SPEC)
GAP_SPEC.loader.exec_module(GAP)


class CoordinatorV7PaperDispatchTest(unittest.TestCase):
    def setUp(self) -> None:
        self.case = FIXTURE.CoordinatorV7AcceptanceTest()
        self.case.setUp()
        self.case.install_legacy_selected_review_basis()

    def tearDown(self) -> None:
        self.case.tearDown()

    def open_paper_round(self, round_id: str, goal: str, *, gap_route_id: str | None = None) -> dict[str, Any]:
        payload = {
            "kind": "open_round",
            "source": "paper",
            "search_goal": goal,
            "round_id": round_id,
            "reason": f"registered {goal} paper round",
        }
        if gap_route_id is not None:
            payload["gap_route_id"] = gap_route_id
        self.case.run_action("intervene", payload)
        return self.case.read_state()["paper_rounds"][round_id]

    def seed_selected_paper(self, round_id: str, goal: str, candidates: list[dict[str, Any]]) -> str:
        state = self.case.read_state()
        task_key = f"paper:{round_id}"
        attempt_id = "attempt_001"
        attempt_dir = f"attempts/{task_key.replace(':', '_')}/{attempt_id}"
        candidate_relative = f"{attempt_dir}/logs/enriched_candidates.json"
        candidate_bytes = (
            json.dumps({"round_id": round_id, "candidates": candidates}, ensure_ascii=False, sort_keys=True) + "\n"
        ).encode("utf-8")
        candidate_path = self.case.case / candidate_relative
        candidate_path.parent.mkdir(parents=True)
        candidate_path.write_bytes(candidate_bytes)
        output_relative = f"{attempt_dir}/result.json"
        result = {
            "task_id": state.get("task_id"),
            "task_key": task_key,
            "attempt_id": attempt_id,
            "round_id": round_id,
            "paper_search_goal": goal,
            "prior_art_cutoff_date": json.loads((self.case.case / "task_info.json").read_text(encoding="utf-8"))["prior_art_cutoff_date"],
            "status": "completed",
            "logs": {"enriched_candidates": candidate_relative},
            "evidence_manifest": [{
                "path": candidate_relative,
                "sha256": hashlib.sha256(candidate_bytes).hexdigest(),
            }],
        }
        result_bytes = (json.dumps(result, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        output_path = self.case.case / output_relative
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(result_bytes)
        attempt = {
            "attempt_id": attempt_id,
            "status": "completed",
            "contract_version": 6,
            "attempt_dir": attempt_dir,
            "output_file": output_relative,
            "result_sha256": hashlib.sha256(result_bytes).hexdigest(),
        }
        state["tasks"][task_key] = {
            "agent": "paper",
            "status": "completed",
            "selected_attempt": attempt_id,
            "round_id": round_id,
            "paper_search_goal": goal,
            "attempts": [attempt],
        }
        state["paper_rounds"][round_id]["status"] = "completed"
        self.case.write_state(state)
        return output_relative

    def seed_selected_gap_source(self) -> str:
        state = self.case.read_state()
        relative = "attempts/pscreen_legacy/attempt_001/result.json"
        result = {
            "task_key": "pscreen:legacy",
            "attempt_id": "attempt_001",
            "gap_features_for_search": ["F3"],
            "coverage_observations": {"gap_features_for_search": ["F3"]},
        }
        payload = (json.dumps(result, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        output = self.case.case / relative
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(payload)
        state["tasks"]["pscreen:legacy"] = {
            "agent": "pscreen", "status": "completed", "selected_attempt": "attempt_001",
            "round_id": "legacy", "attempts": [{
                "attempt_id": "attempt_001", "status": "completed", "contract_version": 6,
                "attempt_dir": "attempts/pscreen_legacy/attempt_001", "output_file": relative,
                "result_sha256": hashlib.sha256(payload).hexdigest(),
            }],
        }
        self.case.write_state(state)
        return relative

    @staticmethod
    def write_json(case: Path, relative: str, value: Any) -> tuple[Path, bytes]:
        path = case / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        data = (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
        path.write_bytes(data)
        return path, data

    def run_paper_then_pscreen(
        self, round_id: str, *, need_fulltext: list[dict[str, Any]],
        goal: str = "novelty_search", gap_route_id: str | None = None,
        residual_feature_ids: list[str] | None = None,
    ) -> str:
        residual_feature_ids = list(residual_feature_ids or [])
        self.open_paper_round(round_id, goal, gap_route_id=gap_route_id)
        paper_dispatch = self.case.run_action("start", {
            "agent": "paper", "round_id": round_id,
            "executor": {"mode": "coordinator"},
        })["dispatch"]
        state = self.case.read_state()
        paper_attempt = state["tasks"][paper_dispatch["task_key"]]["attempts"][0]
        attempt_dir = paper_attempt["attempt_dir"]
        candidate_relative = f"{attempt_dir}/logs/enriched_candidates.json"
        candidate, candidate_bytes = self.write_json(self.case.case, candidate_relative, {
            "round_id": round_id,
            "candidates": [{"paper_id": "AM-CLOSE", "doi": "10.1000/close", "title": "Controlled paper"}],
        })
        raw_relative = f"{attempt_dir}/logs/calls/call-001.json"
        request = {"query": "controlled fixture query", "size": 1}
        response = {"papers": [{"id": "AM-CLOSE", "doi": "10.1000/close", "title": "Controlled paper"}]}
        sha_json = lambda value: hashlib.sha256(
            json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        raw_record = {
            "schema_version": "paper-aminer-call-record-v1",
            "local_call_id": f"{round_id}-call-001", "native_call_id": f"{round_id}-receipt-001",
            "ordinal": 1, "tool": "mcp__aminer_mcp__search_papers", "api": "paper_qa_search",
            "request": request, "response": response,
            "request_sha256": sha_json(request), "response_sha256": sha_json(response), "status": "success",
        }
        raw_path, raw_bytes = self.write_json(self.case.case, raw_relative, raw_record)
        receipts_relative = f"{attempt_dir}/logs/capture_receipts.json"
        receipts_path, _receipts_bytes = self.write_json(self.case.case, receipts_relative, {
            "schema_version": "paper-aminer-receipt-manifest-v1",
            "task_key": paper_dispatch["task_key"], "attempt_id": paper_dispatch["attempt_id"],
            "receipts": [{
                "schema_version": "paper-aminer-call-receipt-v1",
                "task_key": paper_dispatch["task_key"], "attempt_id": paper_dispatch["attempt_id"],
                "ordinal": 1, "local_call_id": f"{round_id}-call-001",
                "tool": "mcp__aminer_mcp__search_papers", "api": "paper_qa_search", "status": "success",
                "raw_file": raw_relative, "raw_sha256": hashlib.sha256(raw_bytes).hexdigest(),
                "request_sha256": raw_record["request_sha256"], "response_sha256": raw_record["response_sha256"],
            }],
        })
        ledger_relative = f"{attempt_dir}/logs/call_ledger.json"
        summary_relative = f"{attempt_dir}/logs/call_ledger_summary.json"
        built = subprocess.run([
            "python3", str(ROOT / "scripts" / "build_paper_call_ledger.py"),
            "--workspace-root", str(self.case.case),
            "--attempt-dir", str(self.case.case / attempt_dir),
            "--task-key", paper_dispatch["task_key"], "--attempt-id", paper_dispatch["attempt_id"],
            "--receipts-file", str(receipts_path),
            "--ledger-file", str(self.case.case / ledger_relative),
            "--summary-file", str(self.case.case / summary_relative),
        ], capture_output=True, text=True, check=False)
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        summary = json.loads(built.stdout)
        # The builder has already written the immutable ledger and summary.
        summary_bytes = (self.case.case / summary_relative).read_bytes()
        task_info = self.case.case / "task_info.json"
        feature_path = self.case.case / "attempts/feature/attempt_001/result.json"
        paper_result = {
            "task_id": FIXTURE.PUBLICATION,
            "task_key": paper_dispatch["task_key"], "attempt_id": paper_dispatch["attempt_id"],
            "round_id": round_id, "paper_search_goal": goal, "status": "completed",
            "prior_art_cutoff_date": paper_dispatch["prior_art_cutoff_date"],
            "input_manifest": [
                {"path": "task_info.json", "sha256": hashlib.sha256(task_info.read_bytes()).hexdigest()},
                {"path": "attempts/feature/attempt_001/result.json", "sha256": hashlib.sha256(feature_path.read_bytes()).hexdigest()},
            ],
            "evidence_manifest": [
                {"path": receipts_relative, "sha256": hashlib.sha256(receipts_path.read_bytes()).hexdigest()},
                {"path": summary_relative, "sha256": hashlib.sha256(summary_bytes).hexdigest()},
                {"path": ledger_relative, "sha256": hashlib.sha256((self.case.case / ledger_relative).read_bytes()).hexdigest()},
                {"path": raw_relative, "sha256": hashlib.sha256(raw_bytes).hexdigest()},
                {"path": candidate_relative, "sha256": hashlib.sha256(candidate_bytes).hexdigest()},
            ],
            "query_plan": [{"query": "controlled fixture query", "purpose": goal}],
            "candidate_count": 1, "doi_present_count": 1, "doi_missing_count": 0,
            "logs": {**summary["logs"], "enriched_candidates": candidate_relative},
            "api_calls": summary["api_calls"], "call_ledger": summary["call_ledger"],
            "paper_call_ledger_version": 1, "paper_call_capture_version": 1,
            "capture_manifest": {"result_file": summary_relative, "sha256": hashlib.sha256(summary_bytes).hexdigest()},
        }
        self.write_json(self.case.case, paper_attempt["output_file"], paper_result)
        registered = self.case.run_action("intervene", {
            "kind": "record_paper_artifacts", "task_key": paper_dispatch["task_key"],
            "attempt_id": paper_dispatch["attempt_id"],
            "reason": "register the exact captured Paper evidence declared by its result",
        })
        self.assertEqual(registered["status"], "recorded")
        repeated = self.case.run_action("intervene", {
            "kind": "record_paper_artifacts", "task_key": paper_dispatch["task_key"],
            "attempt_id": paper_dispatch["attempt_id"],
            "reason": "repeat the same exact captured Paper evidence registration",
        })
        self.assertEqual(repeated["status"], "already_registered")
        self.assertEqual(repeated["provider_calls_used"], registered["provider_calls_used"])
        accepted_paper = self.case.run_action("accept", {
            "task_key": paper_dispatch["task_key"], "attempt_id": paper_dispatch["attempt_id"],
        })
        self.assertEqual(accepted_paper["status"], "accepted")

        pscreen_dispatch = self.case.run_action("start", {
            "agent": "pscreen", "round_id": round_id,
            "executor": {"mode": "coordinator"},
        })["dispatch"]
        pscreen_attempt = self.case.read_state()["tasks"][pscreen_dispatch["task_key"]]["attempts"][-1]
        selected_files = pscreen_attempt["selected_inputs"]
        candidates_binding = next(item for item in selected_files if item.get("kind") == "paper_candidates")
        pscreen_result = {
            "task_id": FIXTURE.PUBLICATION,
            "task_key": pscreen_dispatch["task_key"], "attempt_id": pscreen_dispatch["attempt_id"],
            "round_id": round_id, "paper_search_goal": goal,
            "prior_art_cutoff_date": pscreen_dispatch["prior_art_cutoff_date"],
            "input_manifest": [{"path": item["path"], "sha256": item["sha256"]} for item in selected_files],
            "evidence_manifest": [{
                "path": candidates_binding["path"],
                "sha256": candidates_binding["sha256"],
            }],
            "high_relevance": [], "low_relevance": [], "not_relevant": [],
            "need_fulltext": need_fulltext, "optional_fulltext": [],
            "is_valid_round": True, "has_actionable_candidates": bool(need_fulltext),
            "coverage_complete": not residual_feature_ids, "re_search_needed": bool(residual_feature_ids),
            "coverage_observations": {
                "gap_features_for_search": [], "unsearched_essential_feature_ids": residual_feature_ids,
                "ungrounded_covered_feature_ids": [], "narrowing_terms_required_by_all_accepted_queries": [],
            },
            "summary": "Controlled Paper screening result with explicit residual features." if residual_feature_ids else "Controlled Paper screening result with complete feature coverage.",
        }
        self.write_json(self.case.case, pscreen_attempt["output_file"], pscreen_result)
        accepted_pscreen = self.case.run_action("accept", {
            "task_key": pscreen_dispatch["task_key"], "attempt_id": pscreen_dispatch["attempt_id"],
        })
        self.assertEqual(accepted_pscreen["status"], "accepted")
        return round_id

    def test_novelty_paper_start_registers_attempt_local_capture_io(self) -> None:
        self.open_paper_round("paper_round_001", "novelty_search")
        started = self.case.run_action("start", {
            "agent": "paper",
            "round_id": "paper_round_001",
            "executor": {"mode": "coordinator"},
        })
        dispatch = started["dispatch"]
        role_io = dispatch["role_io"]
        self.assertEqual(role_io["paper_search_goal"], "novelty_search")
        self.assertEqual(role_io["known_paper_ids"], [])
        self.assertEqual(role_io["known_dois"], [])
        self.assertEqual(role_io["paper_call_ledger_version"], 1)
        self.assertEqual(role_io["paper_call_capture_version"], 1)
        self.assertEqual(role_io["log_dir"], "attempts/paper_paper_round_001/attempt_001/logs")
        self.assertTrue(Path(dispatch["log_dir"]).is_absolute())
        self.assertEqual(dispatch["prior_art_cutoff_date"], role_io["prior_art_cutoff_date"])

        state = self.case.read_state()
        task = state["tasks"]["paper:paper_round_001"]
        attempt = task["attempts"][0]
        self.assertEqual(attempt["paper_call_ledger_version"], 1)
        self.assertEqual(attempt["paper_call_capture_version"], 1)
        self.assertEqual(attempt["log_dir"], role_io["log_dir"])
        self.assertEqual(task["paper_search_goal"], "novelty_search")

    def test_second_paper_round_carries_selected_h_gap_scope_and_compare_feedback(self) -> None:
        self.case.run_action("intervene", {
            "kind": "adjust_default", "field": "source_order", "value": ["paper", "patent", "web"],
            "reason": "controlled fixture routes the paper source first for this gap dispatch case",
        })
        self.open_paper_round("paper_round_001", "novelty_search")
        previous_h = self.seed_selected_paper("paper_round_001", "novelty_search", [
            {"paper_id": "AM-001", "doi": "10.1000/previous"},
        ])
        compare_key = "compare_candidate_prior"
        compare_attempt_id = "attempt_001"
        compare_output = f"attempts/{compare_key.replace(':', '_')}/{compare_attempt_id}/result.json"
        compare_payload = {"task_key": compare_key, "attempt_id": compare_attempt_id, "status": "completed"}
        compare_bytes = (json.dumps(compare_payload, sort_keys=True) + "\n").encode("utf-8")
        compare_path = self.case.case / compare_output
        compare_path.parent.mkdir(parents=True, exist_ok=True)
        compare_path.write_bytes(compare_bytes)
        state = self.case.read_state()
        state["tasks"][compare_key] = {
            "agent": "compare", "status": "completed", "selected_attempt": compare_attempt_id,
            "attempts": [{
                "attempt_id": compare_attempt_id, "status": "completed", "contract_version": 6,
                "attempt_dir": str(Path(compare_output).parent), "output_file": compare_output,
                "result_sha256": hashlib.sha256(compare_bytes).hexdigest(),
            }],
        }
        self.case.write_state(state)
        gap_source = self.seed_selected_gap_source()
        self.case.run_action("intervene", {
            "kind": "register_gap_route", "gap_route_id": "paper_gap_route_001",
            "source_result_file": gap_source, "target_feature_ids": ["F3"],
            "reason": "the controlled selected PScreen source reports F3 as a coverage gap",
        })
        self.open_paper_round("paper_round_002", "gap_search", gap_route_id="paper_gap_route_001")

        started = self.case.run_action("start", {
            "agent": "paper",
            "round_id": "paper_round_002",
            "executor": {"mode": "coordinator"},
        })
        dispatch = started["dispatch"]
        role_io = dispatch["role_io"]
        self.assertEqual(role_io["paper_search_goal"], "gap_search")
        self.assertEqual(role_io["previous_h_result_file"], previous_h)
        self.assertEqual(dispatch["previous_h_result_file"], str(self.case.case / previous_h))
        self.assertEqual(role_io["known_paper_ids"], ["AM-001"])
        self.assertEqual(role_io["known_dois"], ["10.1000/previous"])
        self.assertEqual(role_io["target_features"], ["F3"])
        self.assertEqual(role_io["base_docs"], self.case.read_state()["paper_rounds"]["paper_round_002"]["base_docs"])
        self.assertEqual(role_io["previous_a_result_files"], [compare_output])
        self.assertEqual(dispatch["previous_a_result_files"], [str(self.case.case / compare_output)])
        self.assertEqual(role_io["previous_a_confirmation"], {"status": "confirmed", "result_files": [compare_output]})
        self.assertIn(previous_h, role_io["input_files"])
        self.assertIn(compare_output, role_io["input_files"])

        state = self.case.read_state()
        attempt = state["tasks"]["paper:paper_round_002"]["attempts"][0]
        round_state = state["paper_rounds"]["paper_round_002"]
        self.assertEqual(attempt["previous_h_result_file"], previous_h)
        self.assertEqual(attempt["target_features"], round_state["target_features"])
        self.assertEqual(attempt["base_docs"], round_state["base_docs"])
        self.assertEqual(attempt["previous_a_result_files"], round_state["previous_a_result_files"])

    def test_pscreen_binds_g_and_known_dois_to_its_round_paper_not_global_paper(self) -> None:
        self.open_paper_round("paper_round_001", "novelty_search")
        self.seed_selected_paper("paper_round_001", "novelty_search", [
            {"paper_id": "AM-OLD", "doi": "10.1000/older"},
        ])
        self.open_paper_round("paper_round_002", "novelty_search")
        current_h = self.seed_selected_paper("paper_round_002", "novelty_search", [
            {"paper_id": "AM-CURRENT", "doi": "10.1000/current"},
        ])

        started = self.case.run_action("start", {
            "agent": "pscreen",
            "round_id": "paper_round_002",
            "executor": {"mode": "coordinator"},
        })
        dispatch = started["dispatch"]
        role_io = dispatch["role_io"]
        self.assertEqual(role_io["g_result_file"], current_h)
        self.assertEqual(role_io["paper_result_file"], current_h)
        self.assertEqual(dispatch["g_result_file"], str(self.case.case / current_h))
        self.assertEqual(role_io["known_dois"], ["10.1000/current"])
        current_paper_bindings = [
            item for item in role_io["selected_inputs"]
            if item.get("kind") == "paper"
        ]
        self.assertEqual(len(current_paper_bindings), 1)
        self.assertEqual(current_paper_bindings[0]["task_key"], "paper:paper_round_002")
        self.assertEqual(current_paper_bindings[0]["path"], current_h)
        self.assertNotIn("10.1000/older", role_io["known_dois"])

        state = self.case.read_state()
        task = state["tasks"]["pscreen:paper_round_002"]
        attempt = task["attempts"][0]
        self.assertEqual(attempt["g_result_file"], current_h)
        self.assertEqual(attempt["known_dois"], ["10.1000/current"])
        self.assertEqual(task["paper_task_key"], "paper:paper_round_002")

    def test_paper_round_closes_after_selected_paper_and_pscreen_accept(self) -> None:
        round_id = "paper_round_close_001"
        self.run_paper_then_pscreen(round_id, need_fulltext=[])

        closed = self.case.run_action("intervene", {
            "kind": "close_paper_round", "round_id": round_id,
            "reason": "the selected Paper result and accepted PScreen have complete coverage and no required fulltext queue",
        })
        self.assertEqual(closed["status"], "round_closed")
        state = self.case.read_state()
        self.assertEqual(state["paper_rounds"][round_id]["status"], "completed")
        self.assertEqual(state["paper_search_loops"]["novelty_search"]["status"], "completed")
        self.assertEqual(state["paper_search_loops"]["novelty_search"]["round_id"], round_id)
        self.assertEqual(state["paper_search_loops"]["novelty_search"]["termination_reason"], "coverage_confirmed")

    def test_paper_round_cannot_close_with_unselected_required_fulltext(self) -> None:
        round_id = "paper_round_blocked_001"
        self.run_paper_then_pscreen(round_id, need_fulltext=[{
            "doc_id": "NPL:AM-MISSING", "external_doc_id": "AM-MISSING",
        }])

        refused = self.case.run_action("intervene", {
            "kind": "close_paper_round", "round_id": round_id,
            "reason": "verify the required PScreen fulltext queue blocks premature closure",
        }, success=False)
        self.assertIn("needs exactly one registered document", refused["error"])
        state = self.case.read_state()
        self.assertEqual(state["paper_rounds"][round_id]["status"], "registered")
        self.assertEqual(state["paper_search_loops"]["novelty_search"]["status"], "not_started")

    def test_paper_round_closes_after_required_retrieval_candidate_fetch_and_compare(self) -> None:
        round_id = "paper_round_candidate_close_001"
        doi = "10.1000/close"
        p_screen_item = {
            "doc_id": "NPL:AM-CLOSE", "external_doc_id": "AM-CLOSE", "doi": doi,
        }
        self.run_paper_then_pscreen(round_id, need_fulltext=[p_screen_item])

        registered = self.case.run_action("register-material", {
            "source": doi, "source_kind": "reference", "source_type": "retrieval",
            "source_round_id": round_id, "purposes": ["novelty_search"],
            "requested_actions": ["fetch", "compare"], "required_by": "coordinator_judgment",
        })
        candidate_id = registered["candidate_ids"][0]
        fetch_dispatch = self.case.run_action("start", {
            "agent": "fetch", "candidate_id": candidate_id, "purpose": "novelty_search",
            "executor": {"mode": "coordinator", "execution_id": "paper-close-fetch"},
        })["dispatch"]
        fetch_attempt = self.case.read_state()["tasks"][fetch_dispatch["task_key"]]["attempts"][0]
        selected_pscreen = [
            item for item in fetch_attempt["selected_inputs"]
            if item.get("kind") == "pscreen" and item.get("task_key") == f"pscreen:{round_id}"
        ]
        self.assertEqual(len(selected_pscreen), 1)
        self.assertEqual(fetch_attempt["doc_id"], doi)
        self.assertNotEqual(fetch_attempt["doc_id"], p_screen_item["doc_id"])
        donor_compare_path = self.case.case / "attempts/compare_CN115034454A/attempt_001/result.preflight.json"
        donor_compare = json.loads(donor_compare_path.read_text(encoding="utf-8"))
        evidence_quotes = [
            donor_compare.get("quote_from_text", ""),
            *[
                item.get("evidence_quote", "")
                for item in donor_compare.get("feature_matrix", [])
                if isinstance(item, dict)
            ],
        ]
        fulltext = (
            "# Controlled local paper fixture\n\n"
            "Title: Controlled energy accounting study\n"
            f"DOI: {doi}\nPublication date: 2021-06-15\n\n"
            + "\n\n".join(dict.fromkeys(value for value in evidence_quotes if value))
            + "\n"
        ).encode("utf-8")
        fulltext_rel = fetch_attempt["fulltext_output_file"]
        fulltext_path = self.case.case / fulltext_rel
        fulltext_path.parent.mkdir(parents=True, exist_ok=True)
        fulltext_path.write_bytes(fulltext)
        raw_rel = f"{fetch_attempt['attempt_dir']}/raw-paper.txt"
        raw_path = self.case.case / raw_rel
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        raw_path.write_bytes(fulltext)
        fulltext_sha = hashlib.sha256(fulltext).hexdigest()
        raw_sha = fulltext_sha
        fetch_result = {
            "task_id": FIXTURE.PUBLICATION,
            "task_key": fetch_dispatch["task_key"], "attempt_id": fetch_dispatch["attempt_id"],
            "mode": "candidate_document", "status": "success", "method": "existing_file",
            "file_path": fulltext_rel, "char_count": len(fulltext.decode("utf-8")),
            "attempts": [{
                "source": "existing_file", "status": "success",
                "raw_evidence_path": raw_rel, "raw_evidence_sha256": raw_sha,
            }],
            "error_code": None, "error": None, "fetch_contract_version": 7,
            "source": fetch_attempt["source"], "purpose": "novelty_search",
            "doc_type": "paper", "doc_id": doi, "identity_kind": "doi",
            "identity_check": {
                "status": "verified", "observed_identity": {"kind": "doi", "value": doi},
                "evidence": {"path": raw_rel, "sha256": raw_sha, "locator": "DOI header"},
            },
            "publication_date_status": "verified", "publication_date": "2021-06-15",
            "publication_date_evidence": {"path": raw_rel, "sha256": raw_sha, "locator": "Publication date line"},
            "fulltext_sha256": fulltext_sha,
        }
        output_path = self.case.case / fetch_attempt["output_file"]
        output_path.write_text(json.dumps(fetch_result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.case.run_action("accept", {
            "task_key": fetch_dispatch["task_key"], "attempt_id": fetch_dispatch["attempt_id"],
        })
        self.case.run_action("intervene", {
            "kind": "resolve_identity", "candidate_id": candidate_id,
            "reason": "the controlled Fetch receipt verifies the registered DOI identity and date",
            "verification": {
                "status": "verified", "resolved_identity": {"kind": "doi", "value": doi},
                "publication_date_status": "verified", "publication_date": "2021-06-15",
                "evidence_path": fetch_attempt["output_file"],
                "evidence_sha256": hashlib.sha256(output_path.read_bytes()).hexdigest(),
                "source": "controlled selected candidate-document Fetch receipt",
                "observed_at": "2026-09-23T00:00:00Z",
            },
        })

        compare_dispatch = self.case.run_action("start", {
            "agent": "compare", "candidate_id": candidate_id,
            "fetch_task_key": fetch_dispatch["task_key"],
            "executor": {"mode": "coordinator", "execution_id": "paper-close-compare"},
        })["dispatch"]
        compare_attempt = self.case.read_state()["tasks"][compare_dispatch["task_key"]]["attempts"][0]
        donor_compare.update({
            "task_id": FIXTURE.PUBLICATION,
            "task_key": compare_dispatch["task_key"], "attempt_id": compare_dispatch["attempt_id"],
            "task_info_file": "task_info.json",
            "task_info_sha256": hashlib.sha256((self.case.case / "task_info.json").read_bytes()).hexdigest(),
            "a_result_file": compare_attempt["output_file"],
            "source_round_id": round_id, "search_goal": "novelty_search",
            "d_result_file": None, "h_result_file": None,
            "doc_type": "paper", "external_doc_id": None,
            "doc_id": doi, "selected_fulltext_file": fulltext_rel,
            "selected_fulltext_sha256": fulltext_sha,
            "source": fetch_result["source"], "purpose": "novelty_search",
        })
        task_info = json.loads((self.case.case / "task_info.json").read_text(encoding="utf-8"))
        donor_compare["claims_sha256"] = hashlib.sha256(
            json.dumps(task_info["claims"], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        feature_file = "attempts/feature/attempt_001/result.json"
        donor_compare["feature_result_file"] = feature_file
        donor_compare["feature_result_sha256"] = hashlib.sha256((self.case.case / feature_file).read_bytes()).hexdigest()
        compare_draft = self.case.case / compare_dispatch["draft_file"]
        compare_draft.write_text(json.dumps(donor_compare, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.case.run_prepare_result(compare_dispatch["task_key"], compare_dispatch["attempt_id"], "publish")
        accepted_compare = self.case.run_action("accept", {
            "task_key": compare_dispatch["task_key"], "attempt_id": compare_dispatch["attempt_id"],
        })
        self.assertEqual(accepted_compare["status"], "accepted")

        closed = self.case.run_action("intervene", {
            "kind": "close_paper_round", "round_id": round_id,
            "reason": "the DOI named by the required PScreen item has a source-bound selected v7 Fetch and Compare",
        })
        self.assertEqual(closed["status"], "round_closed")
        self.assertEqual(closed["reviewed_fulltext_doc_ids"], [p_screen_item["doc_id"]])
        state = self.case.read_state()
        self.assertEqual(state["paper_rounds"][round_id]["status"], "completed")
        self.assertEqual(state["paper_search_loops"]["novelty_search"]["round_id"], round_id)
        self.assertEqual(state["coordination"]["obligations"][f"obl_{candidate_id}_fetch"]["status"], "fulfilled")
        self.assertEqual(state["coordination"]["obligations"][f"obl_{candidate_id}_compare"]["status"], "fulfilled")
        selected_comparisons = GAP._selected_comparisons(self.case.case, state, round_id)
        self.assertEqual(len(selected_comparisons), 1)
        selected_task, selected_attempt, selected_output, covered_feature_ids = selected_comparisons[0]
        self.assertNotIn("candidate_id", state["tasks"][compare_dispatch["task_key"]])
        self.assertEqual(selected_task["candidate_id"], candidate_id)
        self.assertEqual(selected_attempt["candidate_id"], candidate_id)
        self.assertEqual(selected_task["source_fetch_task_key"], fetch_dispatch["task_key"])
        selected_fetch_attempt = state["tasks"][fetch_dispatch["task_key"]]["attempts"][0]
        self.assertEqual(selected_output["evidence"], {
            "fetch": {
                "task_key": fetch_dispatch["task_key"], "attempt_id": fetch_dispatch["attempt_id"],
                "result_file": selected_fetch_attempt["output_file"],
                "result_sha256": selected_fetch_attempt["result_sha256"],
            },
            "compare": {
                "task_key": compare_dispatch["task_key"], "attempt_id": compare_dispatch["attempt_id"],
                "result_file": selected_attempt["output_file"],
                "result_sha256": selected_attempt["result_sha256"],
            },
        })
        expected_covered = {
            row["feature_id"] for row in donor_compare["feature_matrix"]
            if row.get("match_status") in {"full", "equivalent"}
        }
        self.assertEqual(covered_feature_ids, expected_covered)


if __name__ == "__main__":
    unittest.main()
