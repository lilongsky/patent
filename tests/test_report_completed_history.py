"""Completed Report receipts remain valid across later acquisition failures."""
from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path

from tests import test_pr18_review_regressions as fixtures
from tests import test_prepare_report_result as report


VALIDATOR = report.RESULT.DRAFT_CHECK.VALIDATOR


class ReportCompletedHistoryTest(unittest.TestCase):
    def setUp(self):
        self.helper = fixtures.PR18ReviewRegressions("runTest")
        self.addCleanup(self.helper.doCleanups)
        self.case = self.helper._case_with_judge()
        self.source, self.original_task, self.original_source = self.helper._install_failed_paper(self.case)

    def _publish_and_accept(self, *, execution_id):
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

    def _later_failure(self):
        state = self.case.read_state()
        state["documents"]["later_failed_paper"] = {
            "doc_type": "paper", "title": "Later independent failure", "f_status": "abandoned",
            "reason": "user_declined_manual_fulltext",
        }
        self.case.write_state(state)

    def _validate(self, dispatch, *, state=None):
        errors = []
        VALIDATOR.validate_report_markdown(
            self.case.case / dispatch["output_file"], errors,
            state=self.case.read_state() if state is None else state,
            task_dir=self.case.case, strict=True,
        )
        return errors

    def _reopen(self):
        self.case.run_action("intervene", {
            "kind": "reopen_selection", "task_key": "report",
            "reason": "Continue the case after the first published Report.",
        })

    def test_two_accepted_reports_keep_workspace_and_first_receipt_valid(self):
        first = self._publish_and_accept(execution_id="completed-history-first")
        self.assertEqual(VALIDATOR.validate_task_workspace(self.case.case), [])
        first_output = self.case.case / first["output_file"]
        paths = [first_output, first_output.with_name("report.json")]
        original = {path: path.read_bytes() for path in paths}
        original_attempt = copy.deepcopy(self.case.read_state()["tasks"]["report"]["attempts"][0])
        self._reopen()
        self._later_failure()
        self.assertEqual(self._validate(first), [])
        self.assertEqual(VALIDATOR.validate_task_workspace(self.case.case), [])
        second = self._publish_and_accept(execution_id="completed-history-second")
        self.assertNotEqual(second["attempt_id"], first["attempt_id"])
        self.assertEqual(len(second["role_io"]["failure_disclosure"]["papers"]), 2)
        self.assertEqual(VALIDATOR.validate_task_workspace(self.case.case), [])
        self.assertEqual(self.case.read_state()["tasks"]["report"]["attempts"][0], original_attempt)
        self.assertEqual(self.case.read_state()["tasks"]["fetch:paper_001"], self.original_task)
        self.assertEqual((self.case.case / self.source).read_bytes(), self.original_source)
        for path, data in original.items():
            self.assertEqual(path.read_bytes(), data)

    def test_current_selected_report_still_rejects_new_failure(self):
        first = self._publish_and_accept(execution_id="selected-history-report")
        delivery_errors = []
        VALIDATOR.validate_report_markdown(self.case.case / "report.md", delivery_errors,
            state=self.case.read_state(), task_dir=self.case.case, strict=True)
        self.assertEqual(delivery_errors, [])
        self._later_failure()
        self.assertTrue(any("failure disclosure changed after dispatch" in error for error in self._validate(first)))
        self.assertTrue(any("failure disclosure changed after dispatch" in error for error in VALIDATOR.validate_task_workspace(self.case.case)))

    def test_current_artifact_cannot_claim_a_completed_historical_attempt(self):
        first = self._publish_and_accept(execution_id="bound-history-first")
        old_output = self.case.case / first["output_file"]
        self._reopen()
        self._later_failure()
        second = self.case.run_action("start", {
            "agent": "report", "executor": {"mode": "coordinator", "execution_id": "bound-history-second"},
        })["dispatch"]
        self.helper._write_report_using_dispatch_only(self.case, second)
        # Even a complete valid old manifest cannot lend its historical status
        # to a different Report's staging artifact.
        (self.case.case / second["draft_file"]).write_bytes(old_output.read_bytes())
        (self.case.case / second["manifest_file"]).write_bytes(old_output.with_name("report.json").read_bytes())
        errors = []
        VALIDATOR.validate_report_markdown(self.case.case / second["draft_file"], errors,
            state=self.case.read_state(), task_dir=self.case.case, strict=True,
            manifest_path=self.case.case / second["manifest_file"])
        self.assertTrue(any("artifact does not match its registered Report attempt" in error for error in errors))
        for mode in ("check", "publish"):
            result = self.helper._report_cli(self.case, second, mode)
            self.assertNotEqual(result.returncode, 0)

    def test_trusted_system_alias_accepts_current_and_historical_artifacts(self):
        root = self.case.case.resolve()
        if root.is_relative_to("/private/var"):
            alias = Path("/var") / root.relative_to("/private/var")
        elif root.is_relative_to("/private/tmp"):
            alias = Path("/tmp") / root.relative_to("/private/tmp")
        else:
            self.skipTest("The fixture is not beneath a fixed macOS system alias")
        first = self._publish_and_accept(execution_id="alias-history-report")
        self.assertTrue(report.RESULT.DRAFT_CHECK.check_report_draft(alias, first["output_file"], with_state=True)["valid"])
        self._reopen()
        self._later_failure()
        checked = report.RESULT.DRAFT_CHECK.check_report_draft(alias, first["output_file"], with_state=True)
        self.assertTrue(checked["valid"], checked["errors"])

    def test_historical_source_bytes_registration_and_own_dispatch_remain_strict(self):
        first = self._publish_and_accept(execution_id="source-history-report")
        self._reopen()
        self._later_failure()
        self.assertEqual(self._validate(first), [])
        source = self.case.case / self.source
        source.write_text("{}")
        self.assertTrue(any("failure disclosure rejected" in error for error in self._validate(first)))
        source.write_bytes(self.original_source)
        state = self.case.read_state()
        for field, value in (("contract_version", 7), ("result_sha256", "0" * 64), ("output_file", "attempts/unregistered/result.json")):
            with self.subTest(field=field):
                changed = copy.deepcopy(state)
                changed["tasks"]["fetch:paper_001"]["attempts"][0][field] = value
                self.assertTrue(any("failure disclosure rejected" in error for error in self._validate(first, state=changed)))
        changed = copy.deepcopy(state)
        changed["tasks"]["report"]["attempts"][0]["role_io"]["failure_disclosure"]["papers"][0]["title"] = "Different frozen title"
        self.assertTrue(any("differs from frozen dispatch payload" in error for error in self._validate(first, state=changed)))
        self.assertEqual(self._validate(first), [])

    def test_historical_missing_result_observation_is_still_frozen(self):
        missing = "attempts/completed_history_missing/attempt_001/result.json"
        state = self.case.read_state()
        state["tasks"]["completed_history_missing"] = {
            "agent": "fetch", "status": "failed", "selected_attempt": None,
            "attempts": [{"attempt_id": "attempt_001", "status": "failed", "contract_version": 6, "output_file": missing}],
        }
        state["documents"]["completed_history_missing"] = {
            "doc_type": "paper", "task_key": "completed_history_missing", "f_status": "failed",
            "title": "Missing historical receipt", "reason": "No receipt was produced",
        }
        self.case.write_state(state)
        first = self._publish_and_accept(execution_id="missing-history-report")
        self.assertEqual(first["role_io"]["failure_disclosure"]["unavailable_inputs"][0]["path"], missing)
        self._reopen()
        self._later_failure()
        self.assertEqual(self._validate(first), [])
        appeared = self.case.case / missing
        appeared.parent.mkdir(parents=True)
        appeared.write_text(json.dumps({"status": "partial"}))
        self.assertTrue(any("failure disclosure rejected" in error for error in self._validate(first)))
        self.assertTrue(any("failure disclosure rejected" in error for error in VALIDATOR.validate_task_workspace(self.case.case)))

    def test_historical_report_and_manifest_keep_registered_hashes(self):
        first = self._publish_and_accept(execution_id="own-bytes-history-report")
        self._reopen()
        self._later_failure()
        self.assertEqual(self._validate(first), [])
        output = self.case.case / first["output_file"]
        manifest = output.with_name("report.json")
        original_report, original_manifest = output.read_bytes(), manifest.read_bytes()
        output.write_text(original_report.decode().replace("<!-- REPORT_END -->", "An extra historical paragraph.\n\n<!-- REPORT_END -->"))
        self.assertTrue(any("result_sha256 mismatch" in error for error in self._validate(first)))
        self.assertTrue(any("result_sha256 mismatch" in error for error in VALIDATOR.validate_task_workspace(self.case.case)))
        output.write_bytes(original_report)
        changed_manifest = json.loads(original_manifest)
        changed_manifest["unregistered_note"] = "Added after immutable acceptance"
        manifest.write_text(json.dumps(changed_manifest))
        self.assertTrue(any("report_manifest_sha256 mismatch" in error for error in self._validate(first)))
        self.assertTrue(any("report_manifest_sha256 mismatch" in error for error in VALIDATOR.validate_task_workspace(self.case.case)))
        manifest.write_bytes(original_manifest)
        state = self.case.read_state()
        for field in ("result_sha256", "report_manifest_sha256"):
            with self.subTest(field=field):
                changed = copy.deepcopy(state)
                del changed["tasks"]["report"]["attempts"][0][field]
                self.assertTrue(any(field + " must be SHA-256" in error for error in self._validate(first, state=changed)))
        self.assertEqual(VALIDATOR.validate_task_workspace(self.case.case), [])

    def test_registered_new_report_cannot_opt_into_legacy_by_deleting_manifest_fields(self):
        first = self._publish_and_accept(execution_id="missing-payload-history-report")
        output = self.case.case / first["output_file"]
        manifest = output.with_name("report.json")
        original_manifest = manifest.read_bytes()
        # Verify both attempt-local and selected root delivery paths. Removing
        # the attempt_id must not remove the actual artifact's registration.
        for remove_id in (False, True):
            with self.subTest(remove_attempt_id=remove_id):
                changed = json.loads(original_manifest)
                changed.pop("failure_disclosure")
                if remove_id:
                    changed.pop("attempt_id")
                manifest.write_text(json.dumps(changed))
                (self.case.case / "report.json").write_bytes(manifest.read_bytes())
                self.assertTrue(any("lacks its registered frozen failure disclosure" in error for error in self._validate(first)))
                self.assertTrue(any("lacks its registered frozen failure disclosure" in error for error in VALIDATOR.validate_task_workspace(self.case.case)))
                errors = []
                VALIDATOR.validate_report_markdown(self.case.case / "report.md", errors,
                    state=self.case.read_state(), task_dir=self.case.case, strict=True)
                self.assertTrue(any("lacks its registered frozen failure disclosure" in error for error in errors))
        manifest.write_bytes(original_manifest)
        (self.case.case / "report.json").write_bytes(original_manifest)
        self.assertEqual(VALIDATOR.validate_task_workspace(self.case.case), [])


if __name__ == "__main__":
    unittest.main()
