"""Coordinator-owned Paper service failure closes with exact zero-call evidence."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "paper_failure_fixture", ROOT / "tests" / "test_coordinator_v7_paper_dispatch.py"
)
assert SPEC and SPEC.loader
FIXTURE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(FIXTURE)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class CoordinatorV7PaperFailureTest(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = FIXTURE.CoordinatorV7PaperDispatchTest()
        self.fixture.setUp()
        self.case = self.fixture.case
        capture_helpers = self.case.checkout / "mcp_servers_mac"
        capture_helpers.mkdir()
        shutil.copy2(ROOT / "mcp_servers_mac" / "mcp_workspace.py", capture_helpers / "mcp_workspace.py")
        self.round_id = "paper_round_001"
        self.fixture.open_paper_round(self.round_id, "novelty_search")
        self.dispatch = self.case.run_action("start", {
            "agent": "paper", "round_id": self.round_id,
            "executor": {"mode": "coordinator", "execution_id": "paper-local-zero-call"},
        })["dispatch"]
        self.task_key = self.dispatch["task_key"]
        self.attempt_id = self.dispatch["attempt_id"]
        self.attempt = self.case.read_state()["tasks"][self.task_key]["attempts"][0]
        self.attempt_dir = self.attempt["attempt_dir"]

    def tearDown(self) -> None:
        self.fixture.tearDown()

    def write_json(self, relative: str, value: object) -> bytes:
        path = self.case.case / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        data = (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
        path.write_bytes(data)
        return data

    def prepare_failure(self, *, status: str = "failed_mcp_unavailable") -> tuple[dict, dict[str, bytes]]:
        logs = f"{self.attempt_dir}/logs"
        receipts = f"{logs}/capture_receipts.json"
        receipt_bytes = self.write_json(receipts, {
            "schema_version": "paper-aminer-receipt-manifest-v1",
            "task_key": self.task_key, "attempt_id": self.attempt_id, "receipts": [],
        })
        ledger = f"{logs}/call_ledger.json"
        summary = f"{logs}/call_ledger_summary.json"
        built = subprocess.run([
            "python3", str(self.case.checkout / "scripts" / "build_paper_call_ledger.py"),
            "--workspace-root", str(self.case.case),
            "--attempt-dir", str(self.case.case / self.attempt_dir),
            "--task-key", self.task_key, "--attempt-id", self.attempt_id,
            "--receipts-file", str(self.case.case / receipts),
            "--ledger-file", str(self.case.case / ledger),
            "--summary-file", str(self.case.case / summary),
        ], capture_output=True, text=True, check=False)
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        summary_value = json.loads(built.stdout)
        ledger_bytes = (self.case.case / ledger).read_bytes()
        summary_bytes = (self.case.case / summary).read_bytes()
        files = {receipts: receipt_bytes, ledger: ledger_bytes, summary: summary_bytes}
        info = (self.case.case / "task_info.json").read_bytes()
        feature_path = "attempts/feature/attempt_001/result.json"
        feature = (self.case.case / feature_path).read_bytes()
        result = {
            "task_id": self.case.case.name,
            "task_key": self.task_key, "attempt_id": self.attempt_id,
            "round_id": self.round_id, "paper_search_goal": "novelty_search",
            "status": status, "error": {"code": "failed_mcp_unavailable", "message": "AMiner MCP unavailable locally"},
            "prior_art_cutoff_date": self.dispatch["prior_art_cutoff_date"],
            "input_manifest": [
                {"path": "task_info.json", "sha256": sha(info)},
                {"path": feature_path, "sha256": sha(feature)},
            ],
            "evidence_manifest": [{"path": path, "sha256": sha(data)} for path, data in files.items()],
            "query_plan": [{"query": "controlled unavailable service query", "purpose": "novelty_search"}],
            "candidate_count": 0, "doi_present_count": 0, "doi_missing_count": 0,
            "logs": summary_value["logs"], "api_calls": summary_value["api_calls"],
            "call_ledger": summary_value["call_ledger"],
            "paper_call_ledger_version": 1, "paper_call_capture_version": 1,
            "capture_manifest": {"result_file": summary, "sha256": sha(summary_bytes)},
        }
        files[self.attempt["output_file"]] = self.write_json(self.attempt["output_file"], result)
        return result, files

    def end(self, *, failure_code: str = "failed_mcp_unavailable", success: bool = True) -> dict:
        return self.case.run_action("intervene", {
            "kind": "end_local_execution", "task_key": self.task_key,
            "attempt_id": self.attempt_id, "terminal_status": "failed",
            "failure_code": failure_code, "reason": "validated local AMiner MCP unavailable",
        }, success=success)

    def test_zero_call_failure_ends_without_selection_or_native_termination(self) -> None:
        _result, files = self.prepare_failure()
        ended = self.end()
        self.assertEqual(ended["status"], "execution_ended")
        state = self.case.read_state()
        task = state["tasks"][self.task_key]
        attempt = task["attempts"][0]
        self.assertEqual(task["status"], "failed")
        self.assertIsNone(task["selected_attempt"])
        self.assertEqual(attempt["status"], "failed")
        self.assertEqual(attempt["result_sha256"], sha(files[self.attempt["output_file"]]))
        self.assertEqual(attempt["provider_calls_used"], 0)
        self.assertEqual(attempt["artifact_files"], list(files)[:-1])
        self.assertEqual(attempt["paper_evidence_artifacts"], [
            {"path": path, "sha256": sha(data)} for path, data in list(files.items())[:-1]
        ])
        self.assertEqual(attempt["execution_ended"]["result_sha256"], attempt["result_sha256"])
        self.assertEqual(attempt["execution_ended"]["evidence"], "local coordinator execution ended")
        self.assertNotIn("runtime_task_id", attempt["execution_ended"])
        self.assertFalse(any(marker.get("task_key") == self.task_key for marker in state["running_tasks"]))
        self.assertEqual(state["paper_rounds"][self.round_id]["status"], "failed")
        self.assertEqual(state["paper_rounds"][self.round_id]["provider_calls_used"], 0)
        self.assertEqual(state["provider_calls_used"], 0)
        self.assertEqual(state["paper_search_loops"]["novelty_search"]["status"], "failed")
        self.assertEqual(state["paper_search_loops"]["novelty_search"]["termination_reason"], "failed_mcp_unavailable")
        self.assertFalse(any(item.get("agent") == "pscreen" for item in state["tasks"].values()))
        self.assertIsInstance(self.case.run_action("inspect"), dict)
        for relative, data in files.items():
            self.assertEqual((self.case.case / relative).read_bytes(), data)

    def test_capability_failure_without_official_capture_is_rejected(self) -> None:
        rejected = self.end(success=False)
        self.assertIn("official zero-call result", rejected["error"])
        self.assertEqual(self.case.read_state()["tasks"][self.task_key]["status"], "running")

    def test_success_status_cannot_use_failure_terminalization(self) -> None:
        self.prepare_failure(status="completed")
        rejected = self.end(success=False)
        self.assertIn("failed_mcp_unavailable", rejected["error"])
        self.assertEqual(self.case.read_state()["tasks"][self.task_key]["status"], "running")

    def test_changed_ledger_bytes_rejected_without_state_mutation(self) -> None:
        _result, files = self.prepare_failure()
        ledger = next(path for path in files if path.endswith("/call_ledger.json"))
        (self.case.case / ledger).write_bytes(files[ledger] + b" ")
        rejected = self.end(success=False)
        self.assertIn("Paper", rejected["error"])
        state = self.case.read_state()
        self.assertEqual(state["tasks"][self.task_key]["status"], "running")
        self.assertTrue(any(marker.get("task_key") == self.task_key for marker in state["running_tasks"]))


if __name__ == "__main__":
    unittest.main()
