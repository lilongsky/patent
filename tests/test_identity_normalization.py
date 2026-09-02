"""Table-driven regression tests for shared identity normalization root.

Covers:
  - normalize_application_number formatting variants (dot, whitespace, full-width punctuation)
  - normalize_doc_id formatting variants (whitespace, full-width spaces)
  - Case-document identity_check comparison uses normalizers (integration)
  - Fail-closed: genuinely different digit identities do not compare equal
"""
import hashlib
import importlib.util
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).parents[1] / ".agents/skills/fetch-document/scripts/validate_fetch_result.py"
SPEC = importlib.util.spec_from_file_location("validate_fetch_result", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader
SPEC.loader.exec_module(MODULE)


class NormalizeApplicationNumberTest(unittest.TestCase):
    """normalize_application_number strips formatting-only separators."""

    def _normalize(self, raw):
        return MODULE.normalize_application_number(raw)

    def test_app_number_variants_compare_equal(self):
        """Dot, whitespace, full-width punctuation — all collapse to digit-only."""
        cases = [
            # (a, b, expect_equal, description)
            ("202310293663.6", "2023102936636", True, "dot vs plain digits"),
            ("202310293663.6", "202310293663.6", True, "identical with dot"),
            ("2023102936636",  "2023102936636", True, "identical plain digits"),
            ("CN202310293663.6", "2023102936636", True, "CN-prefixed with dot vs plain"),
            ("CN202310293663.6", "202310293663.6", True, "CN-prefixed vs dotted"),
            ("202310293663．6", "2023102936636", True, "full-width dot (U+FF0E) vs plain"),
            ("202310293663.6", "202310293663．6", True, "dot vs full-width dot"),
            ("202310293663 6", "2023102936636", True, "whitespace vs plain"),
            (" 202310293663.6 ", "2023102936636", True, "surrounding whitespace"),
            # Genuinely different digit identities — fail-closed
            ("202310293663.6", "202310293663.7", False, "different last digit"),
            ("202310293663.6", "202310293662.6", False, "different middle digit"),
            ("202310293663.6", "202410293663.6", False, "different leading digit"),
            ("202310293663.6", "", False, "non-empty vs empty"),
        ]
        for a, b, expect_equal, desc in cases:
            with self.subTest(desc=desc):
                na, nb = self._normalize(a), self._normalize(b)
                are_equal = na == nb
                self.assertEqual(are_equal, expect_equal,
                                 f"{desc}: normalize({a!r})={na!r} vs ({b!r})={nb!r}")


class NormalizeDocIdTest(unittest.TestCase):
    """normalize_doc_id strips whitespace/punctuation preserving CN prefix."""

    def _normalize(self, raw):
        return MODULE.normalize_doc_id(raw)

    def test_publication_variants_compare_equal(self):
        cases = [
            ("CN116306637A", "CN116306637A", True, "identical"),
            ("CN116306637A", "CN 116306637 A", True, "spaces"),
            ("CN116306637A", "CN  116306637  A", True, "multiple spaces"),
            ("CN116306637A", "cn116306637a", True, "lowercase"),
            ("CN116306637A", "CN116306637A", True, "exact match"),
            ("CN　116306637　A", "CN116306637A", True, "full-width spaces (U+3000)"),
            # Genuinely different
            ("CN116306637A", "CN116306637B", False, "different kind code"),
            ("CN116306637A", "CN116306638A", False, "different serial"),
            ("CN116306637A", "CN116306637", False, "missing kind code"),
        ]
        for a, b, expect_equal, desc in cases:
            with self.subTest(desc=desc):
                na, nb = self._normalize(a), self._normalize(b)
                are_equal = na == nb
                self.assertEqual(are_equal, expect_equal,
                                 f"{desc}: normalize_doc_id({a!r})={na!r} vs ({b!r})={nb!r}")


class CaseDocumentIdentityNormalizationIntegrationTest(unittest.TestCase):
    """The case_document validator must use normalize_application_number
    for the identity_check application_number comparisons (lines 331-334)."""

    def _build_result(self, identity_expected_app, identity_observed_app, result_app_number):
        """Construct a minimal valid case_document result dict."""
        content = b"%PDF-1.7\ncase document content"
        digest = hashlib.sha256(content).hexdigest()
        root = Path(self._tmpdir)
        source_dir = root / "reply_rounds/oa_03_reply/inputs/previous_office_action"
        source_dir.mkdir(parents=True)
        copied = source_dir / f"{digest}.pdf"
        copied.write_bytes(content)
        artifact = root / "attempts/case_document_oa_03_previous_office_action/attempt_001/artifacts/normalized.md"
        artifact.parent.mkdir(parents=True)
        artifact.write_text("notice body text", encoding="utf-8")

        result = MODULE.template_for_mode("case_document", MODULE.load_contract())
        result.update({
            "task_key": "case-document:oa_03:previous_office_action",
            "attempt_id": "attempt_001",
            "task_id": "CN2024000001A",
            "status": "success",
            "method": "local_pdf_ocr",
            "file_path": str(artifact.relative_to(root)),
            "char_count": len("notice body text"),
            "attempts": [
                {"source": "local_pdf", "status": "success"},
                {"source": "paddleocr_vl", "status": "success"},
            ],
            "error_code": None,
            "error": None,
            "case_document_role": "previous_office_action",
            "source_copy_path": str(copied.relative_to(root)),
            "source_copy_sha256": digest,
            "application_number": result_app_number,
            "reply_round_id": "oa_03_reply",
            "attempt_dir": "attempts/case_document_oa_03_previous_office_action/attempt_001",
            "notice_round": 3,
            "identity_check": {
                "status": "passed",
                "expected_application_number": identity_expected_app,
                "observed_application_number": identity_observed_app,
                "notice_round_applicability": "required",
                "expected_notice_round": 3,
                "observed_notice_round": 3,
                "evidence": "local notice QA",
            },
            "ocr_source": "paddleocr_vl",
        })
        return result, root

    def test_casedoc_accepts_dotted_app_number(self):
        """202310293663.6 vs 2023102936636 must compare equal."""
        with tempfile.TemporaryDirectory() as d:
            self._tmpdir = d
            result, root = self._build_result(
                identity_expected_app="202310293663.6",
                identity_observed_app="202310293663.6",
                result_app_number="2023102936636",
            )
            errors = MODULE.validate_result(
                result, "case_document", result["task_key"], "attempt_001",
                result["file_path"], root,
            )
            self.assertEqual(errors, [],
                             f"unexpected errors: {errors}")

    def test_casedoc_accepts_fullwidth_punctuation(self):
        """202310293663．6 (U+FF0E) vs 2023102936636 must compare equal."""
        with tempfile.TemporaryDirectory() as d:
            self._tmpdir = d
            result, root = self._build_result(
                identity_expected_app="202310293663．6",
                identity_observed_app="202310293663．6",
                result_app_number="2023102936636",
            )
            errors = MODULE.validate_result(
                result, "case_document", result["task_key"], "attempt_001",
                result["file_path"], root,
            )
            self.assertEqual(errors, [],
                             f"unexpected errors: {errors}")

    def test_casedoc_accepts_cn_prefixed_app_number(self):
        """CN202310293663.6 vs 2023102936636 must compare equal (CN stripped)."""
        with tempfile.TemporaryDirectory() as d:
            self._tmpdir = d
            result, root = self._build_result(
                identity_expected_app="CN202310293663.6",
                identity_observed_app="CN202310293663.6",
                result_app_number="2023102936636",
            )
            errors = MODULE.validate_result(
                result, "case_document", result["task_key"], "attempt_001",
                result["file_path"], root,
            )
            self.assertEqual(errors, [],
                             f"unexpected errors: {errors}")

    def test_casedoc_rejects_different_digit_identity(self):
        """202310293663.6 vs 202310293662.6 must NOT compare equal (fail-closed)."""
        with tempfile.TemporaryDirectory() as d:
            self._tmpdir = d
            result, root = self._build_result(
                identity_expected_app="202310293663.6",
                identity_observed_app="202310293663.6",
                result_app_number="202310293662.6",
            )
            errors = MODULE.validate_result(
                result, "case_document", result["task_key"], "attempt_001",
                result["file_path"], root,
            )
            self.assertTrue(
                any("identity_check does not match" in e for e in errors),
                f"expected fail-closed rejection, got: {errors}",
            )

    def test_casedoc_rejects_empty_normalized_identity(self):
        """Formatting-only input must not make empty normalized identities equal."""
        with tempfile.TemporaryDirectory() as d:
            self._tmpdir = d
            result, root = self._build_result(
                identity_expected_app="CN",
                identity_observed_app="CN",
                result_app_number="CN",
            )
            errors = MODULE.validate_result(
                result, "case_document", result["task_key"], "attempt_001",
                result["file_path"], root,
            )
            self.assertTrue(
                any("identity_check does not match" in e for e in errors),
                f"expected empty normalized identity rejection, got: {errors}",
            )


if __name__ == "__main__":
    unittest.main()
