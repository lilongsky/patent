"""Independent acceptance of completed Report history and current Report gates."""
from __future__ import annotations

import copy
import importlib.util
import json
import subprocess
import unittest
from pathlib import Path

from tests import test_pr18_review_regressions as fixtures
from tests import test_prepare_report_result as report


class PR18CompletedReportHistoryTests(unittest.TestCase):
    def setUp(self):
        self.helper = fixtures.PR18ReviewRegressions("runTest")
        self.case = self.helper._case_with_judge()
        self.addCleanup(self.helper.doCleanups)
        self.source, _task, _bytes = self.helper._install_failed_paper(self.case)
        state = self.case.read_state()
        self.missing_source = "attempts/history_missing_paper/attempt_001/result.json"
        state["tasks"]["history_missing_paper"] = {
            "agent": "fetch", "status": "failed", "selected_attempt": None,
            "attempts": [{"attempt_id": "attempt_001", "status": "failed", "contract_version": 6,
                          "attempt_dir": "attempts/history_missing_paper/attempt_001",
                          "output_file": self.missing_source}],
        }
        state["documents"]["history_missing_paper"] = {
            "doc_type": "paper", "task_key": "history_missing_paper", "f_status": "failed",
            "title": "Missing paper before first Report", "reason": "No result was produced",
        }
        self.case.write_state(state)
        self.first = self._complete_report("history-first-report")
        self.first_output = self.case.case / self.first["output_file"]
        self.first_manifest = self.first_output.with_name("report.json")
        self.originals = {path: path.read_bytes() for path in (
            self.first_output, self.first_manifest, self.case.case / self.source,
        )}
        self.validator = report.RESULT.DRAFT_CHECK.VALIDATOR
        self.assertEqual(self.validator.validate_task_workspace(self.case.case), [])

    def _complete_report(self, execution_id):
        dispatch = self.case.run_action("start", {
            "agent": "report", "executor": {"mode": "coordinator", "execution_id": execution_id},
        })["dispatch"]
        self.helper._write_report_using_dispatch_only(self.case, dispatch)
        for mode in ("check", "publish"):
            result = self.helper._report_cli(self.case, dispatch, mode)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        accepted = self.case.run_action("accept", {"task_key": "report", "attempt_id": dispatch["attempt_id"]})
        self.assertEqual(accepted["status"], "accepted")
        return dispatch

    def _old_report_errors(self, state=None):
        errors = []
        self.validator.validate_report_markdown(self.first_output, errors,
            state=self.case.read_state() if state is None else state,
            task_dir=self.case.case, strict=True)
        return errors

    def _record_later_failure(self, key):
        state = self.case.read_state()
        state["documents"][key] = {
            "doc_type": "paper", "title": "Later independent failed paper " + key,
            "f_status": "abandoned", "reason": "user_declined_manual_fulltext",
        }
        self.case.write_state(state)

    def _reopen_then_add_failure(self):
        self.case.run_action("intervene", {
            "kind": "reopen_selection", "task_key": "report",
            "reason": "Continue with another independently failed paper after delivery.",
        })
        self._record_later_failure("later_paper")

    def test_two_completed_reports_keep_general_workspace_and_completion_base_valid(self):
        self._reopen_then_add_failure()
        self.assertEqual(self._old_report_errors(), [])
        self.assertEqual(self.validator.validate_task_workspace(self.case.case), [])
        second = self._complete_report("history-second-report")
        self.assertNotEqual(second["attempt_id"], self.first["attempt_id"])
        self.assertEqual(len(second["role_io"]["failure_disclosure"]["papers"]), 3)
        self.assertEqual(self._old_report_errors(), [])
        self.assertEqual(self.validator.validate_task_workspace(self.case.case), [])
        spec = importlib.util.spec_from_file_location("pr18_completed_history_completion", self.case.checkout / "scripts/verify_case_completion.py")
        completion = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(completion)
        receipt = completion.verify_case_completion(self.case.case, include_receipt=True)
        self.assertEqual(receipt["receipt"]["base_validator"]["hard"], [])
        self.assertFalse(any(item["code"] == "BASE_VALIDATOR" for item in receipt["errors"]))
        # The fixture still has explicit material obligations, so this is a
        # base-gate assertion, not a claim that the whole case is complete.
        for path, content in self.originals.items():
            self.assertEqual(path.read_bytes(), content)

    def test_historical_report_still_rejects_source_binding_bytes_absence_and_manifest_tamper(self):
        self._reopen_then_add_failure()
        self.assertEqual(self._old_report_errors(), [])
        original_state = self.case.read_state()
        # Accepted v7 Reports already record both artifact digests. Changes
        # that preserve valid content still must not change those receipts.
        self.first_output.write_bytes(self.originals[self.first_output].replace(
            b"<!-- REPORT_END -->", b"Unregistered historical appendix.\n<!-- REPORT_END -->"))
        self.assertTrue(self._old_report_errors())
        self.assertTrue(self.validator.validate_task_workspace(self.case.case))
        self.first_output.write_bytes(self.originals[self.first_output])
        changed_manifest = json.loads(self.originals[self.first_manifest])
        changed_manifest["unregistered_note"] = "Changed immutable artifact without changing failure facts"
        self.first_manifest.write_text(json.dumps(changed_manifest))
        self.assertTrue(self._old_report_errors())
        self.assertTrue(self.validator.validate_task_workspace(self.case.case))
        self.first_manifest.write_bytes(self.originals[self.first_manifest])
        for remove_identity in (False, True):
            with self.subTest(deleted_failure_disclosure=True, deleted_attempt_id=remove_identity):
                changed_manifest = json.loads(self.originals[self.first_manifest])
                del changed_manifest["failure_disclosure"]
                if remove_identity:
                    del changed_manifest["attempt_id"]
                self.first_manifest.write_text(json.dumps(changed_manifest))
                self.assertTrue(self._old_report_errors())
                self.assertTrue(self.validator.validate_task_workspace(self.case.case))
        self.first_manifest.write_bytes(self.originals[self.first_manifest])
        for field in ("result_sha256", "report_manifest_sha256"):
            for value in (None, "0" * 64):
                with self.subTest(report_hash=field, value=value):
                    changed = copy.deepcopy(original_state)
                    historical = changed["tasks"]["report"]["attempts"][0]
                    if value is None:
                        historical.pop(field)
                    else:
                        historical[field] = value
                    self.assertTrue(self._old_report_errors(changed))
        for field, value in (("contract_version", 5), ("result_sha256", "0" * 64),
                             ("output_file", "attempts/unregistered-history/result.json")):
            with self.subTest(binding=field):
                changed = copy.deepcopy(original_state)
                changed["tasks"]["fetch:paper_001"]["attempts"][0][field] = value
                errors = self._old_report_errors(changed)
                self.assertTrue(any("Report failure disclosure rejected" in item for item in errors), errors)
        source = self.case.case / self.source
        source.write_text("{}")
        errors = self._old_report_errors()
        self.assertTrue(any("changed bytes" in item for item in errors), errors)
        source.write_bytes(self.originals[source])
        missing = self.case.case / self.missing_source
        missing.parent.mkdir(parents=True)
        missing.write_text("{}")
        errors = self._old_report_errors()
        self.assertTrue(any("appeared after dispatch" in item for item in errors), errors)
        missing.unlink()
        manifest = json.loads(self.originals[self.first_manifest])
        manifest["failure_disclosure"]["papers"][0]["title"] = "Changed immutable historical manifest"
        self.first_manifest.write_text(json.dumps(manifest))
        errors = self._old_report_errors()
        self.assertTrue(any("frozen dispatch payload" in item or "failed_paper_fulltexts differs" in item for item in errors), errors)
        self.first_manifest.write_bytes(self.originals[self.first_manifest])
        self.assertEqual(self._old_report_errors(), [])
        self.assertEqual(self.validator.validate_task_workspace(self.case.case), [])

    def test_current_selected_and_running_reports_keep_current_failure_list_gate(self):
        self._record_later_failure("after_selected_report")
        errors = self._old_report_errors()
        self.assertTrue(any("failure disclosure changed after dispatch" in item for item in errors), errors)
        self.assertTrue(any("failure disclosure changed after dispatch" in item for item in self.validator.validate_task_workspace(self.case.case)))
        self.case.run_action("intervene", {
            "kind": "reopen_selection", "task_key": "report", "reason": "Prepare a fresh current failure account.",
        })
        dispatch = self.case.run_action("start", {
            "agent": "report", "executor": {"mode": "coordinator", "execution_id": "history-current-running"},
        })["dispatch"]
        self.helper._write_report_using_dispatch_only(self.case, dispatch)
        current_draft = self.case.case / dispatch["draft_file"]
        current_manifest = self.case.case / dispatch["manifest_file"]
        preserved_manifest = current_manifest.read_bytes()
        for manifest_path in (self.first_manifest, current_manifest):
            with self.subTest(masquerading_manifest=str(manifest_path)):
                if manifest_path == current_manifest:
                    current_manifest.write_bytes(self.originals[self.first_manifest])
                errors = []
                self.validator.validate_report_markdown(current_draft, errors,
                    state=self.case.read_state(), task_dir=self.case.case, strict=True,
                    manifest_path=manifest_path)
                self.assertTrue(any("artifact does not match" in item for item in errors), errors)
        current_manifest.write_bytes(preserved_manifest)
        self._record_later_failure("after_running_report")
        before = self.case.state_path.read_bytes()
        for mode in ("check", "publish"):
            result = self.helper._report_cli(self.case, dispatch, mode)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("failure disclosure changed after dispatch", result.stdout + result.stderr)
        self.case.run_action("accept", {"task_key": "report", "attempt_id": dispatch["attempt_id"]}, success=False)
        self.assertEqual(self.case.state_path.read_bytes(), before)
        self.assertFalse((self.case.case / dispatch["output_file"]).exists())

    def test_system_tmp_alias_keeps_the_same_registered_report_identity(self):
        self.assertTrue(str(self.case.case).startswith("/private/tmp/"))
        alias = Path(str(self.case.case).replace("/private/tmp/", "/tmp/", 1))
        checked = subprocess.run([
            "python3", str(self.case.checkout / "scripts/check_report_draft.py"), "--task", str(alias),
            "--report-file", self.first["output_file"], "--with-state",
        ], capture_output=True, text=True, check=False)
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertTrue(json.loads(checked.stdout)["valid"])
        self._reopen_then_add_failure()
        errors = []
        self.validator.validate_report_markdown(alias / self.first["output_file"], errors,
            state=self.case.read_state(), task_dir=alias, strict=True)
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
