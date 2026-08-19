import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from patent_review import runner
from patent_review.db import case_status, current_selection
from tests import test_m4_6


FULLTEXT = test_m4_6.FULLTEXT


class M47Test(unittest.TestCase):
    def setUp(self):
        self.base = test_m4_6.M46Test("test_text_layer_pdf_calls_one_pdf_source_then_compare")
        self.base.setUp()
        self.workspace_root = self.base.workspace_root
        self.workspace = self.base.workspace
        self.database = self.base.database
        self.case_id = self.base.case_id

    def tearDown(self):
        self.base.tearDown()

    def _run(self, *args, **kwargs):
        return self.base._run(*args, **kwargs)

    def _create_manual_barrier(self, calls):
        def anna_unavailable(_request):
            calls.append("anna")
            return {"status": "failed", "error_class": "anna_no_exact_match"}

        def needs_manual_pdf(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            result = context["fetch_source"]("anna", context["doc_id"])
            self.assertEqual(result["status"], "failed")
            return context["finish_fetch"]("needs_input", "sources_exhausted")

        blocked = self._run(
            needs_manual_pdf,
            anna_unavailable,
            {"mcp_pdf": lambda _request: self.fail("automatic PDF source was called")},
        )
        self.assertEqual(blocked["waiting_input_type"], "manual_paper_pdf")
        barrier = current_selection(
            self.database, self.case_id, "barrier:manual-paper-pdf:paper_round_001"
        )
        self.assertIsNotNone(barrier)
        self.assertEqual(case_status(self.workspace_root, self.case_id)["status"], "waiting_user")
        self.assertEqual(case_status(self.workspace_root, self.case_id)["phase"], "manual_paper_pdf")
        return barrier

    def test_manual_text_layer_pdf_creates_barrier_then_resumes_m46(self):
        calls = []
        barrier = self._create_manual_barrier(calls)
        barrier_value = json.loads((self.workspace / barrier["artifact_path"]).read_text())
        self.assertEqual(barrier_value["waiting_input_type"], "manual_paper_pdf")
        self.assertEqual(barrier_value["round_barrier"], "open")

        def manual_fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            self.assertEqual(context["allowed_sources"], ["mcp_pdf"])
            value = context["fetch_source"]("mcp_pdf", context["doc_id"])
            return context["submit_fetch"](value["receipt_id"])

        with tempfile.TemporaryDirectory() as directory:
            pdf = Path(directory) / "manual.pdf"
            pdf.write_bytes(b"%PDF-1.7 synthetic text layer")
            resumed = runner.provide_paper_pdf(
                self.workspace_root,
                self.case_id,
                pdf,
                paper_round_id="paper_round_001",
                m46_fetch_agent=manual_fetch,
                m46_compare_agent=self.base._compare,
                pdf_tools={
                    "mcp_pdf": lambda _request: calls.append("mcp_pdf") or {
                        "status": "success", "text": FULLTEXT,
                    },
                },
            )

        self.assertEqual(resumed["status"], "m4_6_npl_fetch_compare_selected")
        self.assertEqual(calls, ["anna", "mcp_pdf"])
        self.assertIsNotNone(
            current_selection(self.database, self.case_id, "compare_NPL_aminer-paper-1")
        )
        closed = current_selection(
            self.database, self.case_id, "barrier:manual-paper-pdf:paper_round_001"
        )
        closed_value = json.loads((self.workspace / closed["artifact_path"]).read_text())
        self.assertEqual(closed_value["status"], "closed")
        self.assertEqual(closed_value["round_barrier"], "closed")
        self.assertIsNotNone(closed_value["selected"]["manual_pdf"])
        state = case_status(self.workspace_root, self.case_id)
        self.assertEqual(state["status"], "active")
        self.assertEqual(state["phase"], "m4_7_manual_paper_pdf_resumed")
        with sqlite3.connect(self.database) as connection:
            sources = connection.execute(
                "SELECT args_json FROM tool_calls "
                "WHERE task_key = 'fetch_NPL_aminer-paper-1' AND tool_name = 'fetch_source' "
                "ORDER BY rowid"
            ).fetchall()
        self.assertEqual([json.loads(value)["source"] for (value,) in sources], ["anna", "mcp_pdf"])

    def test_manual_scanned_pdf_lets_agent_choose_one_ocr(self):
        calls = []
        self._create_manual_barrier(calls)

        def manual_scanned_fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            pdf = context["fetch_source"]("mcp_pdf", context["doc_id"])
            self.assertEqual(pdf["status"], "no_text")
            ocr = context["fetch_source"]("paddleocr_vl", context["doc_id"])
            self.assertEqual(ocr["status"], "success")
            return context["submit_fetch"](ocr["receipt_id"])

        def ocr(request):
            calls.append("paddleocr_vl")
            Path(request["output_file"]).write_text(FULLTEXT, encoding="utf-8")
            return {
                "status": "success",
                "output_file": request["output_file"],
                "char_count": len(FULLTEXT),
            }

        with tempfile.TemporaryDirectory() as directory:
            pdf = Path(directory) / "manual-scanned.pdf"
            pdf.write_bytes(b"%PDF-1.7 synthetic scanned")
            result = runner.provide_paper_pdf(
                self.workspace_root,
                self.case_id,
                pdf,
                paper_round_id="paper_round_001",
                m46_fetch_agent=manual_scanned_fetch,
                m46_compare_agent=self.base._compare,
                pdf_tools={
                    "mcp_pdf": lambda _request: calls.append("mcp_pdf") or {
                        "status": "no_text",
                    },
                    "paddleocr_vl": ocr,
                },
            )
        self.assertEqual(result["status"], "m4_6_npl_fetch_compare_selected")
        self.assertEqual(calls, ["anna", "mcp_pdf", "paddleocr_vl"])
        self.assertIsNotNone(
            current_selection(self.database, self.case_id, "compare_NPL_aminer-paper-1")
        )

    def test_same_hash_after_selected_fetch_compare_crash_closes_without_replay(self):
        calls = []
        self._create_manual_barrier(calls)

        def manual_fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            value = context["fetch_source"]("mcp_pdf", context["doc_id"])
            return context["submit_fetch"](value["receipt_id"])

        original_persist = runner._persist_m4_1_snapshot

        def crash_before_manual_close(*args):
            snapshot = args[4]
            if (
                snapshot.get("task_key") == "barrier:manual-paper-pdf:paper_round_001"
                and snapshot.get("status") == "closed"
            ):
                raise SystemExit("crash before manual barrier close")
            return original_persist(*args)

        with tempfile.TemporaryDirectory() as directory:
            pdf = Path(directory) / "manual-selected-before-close.pdf"
            pdf.write_bytes(b"%PDF-1.7 selected fetch compare crash")
            with mock.patch.object(
                runner, "_persist_m4_1_snapshot", side_effect=crash_before_manual_close
            ):
                with self.assertRaises(SystemExit):
                    runner.provide_paper_pdf(
                        self.workspace_root, self.case_id, pdf,
                        paper_round_id="paper_round_001",
                        m46_fetch_agent=manual_fetch,
                        m46_compare_agent=self.base._compare,
                        pdf_tools={
                            "mcp_pdf": lambda _request: calls.append("mcp_pdf") or {
                                "status": "success", "text": FULLTEXT,
                            },
                        },
                    )
            open_barrier = current_selection(
                self.database, self.case_id,
                "barrier:manual-paper-pdf:paper_round_001",
            )
            open_value = json.loads(
                (self.workspace / open_barrier["artifact_path"]).read_text()
            )
            self.assertEqual(open_value["status"], "open")
            current_candidate = current_selection(
                self.database, self.case_id,
                "candidate-state:m4-6:paper_round_001",
            )
            self.assertNotEqual(
                current_candidate["selection_seq"],
                open_value["selected"]["candidate_snapshot"]["selection_seq"],
            )
            self.assertEqual(case_status(self.workspace_root, self.case_id)["status"], "waiting_user")
            with sqlite3.connect(self.database) as connection:
                before_fetch_tools = connection.execute(
                    "SELECT COUNT(*) FROM tool_calls WHERE task_key = ?",
                    ("fetch_NPL_aminer-paper-1",),
                ).fetchone()[0]
                before_compare_tools = connection.execute(
                    "SELECT COUNT(*) FROM tool_calls WHERE task_key = ?",
                    ("compare_NPL_aminer-paper-1",),
                ).fetchone()[0]
                before_fetch_attempts = connection.execute(
                    "SELECT COUNT(*) FROM attempts WHERE task_key = ?",
                    ("fetch_NPL_aminer-paper-1",),
                ).fetchone()[0]
                before_compare_attempts = connection.execute(
                    "SELECT COUNT(*) FROM attempts WHERE task_key = ?",
                    ("compare_NPL_aminer-paper-1",),
                ).fetchone()[0]
            resumed = runner.provide_paper_pdf(
                self.workspace_root, self.case_id, pdf,
                paper_round_id="paper_round_001",
                m46_fetch_agent=lambda _context: self.fail("Fetch Agent replayed"),
                m46_compare_agent=lambda _context: self.fail("Compare replayed"),
                pdf_tools={"mcp_pdf": lambda _request: self.fail("MCP replayed")},
            )
            self.assertEqual(resumed["status"], "m4_6_npl_fetch_compare_selected")
            with sqlite3.connect(self.database) as connection:
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM tool_calls WHERE task_key = ?",
                        ("fetch_NPL_aminer-paper-1",),
                    ).fetchone()[0],
                    before_fetch_tools,
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM tool_calls WHERE task_key = ?",
                        ("compare_NPL_aminer-paper-1",),
                    ).fetchone()[0],
                    before_compare_tools,
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM attempts WHERE task_key = ?",
                        ("fetch_NPL_aminer-paper-1",),
                    ).fetchone()[0],
                    before_fetch_attempts,
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM attempts WHERE task_key = ?",
                        ("compare_NPL_aminer-paper-1",),
                    ).fetchone()[0],
                    before_compare_attempts,
                )
            closed = current_selection(
                self.database, self.case_id,
                "barrier:manual-paper-pdf:paper_round_001",
            )
            closed_value = json.loads(
                (self.workspace / closed["artifact_path"]).read_text()
            )
            self.assertEqual(closed_value["status"], "closed")
            self.assertEqual(
                case_status(self.workspace_root, self.case_id)["phase"],
                "m4_7_manual_paper_pdf_resumed",
            )
        self.assertEqual(calls, ["anna", "mcp_pdf"])

    def test_historical_candidate_artifact_tamper_blocks_crash_retry(self):
        calls = []
        self._create_manual_barrier(calls)

        def manual_fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            value = context["fetch_source"]("mcp_pdf", context["doc_id"])
            return context["submit_fetch"](value["receipt_id"])

        original_persist = runner._persist_m4_1_snapshot

        def crash_before_manual_close(*args):
            snapshot = args[4]
            if (
                snapshot.get("task_key") == "barrier:manual-paper-pdf:paper_round_001"
                and snapshot.get("status") == "closed"
            ):
                raise SystemExit("crash before manual barrier close")
            return original_persist(*args)

        with tempfile.TemporaryDirectory() as directory:
            pdf = Path(directory) / "manual-selected-before-close.pdf"
            pdf.write_bytes(b"%PDF-1.7 selected fetch compare tamper")
            with mock.patch.object(
                runner, "_persist_m4_1_snapshot", side_effect=crash_before_manual_close
            ):
                with self.assertRaises(SystemExit):
                    runner.provide_paper_pdf(
                        self.workspace_root, self.case_id, pdf,
                        paper_round_id="paper_round_001",
                        m46_fetch_agent=manual_fetch,
                        m46_compare_agent=self.base._compare,
                        pdf_tools={
                            "mcp_pdf": lambda _request: calls.append("mcp_pdf") or {
                                "status": "success", "text": FULLTEXT,
                            },
                        },
                    )
            barrier = current_selection(
                self.database, self.case_id,
                "barrier:manual-paper-pdf:paper_round_001",
            )
            barrier_value = json.loads(
                (self.workspace / barrier["artifact_path"]).read_text()
            )
            candidate_path = self.workspace / barrier_value["selected"]["candidate_snapshot"]["artifact_path"]
            candidate_path.chmod(0o644)
            candidate_path.write_text("tampered historical candidate", encoding="utf-8")
            with self.assertRaises(runner.M2Error):
                runner.provide_paper_pdf(
                    self.workspace_root, self.case_id, pdf,
                    paper_round_id="paper_round_001",
                    m46_fetch_agent=lambda _context: self.fail("Fetch Agent replayed"),
                    m46_compare_agent=lambda _context: self.fail("Compare replayed"),
                    pdf_tools={"mcp_pdf": lambda _request: self.fail("MCP replayed")},
                )
        self.assertEqual(calls, ["anna", "mcp_pdf"])

    def test_same_manual_pdf_after_closed_barrier_is_rejected_without_side_effect(self):
        calls = []
        self._create_manual_barrier(calls)

        def manual_fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            value = context["fetch_source"]("mcp_pdf", context["doc_id"])
            return context["submit_fetch"](value["receipt_id"])

        with tempfile.TemporaryDirectory() as directory:
            pdf = Path(directory) / "manual.pdf"
            pdf.write_bytes(b"%PDF-1.7 synthetic text layer")
            resumed = runner.provide_paper_pdf(
                self.workspace_root,
                self.case_id,
                pdf,
                paper_round_id="paper_round_001",
                m46_fetch_agent=manual_fetch,
                m46_compare_agent=self.base._compare,
                pdf_tools={
                    "mcp_pdf": lambda _request: calls.append("mcp_pdf") or {
                        "status": "success", "text": FULLTEXT,
                    },
                },
            )
            self.assertEqual(resumed["status"], "m4_6_npl_fetch_compare_selected")
            with sqlite3.connect(self.database) as connection:
                before = connection.execute(
                    "SELECT COUNT(*) FROM artifacts WHERE case_id = ?",
                    (self.case_id,),
                ).fetchone()[0]
                before_calls = connection.execute(
                    "SELECT COUNT(*) FROM tool_calls WHERE case_id = ?",
                    (self.case_id,),
                ).fetchone()[0]
            with self.assertRaises(runner.M2Error):
                runner.provide_paper_pdf(
                    self.workspace_root,
                    self.case_id,
                    pdf,
                    paper_round_id="paper_round_001",
                    m46_fetch_agent=lambda _context: self.fail("Fetch Agent replayed"),
                    m46_compare_agent=lambda _context: self.fail("Compare replayed"),
                    pdf_tools={"mcp_pdf": lambda _request: self.fail("MCP replayed")},
                )
            with sqlite3.connect(self.database) as connection:
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM artifacts WHERE case_id = ?",
                        (self.case_id,),
                    ).fetchone()[0],
                    before,
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM tool_calls WHERE case_id = ?",
                        (self.case_id,),
                    ).fetchone()[0],
                    before_calls,
                )
        self.assertEqual(calls, ["anna", "mcp_pdf"])

    def test_anna_provider_failure_and_raw_candidate_do_not_create_manual_barrier(self):
        calls = []

        def provider_failure(_request):
            calls.append("anna")
            return {"status": "failed", "error_class": "anna_tool_failed"}

        def failed_fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            self.assertEqual(
                context["fetch_source"]("anna", context["doc_id"])["status"],
                "failed",
            )
            return context["finish_fetch"]("needs_input", "sources_exhausted")

        failed = self._run(
            failed_fetch,
            provider_failure,
            {"mcp_pdf": lambda _request: self.fail("MCP ran")},
        )
        self.assertEqual(failed["status"], "m4_6_fetch_failed")
        self.assertIsNone(
            current_selection(
                self.database, self.case_id,
                "barrier:manual-paper-pdf:paper_round_001",
            )
        )
        self.assertNotEqual(case_status(self.workspace_root, self.case_id)["status"], "waiting_user")
        self.assertEqual(calls, ["anna"])

    def test_anna_candidate_without_mcp_attempt_cannot_create_manual_barrier(self):
        calls = []

        def anna(request):
            calls.append("anna")
            return self.base._anna([], b"%PDF-1.7 Anna candidate")(request)

        def raw_candidate(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            candidate = context["fetch_source"]("anna", context["doc_id"])
            self.assertEqual(candidate["status"], "needs_normalization")
            return context["finish_fetch"]("needs_input", "manual_fulltext")

        result = self._run(
            raw_candidate,
            anna,
            {"mcp_pdf": lambda _request: self.fail("MCP ran")},
        )
        self.assertEqual(result["status"], "m4_6_fetch_needs_normalization")
        self.assertIsNone(
            current_selection(
                self.database, self.case_id,
                "barrier:manual-paper-pdf:paper_round_001",
            )
        )
        self.assertEqual(calls, ["anna"])

    def test_pdf_parent_symlink_is_rejected_by_m2_stable_fd(self):
        processor_calls = []

        def processor(_path):
            processor_calls.append(True)
            return {
                "publication_number": self.case_id,
                "application_number": "CN202211394832.7",
                "extracted_text": FULLTEXT,
                "fulltext": FULLTEXT,
            }

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            real = root / "real"
            real.mkdir()
            pdf = real / "paper.pdf"
            pdf.write_bytes(b"%PDF-1.7 parent symlink")
            linked = root / "linked"
            linked.symlink_to(real, target_is_directory=True)
            with self.assertRaisesRegex(runner.M2Error, "regular non-symlink"):
                runner.provide_pdf(
                    self.workspace_root, self.case_id, linked / "paper.pdf", processor
                )
        self.assertEqual(processor_calls, [])

    def test_pdf_mutation_during_stable_fd_read_fails_before_registration(self):
        processor_calls = []

        def processor(_path):
            processor_calls.append(True)
            return {
                "publication_number": self.case_id,
                "application_number": "CN202211394832.7",
                "extracted_text": FULLTEXT,
                "fulltext": FULLTEXT,
            }

        with tempfile.TemporaryDirectory() as directory:
            pdf = Path(directory) / "paper.pdf"
            pdf.write_bytes(b"%PDF-1.7 stable input before mutation" * 2)
            original_read = runner.os.read
            mutated = False

            def read_and_mutate(fd, size):
                nonlocal mutated
                data = original_read(fd, size)
                if not mutated:
                    mutated = True
                    pdf.write_bytes(b"%PDF-1.7 changed while being read")
                return data

            with mock.patch.object(runner.os, "read", side_effect=read_and_mutate):
                with self.assertRaisesRegex(runner.M2Error, "stable read"):
                    runner.provide_pdf(
                        self.workspace_root, self.case_id, pdf, processor
                    )
        self.assertEqual(processor_calls, [])

    def test_same_manual_pdf_reuses_open_barrier_artifact_without_fetch_side_effect(self):
        calls = []
        self._create_manual_barrier(calls)

        def blocked_fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            value = context["fetch_source"]("mcp_pdf", context["doc_id"])
            return context["finish_fetch"]("needs_input", value["reason_code"])

        with tempfile.TemporaryDirectory() as directory:
            pdf = Path(directory) / "manual.pdf"
            pdf.write_bytes(b"%PDF-1.7 synthetic text layer")
            first = runner.provide_paper_pdf(
                self.workspace_root,
                self.case_id,
                pdf,
                paper_round_id="paper_round_001",
                m46_fetch_agent=blocked_fetch,
                m46_compare_agent=lambda _context: self.fail("Compare ran"),
                pdf_tools={
                    "mcp_pdf": lambda _request: calls.append("mcp_pdf") or {
                        "status": "no_text",
                    },
                },
            )
            self.assertEqual(first["status"], "m4_6_fetch_needs_normalization")
            with sqlite3.connect(self.database) as connection:
                before = connection.execute(
                    "SELECT COUNT(*) FROM artifacts WHERE case_id = ?",
                    (self.case_id,),
                ).fetchone()[0]
                attempts_before = connection.execute(
                    "SELECT COUNT(*) FROM attempts WHERE task_key = ?",
                    ("fetch_NPL_aminer-paper-1",),
                ).fetchone()[0]
            second = runner.provide_paper_pdf(
                self.workspace_root,
                self.case_id,
                pdf,
                paper_round_id="paper_round_001",
                m46_fetch_agent=lambda _context: self.fail("Fetch Agent replayed"),
                m46_compare_agent=lambda _context: self.fail("Compare replayed"),
                pdf_tools={"mcp_pdf": lambda _request: self.fail("MCP replayed")},
            )
            self.assertEqual(second["status"], "m4_6_fetch_needs_normalization")
            self.assertEqual(second["fetch_result_path"], first["fetch_result_path"])
            self.assertEqual(second["fetch_result_sha256"], first["fetch_result_sha256"])
            with sqlite3.connect(self.database) as connection:
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM artifacts WHERE case_id = ?",
                        (self.case_id,),
                    ).fetchone()[0],
                    before,
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM attempts WHERE task_key = ?",
                        ("fetch_NPL_aminer-paper-1",),
                    ).fetchone()[0],
                    attempts_before,
                )
                receipt_paths = connection.execute(
                    "SELECT relative_path FROM artifacts WHERE case_id = ? "
                    "AND task_key = ? AND kind = 'fetch_receipt' ORDER BY rowid",
                    (self.case_id, "fetch_NPL_aminer-paper-1"),
                ).fetchall()
            receipts = [
                json.loads((self.workspace / path).read_text(encoding="utf-8"))
                for (path,) in receipt_paths
            ]
            manual_receipt = next(
                receipt for receipt in receipts if receipt["source"] == "manual_pdf"
            )
            self.assertEqual(manual_receipt["operation"], "manual_input")
            self.assertEqual(
                manual_receipt["source_attempt_id"], manual_receipt["attempt_id"]
            )
            self.assertIsNone(manual_receipt["prior_receipt_path"])
        self.assertEqual(calls, ["anna", "mcp_pdf"])

    def test_different_manual_pdf_hash_starts_new_attempt_and_preserves_old_evidence(self):
        calls = []
        self._create_manual_barrier(calls)

        def blocked_fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            value = context["fetch_source"]("mcp_pdf", context["doc_id"])
            return context["finish_fetch"]("needs_input", value["reason_code"])

        def successful_fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            value = context["fetch_source"]("mcp_pdf", context["doc_id"])
            return context["submit_fetch"](value["receipt_id"])

        pdf_calls = []

        def pdf_tool(_request):
            pdf_calls.append(True)
            return {"status": "no_text"} if len(pdf_calls) == 1 else {
                "status": "success", "text": FULLTEXT,
            }

        with tempfile.TemporaryDirectory() as directory:
            first_pdf = Path(directory) / "first.pdf"
            second_pdf = Path(directory) / "second.pdf"
            first_pdf.write_bytes(b"%PDF-1.7 first manual file")
            second_pdf.write_bytes(b"%PDF-1.7 second manual file")
            first = runner.provide_paper_pdf(
                self.workspace_root, self.case_id, first_pdf,
                paper_round_id="paper_round_001", m46_fetch_agent=blocked_fetch,
                m46_compare_agent=lambda _context: self.fail("Compare ran"),
                pdf_tools={"mcp_pdf": pdf_tool},
            )
            candidate_task = "candidate-state:m4-6:paper_round_001"
            first_candidate = current_selection(self.database, self.case_id, candidate_task)
            first_fetch = current_selection(
                self.database, self.case_id, "fetch_NPL_aminer-paper-1"
            )
            self.assertIsNone(first_fetch)
            first_candidate_bytes = (
                self.workspace / first_candidate["artifact_path"]
            ).read_bytes()
            second = runner.provide_paper_pdf(
                self.workspace_root, self.case_id, second_pdf,
                paper_round_id="paper_round_001", m46_fetch_agent=successful_fetch,
                m46_compare_agent=self.base._compare,
                pdf_tools={"mcp_pdf": pdf_tool},
            )
            self.assertEqual(first["status"], "m4_6_fetch_needs_normalization")
            self.assertEqual(second["status"], "m4_6_npl_fetch_compare_selected")
            self.assertEqual(pdf_calls, [True, True])
            self.assertEqual(
                (self.workspace / first_candidate["artifact_path"]).read_bytes(),
                first_candidate_bytes,
            )
            with sqlite3.connect(self.database) as connection:
                candidate_rows = connection.execute(
                    "SELECT relative_path, sha256 FROM artifacts "
                    "WHERE task_key = ? AND kind = 'npl_candidate_pdf' ORDER BY rowid",
                    ("fetch_NPL_aminer-paper-1",),
                ).fetchall()
                candidate_selections = connection.execute(
                    "SELECT attempt_id, artifact_path, artifact_sha256 FROM task_selections "
                    "WHERE case_id = ? AND task_key = ? AND action = 'select' ORDER BY selection_seq",
                    (self.case_id, candidate_task),
                ).fetchall()
            self.assertEqual(len(candidate_rows), 2)
            self.assertNotEqual(candidate_rows[0][1], candidate_rows[1][1])
            self.assertIn(
                (first_candidate["attempt_id"], first_candidate["artifact_path"], first_candidate["artifact_sha256"]),
                candidate_selections,
            )

    def test_same_manual_pdf_retries_after_completed_fetch_failure(self):
        self._create_manual_barrier([])
        pdf_calls = []

        def fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            value = context["fetch_source"]("mcp_pdf", context["doc_id"])
            return (
                context["submit_fetch"](value["receipt_id"])
                if value["status"] == "success"
                else context["finish_fetch"]("needs_input", value["reason_code"])
            )

        def pdf_tool(_request):
            pdf_calls.append(True)
            return (
                {"status": "no_text"}
                if len(pdf_calls) == 1
                else {"status": "success", "text": FULLTEXT}
            )

        with tempfile.TemporaryDirectory() as directory:
            pdf = Path(directory) / "manual.pdf"
            pdf.write_bytes(b"%PDF-1.7 same manual file")
            first = runner.provide_paper_pdf(
                self.workspace_root, self.case_id, pdf,
                paper_round_id="paper_round_001", m46_fetch_agent=fetch,
                m46_compare_agent=self.base._compare,
                pdf_tools={"mcp_pdf": pdf_tool},
            )
            second = runner.provide_paper_pdf(
                self.workspace_root, self.case_id, pdf,
                paper_round_id="paper_round_001", m46_fetch_agent=fetch,
                m46_compare_agent=self.base._compare,
                pdf_tools={"mcp_pdf": pdf_tool},
            )
        self.assertEqual(first["status"], "m4_6_fetch_needs_normalization")
        self.assertEqual(second["status"], "m4_6_npl_fetch_compare_selected")
        self.assertEqual(pdf_calls, [True, True])

    def test_same_manual_pdf_retries_after_safe_model_rejection(self):
        self._create_manual_barrier([])

        def malformed_fetch(context):
            context["fetch_source"]("mcp_pdf", context["doc_id"])

        def valid_fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            value = context["fetch_source"]("mcp_pdf", context["doc_id"])
            return context["submit_fetch"](value["receipt_id"])

        pdf_calls = []
        with tempfile.TemporaryDirectory() as directory:
            pdf = Path(directory) / "manual.pdf"
            pdf.write_bytes(b"%PDF-1.7 safe model retry")
            with self.assertRaises(runner.M2Error):
                runner.provide_paper_pdf(
                    self.workspace_root, self.case_id, pdf,
                    paper_round_id="paper_round_001", m46_fetch_agent=malformed_fetch,
                    m46_compare_agent=self.base._compare,
                    pdf_tools={"mcp_pdf": lambda _request: self.fail("MCP called")},
                )
            with sqlite3.connect(self.database) as connection:
                error_class = connection.execute(
                    "SELECT error_class FROM attempts WHERE task_key = ? "
                    "ORDER BY started_at DESC LIMIT 1",
                    ("fetch_NPL_aminer-paper-1",),
                ).fetchone()[0]
            self.assertEqual(error_class, "fetch_terminal_missing")
            result = runner.provide_paper_pdf(
                self.workspace_root, self.case_id, pdf,
                paper_round_id="paper_round_001", m46_fetch_agent=valid_fetch,
                m46_compare_agent=self.base._compare,
                pdf_tools={"mcp_pdf": lambda _request: pdf_calls.append(True) or {
                    "status": "success", "text": FULLTEXT,
                }},
            )
        self.assertEqual(result["status"], "m4_6_npl_fetch_compare_selected")
        self.assertEqual(pdf_calls, [True])

    def test_manual_pdf_tolerates_rejected_terminal_after_submit(self):
        self._create_manual_barrier([])

        def fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            receipt = context["fetch_source"]("mcp_pdf", context["doc_id"])
            submitted = context["submit_fetch"](receipt["receipt_id"])
            context["finish_fetch"]("needs_input", "no_text")
            return submitted

        with tempfile.TemporaryDirectory() as directory:
            pdf = Path(directory) / "manual.pdf"
            pdf.write_bytes(b"%PDF-1.7 extra terminal")
            result = runner.provide_paper_pdf(
                self.workspace_root, self.case_id, pdf,
                paper_round_id="paper_round_001", m46_fetch_agent=fetch,
                m46_compare_agent=self.base._compare,
                pdf_tools={"mcp_pdf": lambda _request: {
                    "status": "success", "text": FULLTEXT,
                }},
            )

        self.assertEqual(result["status"], "m4_6_npl_fetch_compare_selected")
        with sqlite3.connect(self.database) as connection:
            terminals = connection.execute(
                "SELECT status, error_class FROM tool_calls WHERE task_key = ? "
                "AND attempt_id = (SELECT attempt_id FROM attempts WHERE task_key = ? "
                "ORDER BY started_at DESC LIMIT 1) "
                "AND tool_name IN ('submit_fetch', 'finish_fetch') ORDER BY call_seq",
                ("fetch_NPL_aminer-paper-1", "fetch_NPL_aminer-paper-1"),
            ).fetchall()
        self.assertEqual(terminals, [("completed", None), ("failed", "attempt_already_submitted")])

    def test_same_manual_pdf_after_crash_interrupts_running_attempt_without_replay(self):
        calls = []
        self._create_manual_barrier(calls)

        def crash_fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            context["fetch_source"]("mcp_pdf", context["doc_id"])
            raise SystemExit("crash after manual PDF extraction")

        with tempfile.TemporaryDirectory() as directory:
            pdf = Path(directory) / "manual.pdf"
            pdf.write_bytes(b"%PDF-1.7 crash retry file")
            with self.assertRaises(SystemExit):
                runner.provide_paper_pdf(
                    self.workspace_root, self.case_id, pdf,
                    paper_round_id="paper_round_001", m46_fetch_agent=crash_fetch,
                    m46_compare_agent=self.base._compare,
                    pdf_tools={
                        "mcp_pdf": lambda _request: calls.append("mcp_pdf") or {
                            "status": "success", "text": FULLTEXT,
                        },
                    },
                )
            with sqlite3.connect(self.database) as connection:
                before_artifacts = connection.execute(
                    "SELECT COUNT(*) FROM artifacts WHERE case_id = ?",
                    (self.case_id,),
                ).fetchone()[0]
                before_attempts = connection.execute(
                    "SELECT COUNT(*) FROM attempts WHERE task_key = ?",
                    ("fetch_NPL_aminer-paper-1",),
                ).fetchone()[0]
            retried = runner.provide_paper_pdf(
                self.workspace_root, self.case_id, pdf,
                paper_round_id="paper_round_001",
                m46_fetch_agent=lambda _context: self.fail("Fetch Agent replayed"),
                m46_compare_agent=lambda _context: self.fail("Compare replayed"),
                pdf_tools={"mcp_pdf": lambda _request: self.fail("MCP replayed")},
            )
            self.assertEqual(retried["status"], "m4_7_manual_pdf_reused")
            with sqlite3.connect(self.database) as connection:
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM artifacts WHERE case_id = ?",
                        (self.case_id,),
                    ).fetchone()[0],
                    before_artifacts,
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM attempts WHERE task_key = ?",
                        ("fetch_NPL_aminer-paper-1",),
                    ).fetchone()[0],
                    before_attempts,
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT status, error_class FROM attempts WHERE task_key = ? ORDER BY rowid DESC LIMIT 1",
                        ("fetch_NPL_aminer-paper-1",),
                    ).fetchone(),
                    ("failed", "runner_interrupted"),
                )
        self.assertEqual(calls, ["anna", "mcp_pdf"])

    def test_manual_pdf_hash_tamper_fails_before_same_hash_retry(self):
        calls = []
        self._create_manual_barrier(calls)

        def blocked_fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            value = context["fetch_source"]("mcp_pdf", context["doc_id"])
            return context["finish_fetch"]("needs_input", value["reason_code"])

        with tempfile.TemporaryDirectory() as directory:
            pdf = Path(directory) / "manual.pdf"
            pdf.write_bytes(b"%PDF-1.7 manual tamper file")
            runner.provide_paper_pdf(
                self.workspace_root, self.case_id, pdf,
                paper_round_id="paper_round_001", m46_fetch_agent=blocked_fetch,
                m46_compare_agent=lambda _context: self.fail("Compare ran"),
                pdf_tools={
                    "mcp_pdf": lambda _request: calls.append("mcp_pdf") or {
                        "status": "no_text",
                    },
                },
            )
            with sqlite3.connect(self.database) as connection:
                candidate_path = connection.execute(
                    "SELECT relative_path FROM artifacts WHERE task_key = ? "
                    "AND kind = 'npl_candidate_pdf' ORDER BY rowid DESC LIMIT 1",
                    ("fetch_NPL_aminer-paper-1",),
                ).fetchone()[0]
            candidate = self.workspace / candidate_path
            candidate.chmod(0o644)
            candidate.write_bytes(b"%PDF-1.7 tampered manual file")
            with self.assertRaises(runner.M2Error):
                runner.provide_paper_pdf(
                    self.workspace_root, self.case_id, pdf,
                    paper_round_id="paper_round_001",
                    m46_fetch_agent=lambda _context: self.fail("Fetch Agent ran"),
                    m46_compare_agent=lambda _context: self.fail("Compare ran"),
                    pdf_tools={"mcp_pdf": lambda _request: self.fail("MCP ran")},
                )
        self.assertEqual(calls, ["anna", "mcp_pdf"])

    def test_manual_barrier_hash_tamper_fails_before_agent_or_mcp(self):
        calls = []
        barrier = self._create_manual_barrier(calls)
        barrier_path = self.workspace / barrier["artifact_path"]
        barrier_path.chmod(0o644)
        barrier_path.write_text("tampered barrier", encoding="utf-8")
        agent_called = []
        mcp_called = []

        def agent(_context):
            agent_called.append(True)
            self.fail("Fetch Agent ran after barrier tamper")

        with tempfile.TemporaryDirectory() as directory:
            pdf = Path(directory) / "manual.pdf"
            pdf.write_bytes(b"%PDF-1.7 synthetic text layer")
            with self.assertRaises(runner.M2Error):
                runner.provide_paper_pdf(
                    self.workspace_root,
                    self.case_id,
                    pdf,
                    paper_round_id="paper_round_001",
                    m46_fetch_agent=agent,
                    m46_compare_agent=self.base._compare,
                    pdf_tools={
                        "mcp_pdf": lambda _request: mcp_called.append(True),
                    },
                )
        self.assertEqual(agent_called, [])
        self.assertEqual(mcp_called, [])


if __name__ == "__main__":
    unittest.main()
