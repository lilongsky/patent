import importlib.util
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

    def test_comparative_contract_allows_local_pdf_ocr(self):
        methods = MODULE.load_contract()["modes"]["comparative_docs"]["methods"]
        self.assertIn("local_pdf_ocr", methods)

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


if __name__ == "__main__":
    unittest.main()
