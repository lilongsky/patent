import contextlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from patent_review import cli  # noqa: E402
from patent_review.db import current_selection  # noqa: E402
from patent_review.google_patents import (  # noqa: E402
    MAX_PDF_BYTES,
    GooglePatentsError,
    fetch_google_compare_html,
    fetch_google_compare_pdf,
    fetch_google_html,
    fetch_google_pdf,
    formal_compare_fetch_sources,
    formal_fetch_sources,
    process_local_pdf,
    resolve_google_identity,
)
from patent_review.runner import (  # noqa: E402
    M2Error,
    create_case_from_identifier,
    create_case_from_pdf,
    run_case,
    validate_task_info,
)


CASE_ID = "CN115600578A"
APPLICATION_ID = "CN202211394832.7"
COMPARE_DOC_ID = "US20220342884A1"
PAGE_URL = f"https://patents.google.com/patent/{CASE_ID}/en"
PDF_URL = f"https://patentimages.storage.googleapis.com/a/b/{CASE_ID}.pdf"
FORMAL_ROUTES = {
    role: {
        "primary_provider": "test-provider",
        "primary_protocol": "openai_chat_completions",
        "primary_model": f"test-{role}",
        "config_sha256": "a" * 64,
    }
    for role in ("coordinator", "fetch", "feature")
}


def patent_html(*, application=APPLICATION_ID, claims="1. A complete claim."):
    return f"""
    <meta name="DC.title" content="Test patent">
    <meta name="citation_pdf_url" content="{PDF_URL}">
    <dd itemprop="publicationNumber">{CASE_ID}</dd>
    <dd itemprop="applicationNumber">{application}A</dd>
    <dd itemprop="assigneeOriginal">Test Company</dd>
    <time itemprop="priorityDate" datetime="2022-11-08"></time>
    <time itemprop="filingDate" datetime="2022-11-08"></time>
    <time itemprop="publicationDate" datetime="2023-01-13"></time>
    <span itemprop="Code">G06F40/20</span>
    <section itemprop="abstract"><div>A complete abstract.</div></section>
    <section itemprop="description"><p>A complete description.</p></section>
    <section itemprop="claims"><div>{claims}</div></section>
    """.encode()


def comparison_html():
    return f"""
    <meta name="DC.title" content="Comparison patent">
    <dd itemprop="publicationNumber">{COMPARE_DOC_ID}</dd>
    <dd itemprop="applicationNumber">US17123456</dd>
    <section itemprop="abstract"><div>A comparison abstract.</div></section>
    <section itemprop="description"><p>A comparison description.</p></section>
    <section itemprop="claims"><div>1. A comparison claim.</div></section>
    """.encode()


def response(request, *, body=None, status=200, content_type="text/html", headers=None):
    return httpx.Response(
        status,
        request=request,
        content=body or b"",
        headers={"content-type": content_type, **(headers or {})},
    )


def client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def identity_evidence():
    return {
        "status": "confirmed",
        "publication_number": CASE_ID,
        "application_number": APPLICATION_ID,
        "evidence_ref": PAGE_URL,
    }


class GoogleAdaptersTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.workspace_root = Path(self.temporary.name) / "workspace"

    def tearDown(self):
        self.temporary.cleanup()

    def create_case(self):
        create_case_from_identifier(
            self.workspace_root,
            CASE_ID,
            {"google_patents": lambda _identifier: identity_evidence()},
            execution_profile="formal",
            routes=FORMAL_ROUTES,
        )
        return self.workspace_root / CASE_ID

    def test_identity_resolves_publication_and_application_and_fails_closed(self):
        def handler(request):
            if request.url.path == "/xhr/query":
                body = json.dumps({
                    "results": {
                        "total_num_results": 1,
                        "cluster": [{"result": [{
                            "id": f"patent/{CASE_ID}/en",
                            "patent": {"publication_number": CASE_ID},
                        }]}],
                    }
                }).encode()
                return response(request, body=body, content_type="application/json")
            return response(request, body=patent_html())

        with client(handler) as active:
            publication = resolve_google_identity(CASE_ID, client=active)
            application = resolve_google_identity(APPLICATION_ID, client=active)
        self.assertEqual(publication["status"], "confirmed")
        self.assertEqual(application["status"], "confirmed")
        self.assertEqual(application["application_number"], APPLICATION_ID)
        self.assertEqual(application["evidence_ref"], PAGE_URL)

        with client(lambda request: response(
            request,
            body=b'{"results":{"total_num_results":0,"cluster":[{}]}}',
            content_type="application/json",
        )) as active:
            failed = resolve_google_identity(APPLICATION_ID, client=active)
        self.assertEqual(failed, {"status": "failed", "error": "identity_not_unique"})

        with self.assertRaisesRegex(M2Error, "safe HTTPS URL"):
            create_case_from_identifier(
                Path(self.temporary.name) / "unsafe-evidence",
                CASE_ID,
                {"google_patents": lambda _identifier: {
                    **identity_evidence(),
                    "evidence_ref": "https://user:secret@patents.google.com/private",
                }},
                execution_profile="formal",
                routes=FORMAL_ROUTES,
            )

    def test_redirect_to_non_google_host_is_rejected_without_echoing_url(self):
        secret_url = "https://user:secret@evil.example/private?token=top-secret"
        with client(lambda request: response(
            request, status=302, headers={"location": secret_url}
        )) as active:
            result = resolve_google_identity(CASE_ID, client=active)
        self.assertEqual(result, {"status": "failed", "error": "redirect_target_rejected"})
        self.assertNotIn("secret", json.dumps(result))
        self.assertNotIn("evil.example", json.dumps(result))

    def test_html_requires_all_three_sections(self):
        missing = patent_html(claims="")
        with client(lambda request: response(request, body=missing)) as active:
            result = fetch_google_html(
                {"case_id": CASE_ID, "aliases": [CASE_ID, APPLICATION_ID]},
                client=active,
            )
        self.assertEqual(result, {"status": "failed", "error": "html_sections_incomplete"})

    def test_compare_html_reuses_google_parser_for_exact_non_cn_doc_id(self):
        with client(lambda request: response(request, body=comparison_html())) as active:
            result = fetch_google_compare_html(COMPARE_DOC_ID, client=active)
            mapped = formal_compare_fetch_sources(active)["google_patents_html"](
                {"doc_id": COMPARE_DOC_ID}
            )
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["doc_id"], COMPARE_DOC_ID)
        self.assertEqual(result["sections"], mapped["sections"])
        self.assertIn(COMPARE_DOC_ID, result["fulltext"])

    def test_compare_pdf_requires_doc_id_in_extracted_text(self):
        def handler(request):
            if request.url.path.endswith("/pdf"):
                return response(
                    request, body=b"%PDF-1.4\n%%EOF", content_type="application/pdf"
                )
            return response(request, body=comparison_html())

        with client(handler) as active, mock.patch(
            "patent_review.google_patents._extract_pdf",
            return_value=("Abstract Description Claims for another document.", "first"),
        ):
            result = fetch_google_compare_pdf(COMPARE_DOC_ID, client=active)
        self.assertEqual(result, {"status": "failed", "error": "pdf_identity_mismatch"})

    def test_pdf_rejects_magic_size_and_incomplete_extraction(self):
        cases = (
            (b"not-a-pdf", {}, "application/pdf", "invalid_pdf_magic"),
            (b"%PDF-1.4", {}, "text/html", "invalid_content_type"),
            (
                b"", {"content-length": str(MAX_PDF_BYTES + 1)},
                "application/pdf", "response_too_large",
            ),
        )
        for payload, headers, content_type, expected in cases:
            with self.subTest(expected=expected):
                def handler(request):
                    if request.url.host == "patents.google.com":
                        return response(request, body=patent_html())
                    return response(
                        request, body=payload, content_type=content_type, headers=headers
                    )

                with client(handler) as active:
                    result = fetch_google_pdf(
                        {"case_id": CASE_ID, "aliases": [CASE_ID, APPLICATION_ID]},
                        client=active,
                    )
                self.assertEqual(result, {"status": "failed", "error": expected})

        def handler(request):
            if request.url.host == "patents.google.com":
                return response(request, body=patent_html())
            return response(request, body=b"%PDF-1.4\n%%EOF", content_type="application/pdf")

        with client(handler) as active, mock.patch(
            "patent_review.google_patents._extract_pdf",
            side_effect=GooglePatentsError("pdf_text_incomplete"),
        ):
            result = fetch_google_pdf(
                {"case_id": CASE_ID, "aliases": [CASE_ID, APPLICATION_ID]},
                client=active,
            )
        self.assertEqual(result, {"status": "failed", "error": "pdf_text_incomplete"})

    def test_pdf_failure_falls_through_to_complete_html(self):
        case_workspace = self.create_case()
        calls = []

        def handler(request):
            calls.append(str(request.url))
            if request.url.host == "patents.google.com":
                return response(request, body=patent_html())
            return response(request, body=b"not-a-pdf", content_type="application/pdf")

        with client(handler) as active:
            result = run_case(
                self.workspace_root,
                CASE_ID,
                fetch_sources=formal_fetch_sources(active),
                execution_profile="formal",
                routes=FORMAL_ROUTES,
            )
        self.assertEqual(result["status"], "blocked_task_info_builder")
        selection = current_selection(case_workspace / "workflow.sqlite", CASE_ID, "target-fetch")
        selected = json.loads((case_workspace / selection["artifact_path"]).read_text())
        self.assertEqual(selected["source"], "google_patents_html")
        self.assertEqual([receipt["source"] for receipt in selected["receipts"]], [
            "google_patents_pdf", "google_patents_html",
        ])
        self.assertEqual(len(calls), 3)

    def test_formal_cli_wires_identity_fetch_and_resume_without_network(self):
        identity_calls = []
        fetch_calls = []

        def identity_sources():
            return {name: (
                (lambda identifier: identity_calls.append(identifier) or identity_evidence())
                if name == "google_patents" else lambda _identifier: {"status": "failed"}
            ) for name in ("google_patents", "epo_bibliographic", "opened_web_source")}

        def fetch_sources():
            def pdf(_context):
                fetch_calls.append("pdf")
                return {"status": "failed", "error": "invalid_pdf_magic"}

            def html(_context):
                fetch_calls.append("html")
                sections = {
                    "abstract": "A complete abstract.",
                    "description": "A complete description.",
                    "claims": "1. A complete claim.",
                }
                fulltext = (
                    f"{CASE_ID}\n{APPLICATION_ID}\n"
                    + "\n".join(sections.values())
                )
                return {
                    "status": "success", "publication_number": CASE_ID,
                    "application_number": APPLICATION_ID, "source_format": "html",
                    "complete": True, "sections": sections, "fulltext": fulltext,
                    "evidence_ref": PAGE_URL,
                }

            return {
                "google_patents_pdf": pdf,
                "google_patents_html": html,
                "public_official_pdf": lambda _context: {"status": "failed"},
                "epo_fulltext": lambda _context: {"status": "failed"},
            }

        output = io.StringIO()
        with mock.patch(
            "patent_review.cli.load_runtime_config", return_value=(FORMAL_ROUTES, {})
        ), mock.patch(
            "patent_review.cli.formal_identity_sources", side_effect=identity_sources
        ), mock.patch(
            "patent_review.cli.formal_fetch_sources", side_effect=fetch_sources
        ), contextlib.redirect_stdout(output):
            cli.main(["case", "create", CASE_ID, "--workspace-root", str(self.workspace_root)])
            cli.main(["case", "run", CASE_ID, "--workspace-root", str(self.workspace_root)])
            cli.main(["case", "resume", CASE_ID, "--workspace-root", str(self.workspace_root)])
        results = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(identity_calls, [CASE_ID])
        self.assertEqual(fetch_calls, ["pdf", "html"])
        self.assertEqual([value["status"] for value in results], [
            "active", "blocked_task_info_builder", "blocked_task_info_builder",
        ])

    def test_failed_redirect_receipts_do_not_persist_endpoint_or_secret(self):
        case_workspace = self.create_case()
        secret_url = "https://user:secret@evil.example/private?token=top-secret"
        with client(lambda request: response(
            request, status=302, headers={"location": secret_url}
        )) as active:
            result = run_case(
                self.workspace_root,
                CASE_ID,
                fetch_sources=formal_fetch_sources(active),
                execution_profile="formal",
                routes=FORMAL_ROUTES,
            )
        self.assertEqual(result["status"], "waiting_user_pdf")
        persisted = b"".join(
            path.read_bytes() for path in case_workspace.rglob("*") if path.is_file()
        )
        for value in (b"top-secret", b"evil.example", b"user:secret"):
            self.assertNotIn(value, persisted)
        with contextlib.closing(sqlite3.connect(case_workspace / "workflow.sqlite")) as connection:
            errors = [
                json.loads(row[0])["error"]
                for row in connection.execute(
                    "SELECT result_summary_json FROM tool_calls ORDER BY call_seq"
                )
            ]
        self.assertEqual(errors[:2], ["redirect_target_rejected", "redirect_target_rejected"])

    def test_local_text_pdf_processor_is_wired_and_fails_closed(self):
        import fitz

        document = fitz.open()
        pages = (
            f"{CASE_ID}\n{APPLICATION_ID}A\nAbstract\n" + "abstract detail " * 80,
            "Description\n" + "description detail " * 80,
            "Claims\n1. A complete claim.\n" + "claim detail " * 80,
        )
        for text in pages:
            page = document.new_page()
            page.insert_textbox(fitz.Rect(36, 36, 560, 800), text, fontsize=8)
        pdf = Path(self.temporary.name) / "target.pdf"
        pdf.write_bytes(document.tobytes())
        document.close()

        result = process_local_pdf(pdf, CASE_ID)
        self.assertEqual(result["publication_number"], CASE_ID)
        self.assertEqual(result["application_number"], APPLICATION_ID)
        self.assertEqual(result["method"], "pymupdf_text")

        short = fitz.open()
        short.new_page().insert_text((36, 36), f"{CASE_ID} {APPLICATION_ID} short")
        short_pdf = Path(self.temporary.name) / "short.pdf"
        short_pdf.write_bytes(short.tobytes())
        short.close()
        with self.assertRaisesRegex(GooglePatentsError, "pdf_text_incomplete"):
            process_local_pdf(short_pdf, CASE_ID)

    def test_cn_pdf_page_footer_is_removed_without_weakening_claim_continuity(self):
        claim = "6.一种跨页方法，其特征在于，包括：获取数据。"
        split = claim.index("取")
        footer = "\n权　利　要　求　书\n1/2 页\n2\nCN 115600578 A\n2"
        ordinary_identifier = "正文中保留编号 CN 115600578 A，但没有分页格式。"
        pages = [
            (
                "(21)申请号 202211394832.7\nCN 115600578 A\n"
                "Abstract\nDescription\nClaims\n" + "intro " * 250
            ),
            f"{claim[:split]}{footer}",
            f"{claim[split:]}\n{ordinary_identifier}",
        ]
        document = mock.MagicMock()
        document.needs_pass = False
        document.page_count = len(pages)
        document.__enter__.return_value = document
        document.__iter__.return_value = [
            mock.Mock(get_text=mock.Mock(return_value=page)) for page in pages
        ]
        pdf = Path(self.temporary.name) / "pagination.pdf"
        pdf.write_bytes(b"%PDF-1.4")
        with mock.patch("fitz.open", return_value=document):
            extracted = process_local_pdf(pdf, CASE_ID)["fulltext"]

        self.assertNotIn("1/2 页\n2\nCN 115600578 A\n2", extracted)
        self.assertIn(ordinary_identifier, extracted)
        value = {
            "schema_version": 1,
            "case_id": CASE_ID,
            "publication_number": CASE_ID,
            "application_number": APPLICATION_ID,
            "patent_title": "测试专利",
            "abstract": "测试摘要",
            "ipc_classifications": ["G06F40/20"],
            "applicants": ["测试公司"],
            "applicant_type": "enterprise",
            "claims": [{"claim_number": 6, "text": claim}],
            "priority_dates": [],
            "filing_date": "20221108",
            "publication_date": "20230113",
            "prior_art_cutoff_date": "20221108",
        }
        self.assertEqual(
            validate_task_info(CASE_ID, {CASE_ID, APPLICATION_ID}, value, extracted)["claims"],
            [{"claim_number": 6, "text": claim}],
        )

    def test_local_pdf_official_cn_first_page_identity_and_fails_closed(self):
        pdf = Path(self.temporary.name) / "identity.pdf"
        pdf.write_bytes(b"%PDF-1.4")
        official_first_page = (
            "(21)申请号 202211394832.7\n"
            "CN 115600578 A\n"
            "2023.01.13\n"
        )
        extracted_text = f"{official_first_page}complete extracted text"
        with mock.patch(
            "patent_review.google_patents._extract_pdf",
            return_value=(extracted_text, official_first_page),
        ) as extract:
            result = process_local_pdf(pdf, CASE_ID)
            self.assertEqual(result["publication_number"], CASE_ID)
            self.assertEqual(result["application_number"], APPLICATION_ID)
            self.assertIn(APPLICATION_ID[2:], result["extracted_text"])
            self.assertNotIn(APPLICATION_ID, result["extracted_text"])
            bootstrap = create_case_from_pdf(
                self.workspace_root,
                CASE_ID,
                pdf,
                lambda path: process_local_pdf(path, CASE_ID),
                execution_profile="formal",
                routes=FORMAL_ROUTES,
            )
            self.assertEqual(bootstrap["case_id"], CASE_ID)
            self.assertEqual(bootstrap["target_fetch_status"], "target_fetch_selected")

            duplicate_first_page = official_first_page.replace(
                "2023.01.13\n", "CN 115600579 A\n2023.01.13\n"
            )
            extract.return_value = (
                f"{duplicate_first_page}complete extracted text",
                duplicate_first_page,
            )
            with self.assertRaisesRegex(GooglePatentsError, "pdf_identity_not_unique"):
                process_local_pdf(pdf, CASE_ID)

            extract.return_value = (extracted_text, official_first_page)
            with self.assertRaisesRegex(GooglePatentsError, "pdf_identity_mismatch"):
                process_local_pdf(pdf, "CN115600579A")


if __name__ == "__main__":
    unittest.main()
