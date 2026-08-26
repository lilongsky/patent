import importlib.util
import json
from argparse import Namespace
from contextlib import redirect_stdout
from io import StringIO
import tempfile
import unittest
from pathlib import Path
from urllib.error import URLError


SCRIPT = Path(__file__).parents[1] / ".agents/skills/fetch-document/scripts/fetch_google_patent.py"
SPEC = importlib.util.spec_from_file_location("fetch_google_patent", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader
SPEC.loader.exec_module(MODULE)


class FetchGooglePatentTest(unittest.TestCase):
    def test_failure_metadata_preserves_underlying_url_error(self):
        error = URLError(OSError(8, "nodename nor servname provided, or not known"))

        metadata = MODULE.failure_metadata(
            "US20180373711A1", None, None, error, False,
        )

        expected = (
            "URLError: <urlopen error [Errno 8] "
            "nodename nor servname provided, or not known>"
        )
        self.assertEqual(metadata["error"], expected)
        self.assertEqual(metadata["attempts"][0]["error"], expected)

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
        self.assertIsNone(metadata["requested_application_number"])
        self.assertEqual(metadata["application_identity_status"], "not_requested")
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

    def test_application_discovery_accepts_one_cn_a_publication(self):
        payload = json.dumps({"results": {"cluster": [{"result": [{
            "patent": {"publication_number": "CN117000001A"}
        }]}]}})
        result = MODULE.discover_publication_number("202310293663.6", payload, "https://example.test/query")
        self.assertEqual(result["application_identity_status"], "resolved")
        self.assertEqual(result["resolved_publication_number"], "CN117000001A")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            discovery = root / "discovery.json"
            html = root / "page.html"
            discovery.write_text(payload, encoding="utf-8")
            html.write_text("""
                <dd itemprop="publicationNumber">CN117000001A</dd>
                <dd itemprop="applicationNumber">CN202310293663.6</dd>
                <section itemprop="abstract">A</section>
                <section itemprop="description">D</section>
                <section itemprop="claims">C</section>
            """, encoding="utf-8")
            args = Namespace(
                application_number="202310293663.6", publication_number=None,
                candidate_file=root / "candidate.md", fulltext_output_file=root / "fulltext.md",
                metadata_file=root / "metadata.json", pdf_output_file=None, html_file=html,
                discovery_file=discovery,
            )
            with redirect_stdout(StringIO()):
                self.assertEqual(MODULE.run(args), 0)
            metadata = json.loads(args.metadata_file.read_text(encoding="utf-8"))
            self.assertEqual(metadata["resolved_publication_number"], "CN117000001A")
            self.assertEqual(metadata["observed_application_number"], "CN202310293663.6")
            self.assertTrue(args.fulltext_output_file.is_file())

    def test_application_discovery_fails_closed_for_zero_or_ambiguous_results(self):
        zero = MODULE.discover_publication_number(
            "202310293663.6", json.dumps({"results": {"cluster": []}}), "https://example.test/query",
        )
        self.assertEqual(zero["application_identity_status"], "no_match")
        ambiguous = MODULE.discover_publication_number(
            "202310293663.6",
            json.dumps({"results": {"cluster": [{"result": [
                {"patent": {"publication_number": "CN117000001A"}},
                {"patent": {"publication_number": "CN117000002A"}},
            ]}]}}),
            "https://example.test/query",
        )
        self.assertEqual(ambiguous["application_identity_status"], "ambiguous")
        self.assertIsNone(ambiguous["resolved_publication_number"])

    def test_application_zero_result_writes_candidate_but_no_fulltext(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            discovery = root / "discovery.json"
            discovery.write_text(json.dumps({"results": {"cluster": []}}), encoding="utf-8")
            args = Namespace(
                application_number="202310293663.6", publication_number=None,
                candidate_file=root / "candidate.md", fulltext_output_file=root / "fulltext.md",
                metadata_file=root / "metadata.json", pdf_output_file=None, html_file=None,
                discovery_file=discovery,
            )
            with redirect_stdout(StringIO()):
                self.assertEqual(MODULE.run(args), 2)
            metadata = json.loads(args.metadata_file.read_text(encoding="utf-8"))
            self.assertEqual(metadata["application_identity_status"], "no_match")
            self.assertTrue(args.candidate_file.is_file())
            self.assertFalse(args.fulltext_output_file.exists())

    def test_application_page_mismatch_cannot_be_complete(self):
        html = """
        <dd itemprop="publicationNumber">CN117000001A</dd>
        <dd itemprop="applicationNumber">CN202300000000.0</dd>
        <section itemprop="abstract">A</section>
        <section itemprop="description">D</section>
        <section itemprop="claims">C</section>
        """
        _, metadata = MODULE.parse_patent_html(
            html, "CN117000001A", "https://example.test", "202310293663.6",
        )
        self.assertEqual(metadata["application_identity_status"], "mismatch")
        self.assertFalse(metadata["complete"])

    def test_known_publication_requires_expected_application_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            html = root / "page.html"
            html.write_text("""
                <dd itemprop="publicationNumber">CN117000001A</dd>
                <dd itemprop="applicationNumber">CN202310293663.6</dd>
                <section itemprop="abstract">A</section>
                <section itemprop="description">D</section>
                <section itemprop="claims">C</section>
            """, encoding="utf-8")
            args = Namespace(
                application_number=None, expected_application_number="202310293663.6",
                publication_number="CN117000001A", candidate_file=root / "candidate.md",
                fulltext_output_file=root / "fulltext.md", metadata_file=root / "metadata.json",
                pdf_output_file=None, html_file=html, discovery_file=None,
            )
            with redirect_stdout(StringIO()):
                self.assertEqual(MODULE.run(args), 0)
            metadata = json.loads(args.metadata_file.read_text(encoding="utf-8"))
            self.assertEqual(metadata["application_identity_status"], "passed")
            self.assertFalse(any(
                attempt["source"] == "google_patents_application_discovery"
                for attempt in metadata["attempts"]
            ))
            html.write_text(html.read_text(encoding="utf-8").replace("CN202310293663.6", "CN202300000000.0"), encoding="utf-8")
            args.fulltext_output_file.unlink()
            with redirect_stdout(StringIO()):
                self.assertEqual(MODULE.run(args), 2)
            metadata = json.loads(args.metadata_file.read_text(encoding="utf-8"))
            self.assertEqual(metadata["application_identity_status"], "mismatch")
            self.assertFalse(args.fulltext_output_file.exists())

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
