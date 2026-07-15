import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "validate_workflow_contract.py"
SPEC = importlib.util.spec_from_file_location("validate_workflow_contract", SCRIPT)
VALIDATOR = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(VALIDATOR)


class TaskWorkspaceValidationTest(unittest.TestCase):
    def make_task(self, attempt_status="completed", selected="attempt_001"):
        root = Path(self.tempdir.name)
        attempt_dir = root / "attempts" / "fetch_paper_001" / "attempt_001"
        artifact = attempt_dir / "artifacts" / "fulltext.md"
        artifact.parent.mkdir(parents=True)
        artifact.write_text("verified paper text", encoding="utf-8")

        output = attempt_dir / "result.json"
        output.write_text(json.dumps({
            "task_key": "fetch:paper_001",
            "attempt_id": "attempt_001",
            "task_id": "test-task",
            "mode": "paper_doi",
            "doc_id": "NPL:paper_001",
            "external_doc_id": "paper_001",
            "source_type": "scholar_paper",
            "doi": "{doi}",
            "title": "Test Paper",
            "status": "success",
            "identity_check": {"status": "passed"},
            "attempts": [],
            "error_code": None,
            "file_path": str(artifact.relative_to(root)),
        }), encoding="utf-8")

        state = {
            "contract_version": 4,
            "search_source_priority": {
                "status": "resolved",
                "preferred": "patent",
                "fallback": "paper",
                "basis": "feature_recommendation",
            },
            "search_gap_exists": False,
            "search_gap_source_files": [],
            "search_loops": {"gap_search": {"status": "not_started"}},
            "paper_search_loops": {"gap_search": {"status": "not_started"}},
            "tasks": {
                "fetch:paper_001": {
                    "agent": "fetch",
                    "selected_attempt": selected,
                    "attempts": [{
                        "attempt_id": "attempt_001",
                        "attempt_dir": str(attempt_dir.relative_to(root)),
                        "output_file": str(output.relative_to(root)),
                        "status": attempt_status,
                    }],
                }
            },
            "running_tasks": [],
        }
        (root / "workflow_state.json").write_text(json.dumps(state), encoding="utf-8")
        return root

    def add_judge(self, root):
        output = root / "attempts" / "judge" / "attempt_001" / "result.json"
        output.parent.mkdir(parents=True)
        output.write_text(json.dumps({
            "task_key": "judge",
            "attempt_id": "attempt_001",
        }), encoding="utf-8")
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["judge"] = {
            "agent": "judge",
            "selected_attempt": "attempt_001",
            "attempts": [{
                "attempt_id": "attempt_001",
                "attempt_dir": "attempts/judge/attempt_001",
                "output_file": "attempts/judge/attempt_001/result.json",
                "status": "completed",
            }],
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tempdir.cleanup()

    def test_completed_selected_paper_attempt_passes(self):
        self.assertEqual(VALIDATOR.validate_task_workspace(self.make_task()), [])

    def test_pending_priority_passes_before_search_starts(self):
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["search_source_priority"] = {
            "status": "pending", "preferred": None, "fallback": None, "basis": None,
        }
        state["tasks"] = {}
        state_path.write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_selected_running_attempt_fails(self):
        errors = VALIDATOR.validate_task_workspace(
            self.make_task(attempt_status="running")
        )
        self.assertTrue(any("selects non-completed attempt" in error for error in errors))

    def test_unregistered_running_attempt_fails(self):
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["running_tasks"] = [{
            "task_key": "fetch:paper_002",
            "agent": "fetch",
            "attempt_id": "attempt_001",
            "attempt_dir": "attempts/fetch_paper_002/attempt_001",
            "output_file": "attempts/fetch_paper_002/attempt_001/result.json",
            "input_files": [],
            "status": "running",
        }]
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("is not registered in tasks" in error for error in errors))

    def test_selected_gap_signal_requires_search_gap_exists(self):
        root = self.make_task()
        self.add_judge(root)
        compare = root / "attempts" / "compare_D1" / "attempt_001" / "result.json"
        compare.parent.mkdir(parents=True)
        compare.write_text(json.dumps({
            "confirmed_partial": False,
            "gap_features_for_search": ["F4"],
        }), encoding="utf-8")
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["rounds"] = {
            "R1": {"selected_a_result_file": "attempts/compare_D1/attempt_001/result.json"}
        }
        state["search_loops"]["novelty_search"] = {
            "status": "completed",
            "termination_reason": "stagnation_with_incomplete_coverage",
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("selected results expose a search gap" in error for error in errors))

    def test_judge_requires_fallback_after_preferred_gap_stagnates(self):
        root = self.make_task()
        self.add_judge(root)
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["search_gap_exists"] = True
        state["search_loops"]["gap_search"] = {
            "status": "completed",
            "termination_reason": "stagnation_with_incomplete_coverage",
        }
        state["paper_search_loops"]["gap_search"] = {"status": "not_needed"}
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("fallback paper gap_search" in error for error in errors))

    def test_paper_priority_applies_to_gap_search(self):
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["search_source_priority"].update({"preferred": "paper", "fallback": "patent"})
        state["search_gap_exists"] = True
        state["paper_search_loops"]["gap_search"] = {"status": "not_needed"}
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("preferred paper gap_search cannot be not_needed" in error for error in errors))

    def test_paper_priority_applies_to_novelty_search(self):
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["search_source_priority"].update({"preferred": "paper", "fallback": "patent"})
        state["paper_search_loops"]["novelty_search"] = {"status": "not_started"}
        state["search_loops"]["novelty_search"] = {"status": "running"}
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("fallback patent novelty_search started" in error for error in errors))

    def test_fallback_not_needed_requires_coverage_reason(self):
        root = self.make_task()
        self.add_judge(root)
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["search_gap_exists"] = True
        state["search_loops"]["gap_search"] = {
            "status": "completed",
            "coverage_complete": True,
        }
        state["paper_search_loops"]["gap_search"] = {"status": "not_needed"}
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("covered_by_preferred_source" in error for error in errors))


if __name__ == "__main__":
    unittest.main()
