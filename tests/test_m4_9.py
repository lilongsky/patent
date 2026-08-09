import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from patent_review import runner
from patent_review.db import case_status, current_selection
from tests import test_m4_4


class M49Test(unittest.TestCase):
    def setUp(self):
        self.base = test_m4_4.M44Test()
        self.base.setUp()
        self.workspace_root = self.base.workspace_root
        self.workspace = self.base.workspace
        self.database = self.base.database
        self.case_id = "CN115600578A"
        self.docs = ("aminer-paper-a", "aminer-paper-b", "aminer-paper-c")
        self._complete_three_doc_slice()

    def tearDown(self):
        self.base.tearDown()

    def _complete_three_doc_slice(self):
        candidates = [
            {
                "paper_id": doc,
                "doi": f"10.1000/{doc}",
                "title": f"Object classification {doc}",
                "year": 2020 + index,
                "venue": "Example Journal",
                "authors": [f"Author {doc}"],
                "abstract_slice": f"Object data and classification {doc}.",
            }
            for index, doc in enumerate(self.docs)
        ]
        self._candidates = candidates
        ordered = [
            {
                "external_doc_id": doc,
                "npl_id": f"NPL:{doc}",
                "doi": f"10.1000/{doc}",
                "matched_feature_ids": ["F1"],
                "reason_code": "high_relevance",
            }
            for doc in self.docs
        ]

        def paper(context):
            context["read_file"](context["task_info_path"])
            context["read_file"](context["feature_path"])
            context["search_papers"]("three document fixture")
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
        runner.run_case(
            self.workspace_root,
            self.case_id,
            fetch_sources={},
            paper_agent=self.paper_agent,
            pscreen_agent=self.pscreen_agent,
            paper_tools=self.paper_tools,
            m4_4=True,
        )

    def _fanout_tools(self, manual_docs):
        fulltext = {
            doc: f"Object classification {doc}\n10.1000/{doc}\nNPL:{doc}\ntext"
            for doc in self.docs
        }
        compare_calls = []

        def anna(request):
            doc = request["doi"].rsplit("/", 1)[-1]
            if doc in manual_docs:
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

        def pdf(request):
            doc = Path(request["file_path"]).read_bytes().decode().removeprefix("%PDF-")
            return {"status": "success", "text": fulltext[doc]}

        def fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            doc = context["external_doc_id"]
            anna_result = context["fetch_source"]("anna", context["doc_id"])
            if doc in manual_docs:
                self.assertEqual(anna_result["status"], "failed")
                return context["finish_fetch"]("needs_input", "sources_exhausted")
            result = context["fetch_source"]("mcp_pdf", context["doc_id"])
            return context["submit_fetch"](result["receipt_id"])

        def compare(context):
            for path, _sha256 in context["packet"]["inputs"].values():
                context["read_file"](path)
            compare_calls.append(context["packet"]["external_doc_id"])
            return {"feature_comparisons": [{
                "feature_id": "F1", "conclusion": "uncertain",
                "evidence": "The required concept appears in normalized paper text.",
            }]}

        return fulltext, compare_calls, anna, pdf, fetch, compare

    def _counts(self, doc):
        fetch = f"fetch_NPL:paper_round_001:{doc}"
        compare = f"compare_NPL:paper_round_001:{doc}"
        with sqlite3.connect(self.database) as connection:
            return tuple(
                connection.execute(
                    "SELECT count(*) FROM " + table + " WHERE task_key IN (?, ?)",
                    (fetch, compare),
                ).fetchone()[0]
                for table in ("attempts", "model_calls", "tool_calls", "artifacts")
            )

    def test_three_documents_open_then_provide_one_manual_and_close(self):
        fulltext = {
            doc: f"Object classification {doc}\n10.1000/{doc}\nNPL:{doc}\ntext"
            for doc in self.docs
        }
        compare_calls = []

        def anna(request):
            doc = request["doi"].rsplit("/", 1)[-1]
            if doc == "aminer-paper-c":
                return {"status": "failed", "error_class": "anna_no_exact_match"}
            path = Path(request["download_root"]) / "paper.pdf"
            path.write_bytes(f"%PDF-{doc}".encode())
            candidate = next(
                item for item in self._candidates if item["paper_id"] == doc
            )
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
            payload = Path(request["file_path"]).read_bytes()
            doc = payload.decode().removeprefix("%PDF-")
            return {"status": "success", "text": fulltext[doc]}

        def fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            doc = context["external_doc_id"]
            anna_result = context["fetch_source"]("anna", context["doc_id"])
            if doc == "aminer-paper-c":
                self.assertEqual(anna_result["status"], "failed")
                return context["finish_fetch"]("needs_input", "sources_exhausted")
            result = context["fetch_source"]("mcp_pdf", context["doc_id"])
            return context["submit_fetch"](result["receipt_id"])

        def compare(context):
            for path, _sha256 in context["packet"]["inputs"].values():
                context["read_file"](path)
            compare_calls.append(context["packet"]["external_doc_id"])
            return {"feature_comparisons": [{
                "feature_id": "F1",
                "conclusion": "uncertain",
                "evidence": "The required concept appears in normalized paper text.",
            }]}

        self._candidates = [
            {
                "paper_id": doc,
                "doi": f"10.1000/{doc}",
                "title": f"Object classification {doc}",
                "year": 2020 + index,
                "venue": "Example Journal",
                "authors": [f"Author {doc}"],
                "abstract_slice": f"Object data and classification {doc}.",
            }
            for index, doc in enumerate(self.docs)
        ]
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
        self.assertEqual(result["status"], "m4_8_npl_round_barrier_open")
        self.assertEqual([item["status"] for item in result["documents"]], [
            "selected_compare", "selected_compare", "waiting_manual_pdf",
        ])
        self.assertEqual(result["counts"], {
            "need_fulltext": 3,
            "selected_compare": 2,
            "waiting_manual_pdf": 1,
            "failed": 0,
        })
        self.assertEqual(result["waiting_orders"], [2])
        self.assertEqual(
            json.loads((self.workspace / result["round_barrier_path"]).read_text())["round_barrier"],
            "open",
        )
        self.assertEqual(case_status(self.workspace_root, self.case_id)["status"], "waiting_user")
        self.assertEqual(case_status(self.workspace_root, self.case_id)["phase"], "manual_paper_pdf")
        before = {doc: self._counts(doc) for doc in self.docs[:2]}

        def manual_fetch(context):
            self.assertEqual(context["external_doc_id"], "aminer-paper-c")
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            result = context["fetch_source"]("mcp_pdf", context["doc_id"])
            return context["submit_fetch"](result["receipt_id"])

        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "paper-c.pdf"
            pdf_path.write_bytes(b"%PDF-aminer-paper-c")
            resumed = runner.provide_paper_pdf(
                self.workspace_root,
                self.case_id,
                pdf_path,
                paper_round_id="paper_round_001",
                doc_id="aminer-paper-c",
                m46_fetch_agent=manual_fetch,
                m46_compare_agent=compare,
                pdf_tools={"mcp_pdf": pdf},
            )

        self.assertEqual(resumed["status"], "m4_8_npl_round_barrier_closed")
        self.assertEqual(compare_calls.count("aminer-paper-c"), 1)
        self.assertEqual({doc: self._counts(doc) for doc in self.docs[:2]}, before)
        self.assertEqual(case_status(self.workspace_root, self.case_id)["status"], "active")
        self.assertEqual(case_status(self.workspace_root, self.case_id)["phase"], "m4_9_npl_round_closed")
        round_value = json.loads(
            (self.workspace / current_selection(
                self.database, self.case_id, "paper-round:m4-8:paper_round_001"
            )["artifact_path"]).read_text()
        )
        self.assertEqual([item["status"] for item in round_value["documents"]], [
            "selected_compare", "selected_compare", "selected_compare",
        ])
        self.assertEqual(round_value["round_barrier"], "closed")

    def test_closed_manual_barrier_after_aggregate_crash_rebuilds_without_replay(self):
        _fulltext, compare_calls, anna, pdf, fetch, compare = self._fanout_tools({
            "aminer-paper-c",
        })
        opened = runner.run_case(
            self.workspace_root, self.case_id, fetch_sources={}, m4_8=True,
            m46_fetch_agent=fetch, m46_compare_agent=compare,
            anna_tools={"fetch_source": anna}, pdf_tools={"mcp_pdf": pdf},
        )
        before_crash = {doc: self._counts(doc) for doc in self.docs}

        def manual_fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            value = context["fetch_source"]("mcp_pdf", context["doc_id"])
            return context["submit_fetch"](value["receipt_id"])

        original_run_m4_8 = runner._run_m4_8

        def injected_crash(*_args, **_kwargs):
            raise SystemExit("injected after per-doc close")

        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "paper-c.pdf"
            pdf_path.write_bytes(b"%PDF-aminer-paper-c")
            runner._run_m4_8 = injected_crash
            try:
                with self.assertRaises(SystemExit):
                    runner.provide_paper_pdf(
                        self.workspace_root, self.case_id, pdf_path,
                        paper_round_id="paper_round_001", doc_id="aminer-paper-c",
                        m46_fetch_agent=manual_fetch, m46_compare_agent=compare,
                        pdf_tools={"mcp_pdf": pdf},
                    )
            finally:
                runner._run_m4_8 = original_run_m4_8

            manual_task_key = opened["documents"][2]["manual_barrier"]["task_key"]
            manual_pointer = current_selection(
                self.database, self.case_id, manual_task_key,
            )
            manual_value = json.loads(
                (self.workspace / manual_pointer["artifact_path"]).read_text()
            )
            self.assertEqual(manual_value["status"], "closed")
            round_selection = current_selection(
                self.database, self.case_id,
                "paper-round:m4-8:paper_round_001",
            )
            round_value = json.loads(
                (self.workspace / round_selection["artifact_path"]).read_text()
            )
            self.assertEqual(round_value["round_barrier"], "open")
            before_retry = {doc: self._counts(doc) for doc in self.docs}
            self.assertNotEqual(before_retry, before_crash)

            def unexpected(_context):
                self.fail("retry replayed Fetch/Compare/MCP")

            resumed = runner.provide_paper_pdf(
                self.workspace_root, self.case_id, pdf_path,
                paper_round_id="paper_round_001", doc_id="aminer-paper-c",
                m46_fetch_agent=unexpected, m46_compare_agent=unexpected,
                pdf_tools={"mcp_pdf": unexpected},
            )

        self.assertEqual(resumed["status"], "m4_8_npl_round_barrier_closed")
        self.assertEqual(compare_calls.count("aminer-paper-c"), 1)
        self.assertEqual({doc: self._counts(doc) for doc in self.docs}, before_retry)
        self.assertEqual(case_status(self.workspace_root, self.case_id)["status"], "active")
        self.assertEqual(
            case_status(self.workspace_root, self.case_id)["phase"],
            "m4_9_npl_round_closed",
        )

    def test_closed_manual_barrier_rejects_older_manual_receipt_hash(self):
        _fulltext, compare_calls, anna, pdf, fetch, compare = self._fanout_tools({
            "aminer-paper-c",
        })
        opened = runner.run_case(
            self.workspace_root, self.case_id, fetch_sources={}, m4_8=True,
            m46_fetch_agent=fetch, m46_compare_agent=compare,
            anna_tools={"fetch_source": anna},
            pdf_tools={"mcp_pdf": pdf},
        )
        c_pdf_calls = []

        def pdf_tool(request):
            payload = Path(request["file_path"]).read_bytes().decode()
            doc = "aminer-paper-c"
            if doc == "aminer-paper-c":
                c_pdf_calls.append(payload)
                if len(c_pdf_calls) == 1:
                    return {"status": "no_text"}
            return {
                "status": "success",
                "text": f"Object classification {doc}\n10.1000/{doc}\nNPL:{doc}\ntext",
            }

        def manual_fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            value = context["fetch_source"]("mcp_pdf", context["doc_id"])
            if value["status"] == "no_text":
                return context["finish_fetch"]("needs_input", value["reason_code"])
            return context["submit_fetch"](value["receipt_id"])

        aggregate_keys = (
            "candidate-state:m4-8:%",
            "paper-round:m4-8:%",
            "barrier:paper-fetch-compare:m4-8:%",
        )

        def stable_counts():
            clauses = " AND ".join("task_key NOT LIKE ?" for _ in aggregate_keys)
            parameters = (self.case_id, *aggregate_keys)
            with sqlite3.connect(self.database) as connection:
                values = [
                    connection.execute(
                        f"SELECT count(*) FROM {table} WHERE case_id = ? AND {clauses}",
                        parameters,
                    ).fetchone()[0]
                    for table in ("attempts", "model_calls", "tool_calls", "artifacts")
                ]
                values.append(connection.execute(
                    f"SELECT count(*) FROM task_selections WHERE case_id = ? AND {clauses}",
                    parameters,
                ).fetchone()[0])
            return tuple(values)

        with tempfile.TemporaryDirectory() as directory:
            h1 = Path(directory) / "paper-c-h1.pdf"
            h2 = Path(directory) / "paper-c-h2.pdf"
            h1.write_bytes(b"%PDF-aminer-paper-c-H1")
            h2.write_bytes(b"%PDF-aminer-paper-c-H2")
            first = runner.provide_paper_pdf(
                self.workspace_root, self.case_id, h1,
                paper_round_id="paper_round_001", doc_id="aminer-paper-c",
                m46_fetch_agent=manual_fetch,
                m46_compare_agent=lambda _context: self.fail("H1 Compare ran"),
                pdf_tools={"mcp_pdf": pdf_tool},
            )
            self.assertEqual(first["status"], "m4_8_npl_round_barrier_open")

            original_run_m4_8 = runner._run_m4_8

            def injected_crash(*_args, **_kwargs):
                raise SystemExit("injected after H2 per-doc close")

            runner._run_m4_8 = injected_crash
            try:
                with self.assertRaises(SystemExit):
                    runner.provide_paper_pdf(
                        self.workspace_root, self.case_id, h2,
                        paper_round_id="paper_round_001", doc_id="aminer-paper-c",
                        m46_fetch_agent=manual_fetch,
                        m46_compare_agent=compare,
                        pdf_tools={"mcp_pdf": pdf_tool},
                    )
            finally:
                runner._run_m4_8 = original_run_m4_8

            manual_task = opened["documents"][2]["manual_barrier"]["task_key"]
            manual_selection = current_selection(
                self.database, self.case_id, manual_task,
            )
            manual_value = json.loads(
                (self.workspace / manual_selection["artifact_path"]).read_text()
            )
            self.assertEqual(manual_value["status"], "closed")
            h2_candidate_sha = manual_value["selected"]["manual_pdf"]["candidate"]["artifact_sha256"]
            self.assertNotEqual(h2_candidate_sha, hashlib.sha256(h1.read_bytes()).hexdigest())
            self.assertEqual(
                manual_value["selected"]["manual_pdf"]["candidate"]["artifact_sha256"],
                hashlib.sha256(h2.read_bytes()).hexdigest(),
            )
            round_selection = current_selection(
                self.database, self.case_id,
                "paper-round:m4-8:paper_round_001",
            )
            round_value = json.loads(
                (self.workspace / round_selection["artifact_path"]).read_text()
            )
            self.assertEqual(round_value["round_barrier"], "open")
            before_retry = stable_counts()

            def unexpected(_context):
                self.fail("older-hash retry replayed Fetch/Compare/MCP")

            with self.assertRaisesRegex(runner.M2Error, "closed input SHA"):
                runner.provide_paper_pdf(
                    self.workspace_root, self.case_id, h1,
                    paper_round_id="paper_round_001", doc_id="aminer-paper-c",
                    m46_fetch_agent=unexpected, m46_compare_agent=unexpected,
                    pdf_tools={"mcp_pdf": unexpected},
                )
            self.assertEqual(stable_counts(), before_retry)
            self.assertEqual(compare_calls.count("aminer-paper-c"), 1)
            round_value = json.loads(
                (self.workspace / current_selection(
                    self.database, self.case_id,
                    "paper-round:m4-8:paper_round_001",
                )["artifact_path"]).read_text()
            )
            self.assertEqual(round_value["round_barrier"], "open")

            resumed = runner.provide_paper_pdf(
                self.workspace_root, self.case_id, h2,
                paper_round_id="paper_round_001", doc_id="aminer-paper-c",
                m46_fetch_agent=unexpected, m46_compare_agent=unexpected,
                pdf_tools={"mcp_pdf": unexpected},
            )
            self.assertEqual(resumed["status"], "m4_8_npl_round_barrier_closed")
            self.assertEqual(stable_counts(), before_retry)
            self.assertEqual(compare_calls.count("aminer-paper-c"), 1)
            self.assertEqual(
                case_status(self.workspace_root, self.case_id)["phase"],
                "m4_9_npl_round_closed",
            )

    def test_two_manual_documents_require_doc_id_and_close_one_at_a_time(self):
        _fulltext, compare_calls, anna, pdf, _fetch, compare = self._fanout_tools({
            "aminer-paper-b", "aminer-paper-c",
        })
        opened = runner.run_case(
            self.workspace_root, self.case_id, fetch_sources={}, m4_8=True,
            m46_fetch_agent=_fetch, m46_compare_agent=compare,
            anna_tools={"fetch_source": anna}, pdf_tools={"mcp_pdf": pdf},
        )
        self.assertEqual(opened["waiting_orders"], [1, 2])
        self.assertEqual(opened["status"], "m4_8_npl_round_barrier_open")
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "ambiguous.pdf"
            pdf_path.write_bytes(b"%PDF-aminer-paper-b")
            with self.assertRaisesRegex(runner.M2Error, "requires doc_id"):
                runner.provide_paper_pdf(
                    self.workspace_root, self.case_id, pdf_path,
                    paper_round_id="paper_round_001",
                    m46_fetch_agent=lambda _context: self.fail("ambiguous Fetch ran"),
                    m46_compare_agent=lambda _context: self.fail("ambiguous Compare ran"),
                    pdf_tools={"mcp_pdf": lambda _request: self.fail("ambiguous MCP ran")},
                )

        def manual_fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            value = context["fetch_source"]("mcp_pdf", context["doc_id"])
            return context["submit_fetch"](value["receipt_id"])

        with tempfile.TemporaryDirectory() as directory:
            for doc, expected_waiting, expected_status in (
                ("aminer-paper-b", [2], "m4_8_npl_round_barrier_open"),
                ("aminer-paper-c", [], "m4_8_npl_round_barrier_closed"),
            ):
                pdf_path = Path(directory) / f"{doc}.pdf"
                pdf_path.write_bytes(f"%PDF-{doc}".encode())
                resumed = runner.provide_paper_pdf(
                    self.workspace_root, self.case_id, pdf_path,
                    paper_round_id="paper_round_001", doc_id=doc,
                    m46_fetch_agent=manual_fetch,
                    m46_compare_agent=compare,
                    pdf_tools={"mcp_pdf": pdf},
                )
                self.assertEqual(resumed["status"], expected_status)
                self.assertEqual(resumed["waiting_orders"], expected_waiting)
        self.assertEqual(compare_calls.count("aminer-paper-a"), 1)
        self.assertEqual(compare_calls.count("aminer-paper-b"), 1)
        self.assertEqual(compare_calls.count("aminer-paper-c"), 1)

    def test_round_aggregate_tamper_blocks_provide_before_agent(self):
        _fulltext, compare_calls, anna, pdf, fetch, compare = self._fanout_tools({
            "aminer-paper-c",
        })
        runner.run_case(
            self.workspace_root, self.case_id, fetch_sources={}, m4_8=True,
            m46_fetch_agent=fetch, m46_compare_agent=compare,
            anna_tools={"fetch_source": anna}, pdf_tools={"mcp_pdf": pdf},
        )
        selection = current_selection(
            self.database, self.case_id, "paper-round:m4-8:paper_round_001"
        )
        aggregate_path = self.workspace / selection["artifact_path"]
        aggregate_path.chmod(0o644)
        aggregate_path.write_text("tampered", encoding="utf-8")
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "paper-c.pdf"
            pdf_path.write_bytes(b"%PDF-aminer-paper-c")
            with self.assertRaises(runner.M2Error):
                runner.provide_paper_pdf(
                    self.workspace_root, self.case_id, pdf_path,
                    paper_round_id="paper_round_001", doc_id="aminer-paper-c",
                    m46_fetch_agent=lambda _context: self.fail("tampered Fetch ran"),
                    m46_compare_agent=lambda _context: self.fail("tampered Compare ran"),
                    pdf_tools={"mcp_pdf": lambda _request: self.fail("tampered MCP ran")},
                )
        self.assertNotIn("aminer-paper-c", compare_calls)

    def test_manual_barrier_tamper_blocks_provide_before_agent(self):
        _fulltext, compare_calls, anna, pdf, fetch, compare = self._fanout_tools({
            "aminer-paper-c",
        })
        opened = runner.run_case(
            self.workspace_root, self.case_id, fetch_sources={}, m4_8=True,
            m46_fetch_agent=fetch, m46_compare_agent=compare,
            anna_tools={"fetch_source": anna}, pdf_tools={"mcp_pdf": pdf},
        )
        manual = next(item for item in opened["documents"] if item["status"] == "waiting_manual_pdf")
        manual_path = self.workspace / manual["manual_barrier"]["artifact_path"]
        manual_path.chmod(0o644)
        manual_path.write_text("tampered", encoding="utf-8")
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "paper-c.pdf"
            pdf_path.write_bytes(b"%PDF-aminer-paper-c")
            with self.assertRaises(runner.M2Error):
                runner.provide_paper_pdf(
                    self.workspace_root, self.case_id, pdf_path,
                    paper_round_id="paper_round_001", doc_id="aminer-paper-c",
                    m46_fetch_agent=lambda _context: self.fail("tampered Fetch ran"),
                    m46_compare_agent=lambda _context: self.fail("tampered Compare ran"),
                    pdf_tools={"mcp_pdf": lambda _request: self.fail("tampered MCP ran")},
                )
        self.assertNotIn("aminer-paper-c", compare_calls)


class M490Test(unittest.TestCase):
    def setUp(self):
        self.base = test_m4_4.M44Test()
        self.base.setUp()
        self.workspace_root = self.base.workspace_root
        self.workspace = self.base.workspace
        self.database = self.base.database
        self.case_id = "CN115600578A"
        candidate = {
            "paper_id": "aminer-paper-blocked",
            "doi": None,
            "title": "Object data without DOI",
            "year": 2020,
            "venue": "Example Journal",
            "authors": ["Author"],
            "abstract_slice": "Object data.",
        }

        def paper(context):
            context["read_file"](context["task_info_path"])
            context["read_file"](context["feature_path"])
            context["search_papers"]("zero need fulltext fixture")
            return {"schema_version": 1, "status": "completed", "candidates": [candidate]}

        def pscreen(context):
            for key in (
                "task_info_path", "feature_path", "paper_result_path",
                "enriched_candidates_path",
            ):
                context["read_file"](context[key])
            return {
                "schema_version": 1, "status": "completed",
                "high_relevance": [], "not_relevant": [],
                "blocked_fulltext": [{
                    "external_doc_id": candidate["paper_id"],
                    "npl_id": f"NPL:{candidate['paper_id']}",
                    "doi": None, "matched_feature_ids": [],
                    "reason_code": "doi_missing",
                }],
                "need_fulltext": [],
            }

        runner.run_case(
            self.workspace_root, self.case_id, fetch_sources={},
            paper_agent=paper, pscreen_agent=pscreen,
            paper_tools={"search_papers": lambda _request: {
                "status": "success", "results": [candidate],
            }},
            m4_4=True,
        )

    def tearDown(self):
        self.base.tearDown()

    def test_zero_need_fulltext_closes_without_fetch_or_compare(self):
        result = runner.run_case(
            self.workspace_root, self.case_id, fetch_sources={}, m4_8=True,
            m46_fetch_agent=lambda _context: self.fail("zero-doc Fetch ran"),
            m46_compare_agent=lambda _context: self.fail("zero-doc Compare ran"),
        )
        self.assertEqual(result["status"], "m4_8_npl_round_barrier_closed")
        self.assertEqual(result["documents"], [])
        self.assertEqual(result["counts"], {
            "need_fulltext": 0, "selected_compare": 0,
            "waiting_manual_pdf": 0, "failed": 0,
        })
        self.assertEqual(case_status(self.workspace_root, self.case_id)["status"], "active")
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key LIKE 'fetch_NPL:%'"
            ).fetchone()[0], 0)
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key LIKE 'compare_NPL:%'"
            ).fetchone()[0], 0)
if __name__ == "__main__":
    unittest.main()
