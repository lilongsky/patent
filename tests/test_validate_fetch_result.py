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
            "task_id", "method", "char_count", "identity_check", "paper_id",
            "source_round_id", "h_result_file", "error_code", "error"
        ):
            self.assertIn(field, template)

    def test_success_requires_complete_attempt_and_exact_artifact(self):
        with tempfile.TemporaryDirectory() as directory:
            cwd = Path(directory)
            artifact = cwd / "fulltext.md"
            artifact.write_text("paper text", encoding="utf-8")
            result = MODULE.template_for_mode("paper_doi", MODULE.load_contract())
            result.update({
                "task_key": "fetch_NPL_p1",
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
                    result, "paper_doi", "fetch_NPL_p1", "attempt_001", "fulltext.md", cwd
                ),
                [],
            )

    def test_chinese_paper_without_doi_can_use_verified_public_fulltext(self):
        with tempfile.TemporaryDirectory() as directory:
            cwd = Path(directory)
            artifact = cwd / "fulltext.md"
            artifact.write_text("中文论文全文", encoding="utf-8")
            result = MODULE.template_for_mode("paper_doi", MODULE.load_contract())
            result.update({
                "task_key": "fetch_NPL_p2",
                "attempt_id": "attempt_001",
                "task_id": "task_1",
                "doc_id": "NPL:p2",
                "external_doc_id": "p2",
                "source_type": "scholar_paper",
                "doi": None,
                "title": "中文论文原始标题",
                "paper_id": "aminer-p2",
                "language": "zh",
                "year": 2021,
                "authors": [{"name": "作者"}],
                "venue": "期刊名称",
                "source_round_id": "paper_round_001",
                "h_result_file": "attempts/pscreen_paper_round_001/attempt_001/result.json",
                "downloaded_file": "https://journal.example/article",
                "status": "success",
                "method": "public_article_html",
                "file_path": "fulltext.md",
                "char_count": 6,
                "attempts": [{"source": "exact_title_web_search", "status": "success"}],
                "error_code": None,
                "error": None,
                "identity_check": {
                    "status": "passed",
                    "expected_title": "中文论文原始标题",
                    "observed_title": "中文论文原始标题",
                    "observed_doi": None,
                    "evidence": "title and venue",
                    "matched_secondary_fields": ["venue"],
                },
            })
            self.assertEqual(
                MODULE.validate_result(
                    result, "paper_doi", "fetch_NPL_p2", "attempt_001", "fulltext.md", cwd
                ),
                [],
            )

            result["title"] = "English paper without DOI"
            self.assertIn(
                "paper success without DOI requires a Chinese original title",
                MODULE.validate_result(
                    result, "paper_doi", "fetch_NPL_p2", "attempt_001", "fulltext.md", cwd
                ),
            )

            result["title"] = "中文论文原始标题"
            result["paper_id"] = None
            self.assertIn(
                "paper success without DOI requires paper_id",
                MODULE.validate_result(
                    result, "paper_doi", "fetch_NPL_p2", "attempt_001", "fulltext.md", cwd
                ),
            )

            result["paper_id"] = "aminer-p2"
            result["identity_check"]["matched_secondary_fields"] = []
            self.assertIn(
                "paper success without DOI requires matched secondary identity fields",
                MODULE.validate_result(
                    result, "paper_doi", "fetch_NPL_p2", "attempt_001", "fulltext.md", cwd
                ),
            )

            result["identity_check"]["matched_secondary_fields"] = ["authors"]
            result["authors"] = []
            self.assertIn(
                "paper success without DOI requires matched secondary identity fields",
                MODULE.validate_result(
                    result, "paper_doi", "fetch_NPL_p2", "attempt_001", "fulltext.md", cwd
                ),
            )

    def test_paper_task_key_must_use_current_npl_namespace(self):
        with tempfile.TemporaryDirectory() as directory:
            cwd = Path(directory)
            result = MODULE.template_for_mode("paper_doi", MODULE.load_contract())
            result.update({
                "task_key": "fetch:NPL:p1",
                "attempt_id": "attempt_001",
                "external_doc_id": "p1",
                "doc_id": "NPL:p1",
                "status": "failed",
                "attempts": [{"source": "annas_article_download", "status": "failed"}],
            })
            self.assertIn(
                "DOCUMENT_NAMESPACE_MISMATCH: invalid paper task_key",
                MODULE.validate_result(
                    result, "paper_doi", "fetch:NPL:p1", "attempt_001", None, cwd
                ),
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


if __name__ == "__main__":
    unittest.main()
