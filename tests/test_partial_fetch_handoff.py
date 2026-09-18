"""Portable acceptance checks for a partial historical Fetch handoff.

The fixture is synthetic and lives below a temporary directory in the local
workspace.  The real replay case is audited separately by the development
report; it is deliberately never imported by this test module.
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TOOL = "mcp__web_history__check_web_history"
TASK_KEY = "fetch_NPL_web_fixture"
ATTEMPT_ID = "attempt_001"
URL = "https://example.test/fixture"
RESULT_REL = f"attempts/{TASK_KEY}/{ATTEMPT_ID}/result.json"
RECEIPT_REL = f"attempts/{TASK_KEY}/{ATTEMPT_ID}/web_history/result.json"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


FETCH_VALIDATOR = _load_module(
    "portable_partial_fetch_validate_result",
    ROOT / ".agents/skills/fetch-document/scripts/validate_fetch_result.py",
)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _json_pointer_token(value: str) -> str:
    return value.replace("~", "~0").replace("/", "~1")


class PortableFixture:
    """One synthetic Fetch attempt with an immutable incomplete receipt."""

    def __init__(self, holder: tempfile.TemporaryDirectory[str]) -> None:
        self.holder = holder
        self.root = Path(holder.name)
        self.state_path = self.root / "workflow_state.json"
        self.result_path = self.root / RESULT_REL
        self.receipt_path = self.root / RECEIPT_REL
        self.task_attempt = {
            "attempt_id": ATTEMPT_ID,
            "attempt_dir": str(Path(RESULT_REL).parent),
            "output_file": RESULT_REL,
            "input_files": [],
            "artifact_files": [RESULT_REL, RECEIPT_REL],
            "status": "running",
        }
        self._build()

    @classmethod
    def create(cls) -> "PortableFixture":
        workspace = ROOT / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        holder = tempfile.TemporaryDirectory(dir=workspace, prefix=".partial-fetch-")
        fixture = cls(holder)
        return fixture

    def _build(self) -> None:
        receipt = {
            "schema_version": 1,
            "tool": TOOL,
            "query": {
                "url": URL,
                "prior_art_cutoff_date": "20240201",
                "mode": "find_pre_cutoff_version",
                "cutoff_timezone": "Asia/Shanghai",
                "claimed_publication_date": None,
                "claimed_date_evidence": None,
                "derived_utc_bounds": {
                    "start_utc": None,
                    "end_utc_exclusive": "2024-01-31T16:00:00Z",
                },
            },
            "archive_status": "incomplete",
            "provider_results": [
                {"provider": "common_crawl", "status": "incomplete"},
            ],
            "snapshots": [],
            "selected_snapshot": None,
            "coverage": {
                "cc_batch_limit": 12,
                "cc_batches_queried": 0,
                "wayback_capture_attempts": 0,
                "common_crawl_capture_attempts": 0,
                "complete": False,
                "stop_reason": "synthetic incomplete receipt",
            },
            "artifacts": [],
            "next_cursor": None,
        }
        _write_json(self.receipt_path, receipt)
        receipt_sha = _sha(self.receipt_path)

        # Keep the WebSearch pointer shape in the result.  The result validator
        # checks the exact candidate URL; this portable test does not invoke a
        # provider or revalidate the separate WebSearch source contract.
        result = {
            "task_key": TASK_KEY,
            "attempt_id": ATTEMPT_ID,
            "task_id": "NPL:web_fixture",
            "mode": "external_document",
            "status": "partial",
            "method": "archive_snapshot",
            "file_path": None,
            "char_count": None,
            "attempts": [
                {
                    "source": TOOL,
                    "status": "partial",
                    "archive_status": "incomplete",
                    "error_code": "web_history_archive_incomplete",
                }
            ],
            "error_code": "web_history_archive_incomplete",
            "error": "historical archive lookup incomplete",
            "external_doc_id": "web_fixture",
            "source_type": "web_search",
            "source_path": URL,
            "web_history_contract_version": 1,
            "archive_evidence": {
                "result_file": RECEIPT_REL,
                "result_sha256": receipt_sha,
                "selected_snapshot_id": None,
            },
            "web_search_binding": {
                "result_file": "attempts/web_search/attempt_001/result.json",
                "result_sha256": "0" * 64,
                "round_id": "web_round_001",
                "candidate_id": "web:q1:0",
                "url": URL,
            },
            "ocr_bridge": None,
            "current_page_publication_date": None,
            "current_page_publication_date_evidence": None,
        }
        _write_json(self.result_path, result)
        self.result = result

        state_attempt = copy.deepcopy(self.task_attempt)
        self.state = {
            "contract_version": 6,
            "revision": 1,
            "prior_art_cutoff_date": "20240201",
            "tasks": {
                TASK_KEY: {
                    "agent": "fetch",
                    "mode": "external_document",
                    "task_key": TASK_KEY,
                    "doc_id": "NPL:web_fixture",
                    "external_doc_id": "web_fixture",
                    "source_type": "web_search",
                    "status": "running",
                    "selected_attempt": None,
                    "attempts": [state_attempt],
                }
            },
            "running_tasks": [
                {
                    "task_key": TASK_KEY,
                    "attempt_id": ATTEMPT_ID,
                    "agent": "fetch",
                    "status": "running",
                    "attempt_dir": state_attempt["attempt_dir"],
                    "output_file": RESULT_REL,
                    "input_files": [],
                }
            ],
        }
        _write_json(self.state_path, self.state)

    def validate_result(self, result: dict | None = None) -> list[str]:
        candidate = self.result if result is None else result
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        task = state["tasks"][TASK_KEY]
        attempt = next(item for item in task["attempts"] if item["attempt_id"] == ATTEMPT_ID)
        return FETCH_VALIDATOR.validate_result(
            candidate,
            "external_document",
            TASK_KEY,
            ATTEMPT_ID,
            None,
            self.root,
            self.result_path,
            registered_attempt=attempt,
            workflow_state=state,
        )

    def completion_operations(self, *, selected_attempt: str | None) -> list[dict]:
        token = _json_pointer_token(TASK_KEY)
        return [
            {"op": "replace", "path": f"/tasks/{token}/status", "value": "completed"},
            {
                "op": "add",
                "path": f"/tasks/{token}/attempts/0/result_sha256",
                "value": _sha(self.result_path),
            },
            {
                "op": "replace",
                "path": f"/tasks/{token}/attempts/0/status",
                "value": "completed",
            },
            {
                "op": "replace",
                "path": f"/tasks/{token}/selected_attempt",
                "value": selected_attempt,
            },
            {"op": "remove", "path": "/running_tasks/0"},
        ]

    def run_cli(self, operations: list[dict]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts/update_workflow_state.py"),
                "--state",
                str(self.state_path),
                "--expected-revision",
                "1",
                "--ops-json",
                json.dumps(operations, separators=(",", ":")),
            ],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )


class PartialFetchHandoffTest(unittest.TestCase):
    def test_portable_incomplete_receipt_is_accepted_without_selection(self):
        fixture = PortableFixture.create()
        try:
            self.assertEqual(fixture.validate_result(), [])
            self.assertIsNone(fixture.result["archive_evidence"]["selected_snapshot_id"])
            self.assertIsNone(fixture.result["file_path"])
        finally:
            fixture.holder.cleanup()

    def test_valid_partial_completion_registers_hash_and_keeps_selected_null(self):
        fixture = PortableFixture.create()
        try:
            completed = fixture.run_cli(fixture.completion_operations(selected_attempt=None))
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(json.loads(completed.stdout)["revision"], 2)
            state = json.loads(fixture.state_path.read_text(encoding="utf-8"))
            task = state["tasks"][TASK_KEY]
            self.assertEqual(task["status"], "completed")
            self.assertIsNone(task["selected_attempt"])
            self.assertEqual(task["attempts"][0]["status"], "completed")
            self.assertEqual(task["attempts"][0]["result_sha256"], _sha(fixture.result_path))
            self.assertEqual(state["running_tasks"], [])
            self.assertEqual(fixture.validate_result(), [])
        finally:
            fixture.holder.cleanup()

    def test_partial_selection_is_rejected_before_write_and_preserves_state_bytes(self):
        fixture = PortableFixture.create()
        try:
            before = fixture.state_path.read_bytes()
            before_sha = _sha(fixture.state_path)
            rejected = fixture.run_cli(fixture.completion_operations(selected_attempt=ATTEMPT_ID))
            self.assertNotEqual(rejected.returncode, 0, rejected.stdout)
            self.assertEqual(fixture.state_path.read_bytes(), before)
            self.assertEqual(_sha(fixture.state_path), before_sha)
            self.assertNotIn("recovery_marker", json.loads(fixture.state_path.read_text(encoding="utf-8")))
        finally:
            fixture.holder.cleanup()

    def test_partial_selected_snapshot_and_fulltext_are_rejected(self):
        fixture = PortableFixture.create()
        try:
            selected = copy.deepcopy(fixture.result)
            selected["archive_evidence"]["selected_snapshot_id"] = "forged-snapshot"
            selected_errors = fixture.validate_result(selected)
            self.assertTrue(
                any("selected_snapshot" in error or "selected archive snapshot" in error for error in selected_errors),
                selected_errors,
            )

            fulltext = copy.deepcopy(fixture.result)
            fulltext["file_path"] = RESULT_REL.replace("result.json", "fulltext.md")
            fulltext["char_count"] = 1
            fulltext_errors = fixture.validate_result(fulltext)
            self.assertIn("non-success result requires null file_path", fulltext_errors)
        finally:
            fixture.holder.cleanup()

    def test_status_error_and_receipt_archive_status_mismatches_are_rejected(self):
        fixture = PortableFixture.create()
        try:
            status_mismatch = copy.deepcopy(fixture.result)
            status_mismatch["attempts"][0]["status"] = "failed"
            self.assertTrue(fixture.validate_result(status_mismatch))

            archive_mismatch = copy.deepcopy(fixture.result)
            archive_mismatch["attempts"][0]["archive_status"] = "no_match"
            self.assertTrue(fixture.validate_result(archive_mismatch))

            error_mismatch = copy.deepcopy(fixture.result)
            error_mismatch["error_code"] = None
            self.assertTrue(fixture.validate_result(error_mismatch))

            receipt = json.loads(fixture.receipt_path.read_text(encoding="utf-8"))
            receipt["archive_status"] = "no_match"
            _write_json(fixture.receipt_path, receipt)
            receipt_status_mismatch = copy.deepcopy(fixture.result)
            receipt_status_mismatch["archive_evidence"]["result_sha256"] = _sha(fixture.receipt_path)
            self.assertTrue(fixture.validate_result(receipt_status_mismatch))
        finally:
            fixture.holder.cleanup()


if __name__ == "__main__":
    unittest.main()
