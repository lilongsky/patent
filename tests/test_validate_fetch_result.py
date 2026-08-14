import importlib.util
import hashlib
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).parents[1] / ".claude/skills/fetch-document/scripts/validate_fetch_result.py"
SPEC = importlib.util.spec_from_file_location("validate_fetch_result", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader
SPEC.loader.exec_module(MODULE)


class ValidateFetchResultTest(unittest.TestCase):
    def test_paper_template_contains_canonical_fields(self):
        template = MODULE.template_for_mode("paper_doi", MODULE.load_contract())
        for field in (
            "task_id", "method", "char_count", "identity_check", "error_code", "error"
        ):
            self.assertIn(field, template)

    def test_success_requires_complete_attempt_and_exact_artifact(self):
        with tempfile.TemporaryDirectory() as directory:
            cwd = Path(directory)
            artifact = cwd / "fulltext.md"
            artifact.write_text("paper text", encoding="utf-8")
            result = MODULE.template_for_mode("paper_doi", MODULE.load_contract())
            result.update({
                "task_key": "fetch:NPL:p1",
                "attempt_id": "attempt_001",
                "task_id": "task_1",
                "doc_id": "NPL:p1",
                "external_doc_id": "p1",
                "source_type": "scholar_paper",
                "doi": "10.1/example",
                "title": "Example",
                "downloaded_file": "paper.pdf",
                "status": "success",
                "method": "annas_article_download_ocr",
                "file_path": "fulltext.md",
                "char_count": 10,
                "attempts": [{"source": "annas_article_download", "status": "success"}],
                "error_code": None,
                "error": None,
                "identity_check": {
                    "status": "passed",
                    "expected_title": "Example",
                    "observed_title": "Example",
                    "observed_doi": "10.1/example",
                    "evidence": "header"
                },
            })
            self.assertEqual(
                MODULE.validate_result(
                    result, "paper_doi", "fetch:NPL:p1", "attempt_001", "fulltext.md", cwd
                ),
                [],
            )

    def test_success_does_not_accept_artifact_outside_workspace(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace" / "CN1A"
            workspace.mkdir(parents=True)
            (root / "fulltext.md").write_text("paper text", encoding="utf-8")
            result = {
                "task_key": "fetch:CN2A", "attempt_id": "attempt_001",
                "task_id": "CN1A", "mode": "comparative_docs", "status": "success",
                "method": "google_patents_html", "file_path": "fulltext.md",
                "char_count": 10, "attempts": [{"source": "google_patents", "status": "success"}],
                "error_code": None, "error": None, "batch_id": "fetch_CN2A",
                "doc_id": "CN2A", "source_round_id": "round:1",
                "search_goal": "novelty_search", "d_result_file": "screen.json",
                "publication_date": "20200101", "filing_date": "20190101",
                "priority_dates": ["20190101"], "has_formula": False, "formula_count": 0,
            }
            errors = MODULE.validate_result(
                result, "comparative_docs", "fetch:CN2A", "attempt_001",
                "fulltext.md", workspace,
            )
            self.assertIn("formal artifact is missing", errors)

    def test_application_number_target_requires_discovery_and_matched_page_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            artifact = root / "fulltext.md"
            artifact.write_text("complete text", encoding="utf-8")
            result = MODULE.template_for_mode("target_patent", MODULE.load_contract())
            result.update({
                "task_key": "target_patent", "attempt_id": "attempt_001", "task_id": "CN117000001A",
                "doc_id": "CN117000001A", "batch_id": None, "patent_title": "Example",
                "publication_date": "20240101", "filing_date": "20230322", "priority_dates": ["20230322"],
                "has_formula": False, "formula_count": 0, "claims_count": 1,
                "claims_section": {"status": "complete", "source": "selected_fulltext", "claim_count": 1, "claim_numbers": [1], "section_boundary": "eof"},
                "status": "success", "method": "google_patents_html",
                "file_path": "fulltext.md", "char_count": len("complete text"), "error_code": None, "error": None,
                "attempts": [
                    {"source": "google_patents_application_discovery", "status": "success"},
                    {"source": "google_patents", "status": "success", "application_identity_status": "mismatch"},
                ],
                "requested_application_number": "202310293663.6",
                "resolved_publication_number": "CN117000001A",
                "observed_application_number": "CN202310293663.6",
                "application_identity_status": "passed",
            })
            errors = MODULE.validate_result(result, "target_patent", "target_patent", "attempt_001", "fulltext.md", root)
            self.assertTrue(any("page identity attempt" in error for error in errors))
            wrong_task_id = dict(result)
            wrong_task_id["task_id"] = "202310293663.6"
            self.assertTrue(any("task_id must equal resolved publication" in error for error in MODULE.validate_result(
                wrong_task_id, "target_patent", "target_patent", "attempt_001", "fulltext.md", root
            )))
            result["attempts"][1]["application_identity_status"] = "passed"
            result["observed_application_number"] = "202300000000.0"
            self.assertTrue(any("observed_application_number mismatch" in error for error in MODULE.validate_result(result, "target_patent", "target_patent", "attempt_001", "fulltext.md", root)))

    def test_comparative_contract_allows_local_pdf_ocr(self):
        methods = MODULE.load_contract()["modes"]["comparative_docs"]["methods"]
        self.assertIn("local_pdf_ocr", methods)

    def test_target_application_identity_accepts_known_publication_with_matched_page(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            artifact = root / "fulltext.md"
            artifact.write_text("complete text", encoding="utf-8")
            result = MODULE.template_for_mode("target_patent", MODULE.load_contract())
            result.update({
                "task_key": "target_patent", "attempt_id": "attempt_001", "task_id": "CN117000001A",
                "doc_id": "CN117000001A", "batch_id": None, "patent_title": "Example",
                "publication_date": "20240101", "filing_date": "20230322", "priority_dates": ["20230322"],
                "has_formula": False, "formula_count": 0, "claims_count": 1,
                "claims_section": {"status": "complete", "source": "selected_fulltext", "claim_count": 1, "claim_numbers": [1], "section_boundary": "eof"},
                "status": "success", "method": "google_patents_html",
                "file_path": "fulltext.md", "char_count": len("complete text"), "error_code": None, "error": None,
                "attempts": [
                    {"source": "google_patents_application_discovery", "status": "success"},
                    {"source": "google_patents", "status": "success", "application_identity_status": "passed"},
                ],
                "requested_application_number": "202310293663.6",
                "resolved_publication_number": "CN117000001A",
                "observed_application_number": "CN202310293663.6",
                "application_identity_status": "passed",
            })
            self.assertEqual(MODULE.validate_result(result, "target_patent", "target_patent", "attempt_001", "fulltext.md", root), [])
            direct = dict(result)
            direct["attempts"] = [result["attempts"][1]]
            self.assertEqual(MODULE.validate_result(direct, "target_patent", "target_patent", "attempt_001", "fulltext.md", root), [])
            direct["attempts"] = []
            self.assertTrue(any("page identity attempt" in error for error in MODULE.validate_result(direct, "target_patent", "target_patent", "attempt_001", "fulltext.md", root)))
            direct["attempts"] = [result["attempts"][1]]
            legacy = dict(result)
            for field in ("requested_application_number", "resolved_publication_number", "observed_application_number", "application_identity_status"):
                legacy.pop(field)
            self.assertEqual(MODULE.validate_result(legacy, "target_patent", "target_patent", "attempt_001", "fulltext.md", root), [])
            result["observed_application_number"] = "202300000000.0"
            self.assertTrue(any("observed_application_number mismatch" in error for error in MODULE.validate_result(result, "target_patent", "target_patent", "attempt_001", "fulltext.md", root)))
            result.update({"application_identity_status": "mismatch", "status": "partial", "file_path": None, "char_count": None})
            result["attempts"] = [{"source": "google_patents_application_discovery", "status": "success"}]
            self.assertTrue(any("page identity attempt" in error for error in MODULE.validate_result(result, "target_patent", "target_patent", "attempt_001", "fulltext.md", root)))
            direct["application_identity_status"] = "no_match"
            direct["status"] = "partial"
            direct["file_path"] = None
            direct["char_count"] = None
            self.assertTrue(any("discovery-only" in error for error in MODULE.validate_result(direct, "target_patent", "target_patent", "attempt_001", None, root)))

    def test_target_application_identity_accepts_only_verified_local_public_pdf(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.pdf"
            source.write_bytes(b"%PDF-1.4\nlocal public PDF")
            artifact = root / "fulltext.md"
            artifact.write_text("complete text", encoding="utf-8")
            result = MODULE.template_for_mode("target_patent", MODULE.load_contract())
            result.update({
                "task_key": "target_patent", "attempt_id": "attempt_001", "task_id": "CN117000001A",
                "doc_id": "CN117000001A", "batch_id": None, "patent_title": "Example",
                "publication_date": None, "filing_date": None, "priority_dates": [],
                "has_formula": False, "formula_count": 0, "claims_count": 1,
                "claims_section": {"status": "complete", "source": "selected_fulltext", "claim_count": 1, "claim_numbers": [1], "section_boundary": "eof"},
                "status": "success", "method": "public_pdf",
                "file_path": "fulltext.md", "char_count": len("complete text"), "error_code": None, "error": None,
                "attempts": [{
                    "source": "local_public_pdf", "status": "success", "application_identity_status": "passed",
                    "source_copy_path": "input.pdf", "source_copy_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                    "observed_publication_number": "CN117000001A", "expected_title": "Example", "observed_title": "Example",
                }, {"source": "pypdf", "status": "success"}],
                "requested_application_number": "202310293663.6",
                "resolved_publication_number": "CN117000001A",
                "observed_application_number": "CN202310293663.6",
                "application_identity_status": "passed",
            })
            self.assertEqual(MODULE.validate_result(result, "target_patent", "target_patent", "attempt_001", "fulltext.md", root), [])
            result["attempts"][0]["source_copy_sha256"] = "0" * 64
            self.assertIn("local public PDF source hash mismatch", MODULE.validate_result(result, "target_patent", "target_patent", "attempt_001", "fulltext.md", root))
            result["attempts"] = [{"source": "local_public_pdf", "status": "success"}]
            self.assertTrue(any("identity attempt" in error for error in MODULE.validate_result(result, "target_patent", "target_patent", "attempt_001", "fulltext.md", root)))

    def test_local_pdf_ocr_rejects_online_attempts(self):
        for source in (
            "epo_mcp", "google_patents_pdf", "WebSearch", "WebFetch", "public_pdf"
        ):
            with self.subTest(source=source):
                errors = MODULE.validate_result(
                    {
                        "mode": "comparative_docs",
                        "task_key": "fetch_CN2A",
                        "attempt_id": "attempt_001",
                        "method": "local_pdf_ocr",
                        "attempts": [{"source": source, "status": "failed"}],
                    },
                    "comparative_docs",
                    "fetch_CN2A",
                    "attempt_001",
                    None,
                    Path("/tmp"),
                )
                self.assertTrue(any(
                    error.startswith(
                        "local_pdf_ocr attempts must use only local PDF or OCR sources"
                    )
                    for error in errors
                ))

    def test_local_pdf_ocr_accepts_declared_local_sources(self):
        errors = MODULE.validate_result(
            {
                "mode": "comparative_docs",
                "task_key": "fetch_CN2A",
                "attempt_id": "attempt_001",
                "method": "local_pdf_ocr",
                "attempts": [
                    {"source": "local_pdf", "status": "success"},
                    {"source": "paddleocr_vl", "status": "success"},
                ],
            },
            "comparative_docs",
            "fetch_CN2A",
            "attempt_001",
            None,
            Path("/tmp"),
        )
        self.assertFalse(any(
            error.startswith(
                "local_pdf_ocr attempts must use only local PDF or OCR sources"
            )
            for error in errors
        ))

    def test_case_document_requires_local_identity_checked_immutable_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "reply_rounds/oa_03_reply/inputs/previous_office_action"
            source.mkdir(parents=True)
            content = b"%PDF-1.7\nlocal office action"
            digest = hashlib.sha256(content).hexdigest()
            copied = source / f"{digest}.pdf"
            copied.write_bytes(content)
            artifact = root / "attempts/case_document_oa_03_previous_office_action/attempt_001/artifacts/normalized.md"
            artifact.parent.mkdir(parents=True)
            artifact.write_text("通知书正文", encoding="utf-8")
            result = MODULE.template_for_mode("case_document", MODULE.load_contract())
            result.update({
                "task_key": "case-document:oa_03:previous_office_action",
                "attempt_id": "attempt_001",
                "task_id": "CN2024000001A",
                "status": "success",
                "method": "local_pdf_ocr",
                "file_path": str(artifact.relative_to(root)),
                "char_count": len("通知书正文"),
                "attempts": [
                    {"source": "local_pdf", "status": "success"},
                    {"source": "paddleocr_vl", "status": "success"},
                ],
                "error_code": None,
                "error": None,
                "case_document_role": "previous_office_action",
                "attempt_dir": "attempts/case_document_oa_03_previous_office_action/attempt_001",
                "source_copy_path": str(copied.relative_to(root)),
                "source_copy_sha256": digest,
                "application_number": "CN2024000001A",
                "reply_round_id": "oa_03_reply",
                "notice_round": 3,
                "identity_check": {
                    "status": "passed",
                    "expected_application_number": "CN2024000001A",
                    "observed_application_number": "CN2024000001A",
                    "notice_round_applicability": "required",
                    "expected_notice_round": 3,
                    "observed_notice_round": 3,
                    "evidence": "local notice header",
                },
                "ocr_source": "paddleocr_vl",
            })
            self.assertEqual(
                MODULE.validate_result(
                    result, result["mode"], result["task_key"], "attempt_001",
                    result["file_path"], root,
                ),
                [],
            )

    def test_case_document_rejects_remote_source_or_duplicate_deepseek_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "reply_rounds/oa_03_reply/inputs/previous_office_action"
            source.mkdir(parents=True)
            content = b"%PDF-1.7\nlocal office action"
            digest = hashlib.sha256(content).hexdigest()
            copied = source / f"{digest}.pdf"
            copied.write_bytes(content)
            result = MODULE.template_for_mode("case_document", MODULE.load_contract())
            result.update({
                "task_key": "case-document:oa_03:previous_office_action",
                "attempt_id": "attempt_001",
                "task_id": "CN2024000001A",
                "status": "partial",
                "method": "local_pdf_ocr",
                "file_path": None,
                "char_count": None,
                "attempts": [
                    {"source": "WebFetch", "status": "failed"},
                    {"source": "deepseek_ocr_2", "status": "failed"},
                    {"source": "deepseek_ocr_2", "status": "failed"},
                ],
                "error_code": "OCR_UNAVAILABLE",
                "error": "redacted",
                "case_document_role": "previous_office_action",
                "source_copy_path": str(copied.relative_to(root)),
                "source_copy_sha256": digest,
                "application_number": "CN2024000001A",
                "notice_round": 3,
                "identity_check": None,
                "ocr_source": "deepseek_ocr_2",
            })
            errors = MODULE.validate_result(
                result, "case_document", result["task_key"], "attempt_001", None, root
            )
            self.assertTrue(any("must stay local" in error for error in errors))
            self.assertTrue(any("at most one" in error for error in errors))

    def test_case_document_non_round_roles_use_explicit_not_applicable_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "reply_rounds/oa_03_reply/inputs/original_claims"
            source.mkdir(parents=True)
            content = b"1. original claim"
            digest = hashlib.sha256(content).hexdigest()
            copied = source / f"{digest}.txt"
            copied.write_bytes(content)
            artifact = root / "attempts/case_document_oa_03_original_claims/attempt_001/artifacts/normalized.md"
            artifact.parent.mkdir(parents=True)
            artifact.write_text("原始权利要求", encoding="utf-8")
            result = MODULE.template_for_mode("case_document", MODULE.load_contract())
            result.update({
                "task_key": "case-document:oa_03:original_claims", "attempt_id": "attempt_001",
                "task_id": "CN2024000001A", "status": "success", "method": "local_text",
                "file_path": str(artifact.relative_to(root)), "char_count": len("原始权利要求"),
                "attempts": [{"source": "local_text", "status": "success"}], "error_code": None, "error": None,
                "case_document_role": "original_claims",
                "attempt_dir": "attempts/case_document_oa_03_original_claims/attempt_001",
                "source_copy_path": str(copied.relative_to(root)), "source_copy_sha256": digest,
                "application_number": "CN2024000001A", "reply_round_id": "oa_03_reply", "notice_round": 3,
                "identity_check": {
                    "status": "passed", "expected_application_number": "CN2024000001A",
                    "observed_application_number": "CN2024000001A", "notice_round_applicability": "not_applicable",
                    "expected_notice_round": None, "observed_notice_round": None, "evidence": "local filing header",
                },
                "ocr_source": "native_text",
            })
            self.assertEqual(MODULE.validate_result(result, "case_document", result["task_key"], "attempt_001", result["file_path"], root), [])
            result["identity_check"]["observed_notice_round"] = 3
            self.assertTrue(any("non-round role" in error for error in MODULE.validate_result(result, "case_document", result["task_key"], "attempt_001", result["file_path"], root)))
            result["case_document_role"] = "reference_rejection_decision"
            result["task_key"] = "case-document:oa_03:reference_rejection_decision"
            self.assertTrue(any("role is invalid" in error for error in MODULE.validate_result(result, "case_document", result["task_key"], "attempt_001", result["file_path"], root)))


if __name__ == "__main__":
    unittest.main()
