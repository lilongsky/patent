"""Exact accepted normalization sources remain usable after a retry."""
from __future__ import annotations

import importlib.util
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("normalization_history_acceptance", ROOT / "tests/test_coordinator_v7_acceptance.py")
FIXTURE = importlib.util.module_from_spec(spec)
spec.loader.exec_module(FIXTURE)


class NormalizationHistoryAcceptanceTest(unittest.TestCase):
    def setUp(self):
        self.fixture = FIXTURE.CoordinatorV7AcceptanceTest("runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.fixture.install_legacy_selected_review_basis()
        source = self.fixture.temp_root / "normalization-source.pdf"
        source.write_bytes(b"%PDF-1.4 controlled normalization fixture\n")
        registered = self.fixture.run_action("register-material", {"source": str(source), "source_kind": "file", "source_type": "user", "purposes": ["document_review"], "requested_actions": ["fetch", "compare"], "required_by": "user_explicit_all"})
        self.material_id = registered["material_id"]
        self.first = self.normalize("first")
        state = self.fixture.read_state()
        self.candidate_id = next(key for key, item in state["coordination"]["candidates"].items() if item["material_id"] == self.material_id)
        self.artifact = state["coordination"]["candidates"][self.candidate_id]["source_artifact"]
        self.fixture.run_action("intervene", {"kind": "reopen_selection", "task_key": self.first["task_key"], "reason": "retry normalization from the same registered source"})
        self.second = self.normalize("retry")

    def normalize(self, label, text=None):
        f = self.fixture
        dispatch = f.run_action("start", {"agent": "fetch", "mode": "material_normalization", "material_id": self.material_id, "purpose": "document_review", "executor": {"mode": "coordinator", "execution_id": "normalization-history-" + label}})["dispatch"]
        attempt = next(item for item in f.read_state()["tasks"][dispatch["task_key"]]["attempts"] if item["attempt_id"] == dispatch["attempt_id"])
        material = f.read_state()["coordination"]["materials"][self.material_id]
        text = text or "# Registered citation\n\nPublication CN115034454A.\n"
        fulltext = attempt["fulltext_output_file"]
        (f.case / fulltext).write_text(text, encoding="utf-8")
        result = {"task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"], "task_id": FIXTURE.PUBLICATION, "mode": "material_normalization", "status": "success", "method": "existing_file", "file_path": fulltext, "char_count": len(text), "attempts": [{"source": "existing_file", "status": "success", "raw_evidence_path": material["path"], "raw_evidence_sha256": material["sha256"]}], "error_code": None, "error": None, "fetch_contract_version": 7, "source": attempt["source"], "purpose": "document_review", "fulltext_sha256": FIXTURE._sha(text.encode())}
        (f.case / attempt["output_file"]).write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        f.run_action("accept", {"task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"]})
        return dispatch

    def start_fetch(self, *, success=True):
        return self.fixture.run_action("start", {"agent": "fetch", "candidate_id": self.candidate_id, "purpose": "document_review", "executor": {"mode": "coordinator", "execution_id": "normalization-history-candidate"}}, success=success)

    def test_original_source_starts_and_validates_after_same_bytes_retry(self):
        f = self.fixture
        state = f.read_state()
        material = state["coordination"]["materials"][self.material_id]
        self.assertNotEqual(material["normalization"]["normalized_file"], self.artifact["path"])
        self.assertEqual(state["coordination"]["candidates"][self.candidate_id]["source_artifact"], self.artifact)
        before = {path: (f.case / path).read_bytes() for path in (self.artifact["path"], self.first["output_file"], material["normalization"]["normalized_file"])}
        # Manual candidate registration shares the exact historical source
        # contract and must not retarget its quote to the newer retry path.
        f.run_action("register-candidate", state["coordination"]["candidates"][self.candidate_id])
        dispatch = self.start_fetch()["dispatch"]
        self.assertIn(self.artifact["path"], dispatch["role_io"]["input_files"])
        self.assertNotIn(material["normalization"]["normalized_file"], dispatch["role_io"]["input_files"])
        f.write_candidate_fetch_receipt(dispatch["task_key"], dispatch["attempt_id"])
        accepted = f.run_action("accept", {"task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"]})
        self.assertEqual(accepted["status"], "accepted")
        self.assertEqual(f.read_state()["coordination"]["candidates"][self.candidate_id]["source_artifact"], self.artifact)
        for path, data in before.items():
            self.assertEqual((f.case / path).read_bytes(), data)

    def test_pending_original_candidate_survives_different_current_normalization(self):
        f = self.fixture
        f.run_action("intervene", {"kind": "reopen_selection", "task_key": self.second["task_key"], "reason": "accept another normalized extraction while prior candidates remain pending"})
        self.normalize("different", "# Different extraction\n\nPublication CN115659845A.\n")
        dispatch = self.start_fetch()["dispatch"]
        self.assertIn(self.artifact["path"], dispatch["role_io"]["input_files"])
        f.write_candidate_fetch_receipt(dispatch["task_key"], dispatch["attempt_id"])
        self.assertEqual(f.run_action("accept", {"task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"]})["status"], "accepted")

    def test_unregistered_history_cannot_start(self):
        f = self.fixture
        state = f.read_state()
        state["coordination"]["materials"][self.material_id]["normalization_history"] = []
        f.write_state(state)
        before = f.state_path.read_bytes()
        rejected = self.start_fetch(success=False)
        self.assertIn("exact registered current or historical normalization", rejected["error"])
        self.assertEqual(f.state_path.read_bytes(), before)

    def test_tampered_historical_result_cannot_start(self):
        f = self.fixture
        (f.case / self.first["output_file"]).write_text("{}\n")
        before = f.state_path.read_bytes()
        rejected = self.start_fetch(success=False)
        self.assertIn("exact registered current or historical normalization", rejected["error"])
        self.assertEqual(f.state_path.read_bytes(), before)

    def test_tampered_original_source_bytes_cannot_start(self):
        f = self.fixture
        (f.case / self.artifact["path"]).write_text("changed source\n")
        before = f.state_path.read_bytes()
        rejected = self.start_fetch(success=False)
        self.assertIn("candidate source material hash differs", rejected["error"])
        self.assertEqual(f.state_path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
