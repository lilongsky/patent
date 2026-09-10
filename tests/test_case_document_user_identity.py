"""Tests for reusing an existing user identity assertion for a case PDF."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.reply_test_helpers import ensure_selection_snapshots


ROOT = Path(__file__).resolve().parents[1]


def load_module(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


PREPARER = load_module("user_identity_preparer", "scripts/prepare_reply_inputs.py")
STARTER = load_module("user_identity_starter", "scripts/start_reply_case_document_attempt.py")
FETCH_VALIDATOR = load_module(
    "user_identity_fetch_validator",
    ".agents/skills/fetch-document/scripts/validate_fetch_result.py",
)
REPLY_VALIDATOR = load_module("user_identity_reply_validator", "scripts/validate_reply_round.py")


APPLICATION = "202310110050.4"
PUBLICATION_STYLE_APPLICATION = "CN202310110050.4A"
ROLE = "previous_office_action"
ROUND_ID = "oa_03_reply"
TASK_KEY = "case-document:oa_03:previous_office_action"


class CaseDocumentUserIdentityTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = (Path(self.tempdir.name) / "workspace" / APPLICATION).resolve()
        self.root.mkdir(parents=True)
        self.source = self.root.parent / "source"
        self.source.mkdir()
        self.old_preparer_workspace = PREPARER.WORKSPACE
        self.old_starter_workspace = STARTER.WORKSPACE
        PREPARER.WORKSPACE = self.root.parent.resolve()
        STARTER.WORKSPACE = self.root.parent.resolve()

        self.assertion = {
            "basis_type": "prior_user_explanation",
            "document_type": ROLE,
            "case_association": "same_case_workspace",
            "statement": "The user previously identified this PDF as the office action for this case.",
        }
        self.imported = PREPARER.prepare_inputs(
            self.root,
            APPLICATION,
            3,
            {
                ROLE: (self.write_source("oa.pdf", b"%PDF-1.7\nno application number"), "user_file"),
                "applicant_statement": (
                    self.write_source("statement.pdf", b"%PDF-1.7\nstatement"),
                    "user_file",
                ),
                "amended_claims": (self.write_source("claims.txt", b"1. device"), "user_file"),
                "original_publication": (
                    self.write_source("publication.txt", b"publication"),
                    "user_file",
                ),
            },
            user_identity_assertions={ROLE: self.assertion},
        )
        self.manifest = json.loads(
            (self.root / self.imported["manifest_file"]).read_text(encoding="utf-8")
        )
        self.entry = next(item for item in self.manifest["inputs"] if item["role"] == ROLE)
        self.state_path = self.root / "workflow_state.json"
        state = {
            "revision": 0,
            "contract_version": 5,
            "search_source_priority": {
                "status": "pending", "preferred": None, "fallback": None, "basis": None,
            },
            "search_gap_exists": False,
            "search_gap_source_files": [],
            "gap_source_routes": {},
            "search_loops": {"gap_search": {"status": "not_started"}},
            "paper_search_loops": {"gap_search": {"status": "not_started"}},
            "tasks": {},
            "running_tasks": [],
            "reply_rounds": {
                ROUND_ID: {
                    "notice_round": 3,
                    "application_number": APPLICATION,
                    "status": "input_ready",
                    "input_manifest_file": self.imported["manifest_file"],
                    "input_manifest_sha256": self.imported["manifest_sha256"],
                    "selected_case_documents": {},
                },
            },
        }
        ensure_selection_snapshots(self.root, state, PREPARER.SECURITY)
        self.write_state(state)

    def tearDown(self):
        PREPARER.WORKSPACE = self.old_preparer_workspace
        STARTER.WORKSPACE = self.old_starter_workspace
        self.tempdir.cleanup()

    def write_source(self, name: str, payload: bytes) -> Path:
        path = self.source / name
        path.write_bytes(payload)
        return path

    def read_state(self) -> dict:
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def write_state(self, state: dict) -> None:
        self.state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

    def start_and_build_result(
        self, *, user_identity_path: bool = True,
        application_number_observation: str = "not_present",
    ) -> tuple[dict, dict, dict, dict]:
        context = STARTER.start_attempt(self.state_path, 0, 3, ROLE, "attempt_001")
        verified = STARTER.verify_attempt(self.state_path, 3, ROLE, "attempt_001")
        state = self.read_state()
        attempt = state["tasks"][TASK_KEY]["attempts"][0]
        artifact = self.root / context["fulltext_output_file"]
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text("第3次审查意见通知书", encoding="utf-8")
        result_path = self.root / context["output_file"]
        result = FETCH_VALIDATOR.template_for_mode("case_document", FETCH_VALIDATOR.load_contract())
        identity = {
            "status": "passed",
            "expected_application_number": PUBLICATION_STYLE_APPLICATION,
            "observed_application_number": None if user_identity_path else PUBLICATION_STYLE_APPLICATION,
            "notice_round_applicability": "required",
            "expected_notice_round": 3,
            "observed_notice_round": 3,
            "evidence": (
                f"user identity assertion; PDF application number {application_number_observation}"
                if user_identity_path else "local PDF header"
            ),
        }
        if user_identity_path:
            identity.update({
                "identity_basis": "user_assertion",
                "application_number_observation": application_number_observation,
            })
        result.update({
            "task_key": TASK_KEY,
            "attempt_id": "attempt_001",
            "task_id": "CN117000001A",
            "status": "success",
            "method": "local_pdf_ocr",
            "file_path": context["fulltext_output_file"],
            "char_count": len("第3次审查意见通知书"),
            "attempts": [
                {"source": "local_pdf", "status": "success"},
                {"source": "paddleocr_vl", "status": "success"},
            ],
            "error_code": None,
            "error": None,
            "case_document_role": ROLE,
            "attempt_dir": context["attempt_dir"],
            "source_copy_path": self.entry["copy_path"],
            "source_copy_sha256": self.entry["copy_sha256"],
            # Exercise the shared comparison helper at the Fetch/selection boundary.
            "application_number": PUBLICATION_STYLE_APPLICATION,
            "reply_round_id": ROUND_ID,
            "notice_round": 3,
            "identity_check": identity,
            "ocr_source": "paddleocr_vl",
        })
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")

        result_sha = hashlib.sha256(result_path.read_bytes()).hexdigest()
        artifact_sha = hashlib.sha256(artifact.read_bytes()).hexdigest()
        task = state["tasks"][TASK_KEY]
        task["status"] = "completed"
        task["selected_attempt"] = "attempt_001"
        task["attempts"][0]["status"] = "completed"
        task["attempts"][0]["result_sha256"] = result_sha
        state["running_tasks"] = []
        if user_identity_path:
            result["identity_check"]["user_identity_assertion"] = attempt["user_identity_assertion"]
            result_path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
            result_sha = hashlib.sha256(result_path.read_bytes()).hexdigest()
            task["attempts"][0]["result_sha256"] = result_sha
        state["reply_rounds"][ROUND_ID]["selected_case_documents"] = {
            ROLE: {
                "task_key": TASK_KEY,
                "attempt_id": "attempt_001",
                "result_file": context["output_file"],
                "result_sha256": result_sha,
                "file_path": context["fulltext_output_file"],
                "file_sha256": artifact_sha,
            },
        }
        ensure_selection_snapshots(self.root, state, PREPARER.SECURITY)
        self.write_state(state)
        return result, state, attempt, verified

    def prepare_variant(self, name: str, assertion: dict) -> None:
        """Create a fresh case root for a compact parameterized identity run."""
        self.root = (Path(self.tempdir.name) / "workspace" / name).resolve()
        self.root.mkdir(parents=True)
        self.source = self.root.parent / f"source-{name}"
        self.source.mkdir()
        PREPARER.WORKSPACE = self.root.parent.resolve()
        STARTER.WORKSPACE = self.root.parent.resolve()
        self.assertion = assertion
        self.imported = PREPARER.prepare_inputs(
            self.root,
            APPLICATION,
            3,
            {
                ROLE: (self.write_source("oa.pdf", b"%PDF-1.7\nno application number"), "user_file"),
                "applicant_statement": (
                    self.write_source("statement.pdf", b"%PDF-1.7\nstatement"),
                    "user_file",
                ),
                "amended_claims": (self.write_source("claims.txt", b"1. device"), "user_file"),
                "original_publication": (
                    self.write_source("publication.txt", b"publication"),
                    "user_file",
                ),
            },
            user_identity_assertions={ROLE: assertion},
        )
        self.manifest = json.loads(
            (self.root / self.imported["manifest_file"]).read_text(encoding="utf-8")
        )
        self.entry = next(item for item in self.manifest["inputs"] if item["role"] == ROLE)
        self.state_path = self.root / "workflow_state.json"
        state = {
            "revision": 0,
            "contract_version": 5,
            "search_source_priority": {
                "status": "pending", "preferred": None, "fallback": None, "basis": None,
            },
            "search_gap_exists": False,
            "search_gap_source_files": [],
            "gap_source_routes": {},
            "search_loops": {"gap_search": {"status": "not_started"}},
            "paper_search_loops": {"gap_search": {"status": "not_started"}},
            "tasks": {},
            "running_tasks": [],
            "reply_rounds": {
                ROUND_ID: {
                    "notice_round": 3,
                    "application_number": APPLICATION,
                    "status": "input_ready",
                    "input_manifest_file": self.imported["manifest_file"],
                    "input_manifest_sha256": self.imported["manifest_sha256"],
                    "selected_case_documents": {},
                },
            },
        }
        ensure_selection_snapshots(self.root, state, PREPARER.SECURITY)
        self.write_state(state)

    def test_existing_assertion_flows_manifest_attempt_fetch_and_selection(self):
        manifest_assertion = self.entry["user_identity_assertion"]
        self.assertEqual(manifest_assertion["document_type"], ROLE)
        self.assertEqual(manifest_assertion["case_association"], "same_case_workspace")
        self.assertEqual(manifest_assertion["source_copy_path"], self.entry["copy_path"])
        self.assertEqual(manifest_assertion["source_copy_sha256"], self.entry["copy_sha256"])
        self.assertEqual(
            FETCH_VALIDATOR.normalize_application_number(manifest_assertion["application_number"]),
            FETCH_VALIDATOR.normalize_application_number(PUBLICATION_STYLE_APPLICATION),
        )

        result, state, attempt, verified = self.start_and_build_result()
        self.assertEqual(
            verified["user_identity_assertion"],
            self.read_state()["tasks"][TASK_KEY]["attempts"][0]["user_identity_assertion"],
        )
        self.assertEqual(
            self.read_state()["tasks"][TASK_KEY]["attempts"][0]["user_identity_assertion"]["attempt_id"],
            "attempt_001",
        )
        self.assertEqual(
            attempt["user_identity_assertion"],
            state["tasks"][TASK_KEY]["attempts"][0]["user_identity_assertion"],
        )

        errors = FETCH_VALIDATOR.validate_result(
            result,
            "case_document",
            TASK_KEY,
            "attempt_001",
            result["file_path"],
            self.root,
            self.root / result["attempt_dir"] / "result.json",
            registered_attempt=attempt,
        )
        self.assertEqual(errors, [], errors)

        errors = []
        checked_manifest, _hashes = REPLY_VALIDATOR.validate_manifest(
            self.root,
            ROUND_ID,
            state["reply_rounds"][ROUND_ID],
            errors,
        )
        self.assertEqual(errors, [], errors)
        selected = REPLY_VALIDATOR.validate_selected_case_documents(
            self.root,
            state,
            ROUND_ID,
            state["reply_rounds"][ROUND_ID],
            checked_manifest,
            require_all=False,
            errors=errors,
        )
        self.assertEqual(errors, [], errors)
        self.assertEqual(selected[ROLE], result["file_path"])

    def test_user_assertion_rejects_real_observation_conflict_and_wrong_attempt(self):
        result, _state, attempt, _verified = self.start_and_build_result()
        result["identity_check"]["observed_application_number"] = "CN202310110051.4A"
        errors = FETCH_VALIDATOR.validate_result(
            result,
            "case_document",
            TASK_KEY,
            "attempt_001",
            result["file_path"],
            self.root,
            self.root / result["attempt_dir"] / "result.json",
            registered_attempt=attempt,
        )
        self.assertTrue(any("observed_application_number=null" in error for error in errors), errors)

        result["identity_check"]["observed_application_number"] = None
        wrong_attempt = dict(attempt)
        wrong_attempt["attempt_id"] = "attempt_002"
        errors = FETCH_VALIDATOR.validate_result(
            result,
            "case_document",
            TASK_KEY,
            "attempt_001",
            result["file_path"],
            self.root,
            self.root / result["attempt_dir"] / "result.json",
            registered_attempt=wrong_attempt,
        )
        self.assertTrue(any("attempt_id" in error for error in errors), errors)

    def test_user_assertion_requires_registered_attempt_and_exact_material_binding(self):
        result, _state, attempt, _verified = self.start_and_build_result()

        unregistered_attempt = dict(attempt)
        unregistered_attempt.pop("user_identity_assertion", None)
        errors = FETCH_VALIDATOR.validate_result(
            result,
            "case_document",
            TASK_KEY,
            "attempt_001",
            result["file_path"],
            self.root,
            self.root / result["attempt_dir"] / "result.json",
            registered_attempt=unregistered_attempt,
        )
        self.assertTrue(any("missing from the registered attempt" in error for error in errors), errors)

        assertion = result["identity_check"]["user_identity_assertion"]
        assertion["source_copy_sha256"] = "0" * 64
        errors = FETCH_VALIDATOR.validate_result(
            result,
            "case_document",
            TASK_KEY,
            "attempt_001",
            result["file_path"],
            self.root,
            self.root / result["attempt_dir"] / "result.json",
            registered_attempt=attempt,
        )
        self.assertTrue(any("source_copy_sha256" in error for error in errors), errors)

        assertion["source_copy_sha256"] = attempt["user_identity_assertion"]["source_copy_sha256"]
        assertion["case_document_role"] = "applicant_statement"
        errors = FETCH_VALIDATOR.validate_result(
            result,
            "case_document",
            TASK_KEY,
            "attempt_001",
            result["file_path"],
            self.root,
            self.root / result["attempt_dir"] / "result.json",
            registered_attempt=attempt,
        )
        self.assertTrue(any("case_document_role" in error for error in errors), errors)

    def test_cli_rejects_self_declared_user_basis_without_workflow_registration(self):
        """The standalone validator must not accept a result's self-declared basis."""
        result, _state, _attempt, _verified = self.start_and_build_result()
        self.state_path.unlink()
        result_path = self.root / result["attempt_dir"] / "result.json"
        completed = subprocess.run(
            [
                sys.executable,
                str(ROOT / ".agents/skills/fetch-document/scripts/validate_fetch_result.py"),
                "--workspace-root", str(self.root),
                "--result-file", str(result_path),
                "--mode", "case_document",
                "--task-key", TASK_KEY,
                "--attempt-id", "attempt_001",
                "--fulltext-output-file", result["file_path"],
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertRegex(
            (completed.stdout + completed.stderr).lower(),
            r"registered|workflow_state|attempt",
        )

    def test_manifest_assertion_does_not_force_user_path_when_pdf_observes_match(self):
        """A later readable PDF identity may use the ordinary observed path."""
        result, state, attempt, _verified = self.start_and_build_result(user_identity_path=False)
        errors = FETCH_VALIDATOR.validate_result(
            result,
            "case_document",
            TASK_KEY,
            "attempt_001",
            result["file_path"],
            self.root,
            self.root / result["attempt_dir"] / "result.json",
            registered_attempt=attempt,
        )
        self.assertEqual(errors, [], errors)

        errors = []
        checked_manifest, _hashes = REPLY_VALIDATOR.validate_manifest(
            self.root, ROUND_ID, state["reply_rounds"][ROUND_ID], errors
        )
        selected = REPLY_VALIDATOR.validate_selected_case_documents(
            self.root,
            state,
            ROUND_ID,
            state["reply_rounds"][ROUND_ID],
            checked_manifest,
            require_all=False,
            errors=errors,
        )
        self.assertEqual(errors, [], errors)
        self.assertEqual(selected[ROLE], result["file_path"])

    def test_renamed_filename_and_unreadable_identity_variants_pass(self):
        """Both accepted user-basis forms support the no-visible-number path."""
        for index, (basis_type, observation) in enumerate((
            ("renamed_filename", "not_present"),
            ("prior_user_explanation", "unreadable"),
        )):
            with self.subTest(basis_type=basis_type, observation=observation):
                self.prepare_variant(
                    f"variant_{index}",
                    {
                        "basis_type": basis_type,
                        "document_type": ROLE,
                        "case_association": "same_case_workspace",
                        "statement": "The user identified this PDF as the office action for this case.",
                    },
                )
                result, _state, attempt, _verified = self.start_and_build_result(
                    application_number_observation=observation
                )
                errors = FETCH_VALIDATOR.validate_result(
                    result,
                    "case_document",
                    TASK_KEY,
                    "attempt_001",
                    result["file_path"],
                    self.root,
                    self.root / result["attempt_dir"] / "result.json",
                    registered_attempt=attempt,
                )
                self.assertEqual(errors, [], errors)


if __name__ == "__main__":
    unittest.main()
