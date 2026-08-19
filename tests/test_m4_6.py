import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from patent_review import runner
from patent_review.config import RuntimeCandidate
from patent_review.db import current_selection
from patent_review.model_client import ModelTechnicalError
from patent_review.pdf_mcp import (
    OcrMcpClient,
    OCR_TOOL_SCHEMAS,
    PdfMcpClient,
    PDF_TOOL_SCHEMAS,
    PDF_TOOL_SCHEMA_SHA256,
    OCR_TOOL_SCHEMA_SHA256,
    PdfSource,
    load_ocr_source,
    load_pdf_source,
    PDF_SERVER_SHA256,
)
from tests.test_m4_4 import M44Test


DOI = "10.1000/example-1"
TITLE = "Object classification"
FULLTEXT = f"{TITLE}\n{DOI}\nNPL:aminer-paper-1\nnormalized paper text"


class M46Test(unittest.TestCase):
    def setUp(self):
        self.base = M44Test()
        self.base.setUp()
        self.base._complete_valid_slice()
        self.workspace_root = self.base.workspace_root
        self.workspace = self.base.workspace
        self.database = self.base.database
        self.case_id = "CN115600578A"

    def tearDown(self):
        self.base.tearDown()

    def _anna(self, calls, payload=b"%PDF-1.7 synthetic"):
        def call(request):
            calls.append("anna")
            path = Path(request["download_root"]) / "paper.pdf"
            path.write_bytes(payload)
            return {
                "schema_version": runner.M45_ANNA_RESPONSE_SCHEMA_VERSION,
                "status": "success",
                "doi": DOI,
                "title": TITLE,
                "year": 2020,
                "authors": ["A. Author"],
                "file_path": str(path),
            }
        return call

    @staticmethod
    def _compare(context):
        for path, _sha256 in context["packet"]["inputs"].values():
            context["read_file"](path)
        return {"feature_comparisons": [{
            "feature_id": "F1",
            "conclusion": "uncertain",
            "evidence": "The required concept appears in normalized paper text.",
        }]}

    @staticmethod
    def _fetch_agent(context, source_picker=None):
        context["read_file"](context["pscreen_path"])
        context["read_file"](context["input_packet_path"])
        while context.get("allowed_sources"):
            allowed = context["allowed_sources"]
            source = source_picker(allowed) if source_picker is not None else allowed[0]
            result = context["fetch_source"](source, context["doc_id"])
            if result.get("status") == "success":
                return context["submit_fetch"](result["receipt_id"])
            if result.get("status") not in {"needs_normalization", "no_text"}:
                break
        return context["finish_fetch"]("needs_input", "sources_exhausted")

    def _run(self, fetch, anna, pdf_tools, *, resume=False, compare=None):
        return runner.run_case(
            self.workspace_root,
            self.case_id,
            fetch_sources={},
            m4_6=True,
            m46_fetch_agent=fetch,
            m46_compare_agent=self._compare if compare is None else compare,
            anna_tools={"fetch_source": anna},
            pdf_tools=pdf_tools,
            resume=resume,
        )

    def _tool_rows(self):
        with sqlite3.connect(self.database) as connection:
            return connection.execute(
                "SELECT tool_name, status, args_json, result_summary_json "
                "FROM tool_calls WHERE task_key = 'fetch_NPL_aminer-paper-1' "
                "ORDER BY attempt_id, call_seq"
            ).fetchall()

    def test_text_layer_pdf_calls_one_pdf_source_then_compare(self):
        calls = []
        result = self._run(
            self._fetch_agent,
            self._anna(calls),
            {"mcp_pdf": lambda request: calls.append("mcp_pdf") or {
                "status": "success", "text": FULLTEXT,
            }},
        )
        self.assertEqual(result["status"], "m4_6_npl_fetch_compare_selected")
        self.assertEqual(calls, ["anna", "mcp_pdf"])
        self.assertIsNotNone(current_selection(self.database, self.case_id, "compare_NPL_aminer-paper-1"))
        self.assertEqual(
            [row[0] for row in self._tool_rows()],
            ["read_file", "read_file", "fetch_source", "fetch_source", "submit_fetch"],
        )
        with sqlite3.connect(self.database) as connection:
            payloads = connection.execute(
                "SELECT args_json, result_summary_json FROM tool_calls WHERE case_id = ?",
                (self.case_id,),
            ).fetchall()
        for args_json, summary_json in payloads:
            self.assertNotIn(FULLTEXT, args_json + summary_json)
        self.assertEqual(result["deferred"]["m4_overall_coverage"], "not_closed_by_m4_6")

    def test_scanned_pdf_agent_selects_one_ocr_source_after_no_text(self):
        calls = []

        def ocr(request):
            calls.append("paddleocr_vl")
            Path(request["output_file"]).write_text(FULLTEXT, encoding="utf-8")
            return {
                "status": "success",
                "output_file": request["output_file"],
                "char_count": len(FULLTEXT),
            }

        result = self._run(
            self._fetch_agent,
            self._anna(calls, b"%PDF-1.7 scanned"),
            {
                "mcp_pdf": lambda request: calls.append("mcp_pdf") or {"status": "no_text"},
                "paddleocr_vl": ocr,
                "deepseek_ocr_2": lambda _request: self.fail("second OCR source was called"),
            },
        )
        self.assertEqual(result["status"], "m4_6_npl_fetch_compare_selected")
        self.assertEqual(calls, ["anna", "mcp_pdf", "paddleocr_vl"])

    def test_no_text_terminal_preserves_needs_normalization_without_compare(self):
        compare_called = []

        def fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            context["fetch_source"]("anna", context["doc_id"])
            context["fetch_source"]("mcp_pdf", context["doc_id"])
            return context["finish_fetch"]("needs_input", "no_text")

        result = self._run(
            fetch,
            self._anna([]),
            {"mcp_pdf": lambda _request: {"status": "no_text"}},
            compare=lambda _context: compare_called.append(True),
        )
        self.assertEqual(result["status"], "m4_6_fetch_needs_normalization")
        self.assertEqual(compare_called, [])
        fetch_result = json.loads(
            (self.workspace / result["fetch_result_path"]).read_text(encoding="utf-8")
        )
        self.assertEqual(fetch_result["reason_code"], "no_text")

    def test_technical_model_fallback_continues_from_verified_pdf(self):
        base = runner._execution_routes("fixture", None)
        first = dict(base["fetch"]["candidates"][0])
        second = dict(first)
        second["provider"] = "fixture-fallback"
        fetch_route = {
            **base["fetch"],
            "candidates": [first, second],
            "fallback_provider": second["provider"],
            "fallback_protocol": second["protocol"],
            "fallback_model": second["model"],
        }
        routes = {**base, "fetch": fetch_route}

        def runtime(candidate):
            return RuntimeCandidate(
                provider=candidate["provider"], protocol=candidate["protocol"],
                model_alias=candidate["model_alias"], model=candidate["model"],
                kind=candidate["kind"], tier=candidate["tier"],
                reasoning_effort_requested=candidate["reasoning_effort_requested"],
                reasoning_effort_applied=candidate["reasoning_effort_applied"],
                effort_mode=candidate["effort_mode"],
                capabilities=tuple(candidate["capabilities"]),
                transport=candidate["transport"],
                base_url="https://private.invalid/v1", api_key="test",
                store=None, supports_reasoning_effort=False,
                compatibility_error=None, config_sha256=fetch_route["config_sha256"],
            )

        calls = []

        def agent_factory(_role, model, _workspace, _prompt):
            def agent(context):
                context["read_file"](context["pscreen_path"])
                context["read_file"](context["input_packet_path"])
                if (
                    model.provider == first["provider"]
                    and context["_route_step"] == "primary"
                ):
                    context["fetch_source"]("anna", context["doc_id"])
                    context["fetch_source"]("mcp_pdf", context["doc_id"])
                    raise ModelTechnicalError("model_timeout")
                source = context["allowed_sources"][0]
                value = context["fetch_source"](source, context["doc_id"])
                return context["submit_fetch"](value["receipt_id"])
            return agent

        chain = runner._m45_selected_chain(
            self.database, self.workspace, self.case_id, "paper_round_001"
        )
        snapshot = runner._m45_input_snapshot(chain, self.case_id)
        input_selection = runner._m45_freeze_input(
            self.database, self.workspace, self.case_id, routes["coordinator"], snapshot
        )
        input_selection = {**input_selection, "task_key": snapshot["task_key"]}
        with mock.patch(
            "patent_review.runner.build_model", side_effect=lambda value: value
        ), mock.patch(
            "patent_review.runner.create_langchain_m3_agent",
            side_effect=agent_factory,
        ):
            result = runner._run_m4_6(
                self.database, self.workspace, self.case_id, "fixture", routes,
                runner._m3_capacities(), None, self._compare,
                {"fetch_source": self._anna(calls)},
                {"mcp_pdf": lambda _request: calls.append("mcp_pdf") or {
                    "status": "success", "text": FULLTEXT,
                }},
                {"fetch": [runtime(first), runtime(second)]},
                paper_round_id="paper_round_001",
            )
        self.assertEqual(result["status"], "m4_6_npl_fetch_compare_selected")
        self.assertEqual(calls, ["anna", "mcp_pdf"])
        with sqlite3.connect(self.database) as connection:
            attempts = connection.execute(
                "SELECT candidate_position, status, execution_mode, source_attempt_id "
                "FROM attempts WHERE task_key = ? ORDER BY rowid",
                ("fetch_NPL_aminer-paper-1",),
            ).fetchall()
        self.assertEqual(attempts, [
            (1, "failed", "run", None), (1, "completed", "run", None),
        ])

    def test_agent_phase_violation_does_not_dispatch_second_anna(self):
        calls = []

        def bad_agent(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            context["fetch_source"]("anna", context["doc_id"])
            context["fetch_source"]("anna", context["doc_id"])

        with self.assertRaises(runner.M2Error):
            self._run(
                bad_agent,
                self._anna(calls),
                {"mcp_pdf": lambda _request: self.fail("mcp_pdf was not allowed")},
            )
        self.assertEqual(calls, ["anna"])

    def test_resume_after_terminal_pdf_receipt_reuses_without_source_replay(self):
        calls = []

        def crash_after_extract(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            context["fetch_source"]("anna", context["doc_id"])
            context["fetch_source"]("mcp_pdf", context["doc_id"])
            raise SystemExit("crash after source terminal")

        with self.assertRaises(SystemExit):
            self._run(
                crash_after_extract,
                self._anna(calls),
                {"mcp_pdf": lambda request: calls.append("mcp_pdf") or {
                    "status": "success", "text": FULLTEXT,
                }},
            )
        result = self._run(
            lambda _context: self.fail("Fetch Agent replayed after receipt reuse"),
            lambda _request: self.fail("Anna was replayed"),
            {"mcp_pdf": lambda _request: self.fail("mcp_pdf was replayed")},
            resume=True,
        )
        self.assertEqual(result["status"], "m4_6_npl_fetch_compare_selected")
        self.assertEqual(calls, ["anna", "mcp_pdf"])

    def test_anna_postcheck_race_fails_closed(self):
        calls = []
        armed = threading.Event()
        swap = threading.Event()
        swapped = threading.Event()
        race_thread = []
        with tempfile.TemporaryDirectory() as directory:
            outside = Path(directory)

            def anna(request):
                calls.append("anna")
                root = Path(request["download_root"])
                (root / "paper.pdf").write_bytes(b"%PDF-1.7 inside")

                def replace_root():
                    swap.wait(2)
                    root.rename(root.with_name(root.name + "-saved"))
                    root.symlink_to(outside, target_is_directory=True)
                    (outside / "paper.pdf").write_bytes(b"%PDF-1.7 outside")
                    swapped.set()

                thread = threading.Thread(target=replace_root, daemon=True)
                thread.start()
                race_thread.append(thread)
                armed.set()
                return {
                    "schema_version": runner.M45_ANNA_RESPONSE_SCHEMA_VERSION,
                    "status": "success",
                    "doi": DOI,
                    "title": TITLE,
                    "year": 2020,
                    "authors": ["A. Author"],
                    "file_path": str(root / "paper.pdf"),
                }

            original_read = runner.os.read

            def racing_read(fd, size):
                if armed.is_set():
                    armed.clear()
                    swap.set()
                    if not swapped.wait(2):
                        raise RuntimeError("race thread did not swap Anna root")
                return original_read(fd, size)

            with mock.patch.object(runner.os, "read", side_effect=racing_read):
                result = self._run(
                    self._fetch_agent,
                    anna,
                    {"mcp_pdf": lambda _request: self.fail("PDF extraction must not run")},
                )
            if race_thread:
                race_thread[0].join(2)
            self.assertEqual(result["status"], "m4_6_fetch_failed")
            self.assertEqual(calls, ["anna"])
            self.assertIsNone(current_selection(self.database, self.case_id, "fetch_NPL_aminer-paper-1"))
            self.assertIsNone(current_selection(self.database, self.case_id, "compare_NPL_aminer-paper-1"))
            for _tool_name, _status, args_json, summary_json in self._tool_rows():
                self.assertNotIn(str(outside), args_json + summary_json)
                self.assertNotIn("outside", args_json + summary_json)

    def test_ocr_postcheck_race_fails_closed(self):
        calls = []
        armed = threading.Event()
        swap = threading.Event()
        swapped = threading.Event()
        race_thread = []
        with tempfile.TemporaryDirectory() as directory:
            outside = Path(directory)

            def ocr(request):
                calls.append("paddleocr_vl")
                output = Path(request["output_file"])
                output.write_text(FULLTEXT, encoding="utf-8")

                def replace_root():
                    swap.wait(2)
                    output.parent.rename(output.parent.with_name(output.parent.name + "-saved"))
                    output.parent.symlink_to(outside, target_is_directory=True)
                    (outside / output.name).write_text(FULLTEXT, encoding="utf-8")
                    swapped.set()

                thread = threading.Thread(target=replace_root, daemon=True)
                thread.start()
                race_thread.append(thread)
                armed.set()
                return {
                    "status": "success",
                    "output_file": str(output),
                    "char_count": len(FULLTEXT),
                }

            original_read = runner.os.read

            def racing_read(fd, size):
                if armed.is_set():
                    armed.clear()
                    swap.set()
                    if not swapped.wait(2):
                        raise RuntimeError("race thread did not swap OCR root")
                return original_read(fd, size)

            with mock.patch.object(runner.os, "read", side_effect=racing_read):
                result = self._run(
                    self._fetch_agent,
                    self._anna(calls, b"%PDF-1.7 scanned"),
                    {
                        "mcp_pdf": lambda _request: calls.append("mcp_pdf") or {"status": "no_text"},
                        "paddleocr_vl": ocr,
                        "deepseek_ocr_2": lambda _request: self.fail("second OCR source was called"),
                    },
                )
            if race_thread:
                race_thread[0].join(2)
            self.assertEqual(result["status"], "m4_6_fetch_failed")
            self.assertEqual(calls, ["anna", "mcp_pdf", "paddleocr_vl"])
            self.assertIsNone(current_selection(self.database, self.case_id, "fetch_NPL_aminer-paper-1"))
            self.assertIsNone(current_selection(self.database, self.case_id, "compare_NPL_aminer-paper-1"))
            for _tool_name, _status, args_json, summary_json in self._tool_rows():
                self.assertNotIn(str(outside), args_json + summary_json)
                self.assertNotIn(FULLTEXT, args_json + summary_json)

    def test_mcp_pdf_in_place_mutation_fails_before_fulltext_register(self):
        calls = []

        def pdf(request):
            calls.append("mcp_pdf")
            path = Path(request["file_path"])
            path.chmod(0o644)
            path.write_bytes(b"%PDF-1.7 mutated")
            return {"status": "success", "text": FULLTEXT}

        result = self._run(
            self._fetch_agent,
            self._anna(calls),
            {"mcp_pdf": pdf},
        )
        self.assertEqual(result["status"], "m4_6_fetch_failed")
        self.assertEqual(calls, ["anna", "mcp_pdf"])
        self.assertIsNone(current_selection(self.database, self.case_id, "fetch_NPL_aminer-paper-1"))
        self.assertIsNone(current_selection(self.database, self.case_id, "compare_NPL_aminer-paper-1"))
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM artifacts "
                    "WHERE task_key = 'fetch_NPL_aminer-paper-1' "
                    "AND kind IN ('npl_fulltext_candidate', 'npl_fulltext')"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM tool_calls "
                    "WHERE task_key = 'fetch_NPL_aminer-paper-1' "
                    "AND tool_name = 'submit_fetch' AND status = 'completed'"
                ).fetchone()[0],
                0,
            )
            source_rows = connection.execute(
                "SELECT args_json, status FROM tool_calls "
                "WHERE task_key = 'fetch_NPL_aminer-paper-1' AND tool_name = 'fetch_source' "
                "ORDER BY call_seq"
            ).fetchall()
        self.assertEqual(
            [(json.loads(args)["source"], status) for args, status in source_rows],
            [("anna", "completed"), ("mcp_pdf", "failed")],
        )

    def test_invalid_identity_and_html_text_block_compare(self):
        compare_called = []

        def compare(_context):
            compare_called.append(True)
            self.fail("Compare must not run")

        def fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            anna = context["fetch_source"]("anna", context["doc_id"])
            text = context["fetch_source"]("mcp_pdf", context["doc_id"])
            self.assertEqual(anna["status"], "needs_normalization")
            self.assertEqual(text["status"], "failed")
            return context["finish_fetch"]("needs_input", "sources_exhausted")

        result = runner.run_case(
                self.workspace_root,
                self.case_id,
                fetch_sources={},
                m4_6=True,
                m46_fetch_agent=fetch,
                m46_compare_agent=compare,
                anna_tools={"fetch_source": self._anna([])},
                pdf_tools={"mcp_pdf": lambda _request: {
                    "status": "success", "text": "<html>provider error</html>",
                }},
            )
        self.assertEqual(result["status"], "m4_6_fetch_failed")
        self.assertEqual(compare_called, [])

    def test_mcp_stdio_contracts_pin_hash_and_close(self):
        self.assertEqual(load_pdf_source().server_sha256, PDF_SERVER_SHA256)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "fake_pdf_ocr.py"
            script.write_text(
                "import json, os, pathlib, sys\n"
                f"schemas = {json.dumps([PDF_TOOL_SCHEMAS])} if os.environ.get('FAKE_MODE') == 'pdf' else {json.dumps([OCR_TOOL_SCHEMAS])}\n"
                "for line in sys.stdin:\n"
                "    request = json.loads(line)\n"
                "    if request['method'] == 'initialize': result = {}\n"
                "    elif request['method'] == 'tools/list': result = {'tools': [{'name': k, 'inputSchema': v} for k, v in schemas[0].items()]}\n"
                "    else:\n"
                "        args = request['params']['arguments']\n"
                "        if request['params']['name'] == 'extract_pdf_text':\n"
                "            value = {'type': 'text', 'text': 'text layer'}\n"
                "        else:\n"
                "            pathlib.Path(args['output_file']).write_text('ocr text', encoding='utf-8')\n"
                "            value = {'type': 'text', 'text': json.dumps({'status': 'success', 'output_file': args['output_file'], 'char_count': 8})}\n"
                "        result = {'content': [value]}\n"
                "    print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}), flush=True)\n",
                encoding="utf-8",
            )
            pdf = root / "paper.pdf"
            pdf.write_bytes(b"%PDF-1.7 fake")
            pdf_client = PdfMcpClient(PdfSource(
                (sys.executable, str(script)), {"FAKE_MODE": "pdf"}, "extract_pdf_text", PDF_TOOL_SCHEMA_SHA256,
            ), timeout_seconds=5)
            self.assertEqual(
                pdf_client.extract_pdf_text({"file_path": str(pdf)})["status"], "success"
            )
            ocr_client = OcrMcpClient(PdfSource(
                (sys.executable, str(script)), {"PATENT_WORKSPACE_ROOT": str(root), "FAKE_MODE": "ocr"},
                "paddleocr_vl", OCR_TOOL_SCHEMA_SHA256,
            ), timeout_seconds=5)
            output = root / "ocr.txt"
            ocr_result = ocr_client.ocr({
                "input_data": str(pdf), "output_file": str(output), "file_type": "pdf",
                "workspace_root": str(root),
            })
            self.assertEqual(ocr_result["status"], "success", ocr_result)
            pdf_client.close()
            ocr_client.close()
            self.assertIsNone(pdf_client.process)
            self.assertIsNone(ocr_client.process)

    def test_ocr_source_uses_its_locked_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "mcp_servers_mac/paddleocr_direct/main.py"
            script.parent.mkdir(parents=True)
            script.write_text("", encoding="utf-8")
            python = script.parent / ".venv" / (
                "Scripts/python.exe" if os.name == "nt" else "bin/python"
            )
            python.parent.mkdir(parents=True)
            python.write_text("", encoding="utf-8")
            python.chmod(0o700)
            with mock.patch("patent_review.pdf_mcp._source_script", return_value=script):
                source = load_ocr_source(root, "paddleocr_vl")
            self.assertEqual(source.command, (str(python), str(script)))

    def test_real_local_pdf_server_extracts_synthetic_text_layer_offline(self):
        import fitz

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "text-layer.pdf"
            document = fitz.open()
            page = document.new_page()
            page.insert_text((72, 72), FULLTEXT)
            document.save(path)
            document.close()
            client = PdfMcpClient(load_pdf_source(), timeout_seconds=5)
            try:
                value = client.extract_pdf_text({"file_path": str(path)})
            finally:
                client.close()
            self.assertEqual(value["status"], "success")
            self.assertIn(DOI, value["text"])


if __name__ == "__main__":
    unittest.main()
