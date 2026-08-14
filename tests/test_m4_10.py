import json
import hashlib
import io
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from patent_review import cli, runner
from patent_review.db import case_status, current_selection
from tests import test_m4_4
from tests import test_m4_9


class M410Test(unittest.TestCase):
    def setUp(self):
        self.base = test_m4_4.M44Test()
        self.base.setUp()
        self.workspace_root = self.base.workspace_root
        self.workspace = self.base.workspace
        self.database = self.base.database
        self.case_id = "CN115600578A"
        self.docs = ("aminer-paper-a", "aminer-paper-b", "aminer-paper-c")
        test_m4_9.M49Test._complete_three_doc_slice(self)

    def tearDown(self):
        self.base.tearDown()

    def _tools(
        self, *, anna_no_exact=(), public_unavailable=(), public_unsafe=(),
        public_fatal=(),
    ):
        fulltext = {
            doc: f"Object classification {doc}\n10.1000/{doc}\nNPL:{doc}\ntext"
            + ("\x02formula" if doc == "aminer-paper-c" else "")
            for doc in self.docs
        }
        calls = {doc: {"anna": 0, "public": 0, "pdf": 0} for doc in self.docs}
        compare_calls = []

        def anna(request):
            doc = request["doi"].rsplit("/", 1)[-1]
            calls[doc]["anna"] += 1
            if doc in anna_no_exact:
                return {"status": "failed", "error_class": "anna_no_exact_match"}
            path = Path(request["download_root"]) / "paper.pdf"
            path.write_bytes(f"%PDF-{doc}".encode())
            candidate = next(item for item in self._candidates if item["paper_id"] == doc)
            return {
                "schema_version": runner.M45_ANNA_RESPONSE_SCHEMA_VERSION,
                "status": "success", "doi": candidate["doi"],
                "title": candidate["title"], "year": candidate["year"],
                "authors": candidate["authors"], "file_path": str(path),
            }

        def public(request):
            self.assertEqual(set(request), {
                "doi", "download_root", "expected_root_dev", "expected_root_ino",
            })
            doc = request["doi"].rsplit("/", 1)[-1]
            calls[doc]["public"] += 1
            if doc in public_unavailable:
                return {"status": "failed", "error_class": "public_doi_unavailable"}
            if doc in public_unsafe:
                return {"status": "failed", "error_class": "public_doi_unsafe_url"}
            candidate = next(item for item in self._candidates if item["paper_id"] == doc)
            if doc in public_fatal:
                observed_doi = "10.1000/different"
            else:
                observed_doi = candidate["doi"]
            path = Path(request["download_root"]) / "paper.pdf"
            payload = f"%PDF-{doc}".encode()
            path.write_bytes(payload)
            return {
                "schema_version": 1,
                "status": "success",
                "doi": observed_doi,
                "title": candidate["title"],
                "year": candidate["year"],
                "authors": candidate["authors"],
                "file_path": str(path),
                "content_sha256": hashlib.sha256(payload).hexdigest(),
                "content_size": len(payload),
            }

        def pdf(request):
            payload = Path(request["file_path"]).read_bytes()
            doc = payload.decode().removeprefix("%PDF-")
            calls[doc]["pdf"] += 1
            return {"status": "success", "text": fulltext[doc]}

        def fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            doc = context["external_doc_id"]
            result = context["fetch_source"]("anna", context["doc_id"])
            if result["status"] == "failed":
                result = context["fetch_source"]("public_doi", context["doc_id"])
                if result["status"] != "needs_normalization":
                    return context["finish_fetch"]("needs_input", "sources_exhausted")
            result = context["fetch_source"]("mcp_pdf", context["doc_id"])
            if result["status"] != "success":
                return context["finish_fetch"]("needs_input", "sources_exhausted")
            return context["submit_fetch"](result["receipt_id"])

        def compare(context):
            for path, _sha256 in context["packet"]["inputs"].values():
                context["read_file"](path)
            compare_calls.append(context["packet"]["external_doc_id"])
            return {"feature_comparisons": [{
                "feature_id": "F1", "conclusion": "uncertain",
                "evidence": "The required concept appears in normalized paper text.",
            }]}

        return (
            {"fetch_source": anna},
            {"fetch_source": public},
            {"mcp_pdf": pdf},
            fetch,
            compare,
            calls,
            compare_calls,
        )

    def _run(self, anna_tools, public_tools, pdf_tools, fetch, compare):
        return runner.run_case(
            self.workspace_root,
            self.case_id,
            fetch_sources={},
            m4_10=True,
            m46_fetch_agent=fetch,
            m46_compare_agent=compare,
            anna_tools=anna_tools,
            public_doi_tools=public_tools,
            pdf_tools=pdf_tools,
        )

    def test_public_fallback_mixes_selected_and_manual_in_order(self):
        anna, public, pdf, fetch, compare, calls, compare_calls = self._tools(
            anna_no_exact={"aminer-paper-b", "aminer-paper-c"},
            public_unsafe={"aminer-paper-c"},
        )
        opened = self._run(anna, public, pdf, fetch, compare)
        self.assertEqual(opened["status"], "m4_10_npl_round_barrier_open")
        self.assertEqual(
            [item["status"] for item in opened["documents"]],
            ["selected_compare", "selected_compare", "waiting_manual_pdf"],
        )
        self.assertEqual([item["order"] for item in opened["documents"]], [0, 1, 2])
        self.assertEqual(opened["deferred"]["provider_public_doi_fallback"], "implemented_m4_10")
        self.assertEqual(calls["aminer-paper-b"]["public"], 1)
        self.assertEqual(calls["aminer-paper-c"]["public"], 1)

        fetch_key = "fetch_NPL:paper_round_001:aminer-paper-b"
        with sqlite3.connect(self.database) as connection:
            receipt_rows = connection.execute(
                "SELECT relative_path FROM artifacts WHERE case_id = ? "
                "AND task_key = ? AND kind = 'fetch_receipt'",
                (self.case_id, fetch_key),
            ).fetchall()
        receipts = [
            (row[0], json.loads((self.workspace / row[0]).read_text(encoding="utf-8")))
            for row in receipt_rows
        ]
        anna_path, anna_receipt = next(item for item in receipts if item[1]["source"] == "anna")
        _public_path, public_receipt = next(
            item for item in receipts if item[1]["source"] == "public_doi"
        )
        self.assertEqual(public_receipt["prior_receipt_path"], anna_path)
        serialized = json.dumps(public_receipt, ensure_ascii=False)
        self.assertNotIn("10.1000/aminer-paper-b", serialized)
        self.assertNotIn("Object classification aminer-paper-b", serialized)
        self.assertNotIn("https://", serialized)
        self.assertNotIn("expected_root_dev", serialized)
        self.assertNotIn("expected_root_ino", serialized)

        def manual_fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            result = context["fetch_source"]("mcp_pdf", context["doc_id"])
            return context["submit_fetch"](result["receipt_id"])

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "paper-c.pdf"
            path.write_bytes(b"%PDF-aminer-paper-c")
            resumed = runner.provide_paper_pdf(
                self.workspace_root, self.case_id, path,
                paper_round_id="paper_round_001", doc_id="aminer-paper-c",
                m46_fetch_agent=manual_fetch, m46_compare_agent=compare,
                pdf_tools=pdf,
            )
        self.assertEqual(resumed["status"], "m4_10_npl_round_barrier_closed")
        self.assertCountEqual(
            compare_calls, ["aminer-paper-a", "aminer-paper-b", "aminer-paper-c"]
        )
        self.assertEqual(case_status(self.workspace_root, self.case_id)["phase"], "m4_10_npl_round_closed")
        self.assertIsNotNone(
            current_selection(
                self.database, self.case_id,
                "paper-round:m4-10:paper_round_001",
            )
        )

    def test_public_success_is_reused_without_a_second_public_call(self):
        anna, public, pdf, fetch, compare, calls, _compare_calls = self._tools(
            anna_no_exact={"aminer-paper-b"},
        )
        first = self._run(anna, public, pdf, fetch, compare)
        self.assertEqual(first["status"], "m4_10_npl_round_barrier_closed")
        before = {doc: dict(value) for doc, value in calls.items()}

        def unexpected(_request):
            self.fail("replayed public adapter")

        resumed = runner.run_case(
            self.workspace_root, self.case_id, fetch_sources={}, m4_10=True,
            m46_fetch_agent=lambda _context: self.fail("replayed Fetch Agent"),
            m46_compare_agent=lambda _context: self.fail("replayed Compare Agent"),
            anna_tools={"fetch_source": unexpected},
            public_doi_tools={"fetch_source": unexpected},
            pdf_tools={"mcp_pdf": unexpected},
        )
        self.assertEqual(resumed["status"], "m4_10_npl_round_barrier_closed")
        self.assertEqual(calls, before)

    def test_public_post_verify_mutation_is_fatal_before_registration(self):
        anna, public, pdf, fetch, compare, _calls, compare_calls = self._tools(
            anna_no_exact={"aminer-paper-b"},
        )
        original = runner._m410_adapter_response

        def mutate_after_adapter_verification(value, context, root):
            response = original(value, context, root)
            if response["doi"].endswith("/aminer-paper-b"):
                Path(response["file_path"]).write_bytes(b"%PDF-mutated")
            return response

        def fatal_fetch(context):
            if context["external_doc_id"] != "aminer-paper-b":
                return fetch(context)
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            self.assertEqual(
                context["fetch_source"]("anna", context["doc_id"])["status"],
                "failed",
            )
            result = context["fetch_source"]("public_doi", context["doc_id"])
            self.assertEqual(
                result["reason_code"], "public_doi_content_integrity_failed"
            )
            return context["finish_fetch"]("needs_input", "sources_exhausted")

        with mock.patch.object(
            runner, "_m410_adapter_response", side_effect=mutate_after_adapter_verification
        ):
            with self.assertRaises(runner.M2Error):
                self._run(anna, public, pdf, fatal_fetch, compare)
        self.assertNotIn("aminer-paper-b", compare_calls)
        task_key = "fetch_NPL:paper_round_001:aminer-paper-b"
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM artifacts WHERE case_id = ? "
                    "AND task_key = ? AND kind = 'npl_candidate_pdf'",
                    (self.case_id, task_key),
                ).fetchone()[0],
                0,
            )
            receipt_rows = connection.execute(
                "SELECT relative_path FROM artifacts WHERE case_id = ? "
                "AND task_key = ? AND kind = 'fetch_receipt'",
                (self.case_id, task_key),
            ).fetchall()
        receipts = [
            json.loads((self.workspace / row[0]).read_text(encoding="utf-8"))
            for row in receipt_rows
        ]
        self.assertIn(
            "public_doi_content_integrity_failed",
            [item["reason_code"] for item in receipts if item["source"] == "public_doi"],
        )

    def test_public_content_size_schema_bounds(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            root = Path(directory)
            path = root / "paper.pdf"
            path.write_bytes(b"%PDF-test")
            context = {"candidate": {}, "doi": "10.1000/example"}
            response = {
                "schema_version": 1,
                "status": "success",
                "doi": "10.1000/example",
                "title": "Example",
                "year": 2020,
                "authors": [],
                "file_path": str(path),
                "content_sha256": "0" * 64,
                "content_size": runner.PUBLIC_DOI_MAX_BYTES,
            }
            with mock.patch.object(
                runner, "_m45_identity_check", return_value=(True, "identity_passed")
            ):
                for size in (0, runner.PUBLIC_DOI_MIN_BYTES - 1, runner.PUBLIC_DOI_MAX_BYTES + 1):
                    with self.subTest(size=size):
                        with self.assertRaisesRegex(
                            runner.M2Error, "public_doi_content_integrity_failed"
                        ):
                            runner._m410_adapter_response(
                                {**response, "content_size": size}, context, root
                            )
                accepted = runner._m410_adapter_response(response, context, root)
            self.assertEqual(accepted["content_size"], runner.PUBLIC_DOI_MAX_BYTES)

    def test_public_declared_oversize_rejects_sparse_file_before_candidate(self):
        anna, public, pdf, fetch, compare, _calls, compare_calls = self._tools(
            anna_no_exact={"aminer-paper-b"},
        )
        size = runner.PUBLIC_DOI_MAX_BYTES + 1

        def oversized(request):
            if not request["doi"].endswith("/aminer-paper-b"):
                return public(request)
            candidate = next(
                item for item in self._candidates if item["paper_id"] == "aminer-paper-b"
            )
            path = Path(request["download_root"]) / "paper.pdf"
            prefix = b"%PDF-"
            with path.open("wb") as output:
                output.write(prefix)
                output.truncate(size)
            digest = hashlib.sha256()
            digest.update(prefix)
            remaining = size - len(prefix)
            zeroes = b"\0" * (64 * 1024)
            while remaining:
                chunk_size = min(remaining, len(zeroes))
                digest.update(zeroes[:chunk_size])
                remaining -= chunk_size
            return {
                "schema_version": 1,
                "status": "success",
                "doi": candidate["doi"],
                "title": candidate["title"],
                "year": candidate["year"],
                "authors": candidate["authors"],
                "file_path": str(path),
                "content_sha256": digest.hexdigest(),
                "content_size": size,
            }

        def fatal_fetch(context):
            if context["external_doc_id"] != "aminer-paper-b":
                return fetch(context)
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            self.assertEqual(
                context["fetch_source"]("anna", context["doc_id"])["status"],
                "failed",
            )
            result = context["fetch_source"]("public_doi", context["doc_id"])
            self.assertEqual(
                result["reason_code"], "public_doi_content_integrity_failed"
            )
            return context["finish_fetch"]("needs_input", "sources_exhausted")

        with self.assertRaises(runner.M2Error):
            self._run(
                anna, {"fetch_source": oversized}, pdf, fatal_fetch, compare
            )
        self.assertNotIn("aminer-paper-b", compare_calls)
        task_key = "fetch_NPL:paper_round_001:aminer-paper-b"
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM artifacts WHERE case_id = ? "
                    "AND task_key = ? AND kind = 'npl_candidate_pdf'",
                    (self.case_id, task_key),
                ).fetchone()[0],
                0,
            )

    def test_public_fatal_identity_cannot_fall_back_to_anna_or_manual(self):
        anna, public, pdf, _fetch, _compare, calls, _compare_calls = self._tools(
            anna_no_exact={"aminer-paper-a"},
            public_fatal={"aminer-paper-a"},
        )

        def fatal_fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            self.assertEqual(
                context["fetch_source"]("anna", context["doc_id"])["status"],
                "failed",
            )
            self.assertEqual(
                context["fetch_source"]("public_doi", context["doc_id"])["reason_code"],
                "public_doi_identity_mismatch",
            )
            return context["finish_fetch"]("needs_input", "sources_exhausted")

        with self.assertRaises(runner.M2Error):
            self._run(anna, public, pdf, fatal_fetch, _compare)
        self.assertEqual(calls["aminer-paper-a"]["public"], 1)
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM task_selections WHERE case_id = ? "
                    "AND task_key = 'barrier:manual-paper-pdf:paper_round_001'",
                    (self.case_id,),
                ).fetchone()[0],
                0,
            )

    def test_running_is_persisted_before_public_call_and_resume_does_not_replay(self):
        anna, _public, pdf, _fetch, compare, calls, _compare_calls = self._tools(
            anna_no_exact={"aminer-paper-a"},
        )
        public_calls = []

        def crashing_public(request):
            public_calls.append(request)
            with sqlite3.connect(self.database) as connection:
                status = connection.execute(
                    "SELECT status FROM tool_calls WHERE case_id = ? "
                    "AND task_key = ? AND tool_name = 'fetch_source' "
                    "ORDER BY rowid DESC LIMIT 1",
                    (self.case_id, "fetch_NPL:paper_round_001:aminer-paper-a"),
                ).fetchone()[0]
            self.assertEqual(status, "running")
            raise SystemExit("uncertain public download")

        def crashing_fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            self.assertEqual(
                context["fetch_source"]("anna", context["doc_id"])["status"],
                "failed",
            )
            context["fetch_source"]("public_doi", context["doc_id"])

        with self.assertRaises(SystemExit):
            self._run(
                anna, {"fetch_source": crashing_public}, pdf,
                crashing_fetch, compare,
            )
        with self.assertRaises(runner.M2Error):
            runner.run_case(
                self.workspace_root, self.case_id, fetch_sources={}, resume=True,
                m4_10=True,
                m46_fetch_agent=lambda _context: self.fail("replayed Fetch Agent"),
                m46_compare_agent=lambda _context: self.fail("replayed Compare Agent"),
                anna_tools={"fetch_source": lambda _request: self.fail("replayed Anna")},
                public_doi_tools={"fetch_source": lambda _request: self.fail("replayed public")},
                pdf_tools={"mcp_pdf": lambda _request: self.fail("replayed PDF")},
            )
        self.assertEqual(len(public_calls), 1)

    def test_formal_cli_validates_and_closes_stateless_public_client(self):
        anna = mock.Mock()
        pdf = mock.Mock()
        paddle = mock.Mock()
        deepseek = mock.Mock()
        public = mock.Mock()
        paddle.source.environment = {}
        deepseek.source.environment = {}
        anna.tool_adapters.return_value = {"fetch_source": mock.Mock()}
        public.tool_adapters.return_value = {"fetch_source": mock.Mock()}
        with mock.patch(
            "patent_review.cli._runtime",
            return_value=("formal", {}, {"fetch": [], "compare": []}),
        ), mock.patch("patent_review.cli.load_anna_source", return_value=mock.sentinel.anna), mock.patch(
            "patent_review.cli.load_pdf_source", return_value=mock.sentinel.pdf
        ), mock.patch("patent_review.cli.load_ocr_source", return_value=mock.sentinel.ocr), mock.patch(
            "patent_review.cli.AnnaMcpClient", return_value=anna
        ), mock.patch("patent_review.cli.PdfMcpClient", return_value=pdf), mock.patch(
            "patent_review.cli.OcrMcpClient", side_effect=[paddle, deepseek]
        ), mock.patch("patent_review.cli.PublicDoiClient", return_value=public), mock.patch(
            "patent_review.cli.load_mcp_environment",
            return_value={
                "ANNAS_SECRET_KEY": "test-anna",
                "ANNAS_DOWNLOAD_PATH": "/portable/downloads",
            },
        ), mock.patch(
            "patent_review.cli.formal_fetch_sources", return_value={}
        ), mock.patch(
            "patent_review.cli.run_case",
            return_value={"case_id": self.case_id, "status": "ok"},
        ) as run, mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(
                cli.main(["case", "run", self.case_id, "--m4-10"]),
                0,
            )
        public.validate.assert_called_once_with()
        public.close.assert_called_once_with()
        self.assertTrue(run.call_args.kwargs["m4_10"])
        self.assertIn("fetch_source", run.call_args.kwargs["public_doi_tools"])


if __name__ == "__main__":
    unittest.main()
