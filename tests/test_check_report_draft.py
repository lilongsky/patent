import hashlib
import importlib.util
import json
import unittest
from pathlib import Path
from unittest import mock

from tests import test_case_completion as case_fixture


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("report_draft_test", ROOT / "scripts/check_report_draft.py")
CHECK = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CHECK)


class CheckReportDraftTest(unittest.TestCase):
    def setUp(self):
        self.fixture = case_fixture.CaseCompletionTest("runTest")
        self.fixture.setUp()
        self.root = self.fixture.make_case()
        self.report = "attempts/report/attempt_001/report.md"

    def tearDown(self):
        self.fixture.tearDown()

    def test_same_strict_validator_with_byte_bound_receipts_in_both_modes(self):
        before = {str(p): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        for with_state in (False, True):
            state = json.loads((self.root / "workflow_state.json").read_text()) if with_state else None
            errors = []
            CHECK.VALIDATOR.validate_report_markdown(self.root / self.report, errors, state=state, task_dir=self.root, strict=True)
            result = CHECK.check_report_draft(self.root, self.report, with_state=with_state)
            self.assertTrue(result["valid"], result)
            self.assertEqual(result["errors"], errors)
            self.assertEqual(result["state_checked"], with_state)
            self.assertEqual(result["report_sha256"], hashlib.sha256((self.root / self.report).read_bytes()).hexdigest())
            self.assertEqual(result["report_bytes"], (self.root / self.report).stat().st_size)
            self.assertEqual(result["manifest_sha256"], hashlib.sha256((self.root / self.report).with_name("report.json").read_bytes()).hexdigest())
        self.assertEqual(before, {str(p): p.read_bytes() for p in self.root.rglob("*") if p.is_file()})

    def test_report_mode_does_not_require_workflow_state(self):
        (self.root / "workflow_state.json").unlink()
        self.assertTrue(CHECK.check_report_draft(self.root, self.report)["valid"])
        with self.assertRaises((ValueError, OSError)):
            CHECK.check_report_draft(self.root, self.report, with_state=True)

    def test_bad_markdown_and_bad_manifest_still_fail_original_gate(self):
        path = self.root / self.report
        path.write_text("not a complete report\n")
        errors = []
        CHECK.VALIDATOR.validate_report_markdown(path, errors, task_dir=self.root, strict=True)
        result = CHECK.check_report_draft(self.root, self.report)
        self.assertFalse(result["valid"])
        self.assertEqual(result["errors"], errors)
        path.with_name("report.json").write_text("{}")
        self.assertFalse(CHECK.check_report_draft(self.root, self.report)["valid"])

    def test_changed_report_during_validation_cannot_get_valid_receipt(self):
        original = CHECK.VALIDATOR.validate_report_markdown
        def mutate(*args, **kwargs):
            original(*args, **kwargs)
            (self.root / self.report).write_text("changed after validation\n")
        with mock.patch.object(CHECK.VALIDATOR, "validate_report_markdown", side_effect=mutate):
            with self.assertRaisesRegex(ValueError, "changed after reading"):
                CHECK.check_report_draft(self.root, self.report)

    def test_rejects_root_report_escape_and_symlink(self):
        for path in ("report.md", "../report.md", str(self.root / self.report)):
            with self.subTest(path=path), self.assertRaises(ValueError):
                CHECK.check_report_draft(self.root, path)
        path = self.root / self.report
        path.unlink()
        path.symlink_to(self.root / "report.md")
        with self.assertRaises(ValueError):
            CHECK.check_report_draft(self.root, self.report)


if __name__ == "__main__":
    unittest.main()
