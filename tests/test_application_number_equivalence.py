"""Regression tests for application-number spelling across reply boundaries.

The reply workflow keeps the user supplied spelling in immutable payloads, so
every boundary must compare identities semantically.  In particular,
``202310110050.4`` and ``CN202310110050.4A`` identify the same application;
the ``CN`` prefix and publication-style trailing ``A`` are formatting around
the application token, while a changed digit remains a different identity.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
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


FETCH_GOOGLE = load_module(
    "equivalence_fetch_google", ".agents/skills/fetch-document/scripts/fetch_google_patent.py"
)
FETCH_VALIDATOR = load_module(
    "equivalence_fetch_validator", ".agents/skills/fetch-document/scripts/validate_fetch_result.py"
)
PREPARER = load_module("equivalence_prepare_inputs", "scripts/prepare_reply_inputs.py")
REPLY_VALIDATOR = load_module("equivalence_reply_validator", "scripts/validate_reply_round.py")


APPLICATION_WITHOUT_PREFIX = "202310110050.4"
APPLICATION_WITH_PREFIX_AND_SUFFIX = "CN202310110050.4A"


class ApplicationNumberEquivalenceTest(unittest.TestCase):
    def test_fetch_html_accepts_cn_prefix_and_trailing_a(self):
        html = """
        <dd itemprop="publicationNumber">CN117000001A</dd>
        <dd itemprop="applicationNumber">CN202310110050.4A</dd>
        <section itemprop="abstract">A</section>
        <section itemprop="description">D</section>
        <section itemprop="claims">1. C</section>
        """

        _markdown, metadata = FETCH_GOOGLE.parse_patent_html(
            html,
            "CN117000001A",
            "https://patents.google.com/patent/CN117000001A/en",
            APPLICATION_WITHOUT_PREFIX,
        )

        self.assertEqual(metadata["application_identity_status"], "passed")
        self.assertTrue(metadata["complete"])

    def test_normalization_remains_fail_closed_for_changed_digit(self):
        self.assertEqual(
            FETCH_VALIDATOR.normalize_application_number(APPLICATION_WITHOUT_PREFIX),
            FETCH_VALIDATOR.normalize_application_number(APPLICATION_WITH_PREFIX_AND_SUFFIX),
        )
        self.assertNotEqual(
            FETCH_VALIDATOR.normalize_application_number(APPLICATION_WITHOUT_PREFIX),
            FETCH_VALIDATOR.normalize_application_number("CN202310110051.4A"),
        )
        self.assertTrue(
            FETCH_VALIDATOR.application_numbers_equal(
                APPLICATION_WITHOUT_PREFIX, APPLICATION_WITH_PREFIX_AND_SUFFIX
            )
        )
        self.assertFalse(FETCH_VALIDATOR.application_numbers_equal("CN", ""))
        self.assertFalse(
            FETCH_VALIDATOR.application_numbers_equal(
                APPLICATION_WITHOUT_PREFIX, "CN202310110051.4A"
            )
        )

    def test_reply_manifest_accepts_equivalent_application_spelling(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "case"
            root.mkdir(parents=True)
            old_workspace = PREPARER.WORKSPACE
            # macOS exposes /tmp through /private/tmp; the production helper
            # compares resolved paths when enforcing workspace/<case>.
            PREPARER.WORKSPACE = root.parent.resolve()
            try:
                source = root.parent / "source"
                source.mkdir()
                inputs = {
                    "previous_office_action": (source / "oa.pdf", "user_file"),
                    "applicant_statement": (source / "statement.pdf", "user_file"),
                    "amended_claims": (source / "claims.txt", "user_file"),
                    "original_publication": (source / "publication.txt", "user_file"),
                }
                inputs["previous_office_action"][0].write_bytes(b"%PDF-1.7\nOA")
                inputs["applicant_statement"][0].write_bytes(b"%PDF-1.7\nstatement")
                inputs["amended_claims"][0].write_text("1. device", encoding="utf-8")
                inputs["original_publication"][0].write_text("publication", encoding="utf-8")
                imported = PREPARER.prepare_inputs(
                    root, APPLICATION_WITHOUT_PREFIX, 3, inputs
                )
                round_state = {
                    "notice_round": 3,
                    "application_number": APPLICATION_WITH_PREFIX_AND_SUFFIX,
                    "input_manifest_file": imported["manifest_file"],
                    "input_manifest_sha256": imported["manifest_sha256"],
                }
                state = {"reply_rounds": {"oa_03_reply": round_state}}
                ensure_selection_snapshots(root, state, PREPARER.SECURITY)
                errors: list[str] = []
                manifest, hashes = REPLY_VALIDATOR.validate_manifest(
                    root, "oa_03_reply", round_state, errors
                )
                self.assertEqual(errors, [], errors)
                self.assertIsNotNone(manifest)
                self.assertEqual(hashes.keys(), {
                    "previous_office_action", "applicant_statement", "amended_claims",
                    "original_publication",
                })
            finally:
                PREPARER.WORKSPACE = old_workspace

    def test_reply_result_identity_accepts_equivalent_application_spelling(self):
        errors: list[str] = []
        REPLY_VALIDATOR.validate_identity(
            {
                "reply_round_id": "oa_03_reply",
                "notice_round": 3,
                "application_number": APPLICATION_WITHOUT_PREFIX,
                "input_manifest_file": "manifest.json",
                "input_manifest_sha256": "manifest-sha",
                "input_hashes": {"role": "hash"},
            },
            Path("result.json"),
            "oa_03_reply",
            {
                "notice_round": 3,
                "application_number": APPLICATION_WITH_PREFIX_AND_SUFFIX,
                "input_manifest_file": "manifest.json",
                "input_manifest_sha256": "manifest-sha",
            },
            {"role": "hash"},
            errors,
        )
        self.assertEqual(errors, [], errors)

    def test_selected_case_document_accepts_equivalent_application_spelling(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "case"
            root.mkdir(parents=True)
            old_workspace = PREPARER.WORKSPACE
            PREPARER.WORKSPACE = root.parent.resolve()
            try:
                source = root.parent / "source"
                source.mkdir()
                inputs = {
                    "previous_office_action": (source / "oa.pdf", "user_file"),
                    "applicant_statement": (source / "statement.pdf", "user_file"),
                    "amended_claims": (source / "claims.txt", "user_file"),
                    "original_publication": (source / "publication.txt", "user_file"),
                }
                inputs["previous_office_action"][0].write_bytes(b"%PDF-1.7\nOA")
                inputs["applicant_statement"][0].write_bytes(b"%PDF-1.7\nstatement")
                inputs["amended_claims"][0].write_text("1. device", encoding="utf-8")
                inputs["original_publication"][0].write_text("publication", encoding="utf-8")
                imported = PREPARER.prepare_inputs(
                    root, APPLICATION_WITHOUT_PREFIX, 3, inputs
                )
                manifest = json.loads(
                    (root / imported["manifest_file"]).read_text(encoding="utf-8")
                )
                entry = next(
                    item for item in manifest["inputs"]
                    if item["role"] == "previous_office_action"
                )
                attempt_dir = "attempts/case_document_oa_03_previous_office_action/attempt_001"
                result_path = root / attempt_dir / "result.json"
                artifact = root / attempt_dir / "normalized.md"
                artifact.parent.mkdir(parents=True)
                artifact.write_text("第3次审查意见通知书", encoding="utf-8")
                result = FETCH_VALIDATOR.template_for_mode(
                    "case_document", FETCH_VALIDATOR.load_contract()
                )
                result.update({
                    "task_key": "case-document:oa_03:previous_office_action",
                    "attempt_id": "attempt_001",
                    "task_id": "CN117000001A",
                    "status": "success",
                    "method": "local_pdf_text",
                    "file_path": str(artifact.relative_to(root)),
                    "char_count": len(artifact.read_text(encoding="utf-8")),
                    "attempts": [{"source": "local_pdf", "status": "success"}],
                    "error_code": None,
                    "error": None,
                    "case_document_role": "previous_office_action",
                    "attempt_dir": attempt_dir,
                    "source_copy_path": entry["copy_path"],
                    "source_copy_sha256": entry["copy_sha256"],
                    "application_number": APPLICATION_WITHOUT_PREFIX,
                    "reply_round_id": "oa_03_reply",
                    "notice_round": 3,
                    "identity_check": {
                        "status": "passed",
                        "expected_application_number": APPLICATION_WITH_PREFIX_AND_SUFFIX,
                        "observed_application_number": APPLICATION_WITH_PREFIX_AND_SUFFIX,
                        "notice_round_applicability": "required",
                        "expected_notice_round": 3,
                        "observed_notice_round": 3,
                        "evidence": "local header",
                    },
                    "ocr_source": "native_text",
                })
                result_path.parent.mkdir(parents=True, exist_ok=True)
                result_path.write_text(json.dumps(result), encoding="utf-8")
                result_sha = hashlib.sha256(result_path.read_bytes()).hexdigest()
                artifact_sha = hashlib.sha256(artifact.read_bytes()).hexdigest()
                task_key = result["task_key"]
                pointer = {
                    "task_key": task_key,
                    "attempt_id": "attempt_001",
                    "result_file": str(result_path.relative_to(root)),
                    "result_sha256": result_sha,
                    "file_path": str(artifact.relative_to(root)),
                    "file_sha256": artifact_sha,
                }
                round_state = {
                    "notice_round": 3,
                    "application_number": APPLICATION_WITH_PREFIX_AND_SUFFIX,
                    "input_manifest_file": imported["manifest_file"],
                    "input_manifest_sha256": imported["manifest_sha256"],
                    "selected_case_documents": {
                        "previous_office_action": pointer,
                    },
                }
                state = {
                    "tasks": {
                        task_key: {
                            "agent": "fetch",
                            "reply_round_id": "oa_03_reply",
                            "selected_attempt": "attempt_001",
                            "attempts": [{
                                "attempt_id": "attempt_001",
                                "status": "completed",
                                "attempt_dir": attempt_dir,
                                "output_file": str(result_path.relative_to(root)),
                                "result_sha256": result_sha,
                            }],
                        },
                    },
                    "reply_rounds": {"oa_03_reply": round_state},
                }
                ensure_selection_snapshots(root, state, PREPARER.SECURITY)
                errors: list[str] = []
                checked_manifest, _hashes = REPLY_VALIDATOR.validate_manifest(
                    root, "oa_03_reply", round_state, errors
                )
                self.assertEqual(errors, [], errors)
                normalized = REPLY_VALIDATOR.validate_selected_case_documents(
                    root,
                    state,
                    "oa_03_reply",
                    round_state,
                    checked_manifest,
                    require_all=False,
                    errors=errors,
                )
                self.assertEqual(errors, [], errors)
                self.assertEqual(normalized["previous_office_action"], str(artifact.relative_to(root)))
            finally:
                PREPARER.WORKSPACE = old_workspace


if __name__ == "__main__":
    unittest.main()
