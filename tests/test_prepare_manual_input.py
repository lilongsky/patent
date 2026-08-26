import hashlib
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "prepare_manual_input", ROOT / "scripts/prepare_manual_input.py"
)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)


class PrepareManualInputTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.workspace = self.root / "workspace"
        self.case = self.workspace / "CN1A"
        self.case.mkdir(parents=True)
        (self.case / "workflow_state.json").write_text("{}", encoding="utf-8")
        self.patch = patch.object(MODULE, "WORKSPACE", self.workspace.resolve())
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tempdir.cleanup()

    def test_pdf_is_content_addressed_and_idempotent(self):
        source = self.root / "input.pdf"
        source.write_bytes(b"%PDF-1.7\nmanual")
        first = MODULE.prepare_manual_input(self.case, source.resolve(), "patent_pdf")
        second = MODULE.prepare_manual_input(self.case, source.resolve(), "patent_pdf")
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        self.assertEqual(first["input_file"], f"manual_inputs/patent_pdf/{digest}.pdf")
        self.assertEqual((self.case / first["input_file"]).read_bytes(), source.read_bytes())
        self.assertEqual((first["status"], second["status"]), ("imported", "reused"))

    def test_pdf_kinds_reject_non_pdf_bytes(self):
        source = self.root / "fake.pdf"
        source.write_text("not a pdf", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "real PDF bytes"):
            MODULE.prepare_manual_input(self.case, source.resolve(), "paper_fulltext")

    def test_paper_markdown_is_supported(self):
        source = self.root / "paper.md"
        source.write_text("# Paper\n\nFull text", encoding="utf-8")
        result = MODULE.prepare_manual_input(self.case, source.resolve(), "paper_fulltext")
        self.assertTrue(result["input_file"].endswith(".md"))

    def test_external_document_uses_safe_suffix(self):
        source = self.root / "notes.MD"
        source.write_text("source text", encoding="utf-8")
        result = MODULE.prepare_manual_input(self.case, source.resolve(), "external_document")
        self.assertTrue(result["input_file"].endswith(".md"))

    def test_review_support_document_has_its_own_non_npl_staging_kind(self):
        source = self.root / "review-notes.pdf"
        source.write_bytes(b"%PDF-1.7\nreview support")
        result = MODULE.prepare_manual_input(
            self.case, source.resolve(), "review_support_document"
        )
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        self.assertEqual(result["kind"], "review_support_document")
        self.assertEqual(
            result["input_file"],
            f"manual_inputs/review_support_document/{digest}.pdf",
        )
        self.assertNotIn("NPL", result["input_file"])

    def test_non_case_workspace_directory_is_rejected(self):
        history = self.workspace / ".history"
        history.mkdir()
        source = self.root / "input.pdf"
        source.write_bytes(b"%PDF-1.7\nmanual")
        with self.assertRaisesRegex(ValueError, "workflow_state.json"):
            MODULE.prepare_manual_input(history, source.resolve(), "patent_pdf")


if __name__ == "__main__":
    unittest.main()
