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


if __name__ == "__main__":
    unittest.main()
