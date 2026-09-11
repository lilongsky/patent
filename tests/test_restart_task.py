import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "restart_task.py"
SPEC = importlib.util.spec_from_file_location("restart_task", SCRIPT)
RESTART = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(RESTART)


class RestartTaskTest(unittest.TestCase):
    def test_archives_complete_run_and_refuses_running_work(self):
        with tempfile.TemporaryDirectory() as tempdir:
            workspace = Path(tempdir) / "workspace"
            root = workspace / "CN123A"
            attempt = root / "attempts" / "feature" / "attempt_001"
            attempt.mkdir(parents=True)
            state = {"task_id": "CN123A", "running_tasks": []}
            (root / "workflow_state.json").write_text(json.dumps(state), encoding="utf-8")
            (root / "task_info.json").write_bytes(b"historical task info\n")
            (attempt / "result.json").write_bytes(b"historical attempt\n")

            archived = RESTART.restart_task(root, workspace=workspace)

            self.assertEqual(archived, workspace.resolve() / ".history" / "CN123A" / "run_001")
            self.assertEqual(list(root.iterdir()), [])
            self.assertEqual((archived / "task_info.json").read_bytes(), b"historical task info\n")
            self.assertEqual((archived / "attempts/feature/attempt_001/result.json").read_bytes(), b"historical attempt\n")

            (root / "workflow_state.json").write_text(
                json.dumps({"task_id": "CN123A", "running_tasks": [{"task_key": "feature"}]}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "running_tasks"):
                RESTART.restart_task(root, workspace=workspace)
            self.assertTrue((root / "workflow_state.json").is_file())

    def test_empty_root_with_archive_requires_manual_recovery(self):
        with tempfile.TemporaryDirectory() as tempdir:
            workspace = Path(tempdir) / "workspace"
            root = workspace / "CN999A"
            root.mkdir(parents=True)
            archive = workspace / ".history" / "CN999A" / "run_001"
            archive.mkdir(parents=True)
            with self.assertRaisesRegex(RESTART.ManualRecoveryRequired, "manual recovery"):
                RESTART.restart_task(root, workspace=workspace)
            self.assertTrue(root.is_dir())
            self.assertTrue(archive.is_dir())


if __name__ == "__main__":
    unittest.main()
