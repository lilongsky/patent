import hashlib
import importlib.util
import json
import unittest
from pathlib import Path

from tests import test_case_completion as case_fixture


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("prepare_report_result_test", ROOT / "scripts/prepare_report_result.py")
RESULT = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(RESULT)


class PrepareReportResultTest(unittest.TestCase):
    def setUp(self):
        self.fixture = case_fixture.CaseCompletionTest("runTest")
        self.fixture.setUp()
        self.root = self.fixture.make_case()
        self._make_running_v7_report()

    def tearDown(self):
        self.fixture.tearDown()

    def _make_running_v7_report(self):
        state_path = self.root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        attempt = state["tasks"]["report"]["attempts"][0]
        attempt.update({
            "status": "running",
            "contract_version": 7,
            "executor": {"mode": "specialist", "execution_id": "exec_report_001", "runtime_task_id": "runtime-report-1"},
        })
        attempt.pop("result_sha256", None)
        task = state["tasks"]["report"]
        task.update({"status": "running", "selected_attempt": None})
        state.update({"schema_version": 3, "contract_version": 7})
        state["running_tasks"] = [{
            "task_key": "report",
            "agent": "report",
            "attempt_id": "attempt_001",
            "status": "running",
            "contract_version": 7,
            "executor": attempt["executor"],
            "attempt_dir": attempt["attempt_dir"],
            "output_file": attempt["output_file"],
            "input_files": attempt["input_files"],
        }]
        report_dir = self.root / attempt["attempt_dir"]
        report = report_dir / "report.md"
        manifest = report_dir / "report.json"
        report_data, manifest_data = report.read_bytes(), manifest.read_bytes()
        report.unlink()
        manifest.unlink()
        (report_dir / "report.preflight.md").write_bytes(report_data)
        (report_dir / "report.preflight.json").write_bytes(manifest_data)
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def test_init_returns_bound_paths_without_writing_or_publishing(self):
        before = (self.root / "report.md").read_bytes()
        receipt = RESULT.init(self.root, "report", "attempt_001")
        self.assertEqual(receipt["draft_file"], "attempts/report/attempt_001/report.preflight.md")
        self.assertEqual(receipt["manifest_file"], "attempts/report/attempt_001/report.preflight.json")
        self.assertEqual(receipt["output_file"], "attempts/report/attempt_001/report.md")
        self.assertEqual((self.root / "report.md").read_bytes(), before)
        self.assertFalse((self.root / receipt["output_file"]).exists())

    def test_check_is_strict_repeatable_and_non_mutating(self):
        before = {
            path.relative_to(self.root).as_posix(): path.read_bytes()
            for path in self.root.rglob("*") if path.is_file()
        }
        for _ in range(2):
            receipt = RESULT.check(self.root, "report", "attempt_001")
            self.assertTrue(receipt["valid"], receipt)
            self.assertTrue(receipt["strict"])
            self.assertTrue(receipt["state_checked"])
        after = {
            path.relative_to(self.root).as_posix(): path.read_bytes()
            for path in self.root.rglob("*") if path.is_file()
        }
        self.assertEqual(before, after)

    def test_invalid_draft_is_repairable_and_publish_fails_closed(self):
        draft = self.root / "attempts/report/attempt_001/report.preflight.md"
        draft.write_text("not a complete report\n", encoding="utf-8")
        receipt = RESULT.check(self.root, "report", "attempt_001")
        self.assertFalse(receipt["valid"])
        self.assertTrue(receipt["errors"])
        with self.assertRaisesRegex(RESULT.ReportResultError, "report draft rejected"):
            RESULT.publish(self.root, "report", "attempt_001")
        self.assertFalse((self.root / "attempts/report/attempt_001/report.md").exists())

    def test_publish_freezes_only_attempt_artifacts_and_is_idempotent(self):
        root_report = (self.root / "report.md").read_bytes()
        root_manifest = (self.root / "report.json").read_bytes()
        receipt = RESULT.publish(self.root, "report", "attempt_001")
        self.assertEqual(receipt["status"], "published")
        self.assertEqual(receipt["output_file"], "attempts/report/attempt_001/report.md")
        self.assertEqual(receipt["manifest_file"], "attempts/report/attempt_001/report.json")
        attempt_dir = self.root / "attempts/report/attempt_001"
        self.assertEqual((attempt_dir / "report.md").read_bytes(), (attempt_dir / "report.preflight.md").read_bytes())
        self.assertEqual(hashlib.sha256((attempt_dir / "report.json").read_bytes()).hexdigest(), hashlib.sha256((attempt_dir / "report.preflight.json").read_bytes()).hexdigest())
        self.assertEqual((self.root / "report.md").read_bytes(), root_report)
        self.assertEqual((self.root / "report.json").read_bytes(), root_manifest)
        self.assertEqual(RESULT.publish(self.root, "report", "attempt_001"), receipt)

    def test_publish_binds_declared_markdown_hash_only_at_freeze(self):
        manifest_path = self.root / "attempts/report/attempt_001/report.preflight.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["report_sha256"] = "0" * 64
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        receipt = RESULT.publish(self.root, "report", "attempt_001")
        final = json.loads((self.root / receipt["manifest_file"]).read_text(encoding="utf-8"))
        actual = hashlib.sha256((self.root / receipt["output_file"]).read_bytes()).hexdigest()
        self.assertEqual(final["report_sha256"], actual)

    def test_rejects_stale_or_legacy_attempt(self):
        state_path = self.root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["report"]["attempts"][0]["contract_version"] = 6
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        with self.assertRaisesRegex(RESULT.ReportResultError, "running v7 attempt"):
            RESULT.init(self.root, "report", "attempt_001")


if __name__ == "__main__":
    unittest.main()
