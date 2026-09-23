"""Gap-route source progression, failure, policy resume, and stale-proof checks."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ACCEPTANCE = _load("gap_lifecycle_acceptance", ROOT / "tests/test_coordinator_v7_acceptance.py")
PAPER = _load("gap_lifecycle_paper", ROOT / "tests/test_coordinator_v7_paper_dispatch.py")
GAP = _load("gap_lifecycle_helper", ROOT / "scripts/workflow_v7_gap.py")
CONTRACT = _load("gap_lifecycle_validator", ROOT / "scripts/validate_workflow_contract.py")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_json(path: Path, value: Any) -> tuple[str, str]:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    path.write_bytes(raw)
    return raw.decode("utf-8"), _sha(raw)


class CoordinatorV7GapLifecycleTest(unittest.TestCase):
    def setUp(self) -> None:
        self.case = ACCEPTANCE.CoordinatorV7AcceptanceTest()
        self.case.setUp()
        self.addCleanup(self.case.tearDown)
        self.case.install_legacy_selected_review_basis()

    def _seed_selected_gap_origin(self) -> str:
        state = self.case.read_state()
        task_key, attempt_id = "pscreen:gap_origin", "attempt_001"
        result_file = f"attempts/{task_key.replace(':', '_')}/{attempt_id}/result.json"
        _text, digest = _write_json(self.case.case / result_file, {
            "task_id": ACCEPTANCE.PUBLICATION,
            "task_key": task_key,
            "attempt_id": attempt_id,
            "round_id": "paper_origin_001",
            "paper_search_goal": "gap_search",
            "status": "completed",
            "coverage_gap_exists": True,
            "gap_features_for_search": ["F3"],
            "coverage_observations": {"gap_features_for_search": ["F3"]},
        })
        state["tasks"][task_key] = {
            "agent": "pscreen", "status": "completed", "selected_attempt": attempt_id,
            "round_id": "paper_origin_001", "attempts": [{
                "attempt_id": attempt_id, "status": "completed", "contract_version": 6,
                "attempt_dir": str(Path(result_file).parent), "output_file": result_file,
                "result_sha256": digest,
            }],
        }
        self.case.write_state(state)
        return result_file

    def _register_gap_route(self, *, order: list[str] | None = None, confidence: str = "high") -> str:
        if order is not None:
            self.case.run_action("intervene", {
                "kind": "adjust_default", "field": "source_order", "value": order,
                "reason": "freeze source order for this controlled gap lifecycle case",
            })
        source_file = self._seed_selected_gap_origin()
        registered = self.case.run_action("intervene", {
            "kind": "register_gap_route", "gap_route_id": "route_lifecycle_001",
            "source_result_file": source_file, "target_feature_ids": ["F3"],
            "confidence": confidence, "reason_codes": ["device_structure_or_relationship"],
            "reason": "the selected PScreen result records unresolved F3",
        })
        self.assertEqual(registered["status"], "gap_route_registered")
        return "route_lifecycle_001"

    def test_paper_residual_closes_source_and_resumes_patent_after_stop_is_lifted(self) -> None:
        route_id = self._register_gap_route(order=["paper", "patent", "web"])
        paper = PAPER.CoordinatorV7PaperDispatchTest("test_paper_round_closes_after_selected_paper_and_pscreen_accept")
        paper.case = self.case
        paper.run_paper_then_pscreen(
            "paper_gap_001", need_fulltext=[], goal="gap_search", gap_route_id=route_id,
            residual_feature_ids=["F3"],
        )
        self.case.run_action("record-intent", {
            "instruction": "Pause further provider retrieval until resumed",
            "scope": "new_review", "hard_policy": {"stop": True},
        })

        closed = self.case.run_action("intervene", {
            "kind": "close_paper_round", "round_id": "paper_gap_001",
            "reason": "Paper completed its queries but PScreen retains exact F3 residual",
        })
        self.assertEqual(closed["status"], "round_closed")
        state = self.case.read_state()
        route = state["gap_source_routes"][route_id]
        self.assertEqual(route["remaining_feature_ids"], ["F3"])
        self.assertEqual(route["source_progress"], {"paper": "completed", "patent": "blocked", "web": "not_started"})
        self.assertEqual(route["policy_block"]["source"], "patent")
        self.assertEqual(state["paper_search_loops"]["gap_search"]["termination_reason"], "stagnation_with_incomplete_coverage")
        self.assertFalse(state["paper_search_loops"]["gap_search"]["coverage_complete"])
        self.assertTrue(state["coverage_gap_exists"])
        self.assertTrue(state["search_work_pending"])

        self.case.run_action("record-intent", {
            "instruction": "Resume the remaining patent source",
            "scope": "new_review", "hard_policy": {"stop": False},
        })
        opened = self.case.run_action("intervene", {
            "kind": "open_round", "source": "patent", "search_goal": "gap_search",
            "round_id": "patent_gap_001", "gap_route_id": route_id,
            "reason": "resume the next allowed source after removing the stop",
        })
        self.assertEqual(opened["status"], "round_opened")
        dispatch = self.case.run_action("start", {
            "agent": "search", "round_id": "patent_gap_001",
            "executor": {"mode": "coordinator", "execution_id": "gap-lifecycle-resume"},
        })["dispatch"]
        self.assertEqual(dispatch["role_io"]["retrieval_target_feature_ids"], ["F3"])
        self.assertEqual(self.case.read_state()["gap_source_routes"][route_id]["source_progress"]["patent"], "running")

    def test_web_first_gap_route_dispatches_only_its_frozen_source(self) -> None:
        route_id = self._register_gap_route(order=["web", "patent", "paper"])
        opened = self.case.run_action("intervene", {
            "kind": "open_web_round", "source": "web", "search_goal": "gap_search",
            "round_id": "web_round_001", "gap_route_id": route_id,
            "reason": "the frozen source order authorizes Web first",
        })
        self.assertEqual(opened["status"], "web_round_opened")
        dispatch = self.case.run_action("start", {
            "agent": "search", "round_id": "web_round_001",
            "executor": {"mode": "coordinator", "execution_id": "gap-lifecycle-web-first"},
        })["dispatch"]
        self.assertEqual(dispatch["role_io"]["source_order"], ["web", "patent", "paper"])
        self.assertEqual(dispatch["role_io"]["retrieval_target_feature_ids"], ["F3"])
        self.assertEqual(self.case.read_state()["gap_source_routes"][route_id]["source_progress"], {
            "patent": "not_started", "paper": "not_started", "web": "running",
        })

    def test_official_final_failure_exhausts_sources_without_leaving_pending_loop(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gap-final-failure-") as temporary:
            root = Path(temporary)
            state, state_path = self._minimal_gap_state(root, ["web", "patent", "paper"], {
                "web": "completed", "patent": "failed", "paper": "failed",
            }, source="paper", round_id="paper_last_001", terminal_status="failed")
            state["paper_search_loops"]["gap_search"] = {
                "status": "running", "round_id": "paper_last_001",
            }
            receipt = self._failure_receipt(root, state, "paper", "paper_last_001", "failed")
            transition = GAP.prepare_source_transition(
                state_path, state, "route_lifecycle_001", "paper", "paper_last_001", "failed",
                "the final allowed source returned a typed failure", terminal_receipt=receipt,
            )
            self.assertEqual(transition["outcome"], "exhausted_with_gap")
            self.assertEqual(transition["route"]["status"], "completed")
            self.assertEqual(transition["route"]["completion_reason"], "all_sources_terminated")
            self.assertEqual(transition["route"]["remaining_feature_ids"], ["F3"])
            self.assertTrue(transition["coverage_gap_exists"])
            self.assertFalse(transition["search_work_pending"])

    def test_stop_and_unresolved_budget_block_next_source_and_allow_resume(self) -> None:
        for hard, message in (
            ({"stop": True}, "user hard stop"),
            ({"stop": False, "provider_call_budget": 2}, "provider-call budget"),
        ):
            with self.subTest(hard=hard), tempfile.TemporaryDirectory(prefix="gap-policy-block-") as temporary:
                root = Path(temporary)
                state, state_path = self._minimal_gap_state(root, ["paper", "patent", "web"], {
                    "paper": "failed", "patent": "not_started", "web": "not_started",
                }, source="paper", round_id="paper_failed_001", terminal_status="failed")
                state["coordination"]["policy"]["hard"] = hard
                if "provider_call_budget" in hard:
                    state["provider_calls_used"] = 1
                    state["tasks"]["unused_provider_call"] = {
                        "agent": "search", "status": "failed", "selected_attempt": None,
                        "attempts": [{"status": "failed", "provider_calls_unresolved": 1}],
                    }
                receipt = self._failure_receipt(root, state, "paper", "paper_failed_001", "failed")
                transition = GAP.prepare_source_transition(
                    state_path, state, "route_lifecycle_001", "paper", "paper_failed_001", "failed",
                    "the source failure is official and the remaining source is policy-blocked",
                    terminal_receipt=receipt,
                )
                self.assertEqual(transition["outcome"], "policy_blocked")
                self.assertEqual(transition["route"]["policy_block"]["source"], "patent")
                self.assertIn(message, transition["route"]["policy_block"]["reason"])
                self.assertTrue(transition["search_work_pending"])
                state["coordination"]["policy"]["hard"] = {"stop": False, "provider_call_budget": 8}
                self.assertIsNone(GAP._next_source_block(state, "patent"))

    def test_required_candidate_queue_and_stale_selected_witness_refuse_transition(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gap-negative-") as temporary:
            root = Path(temporary)
            state, state_path = self._minimal_gap_state(root, ["paper", "patent", "web"], {
                "paper": "running", "patent": "not_started", "web": "not_started",
            }, source="paper", round_id="paper_queue_001", terminal_status="running")
            state["coordination"]["candidates"]["cand_pending"] = {"source_round_id": "paper_queue_001"}
            state["coordination"]["obligations"]["obl_pending_fetch"] = {
                "candidate_id": "cand_pending", "action": "fetch", "status": "required",
            }
            with self.assertRaisesRegex(ValueError, "required Fetch/Compare obligations"):
                GAP.prepare_source_transition(
                    state_path, state, "route_lifecycle_001", "paper", "paper_queue_001", "completed",
                    "cannot close with outstanding required fulltext work",
                )

        with tempfile.TemporaryDirectory(prefix="gap-stale-witness-") as temporary:
            root = Path(temporary)
            state, state_path = self._minimal_gap_state(root, ["web", "paper", "patent"], {
                "web": "completed", "paper": "running", "patent": "not_started",
            }, source="paper", round_id="paper_witness_001", terminal_status="running")
            web_round = "web_previous_001"
            task_key, attempt_id = "search:web_previous_001", "attempt_001"
            result_file = f"attempts/search_web_previous_001/{attempt_id}/result.json"
            result = {"task_key": task_key, "attempt_id": attempt_id, "round_id": web_round,
                      "status": "completed", "provider_status": "success", "outcome": "accepted"}
            _text, digest = _write_json(root / result_file, result)
            state["web_search_rounds"][web_round] = {
                "gap_route_id": "route_lifecycle_001", "search_goal": "gap_search",
                "status": "completed", "web_search_task_key": task_key,
            }
            state["tasks"][task_key] = {
                "agent": "search", "status": "completed", "selected_attempt": attempt_id,
                "round_id": web_round, "attempts": [{
                    "attempt_id": attempt_id, "status": "completed", "contract_version": 6,
                    "output_file": result_file, "result_sha256": digest,
                }],
            }
            state["gap_source_routes"]["route_lifecycle_001"]["coverage_witnesses"] = [{
                "source": "web", "round_id": web_round, "covered_feature_ids": [],
                "selected_evidence": [{"task_key": task_key, "attempt_id": attempt_id,
                                       "result_file": result_file, "result_sha256": digest}],
            }]
            # Preserve the registered digest while changing the selected bytes.
            (root / result_file).write_text(json.dumps({**result, "outcome": "changed"}) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "stale prior coverage witness"):
                GAP.prepare_source_transition(
                    state_path, state, "route_lifecycle_001", "paper", "paper_witness_001", "completed",
                    "stale Web witness must block progression",
                )

    def test_direct_user_compare_gap_with_null_round_remains_in_global_projection(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gap-direct-compare-") as temporary:
            root = Path(temporary)
            feature_file = "attempts/feature/attempt_001/result.json"
            _text, feature_sha = _write_json(root / feature_file, {"atomic_features": []})
            compare_key, attempt_id = "compare_candidate_user_001", "attempt_001"
            result_file = f"attempts/{compare_key}/{attempt_id}/result.json"
            selected_inputs = [{
                "kind": "feature", "path": feature_file, "sha256": feature_sha,
                "task_key": "feature", "attempt_id": "feature_001",
            }]
            _text, compare_sha = _write_json(root / result_file, {
                "task_key": compare_key, "attempt_id": attempt_id,
                "source": {"provenance": "user", "source_material_id": None,
                           "source_candidate_id": "cand_user_001", "source_round_id": None},
                "coverage_gap_exists": True,
                "coverage_observations": {"gap_features_for_search": ["F4"]},
            })
            state = {
                "gap_source_routes": {}, "rounds": {}, "paper_rounds": {}, "web_search_rounds": {},
                "search_loops": {}, "paper_search_loops": {}, "web_search_loops": {},
                "coordination": {"candidates": {"cand_user_001": {
                    "source_type": "user", "source_round_id": None,
                }}, "obligations": {}},
                "tasks": {
                    "feature": {"agent": "feature", "status": "completed", "selected_attempt": "feature_001",
                                "attempts": [{"attempt_id": "feature_001", "status": "completed"}]},
                    compare_key: {"agent": "compare", "status": "completed", "selected_attempt": attempt_id,
                                 "candidate_id": "cand_user_001", "attempts": [{
                                     "attempt_id": attempt_id, "status": "completed", "contract_version": 7,
                                     "output_file": result_file, "result_sha256": compare_sha,
                                     "selected_inputs": selected_inputs, "input_files": [feature_file],
                                 }]},
                },
            }
            gap, pending = GAP._all_route_flags(state, root)
            self.assertTrue(gap, "a direct user Compare with null source_round_id must remain a live gap")
            self.assertFalse(pending)

            (root / feature_file).write_text('{"atomic_features":[{"id":"changed"}]}\n', encoding="utf-8")
            gap_after_stale_input, _ = GAP._all_route_flags(state, root)
            self.assertFalse(gap_after_stale_input, "a Compare with stale frozen input is not selected evidence")

    def test_legacy_gap_route_without_frozen_order_keeps_legacy_validation_path(self) -> None:
        state = self.case.read_state()
        source_file = self._seed_selected_gap_origin()
        legacy = {
            "status": "running", "target_feature_ids": ["F3"], "remaining_feature_ids": ["F3"],
            "source_files": [source_file],
            "preferred": "patent", "fallback": "paper", "confidence": "high",
            "reason_codes": ["device_structure_or_relationship"],
            "source_progress": {"patent": "running", "paper": "not_started", "web": "not_started"},
        }
        state["search_gap_source_files"] = list(legacy["source_files"])
        state["gap_source_routes"]["legacy_gap_route"] = legacy
        state["coverage_gap_exists"] = True
        state["search_work_pending"] = True
        self.case.write_state(state)
        errors: list[str] = []
        CONTRACT.validate_gap_source_routes(
            self.case.state_path, state, state["search_gap_source_files"], False, errors,
        )
        self.assertEqual(errors, [])

    def _minimal_gap_state(
        self, root: Path, order: list[str], progress: dict[str, str], *, source: str,
        round_id: str, terminal_status: str,
    ) -> tuple[dict[str, Any], Path]:
        root.mkdir(parents=True, exist_ok=True)
        origin_key, origin_attempt = "pscreen:origin", "attempt_origin"
        origin_file = "attempts/pscreen_origin/attempt_origin/result.json"
        _text, origin_sha = _write_json(root / origin_file, {
            "task_key": origin_key, "attempt_id": origin_attempt, "round_id": "origin_round",
            "gap_features_for_search": ["F3"],
            "coverage_observations": {"gap_features_for_search": ["F3"]},
        })
        state: dict[str, Any] = {
            "contract_version": 7,
            "tasks": {origin_key: {
                "agent": "pscreen", "status": "completed", "selected_attempt": origin_attempt,
                "round_id": "origin_round", "attempts": [{
                    "attempt_id": origin_attempt, "status": "completed", "contract_version": 6,
                    "output_file": origin_file, "result_sha256": origin_sha,
                }],
            }},
            "coordination": {"candidates": {}, "obligations": {}, "policy": {"hard": {"stop": False}},
                             "decisions": []},
            "gap_source_routes": {"route_lifecycle_001": {
                "status": "running", "target_feature_ids": ["F3"], "remaining_feature_ids": ["F3"],
                "source_files": [origin_file], "source_order": order,
                "preferred": next(item for item in order if item in {"patent", "paper"}),
                "fallback": next(item for item in order if item in {"patent", "paper"}
                                  and item != next(value for value in order if value in {"patent", "paper"})),
                "source_evidence": [{"task_key": origin_key, "attempt_id": origin_attempt,
                                     "result_file": origin_file, "result_sha256": origin_sha}],
                "coverage_witnesses": [], "origin_gap_feature_ids": ["F3"],
                "confidence": "high", "reason_codes": ["device_structure_or_relationship"],
                "source_progress": dict(progress),
            }},
            "rounds": {}, "paper_rounds": {}, "web_search_rounds": {},
            "search_loops": {"gap_search": {"status": "not_started"}},
            "paper_search_loops": {"gap_search": {"status": "not_started"}},
            "web_search_loops": {"gap_search": {"status": "not_started"}},
            "provider_calls_used": 0, "attempts_used": 0,
        }
        round_table = {"patent": "rounds", "paper": "paper_rounds", "web": "web_search_rounds"}[source]
        task_key = f"paper:{round_id}" if source == "paper" else f"search:{round_id}"
        state[round_table][round_id] = {
            "gap_route_id": "route_lifecycle_001", "search_goal": "gap_search",
            "status": terminal_status, "search_task_key": task_key,
            "paper_task_key": task_key if source == "paper" else None,
            "pscreen_task_key": f"pscreen:{round_id}" if source == "paper" else None,
            "web_search_task_key": task_key if source == "web" else None,
        }
        if terminal_status in {"failed", "blocked"}:
            self._failure_receipt(root, state, source, round_id, terminal_status)
        state_path = root / "workflow_state.json"
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return state, state_path

    def _failure_receipt(
        self, root: Path, state: dict[str, Any], source: str, round_id: str, terminal_status: str,
    ) -> dict[str, str]:
        task_key = f"paper:{round_id}" if source == "paper" else f"search:{round_id}"
        agent = "paper" if source == "paper" else "search"
        attempt_id = "attempt_failure"
        result_file = f"attempts/{task_key.replace(':', '_')}/{attempt_id}/result.json"
        result_status = "failed_mcp_unavailable" if source == "paper" else terminal_status
        _text, digest = _write_json(root / result_file, {
            "task_key": task_key, "attempt_id": attempt_id, "round_id": round_id,
            "status": result_status,
        })
        attempt = {
            "attempt_id": attempt_id, "status": terminal_status, "contract_version": 7,
            "round_id": round_id, "paper_round_id": round_id if source == "paper" else None,
            "output_file": result_file, "result_sha256": digest,
        }
        state.setdefault("tasks", {})[task_key] = {
            "agent": agent, "status": terminal_status, "selected_attempt": None,
            "round_id": round_id, "attempts": [attempt],
        }
        return {"task_key": task_key, "attempt_id": attempt_id,
                "result_file": result_file, "result_sha256": digest}


if __name__ == "__main__":
    unittest.main()
