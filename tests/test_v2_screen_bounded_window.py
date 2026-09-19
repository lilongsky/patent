import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

from tests.test_validate_workflow_contract import (
    canonical_v3_fixture,
    valid_screen_result,
    valid_search_result,
    write_epo_search_output,
)


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "validate_workflow_contract.py"
SPEC = importlib.util.spec_from_file_location("validate_workflow_contract_v2_screen", SCRIPT)
VALIDATOR = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(VALIDATOR)


class BoundedV2ScreenContractTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tempdir.cleanup()

    def make_workspace(self, *, screen_mode="selected"):
        root, search_path = canonical_v3_fixture(
            Path(self.tempdir.name) / "case",
            search_selected="attempt_001",
        )
        root = Path(root)
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        cutoff = state["prior_art_cutoff_date"]
        state["search_gap_exists"] = False
        state["gap_source_routes"]["gap_route_001"].update(
            status="running",
            completion_reason=None,
            source_progress={"patent": "not_started", "paper": "not_started"},
        )
        state["search_loops"]["gap_search"]["status"] = "not_started"
        round_state = state["rounds"]["round_001"]
        round_state.update(
            retrieval_contract_version=2,
            search_goal="novelty_search",
            screen_task_key="screen:round_001",
            epo_candidate_policy="bounded_window_v1",
        )

        search = valid_search_result()
        search.update(
            retrieval_contract_version=2,
            task_key="search:round_001",
            attempt_id="attempt_001",
            round_id="round_001",
            search_goal="novelty_search",
            prior_art_cutoff_date=cutoff,
            api_calls={"epo_search": 3},
            epo_candidate_policy="bounded_window_v1",
        )
        search["query_diagnostics"] = {"truncated_query_ids": [], "truncated": False}
        evidence_dir = root / "attempts/search_round_001/attempt_001/evidence"
        candidate_sets = (["EP-A"], ["EP-A", "EP-B"], [])
        truncated_ids = []
        evidence_files = []
        for index, (query, candidate_ids) in enumerate(zip(search["search_queries"]["epo"], candidate_sets), start=1):
            evidence_path = evidence_dir / f"bounded-screen-{index}.json"
            total = 109 if candidate_ids else 0
            raw = write_epo_search_output(
                evidence_path,
                candidate_ids,
                total_results=total,
                keywords=query["cql"],
                normalized_query=query["cql"],
                cutoff=cutoff,
                max_results=20,
            )
            relative = str(evidence_path.relative_to(root))
            evidence_files.append(relative)
            query.update({
                "query_id": raw["query_id"],
                "original_keywords": query["cql"],
                "cutoff": cutoff,
                "max_results": 20,
                "total_results": total,
                "evidence_file": relative,
                "raw_sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest(),
                "returned_results": len(candidate_ids),
                "truncated": bool(candidate_ids),
                "accepted": bool(candidate_ids),
                "outcome": "accepted" if candidate_ids else "zero_results",
                "status": "completed",
            })
            if candidate_ids:
                truncated_ids.append(raw["query_id"])
        search["query_diagnostics"] = {
            "truncated_query_ids": sorted(truncated_ids),
            "truncated": True,
        }
        search_path.write_text(json.dumps(search, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        search_task = state["tasks"]["search:round_001"]
        search_task["attempts"][0].update(
            status="completed",
            artifact_files=evidence_files,
            epo_candidate_policy="bounded_window_v1",
        )

        screen_rel = "attempts/screen_round_001/attempt_001/result.json"
        screen_path = root / screen_rel
        screen = valid_screen_result()
        screen.update(
            retrieval_contract_version=2,
            task_key="screen:round_001",
            attempt_id="attempt_001",
            round_id="round_001",
            search_goal="novelty_search",
            high_relevance=[{
                "doc_id": "EP-A",
                "doc_type": "patent",
                "title": "Title EP-A",
                "relevance_score": 0.85,
                "matched_features": ["F1"],
                "unmatched_features": [],
                "technical_field_match": True,
                "reason": "direct relation",
            }],
            low_relevance=[{
                "doc_id": "EP-B",
                "doc_type": "patent",
                "title": "Title EP-B",
                "relevance_score": 0.5,
                "matched_features": ["F1"],
                "unmatched_features": [],
                "technical_field_match": True,
                "reason": "related",
            }],
            not_relevant=[],
            duplicate_doc_ids=[],
            unassessed=[],
            excluded_results=[],
            new_candidate_doc_ids=["EP-A", "EP-B"],
            need_fulltext=[{
                "doc_id": "EP-A",
                "doc_type": "patent",
                "source_round_id": "round_001",
                "search_goal": "novelty_search",
                "d_result_file": screen_rel,
            }],
            optional_fulltext=[],
        )
        if screen_mode == "missing":
            screen["low_relevance"] = []
            screen["new_candidate_doc_ids"] = ["EP-A"]
        elif screen_mode == "extra":
            screen["not_relevant"] = [{"doc_id": "EP-C"}]
        elif screen_mode == "duplicate":
            screen["duplicate_doc_ids"] = ["EP-B"]
        elif screen_mode == "fulltext_extra":
            screen["optional_fulltext"] = [{
                "doc_id": "EP-C",
                "doc_type": "patent",
                "source_round_id": "round_001",
                "search_goal": "novelty_search",
                "d_result_file": screen_rel,
            }]

        screen_path.parent.mkdir(parents=True, exist_ok=True)
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        state["tasks"]["screen:round_001"] = {
            "agent": "screen",
            "selected_attempt": "attempt_001",
            "attempts": [{
                "attempt_id": "attempt_001",
                "attempt_dir": str(screen_path.parent.relative_to(root)),
                "output_file": screen_rel,
                "artifact_files": [],
                "status": "completed",
            }],
        }
        if screen_mode == "draft":
            draft_path = screen_path.with_name("result.preflight.json")
            draft_path.write_bytes(screen_path.read_bytes())
            screen_path.unlink()
            state["tasks"]["screen:round_001"].update(status="running", selected_attempt=None)
            state["tasks"]["screen:round_001"]["attempts"][0].update(
                status="running",
                input_files=[str(search_path.relative_to(root))],
            )
            state["running_tasks"] = [{
                "task_key": "screen:round_001",
                "agent": "screen",
                "attempt_id": "attempt_001",
                "attempt_dir": str(draft_path.parent.relative_to(root)),
                "output_file": screen_rel,
                "input_files": [str(search_path.relative_to(root))],
                "status": "running",
            }]
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return root, search_path, (screen_path.with_name("result.preflight.json") if screen_mode == "draft" else screen_path)

    def test_selected_screen_must_cover_all_selected_search_raw_candidates(self):
        root, _search_path, screen_path = self.make_workspace()
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        screen["low_relevance"] = [{
            "doc_id": "EP-B",
            "doc_type": "patent",
            "title": "Title EP-B",
            "relevance_score": 0.5,
            "matched_features": ["F1"],
            "unmatched_features": [],
            "technical_field_match": True,
            "reason": "related",
        }]
        screen["new_candidate_doc_ids"] = ["EP-A", "EP-B"]
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_selected_screen_rejects_subset_extra_and_out_of_set_fulltext(self):
        for mode, expected in (
            ("missing", "exactly cover selected Search accepted raw candidates"),
            ("extra", "exactly cover selected Search accepted raw candidates"),
            ("duplicate", "candidate partitions must be mutually exclusive"),
            ("fulltext_extra", "fulltext candidate is outside"),
        ):
            with self.subTest(mode=mode):
                root, _search_path, _screen_path = self.make_workspace(screen_mode=mode)
                errors = VALIDATOR.validate_task_workspace(root)
                self.assertTrue(any(expected in error for error in errors), errors)

    def test_screen_draft_uses_same_selected_search_candidate_universe(self):
        root, _search_path, draft_path = self.make_workspace(screen_mode="draft")
        self.assertEqual(VALIDATOR.validate_screen_attempt_draft(root, draft_path), [])

    def test_markerless_historical_v2_screen_remains_compatible(self):
        root, _search_path, screen_path = self.make_workspace()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["rounds"]["round_001"].pop("epo_candidate_policy")
        state["tasks"]["search:round_001"]["attempts"][0].pop("epo_candidate_policy")
        search = json.loads((root / state["tasks"]["search:round_001"]["attempts"][0]["output_file"]).read_text(encoding="utf-8"))
        search.pop("epo_candidate_policy")
        (root / state["tasks"]["search:round_001"]["attempts"][0]["output_file"]).write_text(json.dumps(search, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        screen["high_relevance"] = []
        screen["new_candidate_doc_ids"] = []
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])


if __name__ == "__main__":
    unittest.main()
