import io
import sqlite3
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from patent_review import cli, runner
from patent_review.db import current_selection
from tests import test_m4_4


class M48Test(unittest.TestCase):
    def setUp(self):
        self.base = test_m4_4.M44Test()
        self.base.setUp()
        self.workspace_root = self.base.workspace_root
        self.workspace = self.base.workspace
        self.database = self.base.database
        self.case_id = "CN115600578A"
        self._complete_two_doc_slice()

    def tearDown(self):
        self.base.tearDown()

    def run_slice(self, **kwargs):
        return runner.run_case(
            self.workspace_root,
            self.case_id,
            fetch_sources={},
            paper_agent=self.paper_agent,
            pscreen_agent=self.pscreen_agent,
            paper_tools=self.paper_tools,
            m4_4=True,
            **kwargs,
        )

    def _complete_two_doc_slice(self):
        candidates = [
            {
                "paper_id": "aminer-paper-a",
                "doi": "10.1000/example-a",
                "title": "Object classification A",
                "year": 2020,
                "venue": "Example Journal",
                "authors": ["A. Author"],
                "abstract_slice": "Object data and classification A.",
            },
            {
                "paper_id": "aminer-paper-b",
                "doi": "10.1000/example-b",
                "title": "Object classification B",
                "year": 2021,
                "venue": "Example Journal",
                "authors": ["B. Author"],
                "abstract_slice": "Object data and classification B.",
            },
        ]
        ordered = [
            {
                "external_doc_id": "aminer-paper-b",
                "npl_id": "NPL:aminer-paper-b",
                "doi": "10.1000/example-b",
                "matched_feature_ids": ["F1"],
                "reason_code": "high_relevance",
            },
            {
                "external_doc_id": "aminer-paper-a",
                "npl_id": "NPL:aminer-paper-a",
                "doi": "10.1000/example-a",
                "matched_feature_ids": ["F1"],
                "reason_code": "high_relevance",
            },
        ]

        def paper(context):
            context["read_file"](context["task_info_path"])
            context["read_file"](context["feature_path"])
            context["search_papers"]("two document fixture")
            return {"schema_version": 1, "status": "completed", "candidates": candidates}

        def pscreen(context):
            for key in (
                "task_info_path", "feature_path", "paper_result_path",
                "enriched_candidates_path",
            ):
                context["read_file"](context[key])
            return {
                "schema_version": 1,
                "status": "completed",
                "high_relevance": ordered,
                "not_relevant": [],
                "blocked_fulltext": [],
                "need_fulltext": ordered,
            }

        self.paper_agent = paper
        self.pscreen_agent = pscreen
        self.paper_tools = {
            "search_papers": lambda _request: {
                "status": "success", "results": candidates,
            },
        }
        self.run_slice()

    def test_two_documents_fan_out_and_merge_in_pscreen_order(self):
        release_b = threading.Event()
        b_terminal = threading.Event()
        compare_order = []
        lock = threading.Lock()
        metadata = {
            "10.1000/example-a": ("Object classification A", 2020, ["A. Author"], b"%PDF-A"),
            "10.1000/example-b": ("Object classification B", 2021, ["B. Author"], b"%PDF-B"),
        }
        fulltext = {
            b"%PDF-A": "Object classification A\n10.1000/example-a\nNPL:aminer-paper-a\ntext A",
            b"%PDF-B": "Object classification B\n10.1000/example-b\nNPL:aminer-paper-b\ntext B",
        }

        def anna(request):
            title, year, authors, payload = metadata[request["doi"]]
            path = Path(request["download_root"]) / "paper.pdf"
            path.write_bytes(payload)
            return {
                "schema_version": runner.M45_ANNA_RESPONSE_SCHEMA_VERSION,
                "status": "success",
                "doi": request["doi"],
                "title": title,
                "year": year,
                "authors": authors,
                "file_path": str(path),
            }

        def pdf(request):
            return {"status": "success", "text": fulltext[Path(request["file_path"]).read_bytes()]}

        def fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            context["fetch_source"]("anna", context["doc_id"])
            fetched = context["fetch_source"]("mcp_pdf", context["doc_id"])
            if context["external_doc_id"] == "aminer-paper-b":
                self.assertTrue(release_b.wait(5))
            submitted = context["submit_fetch"](fetched["receipt_id"])
            if context["external_doc_id"] == "aminer-paper-b":
                b_terminal.set()
            return submitted

        def compare(context):
            for path, _sha256 in context["packet"]["inputs"].values():
                context["read_file"](path)
            doc_id = context["packet"]["external_doc_id"]
            if doc_id == "aminer-paper-a":
                self.assertFalse(b_terminal.is_set())
                release_b.set()
            with lock:
                compare_order.append(doc_id)
            return {"feature_comparisons": [{
                "feature_id": "F1",
                "conclusion": "uncertain",
                "evidence": "The required concept appears in normalized paper text.",
            }]}

        result = runner.run_case(
            self.workspace_root,
            self.case_id,
            fetch_sources={},
            m4_8=True,
            m46_fetch_agent=fetch,
            m46_compare_agent=compare,
            anna_tools={"fetch_source": anna},
            pdf_tools={"mcp_pdf": pdf},
        )

        self.assertEqual(result["status"], "m4_8_npl_round_barrier_closed")
        self.assertEqual(compare_order, ["aminer-paper-a", "aminer-paper-b"])
        self.assertEqual(
            [item["order"] for item in result["documents"]], [0, 1]
        )
        self.assertEqual(
            [item["fetch"]["task_key"] for item in result["documents"]],
            [
                "fetch_NPL:paper_round_001:aminer-paper-b",
                "fetch_NPL:paper_round_001:aminer-paper-a",
            ],
        )
        barrier = current_selection(
            self.database, self.case_id, "barrier:paper-fetch-compare:m4-8:paper_round_001"
        )
        self.assertIsNotNone(barrier)
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM attempts WHERE task_key LIKE 'fetch_NPL:paper_round_001:%'"
                ).fetchone()[0],
                2,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM attempts WHERE task_key LIKE 'compare_NPL:paper_round_001:%'"
                ).fetchone()[0],
                2,
            )

        resumed = runner.run_case(
            self.workspace_root,
            self.case_id,
            fetch_sources={},
            m4_8=True,
            m46_fetch_agent=lambda _context: self.fail("Fetch replayed on resume"),
            m46_compare_agent=lambda _context: self.fail("Compare replayed on resume"),
        )
        self.assertEqual(resumed["status"], "m4_8_npl_round_barrier_closed")

    def test_executor_waits_for_other_document_before_propagating_failure(self):
        other_document_done = threading.Event()
        routes = runner._execution_routes("fixture", None)

        def run_document(*_args, **kwargs):
            chain = kwargs.get("chain")
            if chain is None:
                chain = _args[-1]
            if chain["external_doc_id"] == "aminer-paper-b":
                raise RuntimeError("synthetic document failure")
            other_document_done.set()
            return {"status": "unused"}

        with mock.patch.object(runner, "_m48_run_document", side_effect=run_document):
            with self.assertRaisesRegex(RuntimeError, "synthetic document failure"):
                runner._run_m4_8(
                    self.database, self.workspace, self.case_id, "fixture", routes,
                    runner._m3_capacities(), None, None, None, None, None,
                    paper_round_id="paper_round_001",
                )
        self.assertTrue(other_document_done.is_set())

    def test_eleven_documents_keep_fetch_and_compare_peaks_at_ten(self):
        candidates = [
            {
                "paper_id": f"aminer-paper-{index:02d}",
                "doi": f"10.1000/example-{index:02d}",
                "title": f"Object classification {index:02d}",
                "year": 2020,
                "venue": "Example Journal",
                "authors": [f"Author {index:02d}"],
                "abstract_slice": f"Object data and classification {index:02d}.",
            }
            for index in range(11)
        ]
        ordered = [
            {
                "external_doc_id": candidate["paper_id"],
                "npl_id": f"NPL:{candidate['paper_id']}",
                "doi": candidate["doi"],
                "matched_feature_ids": ["F1"],
                "reason_code": "high_relevance",
            }
            for candidate in candidates
        ]

        def paper(context):
            context["read_file"](context["task_info_path"])
            context["read_file"](context["feature_path"])
            context["search_papers"]("eleven document fixture")
            return {"schema_version": 1, "status": "completed", "candidates": candidates}

        def pscreen(context):
            for key in (
                "task_info_path", "feature_path", "paper_result_path",
                "enriched_candidates_path",
            ):
                context["read_file"](context[key])
            return {
                "schema_version": 1,
                "status": "completed",
                "high_relevance": ordered,
                "not_relevant": [],
                "blocked_fulltext": [],
                "need_fulltext": ordered,
            }

        self.paper_agent = paper
        self.pscreen_agent = pscreen
        self.paper_tools = {
            "search_papers": lambda _request: {
                "status": "success", "results": candidates,
            },
        }
        self.assertEqual(
            self.run_slice(paper_round_id="paper_round_011")["status"],
            "m4_4_paper_pscreen_barrier_closed",
        )

        state_lock = threading.Lock()
        release_fetch = threading.Event()
        first_ten_fetch_started = threading.Event()
        fetch_active = 0
        fetch_peak = 0
        compare_active = 0
        compare_peak = 0
        metadata = {
            candidate["doi"]: candidate for candidate in candidates
        }

        def anna(request):
            candidate = metadata[request["doi"]]
            path = Path(request["download_root"]) / "paper.pdf"
            path.write_bytes(f"%PDF-{candidate['paper_id']}".encode())
            return {
                "schema_version": runner.M45_ANNA_RESPONSE_SCHEMA_VERSION,
                "status": "success",
                "doi": candidate["doi"],
                "title": candidate["title"],
                "year": candidate["year"],
                "authors": candidate["authors"],
                "file_path": str(path),
            }

        def pdf(request):
            paper_id = Path(request["file_path"]).read_bytes().decode().removeprefix("%PDF-")
            candidate = next(item for item in candidates if item["paper_id"] == paper_id)
            return {
                "status": "success",
                "text": (
                    f"{candidate['title']}\n{candidate['doi']}\n"
                    f"NPL:{paper_id}\nnormalized text"
                ),
            }

        def fetch(context):
            nonlocal fetch_active, fetch_peak
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            with state_lock:
                fetch_active += 1
                fetch_peak = max(fetch_peak, fetch_active)
                if fetch_active == 10:
                    first_ten_fetch_started.set()
            try:
                if not release_fetch.wait(10):
                    raise RuntimeError("fetch capacity fixture did not release")
                context["fetch_source"]("anna", context["doc_id"])
                result = context["fetch_source"]("mcp_pdf", context["doc_id"])
                return context["submit_fetch"](result["receipt_id"])
            finally:
                with state_lock:
                    fetch_active -= 1

        def compare(context):
            nonlocal compare_active, compare_peak
            for path, _sha256 in context["packet"]["inputs"].values():
                context["read_file"](path)
            with state_lock:
                compare_active += 1
                compare_peak = max(compare_peak, compare_active)
            try:
                threading.Event().wait(0.005)
                return {"feature_comparisons": [{
                    "feature_id": "F1",
                    "conclusion": "uncertain",
                    "evidence": "The required concept appears in normalized paper text.",
                }]}
            finally:
                with state_lock:
                    compare_active -= 1

        result_holder = []
        errors = []

        def run_documents():
            try:
                result_holder.append(runner.run_case(
                    self.workspace_root,
                    self.case_id,
                    fetch_sources={},
                    m4_8=True,
                    m46_fetch_agent=fetch,
                    m46_compare_agent=compare,
                    anna_tools={"fetch_source": anna},
                    pdf_tools={"mcp_pdf": pdf},
                    paper_round_id="paper_round_011",
                ))
            except BaseException as error:
                errors.append(error)

        worker = threading.Thread(target=run_documents)
        worker.start()
        self.assertTrue(first_ten_fetch_started.wait(10))
        with sqlite3.connect(self.database) as connection:
            rows = connection.execute(
                "SELECT task_key, status FROM attempts "
                "WHERE task_key LIKE 'fetch_NPL:paper_round_011:%'"
            ).fetchall()
        self.assertEqual(len(rows), 10)
        self.assertEqual(sum(status == "running" for _task_key, status in rows), 10)
        release_fetch.set()
        worker.join(30)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(result_holder[0]["status"], "m4_8_npl_round_barrier_closed")
        self.assertEqual(fetch_peak, 10)
        self.assertLessEqual(compare_peak, 10)


class M48CliTest(unittest.TestCase):
    def _formal_clients(self, adapters):
        anna = mock.Mock()
        pdf = mock.Mock()
        paddle = mock.Mock()
        deepseek = mock.Mock()
        anna.tool_adapters.return_value = {"fetch_source": adapters["anna"]}
        anna.fetch_source = adapters["anna"]
        pdf.extract_pdf_text = adapters["pdf"]
        paddle.ocr = adapters["paddle"]
        deepseek.ocr = adapters["deepseek"]
        paddle.source.environment = {}
        deepseek.source.environment = {}
        return anna, pdf, paddle, deepseek

    def _formal_patches(self, clients, run_case):
        anna, pdf, paddle, deepseek = clients
        return mock.patch(
            "patent_review.cli._runtime",
            return_value=("formal", {}, {"fetch": [], "compare": []}),
        ), mock.patch("patent_review.cli.load_anna_source", return_value=mock.sentinel.anna), mock.patch(
            "patent_review.cli.load_pdf_source", return_value=mock.sentinel.pdf
        ), mock.patch("patent_review.cli.load_ocr_source", return_value=mock.sentinel.ocr), mock.patch(
            "patent_review.cli.AnnaMcpClient", return_value=anna
        ), mock.patch("patent_review.cli.PdfMcpClient", return_value=pdf), mock.patch(
            "patent_review.cli.OcrMcpClient", side_effect=[paddle, deepseek]
        ), mock.patch("patent_review.cli.formal_fetch_sources", return_value={}), mock.patch(
            "patent_review.cli.load_mcp_environment",
            return_value={
                "ANNAS_SECRET_KEY": "test-anna",
                "ANNAS_DOWNLOAD_PATH": "/portable/downloads",
            },
        ), mock.patch(
            "patent_review.cli.run_case", side_effect=run_case
        )

    def test_formal_cli_assembles_and_closes_m48_clients(self):
        anna = mock.Mock()
        pdf = mock.Mock()
        paddle = mock.Mock()
        deepseek = mock.Mock()
        paddle.source.environment = {}
        deepseek.source.environment = {}
        anna.tool_adapters.return_value = {"fetch_source": mock.Mock()}
        with mock.patch(
            "patent_review.cli._runtime",
            return_value=("formal", {}, {"fetch": [], "compare": []}),
        ), mock.patch("patent_review.cli.load_anna_source", return_value=mock.sentinel.anna), mock.patch(
            "patent_review.cli.load_pdf_source", return_value=mock.sentinel.pdf
        ), mock.patch("patent_review.cli.load_ocr_source", return_value=mock.sentinel.ocr), mock.patch(
            "patent_review.cli.AnnaMcpClient", return_value=anna
        ), mock.patch("patent_review.cli.PdfMcpClient", return_value=pdf), mock.patch(
            "patent_review.cli.OcrMcpClient", side_effect=[paddle, deepseek]
        ), mock.patch("patent_review.cli.formal_fetch_sources", return_value={}), mock.patch(
            "patent_review.cli.load_mcp_environment",
            return_value={
                "ANNAS_SECRET_KEY": "test-anna",
                "ANNAS_DOWNLOAD_PATH": "/portable/downloads",
            },
        ), mock.patch(
            "patent_review.cli.run_case",
            return_value={"case_id": "CN115600578A", "status": "ok"},
        ) as run, mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(cli.main(["case", "run", "CN115600578A", "--m4-8"]), 0)
        for client in (anna, pdf, paddle, deepseek):
            client.validate.assert_called_once_with()
        for client in (anna, pdf, paddle, deepseek):
            client.close.assert_called_once_with()
        self.assertTrue(run.call_args.kwargs["m4_8"])
        self.assertEqual(set(run.call_args.kwargs["pdf_tools"]), {
            "mcp_pdf", "paddleocr_vl", "deepseek_ocr_2",
        })
        self.assertNotIn("epo_search", run.call_args.kwargs)

    def test_formal_m48_serializes_each_client_but_not_other_clients(self):
        state_lock = threading.Lock()
        release = threading.Event()
        entered = {name: threading.Event() for name in ("anna", "pdf", "paddle", "deepseek")}
        states = {name: {"active": 0, "peak": 0} for name in entered}
        overall_peak = [0]

        def adapter(name):
            def invoke(_request):
                with state_lock:
                    states[name]["active"] += 1
                    states[name]["peak"] = max(states[name]["peak"], states[name]["active"])
                    overall_peak[0] = max(
                        overall_peak[0], sum(value["active"] for value in states.values())
                    )
                entered[name].set()
                if not release.wait(2):
                    raise AssertionError(f"{name} adapter did not release")
                with state_lock:
                    states[name]["active"] -= 1
                return {"status": "success"}

            return invoke

        clients = self._formal_clients({name: adapter(name) for name in entered})

        def run_case(*_args, **kwargs):
            adapters = [
                kwargs["anna_tools"]["fetch_source"],
                kwargs["pdf_tools"]["mcp_pdf"],
                kwargs["pdf_tools"]["paddleocr_vl"],
                kwargs["pdf_tools"]["deepseek_ocr_2"],
            ]
            with ThreadPoolExecutor(max_workers=8) as executor:
                futures = [executor.submit(adapter, {}) for adapter in adapters for _ in range(2)]
                all_entered = all(event.wait(2) for event in entered.values())
                release.set()
                for future in futures:
                    future.result()
            self.assertTrue(all_entered)
            self.assertEqual({name: value["peak"] for name, value in states.items()}, {
                "anna": 1, "pdf": 1, "paddle": 1, "deepseek": 1,
            })
            self.assertGreater(overall_peak[0], 1)
            return {"case_id": "CN115600578A", "status": "ok"}

        patches = self._formal_patches(clients, run_case)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7], patches[8], patches[9], mock.patch(
            "sys.stdout", new_callable=io.StringIO
        ):
            self.assertEqual(cli.main(["case", "run", "CN115600578A", "--m4-8"]), 0)
        for client in clients:
            client.close.assert_called_once_with()

    def test_formal_m48_closes_clients_after_executor_exception(self):
        worker_done = threading.Event()
        clients = self._formal_clients({
            name: (lambda _request: {"status": "success"})
            for name in ("anna", "pdf", "paddle", "deepseek")
        })
        for client in clients:
            client.close.side_effect = lambda client=client: self.assertTrue(worker_done.is_set())

        def failing_run_case(*_args, **_kwargs):
            def worker():
                threading.Event().wait(0.05)
                worker_done.set()

            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(worker)
                future.result()
            raise RuntimeError("synthetic executor failure")

        patches = self._formal_patches(clients, failing_run_case)
        with self.assertRaisesRegex(RuntimeError, "synthetic executor failure"):
            with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7], patches[8], patches[9]:
                cli.main(["case", "run", "CN115600578A", "--m4-8"])
        for client in clients:
            client.close.assert_called_once_with()

    def test_formal_provide_paper_pdf_validates_before_runner_exposure(self):
        pdf = mock.Mock()
        paddle = mock.Mock()
        deepseek = mock.Mock()
        paddle.source.environment = {}
        deepseek.source.environment = {}
        events = []
        pdf.validate.side_effect = lambda: events.append("pdf.validate")
        paddle.validate.side_effect = lambda: events.append("paddle.validate")
        deepseek.validate.side_effect = lambda: events.append("deepseek.validate")

        def provide(*_args, **kwargs):
            events.append("runner")
            self.assertEqual(events, [
                "pdf.validate", "paddle.validate", "deepseek.validate", "runner",
            ])
            self.assertEqual(set(kwargs["pdf_tools"]), {
                "mcp_pdf", "paddleocr_vl", "deepseek_ocr_2",
            })
            return {"case_id": "CN115600578A", "status": "ok"}

        with mock.patch(
            "patent_review.cli._runtime",
            return_value=("formal", {}, {"fetch": [], "compare": []}),
        ), mock.patch("patent_review.cli.load_pdf_source", return_value=mock.sentinel.pdf), mock.patch(
            "patent_review.cli.load_ocr_source", return_value=mock.sentinel.ocr
        ), mock.patch("patent_review.cli.PdfMcpClient", return_value=pdf), mock.patch(
            "patent_review.cli.OcrMcpClient", side_effect=[paddle, deepseek]
        ), mock.patch("patent_review.cli.provide_paper_pdf", side_effect=provide), mock.patch(
            "sys.stdout", new_callable=io.StringIO
        ):
            self.assertEqual(cli.main([
                "case", "provide-paper-pdf", "CN115600578A", "paper.pdf",
                "--paper-round-id", "paper_round_001",
            ]), 0)
        self.assertEqual(events[-1], "runner")
        for client in (pdf, paddle, deepseek):
            client.close.assert_called_once_with()

    def test_formal_provide_paper_pdf_validation_failure_closes_without_runner(self):
        pdf = mock.Mock()
        paddle = mock.Mock()
        deepseek = mock.Mock()
        paddle.source.environment = {}
        deepseek.source.environment = {}
        pdf.validate.side_effect = lambda: None
        paddle.validate.side_effect = lambda: None
        deepseek.validate.side_effect = RuntimeError("deepseek validation failed")
        with mock.patch(
            "patent_review.cli._runtime",
            return_value=("formal", {}, {"fetch": [], "compare": []}),
        ), mock.patch("patent_review.cli.load_pdf_source", return_value=mock.sentinel.pdf), mock.patch(
            "patent_review.cli.load_ocr_source", return_value=mock.sentinel.ocr
        ), mock.patch("patent_review.cli.PdfMcpClient", return_value=pdf), mock.patch(
            "patent_review.cli.OcrMcpClient", side_effect=[paddle, deepseek]
        ), mock.patch("patent_review.cli.provide_paper_pdf") as provide:
            with self.assertRaisesRegex(RuntimeError, "deepseek validation failed"):
                cli.main([
                    "case", "provide-paper-pdf", "CN115600578A", "paper.pdf",
                    "--paper-round-id", "paper_round_001",
                ])
        provide.assert_not_called()
        for client in (pdf, paddle, deepseek):
            client.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
