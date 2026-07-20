import importlib.util
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).parents[1] / ".claude/skills/fetch-document/scripts/fetch_google_patent.py"
SPEC = importlib.util.spec_from_file_location("fetch_google_patent", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader
SPEC.loader.exec_module(MODULE)


class FetchGooglePatentTest(unittest.TestCase):
    def test_extracts_complete_matching_patent(self):
        html = """
        <meta name="DC.title" content="Example invention">
        <meta name="citation_pdf_url" content="https://example.test/patent.pdf">
        <dd itemprop="publicationNumber">US123B2</dd>
        <time itemprop="priorityDate" datetime="2020-01-02"></time>
        <time itemprop="filingDate" datetime="2021-02-03"></time>
        <time itemprop="publicationDate" datetime="2022-03-04"></time>
        <section itemprop="abstract"><div>Abstract text.</div></section>
        <section itemprop="description"><p>First paragraph.</p><p>Second paragraph.</p></section>
        <section itemprop="claims"><div><div>1. A device.</div><div>2. The device of claim 1.</div></div></section>
        """
        markdown, metadata = MODULE.parse_patent_html(
            html, "US123B2", "https://patents.google.com/patent/US123B2/en"
        )

        self.assertTrue(metadata["identity_match"])
        self.assertTrue(metadata["complete"])
        self.assertEqual(metadata["method"], "google_patents_html")
        self.assertEqual(metadata["priority_dates"], ["20200102"])
        self.assertEqual(metadata["filing_date"], "20210203")
        self.assertEqual(metadata["publication_date"], "20220304")
        self.assertEqual(metadata["attempts"][0]["source"], "google_patents")
        self.assertEqual(metadata["attempts"][0]["status"], "success")
        self.assertIn("First paragraph.", markdown)
        self.assertIn("2. The device of claim 1.", markdown)

    def test_rejects_identity_mismatch(self):
        html = """
        <dd itemprop="publicationNumber">US999B2</dd>
        <section itemprop="abstract">A</section>
        <section itemprop="description">D</section>
        <section itemprop="claims">C</section>
        """
        _, metadata = MODULE.parse_patent_html(html, "US123B2", "https://example.test")
        self.assertFalse(metadata["complete"])

    def test_pdf_download_rejects_non_pdf_payload(self):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def read(self):
                return b"<html>not pdf</html>"

        original = MODULE.urlopen
        MODULE.urlopen = lambda *args, **kwargs: Response()
        try:
            with tempfile.TemporaryDirectory() as directory:
                with self.assertRaisesRegex(ValueError, "not a PDF"):
                    MODULE.download_pdf("https://example.test/file.pdf", Path(directory) / "file.pdf")
        finally:
            MODULE.urlopen = original


if __name__ == "__main__":
    unittest.main()
