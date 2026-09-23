import hashlib
import importlib.util
import json
import copy
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests import test_cf_top_level_contract as cf_fixture


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "verify_case_completion.py"
SPEC = importlib.util.spec_from_file_location("verify_case_completion", SCRIPT)
VERIFY = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(VERIFY)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_json(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class CaseCompletionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def make_case(self) -> Path:
        """Build a complete case from the existing validated CF chain fixture."""
        source_harness = cf_fixture.CFTopLevelContractTest("runTest")
        source_harness.setUp()
        try:
            source = Path(source_harness.make_workspace())
            root = Path(self.tempdir.name) / "case"
            shutil.copytree(source, root)
        finally:
            source_harness.tearDown()

        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        task_info = json.loads((root / "task_info.json").read_text(encoding="utf-8"))

        # New state records retain the selected target Fetch as a pointer and
        # also register it as a normal immutable task attempt.
        target_result = root / "attempts/fetch_target/attempt_001/result.json"
        target_fulltext = root / "attempts/fetch_target/attempt_001/fulltext.md"
        target_result_rel = str(target_result.relative_to(root))
        target_fulltext_rel = str(target_fulltext.relative_to(root))
        target_attempt = {
            "attempt_id": "attempt_001",
            "attempt_dir": "attempts/fetch_target/attempt_001",
            "output_file": target_result_rel,
            "input_files": [],
            "artifact_files": [target_fulltext_rel],
            "result_sha256": _sha(target_result),
            "status": "completed",
        }
        state["target_patent"].update(
            {
                "status": "completed",
                "selected_result_file": target_result_rel,
                "selected_fulltext_file": target_fulltext_rel,
                "selected_result_sha256": _sha(target_result),
                "selected_fulltext_sha256": _sha(target_fulltext),
            }
        )
        state["tasks"]["target_patent"] = {
            "agent": "fetch",
            "status": "completed",
            "selected_attempt": "attempt_001",
            "attempts": [target_attempt],
        }

        # Add immutable hashes to the existing selected JSON attempts.  This
        # is the new completion gate's selected-result check; it does not
        # rewrite result payloads.
        for task in state["tasks"].values():
            for attempt in task.get("attempts", []):
                output = root / attempt["output_file"]
                if output.is_file() and attempt.get("status") in {"completed", "late_completed"}:
                    attempt["result_sha256"] = _sha(output)
                    if task.get("status") is None:
                        task["status"] = "completed"

        judge_path = root / "attempts/judge/attempt_001/result.json"
        feature_path = root / "attempts/feature/attempt_001/result.json"
        compare_path = root / "attempts/compare_D1/attempt_001/result.json"
        provenance = [
            {"path": str(path.relative_to(root)), "sha256": _sha(path)}
            for path in (root / "task_info.json", feature_path, compare_path)
        ]
        judge = json.loads(judge_path.read_text(encoding="utf-8"))
        judge.update(
            {
                "prior_art_cutoff_date": task_info["prior_art_cutoff_date"],
                "novelty_conclusion": "The selected Compare discloses the claim.",
                "inventive_step_conclusion": "No separate inventive-step combination is required.",
                "input_manifest": provenance,
                "evidence_manifest": provenance,
            }
        )
        _write_json(judge_path, judge)
        state["tasks"]["judge"]["attempts"][0]["result_sha256"] = _sha(judge_path)

        report_dir = root / "attempts/report/attempt_001"
        report_dir.mkdir(parents=True)
        report_path = report_dir / "report.md"
        report_path.write_text(
            "# 报告\n\n## 新颖性\n\n## 创造性\n\n## 检索\n\n"
            "## 最终结论\n\n当前证据支持已披露的结论。\n\n"
            "<!-- REPORT_END -->\n",
            encoding="utf-8",
        )
        judge_rel = str(judge_path.relative_to(root))
        judge_sha = _sha(judge_path)
        selected_evidence = [
            *provenance,
            {"path": judge_rel, "sha256": judge_sha},
        ]
        report_manifest = {
            "schema_version": 1,
            "contract_version": 6,
            "task_id": task_info["publication_number"],
            "publication_number": task_info["publication_number"],
            "failed_paper_fulltexts": [],
            "selected_evidence_manifest": selected_evidence,
            "selected_judge": {"path": judge_rel, "sha256": judge_sha},
            "judge_summary": {
                "claims_allowable": judge["claims_allowable"],
                "rejection_type": judge["rejection_type"],
                "novelty_conclusion": judge["novelty_conclusion"],
                "inventive_step_conclusion": judge["inventive_step_conclusion"],
            },
            "follow_up_search": {
                "required": False,
                "reason": "case_level_final_rejection",
                "suggestions": [],
            },
        }
        _write_json(report_dir / "report.json", report_manifest)
        (root / "report.md").write_bytes(report_path.read_bytes())
        (root / "report.json").write_bytes((report_dir / "report.json").read_bytes())
        report_attempt = {
            "attempt_id": "attempt_001",
            "attempt_dir": "attempts/report/attempt_001",
            "output_file": "attempts/report/attempt_001/report.md",
            "delivery_file": "report.md",
            "input_files": [
                "task_info.json",
                str(feature_path.relative_to(root)),
                str(compare_path.relative_to(root)),
                judge_rel,
            ],
            "artifact_files": ["attempts/report/attempt_001/report.json"],
            "result_sha256": _sha(report_path),
            "status": "completed",
        }
        state["tasks"]["report"] = {
            "agent": "report",
            "status": "completed",
            "selected_attempt": "attempt_001",
            "attempts": [report_attempt],
        }

        state.update(
            {
                "schema_version": 3,
                "contract_version": 6,
                "phase": "completed",
                "validation_contract": {"schema_revision": "r1", "build": "case-completion-test"},
                "coverage_gap_exists": False,
                "search_work_pending": False,
                "provider_calls_used": 0,
                "attempts_used": 0,
                "completed_substantive_rounds": 0,
                "web_search_loops": {
                    "novelty_search": {
                        "status": "not_needed",
                        "round_id": None,
                        "provider_status": None,
                        "provider_error": None,
                        "outcome": None,
                        "termination_reason": "no_gap",
                    }
                },
                "web_search_rounds": {},
                "barriers": {},
                "running_tasks": [],
            }
        )
        _write_json(state_path, state)
        return root

    def test_complete_selected_chain_is_accepted(self) -> None:
        root = self.make_case()
        result = VERIFY.verify_case_completion(root, include_receipt=True)
        self.assertTrue(result["valid"], result["errors"])
        self.assertEqual(result["receipt"]["schema_version"], "case-completion-receipt-v1")

    def test_prelaunch_superseded_history_is_quiescent(self) -> None:
        root = self.make_case()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        task = state["tasks"]["compare_D1"]
        selected_id = task["selected_attempt"]
        selected = next(item for item in task["attempts"] if item["attempt_id"] == selected_id)
        retired = copy.deepcopy(selected)
        retired.update(
            {
                "attempt_id": "attempt_000",
                "status": "superseded",
                "attempt_dir": "attempts/compare_D1/attempt_000",
                "output_file": "attempts/compare_D1/attempt_000/result.json",
                "error_code": "CONTRACT_CORRECTION_NOT_STARTED",
                "superseded_by_attempt": selected_id,
                "superseded_reason": "Pre-registered without runtime; superseded before invocation.",
                "supersession_authorization": {
                    "authorized_by": "user",
                    "scope": ["attempt_supersession", "contract_correction"],
                    "reason": "User authorized contract correction for the selected successor.",
                    "executor": "coordinator",
                },
            }
        )
        retired.pop("result_sha256", None)
        retired["artifact_files"] = []
        task["attempts"].insert(0, retired)
        _write_json(state_path, state)

        result = VERIFY.verify_case_completion(root)
        self.assertTrue(result["valid"], result["errors"])
        self.assertFalse(any(error["code"] == "TASK_ACTIVE" for error in result["errors"]))

    def test_active_round_stages_are_not_hidden_by_terminal_tasks(self) -> None:
        variants = (
            ("rounds", "c_running"),
            ("rounds", "d_running"),
            ("rounds", "f_running"),
            ("rounds", "a_running"),
            ("paper_rounds", "d_running"),
        )
        for container_name, status in variants:
            with self.subTest(container_name=container_name, status=status):
                self.tempdir.cleanup()
                self.tempdir = tempfile.TemporaryDirectory()
                root = self.make_case()
                state_path = root / "workflow_state.json"
                state = json.loads(state_path.read_text(encoding="utf-8"))
                state[container_name] = {
                    "round_001": {
                        "status": status,
                        "provider_calls_used": 0,
                        "attempts_used": 0,
                        "completed_substantive_rounds": 0,
                    }
                }
                _write_json(state_path, state)
                result = VERIFY.verify_case_completion(root)
                self.assertFalse(result["valid"], result["errors"])
                self.assertTrue(any(error["code"] == "RETRIEVAL_WORK" for error in result["errors"]))

    def test_active_document_fetch_or_compare_is_not_hidden_by_terminal_tasks(self) -> None:
        variants = (
            {"f_status": "running", "a_status": "not_started"},
            {"f_status": "success", "a_status": "running"},
            {"f_status": "success", "a_status": "not_started"},
            {"f_status": "success"},
        )
        for document in variants:
            with self.subTest(document=document):
                self.tempdir.cleanup()
                self.tempdir = tempfile.TemporaryDirectory()
                root = self.make_case()
                state_path = root / "workflow_state.json"
                state = json.loads(state_path.read_text(encoding="utf-8"))
                state["documents"] = {"D1": document}
                _write_json(state_path, state)
                result = VERIFY.verify_case_completion(root)
                self.assertFalse(result["valid"], result["errors"])
                self.assertTrue(any(error["code"] == "RETRIEVAL_WORK" for error in result["errors"]))

    def test_terminal_round_failure_and_optional_not_started_work_remain_valid(self) -> None:
        root = self.make_case()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["rounds"] = {
            "round_confirmed": {
                "status": "a_confirmed",
                "provider_calls_used": 0,
                "attempts_used": 0,
                "completed_substantive_rounds": 0,
            },
            "round_failed": {
                "status": "failed",
                "provider_calls_used": 0,
                "attempts_used": 0,
                "completed_substantive_rounds": 0,
            },
            "round_abandoned": {
                "status": "abandoned",
                "reason": "tool_failure",
                "provider_calls_used": 0,
                "attempts_used": 0,
                "completed_substantive_rounds": 0,
            },
        }
        state["documents"] = {
            "optional": {"f_status": "not_started", "a_status": "not_started"},
            "failed": {"f_status": "failed", "a_status": "not_started"},
            "partial_abandoned": {"f_status": "partial", "a_status": "abandoned"},
        }
        state["search_loops"]["gap_search"] = {"status": "not_started"}
        state["paper_search_loops"]["gap_search"] = {"status": "not_started"}
        state["web_search_loops"]["novelty_search"]["status"] = "not_started"
        _write_json(state_path, state)
        result = VERIFY.verify_case_completion(root)
        self.assertTrue(result["valid"], result["errors"])

    def test_phase_is_overview_only_when_selected_chain_is_quiescent(self) -> None:
        root = self.make_case()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["phase"] = "report"
        _write_json(state_path, state)
        result = VERIFY.verify_case_completion(root)
        self.assertTrue(result["valid"], result["errors"])

    def test_success_is_a_valid_target_projection_status(self) -> None:
        root = self.make_case()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["target_patent"]["status"] = "success"
        _write_json(state_path, state)
        result = VERIFY.verify_case_completion(root)
        self.assertTrue(result["valid"], result["errors"])

    def test_missing_target_task_rejects_pointer_only_completion(self) -> None:
        root = self.make_case()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        del state["tasks"]["target_patent"]
        _write_json(state_path, state)
        result = VERIFY.verify_case_completion(root)
        self.assertFalse(result["valid"])
        self.assertTrue(any(error["code"] == "TASK_SELECTION" for error in result["errors"]))

    def test_missing_target_attempt_rejects_selected_target(self) -> None:
        root = self.make_case()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["target_patent"]["attempts"] = []
        _write_json(state_path, state)
        result = VERIFY.verify_case_completion(root)
        self.assertFalse(result["valid"])
        self.assertTrue(any(error["code"] == "TASK_SELECTION" for error in result["errors"]))

    def test_duplicate_target_attempt_rejects_ambiguous_selection(self) -> None:
        root = self.make_case()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        target_task = state["tasks"]["target_patent"]
        target_task["attempts"].append(dict(target_task["attempts"][0]))
        _write_json(state_path, state)
        result = VERIFY.verify_case_completion(root)
        self.assertFalse(result["valid"])
        self.assertTrue(any(error["code"] == "TASK_SELECTION" for error in result["errors"]))

    def test_target_task_agent_status_and_hash_are_gated(self) -> None:
        for field, value, expected_code in (
            ("agent", "screen", "TASK_SELECTION"),
            ("status", "running", "TASK_SELECTION"),
            ("result_sha256", "0" * 64, "RESULT_HASH"),
        ):
            with self.subTest(field=field):
                self.tempdir.cleanup()
                self.tempdir = tempfile.TemporaryDirectory()
                root = self.make_case()
                state_path = root / "workflow_state.json"
                state = json.loads(state_path.read_text(encoding="utf-8"))
                if field == "result_sha256":
                    state["tasks"]["target_patent"]["attempts"][0][field] = value
                else:
                    state["tasks"]["target_patent"][field] = value
                _write_json(state_path, state)
                result = VERIFY.verify_case_completion(root)
                self.assertFalse(result["valid"])
                self.assertTrue(any(error["code"] == expected_code for error in result["errors"]), result["errors"])

    def test_phase_and_report_do_not_hide_running_attempt(self) -> None:
        root = self.make_case()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        report = state["tasks"]["report"]
        report["status"] = "running"
        report["selected_attempt"] = None
        report["attempts"][0]["status"] = "running"
        state["running_tasks"] = [{
            "task_key": "report",
            "agent": "report",
            "attempt_id": "attempt_001",
            "attempt_dir": "attempts/report/attempt_001",
            "output_file": "attempts/report/attempt_001/report.md",
            "input_files": report["attempts"][0]["input_files"],
            "status": "running",
        }]
        _write_json(state_path, state)
        result = VERIFY.verify_case_completion(root)
        self.assertFalse(result["valid"])
        self.assertTrue(any(error["code"] in {"RUNNING_TASKS", "TASK_ACTIVE", "REPORT_SELECTION"} for error in result["errors"]))

    def test_pending_search_work_rejects_even_with_completed_phase(self) -> None:
        root = self.make_case()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["search_work_pending"] = True
        _write_json(state_path, state)
        result = VERIFY.verify_case_completion(root)
        self.assertFalse(result["valid"])
        self.assertTrue(any(error["code"] == "SEARCH_WORK_PENDING" for error in result["errors"]))

    def test_open_barrier_rejects_even_when_report_is_published(self) -> None:
        root = self.make_case()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["barriers"] = {"manual_fulltext": {"status": "blocked", "external_doc_ids": ["NPL:paper-1"]}}
        _write_json(state_path, state)
        result = VERIFY.verify_case_completion(root)
        self.assertFalse(result["valid"])
        self.assertTrue(any(error["code"] == "BARRIERS" for error in result["errors"]))

    def test_root_report_must_equal_selected_attempt(self) -> None:
        root = self.make_case()
        (root / "report.md").write_text("tampered\n", encoding="utf-8")
        result = VERIFY.verify_case_completion(root)
        self.assertFalse(result["valid"])
        self.assertTrue(any(error["code"] == "REPORT_PUBLICATION" for error in result["errors"]))

    def test_selected_result_hash_is_checked(self) -> None:
        root = self.make_case()
        feature = root / "attempts/feature/attempt_001/result.json"
        payload = json.loads(feature.read_text(encoding="utf-8"))
        payload["atomic_features"][0]["feature_en"] = "tampered feature"
        _write_json(feature, payload)
        result = VERIFY.verify_case_completion(root)
        self.assertFalse(result["valid"])
        self.assertTrue(any(error["code"] in {"RESULT_HASH", "BASE_VALIDATOR"} for error in result["errors"]))

    def test_failure_disclosure_and_provisional_fields_are_not_replaced_by_positive_claim(self) -> None:
        root = self.make_case()
        manifest_path = root / "attempts/report/attempt_001/report.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["failed_paper_fulltexts"] = [{"status": "failed", "external_doc_id": "paper-1"}]
        _write_json(manifest_path, manifest)
        (root / "report.json").write_bytes(manifest_path.read_bytes())
        result = VERIFY.verify_case_completion(root)
        self.assertTrue(result["valid"], result["errors"])

    def test_cli_json_and_explicit_receipt_are_read_only(self) -> None:
        root = self.make_case()
        state_path = root / "workflow_state.json"
        before = state_path.read_bytes()
        receipt_path = Path(self.tempdir.name) / "receipt.json"
        completed = subprocess.run(
            [sys.executable, str(SCRIPT), "--task", str(root), "--json", "--receipt", str(receipt_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        output = json.loads(completed.stdout)
        self.assertTrue(output["valid"])
        self.assertTrue(receipt_path.is_file())
        self.assertEqual(json.loads(receipt_path.read_text(encoding="utf-8"))["schema_version"], "case-completion-receipt-v1")
        self.assertEqual(state_path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
