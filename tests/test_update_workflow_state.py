import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "update_workflow_state.py"
SPEC = importlib.util.spec_from_file_location("update_workflow_state", SCRIPT)
UPDATER = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(UPDATER)


class WorkflowStateUpdateTest(unittest.TestCase):
    def test_interruption_before_replace_preserves_entire_state(self):
        original = {
            "revision": 7,
            "tasks": {"search": {"status": "running"}},
            "running_tasks": [{"task_key": "search"}],
            "paper_rounds": {"round_001": {"status": "running"}},
        }
        operations = [
            {"op": "replace", "path": "/tasks/search/status", "value": "completed"},
            {"op": "remove", "path": "/running_tasks/0"},
            {"op": "replace", "path": "/paper_rounds/round_001/status", "value": "completed"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text(json.dumps(original), encoding="utf-8")
            original_bytes = state_path.read_bytes()

            with mock.patch.object(UPDATER.os, "replace", side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    UPDATER.update_state(state_path, 7, operations)

            self.assertEqual(state_path.read_bytes(), original_bytes)
            self.assertEqual(list(state_path.parent.glob(".workflow_state.json.*.tmp")), [])

            self.assertEqual(UPDATER.update_state(state_path, 7, operations), 8)
            updated = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(updated["revision"], 8)
            self.assertEqual(updated["tasks"]["search"]["status"], "completed")
            self.assertEqual(updated["running_tasks"], [])
            self.assertEqual(updated["paper_rounds"]["round_001"]["status"], "completed")

    def test_revision_conflict_preserves_state(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text('{"revision": 3, "phase": "search"}', encoding="utf-8")
            original_bytes = state_path.read_bytes()

            with self.assertRaisesRegex(ValueError, "expected revision 2"):
                UPDATER.update_state(
                    state_path,
                    2,
                    [{"op": "replace", "path": "/phase", "value": "judge"}],
                )

            self.assertEqual(state_path.read_bytes(), original_bytes)

    def test_invalid_path_preserves_state(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text('{"revision": 3, "tasks": {}}', encoding="utf-8")
            original_bytes = state_path.read_bytes()

            with self.assertRaisesRegex(ValueError, "path does not exist"):
                UPDATER.update_state(
                    state_path,
                    3,
                    [{"op": "replace", "path": "/tasks/missing/status", "value": "running"}],
                )

            self.assertEqual(state_path.read_bytes(), original_bytes)


if __name__ == "__main__":
    unittest.main()
