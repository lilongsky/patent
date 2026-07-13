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
            "contract_version": 3,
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

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tempdir.cleanup()

    def test_completed_selected_paper_attempt_passes(self):
        self.assertEqual(VALIDATOR.validate_task_workspace(self.make_task()), [])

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


if __name__ == "__main__":
    unittest.main()
