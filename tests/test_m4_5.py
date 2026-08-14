import json
import os
import sqlite3
import unittest
from pathlib import Path
from unittest import mock

from patent_review import runner
from patent_review.db import current_selection
from tests import test_m4_4


DOI = "10.1000/example-1"
TITLE = "Object classification"
AUTHOR = "A. Author"
FULLTEXT = "Object classification\n10.1000/example-1\nNPL:aminer-paper-1\nfull text"


class M45Test(unittest.TestCase):
    def setUp(self):
        self.base = test_m4_4.M44Test()
        self.base.setUp()
        self.base._complete_valid_slice()
        self.workspace_root = self.base.workspace_root
        self.case_id = "CN115600578A"
        self.workspace = self.base.workspace
        self.database = self.base.database

    def tearDown(self):
        self.base.tearDown()

    def run_slice(self, fetch_agent, compare_agent, anna_tools, *, resume=False):
        return runner.run_case(
            self.workspace_root,
            self.case_id,
            fetch_sources={},
            m4_5=True,
            m45_fetch_agent=fetch_agent,
            m45_compare_agent=compare_agent,
            anna_tools=anna_tools,
            resume=resume,
        )

    @staticmethod
    def _source_response(**extra):
        return {
            "schema_version": runner.M45_ANNA_RESPONSE_SCHEMA_VERSION,
            "status": "success",
            "doi": DOI,
            "title": TITLE,
            "year": 2020,
            "authors": [AUTHOR],
            **extra,
        }

    @staticmethod
    def _fetch_agent(context):
        context["read_file"](context["pscreen_path"])
        context["read_file"](context["input_packet_path"])
        source = context["fetch_source"]("anna", context["doc_id"])
        if source["status"] == "success":
            return context["submit_fetch"](source["receipt_id"])
        return context["finish_fetch"](
            "needs_input",
            "needs_normalization" if source["status"] == "needs_normalization"
            else "source_unavailable",
        )

    @staticmethod
    def _compare_agent(context):
        for path, _sha256 in context["packet"]["inputs"].values():
            context["read_file"](path)
        return {"feature_comparisons": [{
            "feature_id": "F1",
            "conclusion": "uncertain",
            "evidence": "The required concept appears in the normalized text.",
        }]}

    def _inline_anna(self, effects=None):
        def fetch_source(request):
            if effects is not None:
                effects.append(dict(request))
            return self._source_response(normalized_fulltext=FULLTEXT)

        return {"fetch_source": fetch_source}

    def test_formal_compare_repairs_incomplete_feature_coverage_once(self):
        class Graph:
            calls = 0
            messages = []

            def invoke(inner_self, payload, _config=None):
                inner_self.calls += 1
                message = json.loads(payload["messages"][0]["content"])
                inner_self.messages.append(message)
                return {"structured_response": {"feature_comparisons": (
                    [] if inner_self.calls == 1 else [{
                        "feature_id": "F1", "conclusion": "uncertain",
                        "evidence": "The required concept appears in the document.",
                    }]
                )}}

        graph = Graph()
        with mock.patch("langchain.agents.create_agent", return_value=graph):
            agent = runner.create_langchain_m3_agent(
                "compare", object(), self.workspace, "compare prompt"
            )
            value = agent({
                "case_id": self.case_id,
                "task_key": "compare_NPL:paper_round_001:paper-1",
                "packet": {"inputs": {}},
                "_compare_result_validator": lambda result: runner._m45_compare_value(
                    result, ["F1"], forbidden_fulltext="unrelated fulltext"
                ),
                "_compare_required_feature_ids": ["F1"],
            })
        self.assertEqual(graph.calls, 2)
        self.assertEqual(
            graph.messages[1]["validation_feedback"]["error_code"],
            "compare_validation_failed",
        )
        self.assertEqual(
            graph.messages[1]["validation_feedback"]["required_feature_ids"], ["F1"]
        )
        self.assertEqual([item["feature_id"] for item in value["feature_comparisons"]], ["F1"])

    def _fetch_result(self, result):
        return json.loads(
            (self.workspace / result["fetch_result_path"]).read_text(encoding="utf-8")
        )

    def _m45_json_payloads(self):
        with sqlite3.connect(self.database) as connection:
            rows = connection.execute(
                """
                SELECT task_key, kind, relative_path
                FROM artifacts
                WHERE case_id = ? AND (
                    task_key LIKE 'paper-fetch-input:%'
                    OR task_key LIKE 'fetch_NPL_%'
                    OR task_key LIKE 'compare_NPL_%'
                    OR task_key LIKE 'candidate-state:m4-5:%'
                    OR task_key LIKE 'barrier:paper-fetch-compare:%'
                )
                ORDER BY relative_path
                """,
                (self.case_id,),
            ).fetchall()
        payloads = []
        for _task_key, kind, path in rows:
            if kind in {"npl_fulltext", "npl_fulltext_candidate", "npl_candidate_pdf"}:
                continue
            payloads.append((kind, (self.workspace / path).read_text(encoding="utf-8")))
        return payloads

    def _select_m45_chain(self):
        return self.run_slice(
            self._fetch_agent, self._compare_agent, self._inline_anna()
        )

    def _assert_terminal_tamper_stops_before_dispatch(self):
        dispatched = []

        def forbidden_fetch(_context):
            dispatched.append("fetch")
            self.fail("Fetch model should not run")

        def forbidden_compare(_context):
            dispatched.append("compare")
            self.fail("Compare model should not run")

        def forbidden_adapter(_request):
            dispatched.append("adapter")
            self.fail("Anna should not run")

        with self.assertRaisesRegex(runner.M2Error, "fetch_receipt_integrity_failed"):
            self.run_slice(
                forbidden_fetch, forbidden_compare,
                {"fetch_source": forbidden_adapter}, resume=True,
            )
        self.assertEqual(dispatched, [])

    def _assert_selected_resume_without_dispatch(self):
        dispatched = []

        def forbidden_fetch(_context):
            dispatched.append("fetch")
            self.fail("Fetch model should not run")

        def forbidden_compare(_context):
            dispatched.append("compare")
            self.fail("Compare model should not run")

        def forbidden_adapter(_request):
            dispatched.append("adapter")
            self.fail("Anna should not run")

        result = self.run_slice(
            forbidden_fetch, forbidden_compare,
            {"fetch_source": forbidden_adapter}, resume=True,
        )
        self.assertEqual(result["status"], "m4_5_npl_fetch_compare_selected")
        self.assertEqual(dispatched, [])
        return result

    def _crash_after_pdf_source(self, *, finish_terminal):
        effects = []

        def adapter(request):
            root = Path(request["download_root"])
            candidate = root / "candidate.pdf"
            candidate.write_bytes(b"%PDF-1.7 candidate")
            effects.append(dict(request))
            return self._source_response(file_path=str(candidate))

        def crash_agent(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            source = context["fetch_source"]("anna", context["doc_id"])
            self.assertEqual(source["status"], "needs_normalization")
            if finish_terminal:
                self.assertEqual(
                    context["finish_fetch"]("needs_input", "needs_normalization")["status"],
                    "needs_input",
                )
            raise SystemExit

        with self.assertRaises(SystemExit):
            self.run_slice(crash_agent, self._compare_agent, {"fetch_source": adapter})
        return effects

    def _assert_pdf_crash_recovery(self, *, finish_terminal):
        effects = self._crash_after_pdf_source(finish_terminal=finish_terminal)
        task_key = "fetch_NPL_aminer-paper-1"
        with sqlite3.connect(self.database) as connection:
            source_attempt_id = connection.execute(
                """
                SELECT attempt_id FROM attempts
                WHERE task_key = ? AND execution_mode = 'run'
                ORDER BY rowid
                """,
                (task_key,),
            ).fetchone()[0]
            source_summary = json.loads(connection.execute(
                """
                SELECT result_summary_json FROM tool_calls
                WHERE task_key = ? AND attempt_id = ? AND tool_name = 'fetch_source'
                """,
                (task_key, source_attempt_id),
            ).fetchone()[0])
            before = connection.execute(
                """
                SELECT count(*) FROM attempts WHERE task_key = ?
                """,
                (task_key,),
            ).fetchone()[0]
            model_before = connection.execute(
                "SELECT count(*) FROM model_calls WHERE task_key = ?", (task_key,)
            ).fetchone()[0]

        dispatched = []

        def forbidden_fetch(_context):
            dispatched.append("fetch")
            self.fail("Fetch model should not run during verified PDF reuse")

        def forbidden_compare(_context):
            dispatched.append("compare")
            self.fail("Compare should not run before normalization")

        def forbidden_adapter(_request):
            dispatched.append("anna")
            self.fail("Anna should not replay during verified PDF reuse")

        result = self.run_slice(
            forbidden_fetch, forbidden_compare,
            {"fetch_source": forbidden_adapter}, resume=True,
        )
        self.assertEqual(result["status"], "m4_5_fetch_needs_normalization")
        self.assertEqual(len(effects), 1)
        self.assertEqual(dispatched, [])
        fetch_result = self._fetch_result(result)
        self.assertEqual(fetch_result["status"], "needs_normalization")
        receipt = json.loads(
            (self.workspace / fetch_result["receipt_path"]).read_text(encoding="utf-8")
        )
        self.assertEqual(receipt["operation"], "reuse")
        self.assertEqual(receipt["source_attempt_id"], source_attempt_id)
        self.assertEqual(receipt["source_receipt_path"], source_summary["receipt_path"])
        self.assertEqual(receipt["source_receipt_sha256"], source_summary["receipt_sha256"])
        self.assertEqual(receipt["candidate_sha256"], source_summary["candidate_sha256"])
        candidate_selection = current_selection(
            self.database, self.case_id, "candidate-state:m4-5:paper_round_001"
        )
        barrier_selection = current_selection(
            self.database, self.case_id, "barrier:paper-fetch-compare:paper_round_001"
        )
        self.assertIsNotNone(candidate_selection)
        self.assertIsNotNone(barrier_selection)
        self.assertEqual(barrier_selection["artifact_path"], result["barrier_path"])
        self.assertEqual(barrier_selection["artifact_sha256"], result["barrier_sha256"])
        for _kind, payload in self._m45_json_payloads():
            self.assertNotIn(DOI, payload)
            self.assertNotIn(TITLE, payload)
            self.assertNotIn(AUTHOR, payload)

        with sqlite3.connect(self.database) as connection:
            reuse_attempt = connection.execute(
                """
                SELECT attempt_id, status, execution_mode, source_attempt_id
                FROM attempts
                WHERE task_key = ? AND execution_mode = 'reuse'
                ORDER BY rowid
                """,
                (task_key,),
            ).fetchone()
            reuse_tool_calls = connection.execute(
                "SELECT count(*) FROM tool_calls WHERE attempt_id = ?",
                (reuse_attempt[0],),
            ).fetchone()[0]
            after = connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key = ?", (task_key,)
            ).fetchone()[0]
            model_after = connection.execute(
                "SELECT count(*) FROM model_calls WHERE task_key = ?", (task_key,)
            ).fetchone()[0]
            compare_after = connection.execute(
                """
                SELECT count(*) FROM attempts WHERE task_key = ?
                """,
                ("compare_NPL_aminer-paper-1",),
            ).fetchone()[0]
        self.assertEqual(reuse_attempt[1:], ("partial", "reuse", source_attempt_id))
        self.assertEqual(reuse_tool_calls, 0)
        self.assertEqual(after, before + 1)
        self.assertEqual(model_after, model_before)
        self.assertEqual(compare_after, 0)

        again = self.run_slice(
            forbidden_fetch, forbidden_compare,
            {"fetch_source": forbidden_adapter}, resume=True,
        )
        self.assertEqual(again["status"], "m4_5_fetch_needs_normalization")
        self.assertEqual(again["fetch_result_path"], result["fetch_result_path"])
        self.assertEqual(again["fetch_result_sha256"], result["fetch_result_sha256"])
        self.assertEqual(dispatched, [])
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key = ?", (task_key,)
            ).fetchone()[0], after)
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM model_calls WHERE task_key = ?", (task_key,)
            ).fetchone()[0], model_after)
            self.assertEqual(connection.execute(
                """
                SELECT count(*) FROM attempts WHERE task_key = ?
                """,
                ("compare_NPL_aminer-paper-1",),
            ).fetchone()[0], compare_after)

    def test_selected_exact_doi_fetch_compare_chain_is_redacted(self):
        effects = []
        running = []

        def adapter(request):
            effects.append(dict(request))
            with sqlite3.connect(self.database) as connection:
                row = connection.execute(
                    """
                    SELECT status FROM tool_calls
                    WHERE task_key = ? AND tool_name = 'fetch_source'
                    ORDER BY call_seq DESC LIMIT 1
                    """,
                    ("fetch_NPL_aminer-paper-1",),
                ).fetchone()
            running.append(row[0])
            return self._source_response(normalized_fulltext=FULLTEXT)

        result = self.run_slice(
            self._fetch_agent, self._compare_agent, {"fetch_source": adapter}
        )
        self.assertEqual(result["status"], "m4_5_npl_fetch_compare_selected")
        self.assertEqual(running, ["running"])
        self.assertEqual(effects[0]["doi"], DOI)
        self.assertEqual(set(effects[0]), {"doi", "download_root"})
        self.assertTrue(Path(effects[0]["download_root"]).is_dir())

        fetch = current_selection(
            self.database, self.case_id, "fetch_NPL_aminer-paper-1"
        )
        compare = current_selection(
            self.database, self.case_id, "compare_NPL_aminer-paper-1"
        )
        self.assertIsNotNone(fetch)
        self.assertIsNotNone(compare)
        self.assertNotIn(":", fetch["artifact_path"])
        self.assertNotIn(":", compare["artifact_path"])
        with sqlite3.connect(self.database) as connection:
            rows = connection.execute(
                """
                SELECT tool_name, status, args_json, result_summary_json
                FROM tool_calls WHERE task_key = ? ORDER BY call_seq
                """,
                ("fetch_NPL_aminer-paper-1",),
            ).fetchall()
        self.assertEqual(
            [row[0] for row in rows],
            ["read_file", "read_file", "fetch_source", "submit_fetch"],
        )
        self.assertTrue(all(row[1] == "completed" for row in rows))
        self.assertEqual(json.loads(rows[2][2])["doc_id"], "NPL:aminer-paper-1")
        self.assertEqual(json.loads(rows[2][3])["remaining_budget"], 7)
        rendered = json.dumps(rows)
        self.assertNotIn(DOI, rendered)
        self.assertNotIn(TITLE, rendered)
        self.assertNotIn(AUTHOR, rendered)
        for _kind, payload in self._m45_json_payloads():
            self.assertNotIn(DOI, payload)
            self.assertNotIn(TITLE, payload)
            self.assertNotIn(AUTHOR, payload)
            self.assertNotIn(FULLTEXT, payload)

        fetch_value = self._fetch_result(result)
        self.assertEqual(fetch_value["doi_sha256"], runner._m45_doi_sha256(
            runner._m45_selected_chain(
                self.database, self.workspace, self.case_id, "paper_round_001"
            )
        ))
        self.assertNotIn("doi", fetch_value)
        self.assertNotIn("matched_feature_ids", fetch_value)

    def test_pdf_candidate_is_completed_needs_normalization_without_compare(self):
        seen = []

        def adapter(request):
            root = Path(request["download_root"])
            candidate = root / "candidate.pdf"
            candidate.write_bytes(b"%PDF-1.7 candidate")
            seen.append(candidate)
            return self._source_response(file_path=str(candidate))

        result = self.run_slice(
            self._fetch_agent,
            lambda _context: self.fail("Compare must not start before normalization"),
            {"fetch_source": adapter},
        )
        self.assertEqual(result["status"], "m4_5_fetch_needs_normalization")
        fetch_result = self._fetch_result(result)
        self.assertEqual(fetch_result["status"], "needs_normalization")
        self.assertEqual(fetch_result["content_type"], "pdf")
        with sqlite3.connect(self.database) as connection:
            row = connection.execute(
                """
                SELECT status, artifact_path, artifact_sha256, result_summary_json
                FROM tool_calls
                WHERE task_key = ? AND tool_name = 'fetch_source'
                """,
                ("fetch_NPL_aminer-paper-1",),
            ).fetchone()
            compare_attempts = connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key = ?",
                ("compare_NPL_aminer-paper-1",),
            ).fetchone()[0]
        self.assertEqual(row[0], "completed")
        summary = json.loads(row[3])
        self.assertEqual(summary["status"], "needs_normalization")
        self.assertEqual(summary["candidate_path"], row[1])
        self.assertEqual(summary["candidate_sha256"], row[2])
        self.assertEqual(compare_attempts, 0)
        self.assertTrue(seen[0].is_file())

    def test_path_escape_symlink_and_dotdot_are_rejected(self):
        outside = Path(self.base.temporary.name) / "outside.pdf"
        outside.write_bytes(b"%PDF-1.7 outside")
        root = Path(self.base.temporary.name) / "attempt-root"
        root.mkdir()
        linked = root / "linked.pdf"
        linked.symlink_to(outside)
        (root / "candidate.pdf").write_bytes(b"%PDF-1.7 in-root")
        with self.assertRaisesRegex(runner.M2Error, "candidate_unreadable"):
            runner._m45_downloaded_file(str(linked), root)
        with self.assertRaisesRegex(runner.M2Error, "candidate_unreadable"):
            runner._m45_downloaded_file(str(root / "dir" / ".." / "candidate.pdf"), root)

        def adapter(request):
            return self._source_response(file_path=str(outside))

        result = self.run_slice(
            self._fetch_agent,
            lambda _context: self.fail("Compare must not start for an escaped path"),
            {"fetch_source": adapter},
        )
        self.assertEqual(result["status"], "m4_5_fetch_failed")
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key = ?",
                ("compare_NPL_aminer-paper-1",),
            ).fetchone()[0], 0)

    def test_invalid_content_identity_and_html_block_compare(self):
        chain = runner._m45_selected_chain(
            self.database, self.workspace, self.case_id, "paper_round_001"
        )
        with self.assertRaisesRegex(runner.M2Error, "empty_fulltext"):
            runner._m45_normalized_text("", chain["candidate"], chain["doi"])
        with self.assertRaisesRegex(runner.M2Error, "html_content"):
            runner._m45_normalized_text("<html>bad</html>", chain["candidate"], chain["doi"])
        with self.assertRaisesRegex(runner.M2Error, "identity_mismatch"):
            runner._m45_adapter_response(
                self._source_response(doi="10.9999/wrong", normalized_fulltext=FULLTEXT),
                {
                    "execution_profile": "fixture",
                    "candidate": chain["candidate"],
                    "doi": chain["doi"],
                },
            )
        result = self.run_slice(
            self._fetch_agent,
            lambda _context: self.fail("Compare must not start for invalid content"),
            {"fetch_source": lambda _request: self._source_response(normalized_fulltext="")},
        )
        self.assertEqual(result["status"], "m4_5_fetch_failed")
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key = ?",
                ("compare_NPL_aminer-paper-1",),
            ).fetchone()[0], 0)

    def test_duplicate_fetch_source_cannot_be_selected(self):
        effects = []

        def repeat_agent(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            first = context["fetch_source"]("anna", context["doc_id"])
            second = context["fetch_source"]("anna", context["doc_id"])
            self.assertEqual(second["error_class"], "fetch_source_already_called")
            return context["submit_fetch"](first["receipt_id"])

        with self.assertRaisesRegex(runner.M2Error, "terminal result is invalid"):
            self.run_slice(repeat_agent, self._compare_agent, self._inline_anna(effects))
        self.assertEqual(len(effects), 1)
        self.assertIsNone(current_selection(
            self.database, self.case_id, "fetch_NPL_aminer-paper-1"
        ))
        with sqlite3.connect(self.database) as connection:
            rows = connection.execute(
                """
                SELECT status, error_class FROM tool_calls
                WHERE task_key = ? AND tool_name = 'fetch_source' ORDER BY call_seq
                """,
                ("fetch_NPL_aminer-paper-1",),
            ).fetchall()
        self.assertEqual(rows, [("completed", None), ("failed", "fetch_source_already_called")])
        with self.assertRaisesRegex(runner.M2Error, "fetch_source_uncertain"):
            self.run_slice(
                self._fetch_agent,
                self._compare_agent,
                {"fetch_source": lambda _request: self.fail("Anna replayed")},
                resume=True,
            )

    def test_forged_submit_receipt_id_is_rejected_by_database(self):
        self._select_m45_chain()
        with sqlite3.connect(self.database) as connection:
            row = connection.execute(
                """
                SELECT args_json FROM tool_calls
                WHERE task_key = ? AND tool_name = 'submit_fetch'
                """,
                ("fetch_NPL_aminer-paper-1",),
            ).fetchone()
            original = row[0]
            args = json.loads(original)
            args["receipt_id"] = "forged"
            with self.assertRaisesRegex(sqlite3.IntegrityError, "tool call identity is immutable"):
                connection.execute(
                    """
                    UPDATE tool_calls SET args_json = ?
                    WHERE task_key = ? AND tool_name = 'submit_fetch'
                    """,
                    (json.dumps(args, sort_keys=True), "fetch_NPL_aminer-paper-1"),
                )
            self.assertEqual(connection.execute(
                """
                SELECT args_json FROM tool_calls
                WHERE task_key = ? AND tool_name = 'submit_fetch'
                """,
                ("fetch_NPL_aminer-paper-1",),
            ).fetchone()[0], original)
        self._assert_selected_resume_without_dispatch()

    def test_submit_summary_tamper_is_rejected_by_database(self):
        self._select_m45_chain()
        with sqlite3.connect(self.database) as connection:
            row = connection.execute(
                """
                SELECT result_summary_json FROM tool_calls
                WHERE task_key = ? AND tool_name = 'submit_fetch'
                """,
                ("fetch_NPL_aminer-paper-1",),
            ).fetchone()
            original = row[0]
            summary = json.loads(original)
            for key in ("candidate_sha256", "fulltext_sha256"):
                with self.subTest(key=key):
                    tampered = {**summary, key: "0" * 64}
                    with self.assertRaisesRegex(
                        sqlite3.IntegrityError, "terminal tool call is immutable"
                    ):
                        connection.execute(
                            """
                            UPDATE tool_calls SET result_summary_json = ?
                            WHERE task_key = ? AND tool_name = 'submit_fetch'
                            """,
                            (json.dumps(tampered, sort_keys=True), "fetch_NPL_aminer-paper-1"),
                        )
                    self.assertEqual(connection.execute(
                        """
                        SELECT result_summary_json FROM tool_calls
                        WHERE task_key = ? AND tool_name = 'submit_fetch'
                        """,
                        ("fetch_NPL_aminer-paper-1",),
                    ).fetchone()[0], original)
        self._assert_selected_resume_without_dispatch()

    def test_submit_terminal_delete_is_rejected_by_database(self):
        self._select_m45_chain()
        with sqlite3.connect(self.database) as connection:
            original = connection.execute(
                """
                SELECT count(*) FROM tool_calls
                WHERE task_key = ? AND tool_name = 'submit_fetch'
                """,
                ("fetch_NPL_aminer-paper-1",),
            ).fetchone()[0]
            with self.assertRaisesRegex(sqlite3.IntegrityError, "tool calls cannot be deleted"):
                connection.execute(
                    """
                    DELETE FROM tool_calls
                    WHERE task_key = ? AND tool_name = 'submit_fetch'
                    """,
                    ("fetch_NPL_aminer-paper-1",),
                )
            self.assertEqual(connection.execute(
                """
                SELECT count(*) FROM tool_calls
                WHERE task_key = ? AND tool_name = 'submit_fetch'
                """,
                ("fetch_NPL_aminer-paper-1",),
            ).fetchone()[0], original)
        self._assert_selected_resume_without_dispatch()

    def test_extra_terminal_blocks_resume_before_dispatch(self):
        self._select_m45_chain()
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                """
                INSERT INTO tool_calls(
                    case_id, task_key, attempt_id, call_seq, tool_call_id, tool_name,
                    status, started_at, finished_at, args_json, result_summary_json,
                    artifact_path, artifact_sha256, error_class
                )
                SELECT case_id, task_key, attempt_id, 99, tool_call_id || ':extra',
                       'finish_fetch', status, started_at, finished_at, args_json,
                       result_summary_json, artifact_path, artifact_sha256, error_class
                FROM tool_calls
                WHERE task_key = ? AND tool_name = 'submit_fetch'
                """,
                ("fetch_NPL_aminer-paper-1",),
            )
        self._assert_terminal_tamper_stops_before_dispatch()

    def test_submit_finish_interchange_is_rejected_by_database(self):
        self._select_m45_chain()
        with sqlite3.connect(self.database) as connection:
            original = connection.execute(
                """
                SELECT tool_name FROM tool_calls
                WHERE task_key = ? AND tool_name = 'submit_fetch'
                """,
                ("fetch_NPL_aminer-paper-1",),
            ).fetchone()[0]
            with self.assertRaisesRegex(sqlite3.IntegrityError, "tool call identity is immutable"):
                connection.execute(
                    """
                    UPDATE tool_calls SET tool_name = 'finish_fetch'
                    WHERE task_key = ? AND tool_name = 'submit_fetch'
                    """,
                    ("fetch_NPL_aminer-paper-1",),
                )
            self.assertEqual(connection.execute(
                """
                SELECT tool_name FROM tool_calls
                WHERE task_key = ? AND tool_name = 'submit_fetch'
                """,
                ("fetch_NPL_aminer-paper-1",),
            ).fetchone()[0], original)
        self._assert_selected_resume_without_dispatch()

    def test_every_fetch_source_call_consumes_budget_before_validation(self):
        adapter_calls = []
        responses = []

        def adapter(_request):
            adapter_calls.append("anna")
            return {"status": "failed", "error_class": "anna_network_failed"}

        def budget_attack(context):
            responses.append(context["fetch_source"]("other", context["doc_id"]))
            responses.append(context["fetch_source"]("anna", "NPL:wrong"))
            responses.append(context["fetch_source"]("anna", context["doc_id"]))
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            for _ in range(9):
                responses.append(context["fetch_source"]("anna", context["doc_id"]))
            return context["finish_fetch"]("needs_input", "budget_exhausted")

        with self.assertRaisesRegex(runner.M2Error, "terminal result is invalid"):
            self.run_slice(budget_attack, self._compare_agent, {"fetch_source": adapter})
        self.assertEqual(len(responses), 12)
        self.assertEqual(adapter_calls, ["anna"])
        self.assertEqual(
            [item["error_class"] for item in responses],
            [
                "source_not_allowed", "anna_doc_id_mismatch",
                "npl_fetch_input_read_required", "anna_network_failed",
                "fetch_source_already_called", "fetch_source_already_called",
                "fetch_source_already_called", "fetch_source_already_called",
                "fetch_source_budget_exhausted", "fetch_source_budget_exhausted",
                "fetch_source_budget_exhausted", "fetch_source_budget_exhausted",
            ],
        )
        with sqlite3.connect(self.database) as connection:
            rows = connection.execute(
                """
                SELECT status, error_class, result_summary_json
                FROM tool_calls
                WHERE task_key = ? AND tool_name = 'fetch_source'
                ORDER BY call_seq
                """,
                ("fetch_NPL_aminer-paper-1",),
            ).fetchall()
            compare_count = connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key = ?",
                ("compare_NPL_aminer-paper-1",),
            ).fetchone()[0]
        self.assertEqual(len(rows), 12)
        self.assertEqual([row[0] for row in rows], ["failed"] * 12)
        self.assertEqual(
            [json.loads(row[2])["remaining_budget"] for row in rows],
            [7, 6, 5, 4, 3, 2, 1, 0, 0, 0, 0, 0],
        )
        self.assertEqual(
            [row[1] for row in rows[8:]],
            ["fetch_source_budget_exhausted"] * 4,
        )
        self.assertIsNone(current_selection(
            self.database, self.case_id, "fetch_NPL_aminer-paper-1"
        ))
        self.assertEqual(compare_count, 0)

    def test_receipt_tamper_fails_closed_without_replay(self):
        effects = []

        def adapter(request):
            root = Path(request["download_root"])
            path = root / "candidate.pdf"
            path.write_bytes(b"%PDF-1.7 candidate")
            effects.append("download")
            return self._source_response(file_path=str(path))

        result = self.run_slice(
            self._fetch_agent,
            lambda _context: self.fail("Compare must not start"),
            {"fetch_source": adapter},
        )
        receipt_path = self._fetch_result(result)["receipt_path"]
        receipt = self.workspace / receipt_path
        os.chmod(receipt, 0o644)
        receipt.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(runner.M2Error, "fetch_receipt_integrity_failed"):
            self.run_slice(
                self._fetch_agent,
                self._compare_agent,
                {"fetch_source": lambda _request: self.fail("Anna replayed")},
                resume=True,
            )
        self.assertEqual(effects, ["download"])

    def test_system_exit_marks_source_uncertain_without_replay(self):
        effects = []

        def adapter(_request):
            effects.append("download")
            raise SystemExit

        with self.assertRaises(SystemExit):
            self.run_slice(self._fetch_agent, self._compare_agent, {"fetch_source": adapter})
        with self.assertRaisesRegex(runner.M2Error, "fetch_source_uncertain"):
            self.run_slice(
                self._fetch_agent,
                self._compare_agent,
                {"fetch_source": lambda _request: self.fail("Anna replayed")},
                resume=True,
            )
        self.assertEqual(effects, ["download"])
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(connection.execute(
                """
                SELECT status, error_class FROM tool_calls
                WHERE task_key = ? AND tool_name = 'fetch_source'
                """,
                ("fetch_NPL_aminer-paper-1",),
            ).fetchone(), ("interrupted", "runner_interrupted"))

    def test_verified_source_receipt_reuses_without_copying_tool_calls(self):
        effects = []

        def crash_after_receipt(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            context["fetch_source"]("anna", context["doc_id"])
            raise SystemExit

        with self.assertRaises(SystemExit):
            self.run_slice(
                crash_after_receipt, self._compare_agent, self._inline_anna(effects)
            )
        result = self.run_slice(
            self._fetch_agent,
            self._compare_agent,
            {"fetch_source": lambda _request: self.fail("Anna replayed")},
            resume=True,
        )
        self.assertEqual(result["status"], "m4_5_npl_fetch_compare_selected")
        self.assertEqual(len(effects), 1)
        with sqlite3.connect(self.database) as connection:
            tool_count = connection.execute(
                """
                SELECT count(*) FROM tool_calls
                WHERE task_key = ? AND tool_name = 'fetch_source'
                """,
                ("fetch_NPL_aminer-paper-1",),
            ).fetchone()[0]
            model_count = connection.execute(
                "SELECT count(*) FROM model_calls WHERE task_key = ?",
                ("fetch_NPL_aminer-paper-1",),
            ).fetchone()[0]
        self.assertEqual(tool_count, 1)
        self.assertEqual(model_count, 1)

    def test_pdf_source_receipt_crash_reuses_as_needs_normalization(self):
        self._assert_pdf_crash_recovery(finish_terminal=False)

    def test_pdf_finish_crash_reuses_as_needs_normalization(self):
        self._assert_pdf_crash_recovery(finish_terminal=True)

    def test_resultless_pdf_receipt_tamper_blocks_recovery(self):
        effects = self._crash_after_pdf_source(finish_terminal=False)
        with sqlite3.connect(self.database) as connection:
            summary = json.loads(connection.execute(
                """
                SELECT result_summary_json FROM tool_calls
                WHERE task_key = ? AND tool_name = 'fetch_source'
                """,
                ("fetch_NPL_aminer-paper-1",),
            ).fetchone()[0])
        receipt = self.workspace / summary["receipt_path"]
        os.chmod(receipt, 0o644)
        receipt.write_text("{}", encoding="utf-8")
        self._assert_terminal_tamper_stops_before_dispatch()
        self.assertEqual(len(effects), 1)

    def test_resultless_pdf_finish_delete_is_rejected_and_recovery_is_idempotent(self):
        effects = self._crash_after_pdf_source(finish_terminal=True)
        with sqlite3.connect(self.database) as connection:
            original = connection.execute(
                """
                SELECT status, result_summary_json FROM tool_calls
                WHERE task_key = ? AND tool_name = 'finish_fetch'
                """,
                ("fetch_NPL_aminer-paper-1",),
            ).fetchone()
            with self.assertRaisesRegex(sqlite3.IntegrityError, "tool calls cannot be deleted"):
                connection.execute(
                    """
                    DELETE FROM tool_calls
                    WHERE task_key = ? AND tool_name = 'finish_fetch'
                    """,
                    ("fetch_NPL_aminer-paper-1",),
                )
            self.assertEqual(connection.execute(
                """
                SELECT status, result_summary_json FROM tool_calls
                WHERE task_key = ? AND tool_name = 'finish_fetch'
                """,
                ("fetch_NPL_aminer-paper-1",),
            ).fetchone(), original)

        dispatched = []

        def forbidden_fetch(_context):
            dispatched.append("fetch")
            self.fail("Fetch model should not run")

        def forbidden_compare(_context):
            dispatched.append("compare")
            self.fail("Compare should not run")

        def forbidden_adapter(_request):
            dispatched.append("anna")
            self.fail("Anna should not replay")

        result = self.run_slice(
            forbidden_fetch, forbidden_compare,
            {"fetch_source": forbidden_adapter}, resume=True,
        )
        again = self.run_slice(
            forbidden_fetch, forbidden_compare,
            {"fetch_source": forbidden_adapter}, resume=True,
        )
        self.assertEqual(result["status"], "m4_5_fetch_needs_normalization")
        self.assertEqual(again["status"], "m4_5_fetch_needs_normalization")
        self.assertEqual(
            (again["fetch_result_path"], again["fetch_result_sha256"]),
            (result["fetch_result_path"], result["fetch_result_sha256"]),
        )
        self.assertEqual(dispatched, [])
        self.assertEqual(len(effects), 1)

    def test_compare_requires_every_read_and_tampered_packet_fails_closed(self):
        def incomplete_compare(context):
            path, _sha256 = next(iter(context["packet"]["inputs"].values()))
            context["read_file"](path)
            return {"feature_comparisons": [{
                "feature_id": "F1", "conclusion": "uncertain", "evidence": "x",
            }]}

        with self.assertRaisesRegex(runner.M2Error, "required artifact reads"):
            self.run_slice(self._fetch_agent, incomplete_compare, self._inline_anna())
        self.assertIsNotNone(current_selection(
            self.database, self.case_id, "fetch_NPL_aminer-paper-1"
        ))
        selected = self.run_slice(
            self._fetch_agent, self._compare_agent,
            {"fetch_source": lambda _request: self.fail("verified Fetch was replayed")},
            resume=True,
        )
        compare_result = json.loads(
            (self.workspace / selected["compare_result_path"]).read_text(encoding="utf-8")
        )
        packet = self.workspace / compare_result["packet_path"]
        os.chmod(packet, 0o644)
        packet.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(runner.M2Error, "compare_result_integrity_failed"):
            self.run_slice(
                self._fetch_agent,
                lambda _context: self.fail("Compare should not restart"),
                {"fetch_source": lambda _request: self.fail("Fetch should not restart")},
                resume=True,
            )

    def test_compare_does_not_persist_raw_fulltext(self):
        raw_evidence = "provider body that must never be persisted verbatim"

        def adapter(_request):
            return self._source_response(
                normalized_fulltext=f"{FULLTEXT}\n{raw_evidence}"
            )

        def leaky_compare(context):
            for path, _sha256 in context["packet"]["inputs"].values():
                context["read_file"](path)
            return {"feature_comparisons": [{
                "feature_id": "F1", "conclusion": "uncertain",
                "evidence": raw_evidence,
            }]}

        with self.assertRaisesRegex(runner.M2Error, "raw fulltext"):
            self.run_slice(self._fetch_agent, leaky_compare, {"fetch_source": adapter})
        self.assertIsNone(current_selection(
            self.database, self.case_id, "compare_NPL_aminer-paper-1"
        ))

    def test_input_freeze_and_npl_identity_fail_closed(self):
        chain = runner._m45_selected_chain(
            self.database, self.workspace, self.case_id, "paper_round_001"
        )
        routes = runner._execution_routes("fixture", None)
        snapshot = runner._m45_input_snapshot(chain, self.case_id)
        runner._m45_freeze_input(
            self.database, self.workspace, self.case_id, routes["coordinator"], snapshot
        )
        changed = json.loads(json.dumps(snapshot))
        changed["selected"]["pscreen"]["artifact_sha256"] = "0" * 64
        with self.assertRaisesRegex(runner.M2Error, "frozen input contract changed"):
            runner._m45_freeze_input(
                self.database, self.workspace, self.case_id, routes["coordinator"], changed
            )
        with self.assertRaisesRegex(runner.M2Error, "patent"):
            runner._paper_safe_id("CN115600578A")

    def test_formal_npl_fetch_keeps_four_tools_and_inline_text_is_fixture_only(self):
        captured = {}
        with mock.patch(
            "langchain.agents.create_agent",
            side_effect=lambda **kwargs: captured.update(kwargs) or mock.Mock(),
        ):
            runner.create_langchain_m3_agent(
                "npl_fetch", object(), Path(self.base.temporary.name), "prompt"
            )
        self.assertIsNone(captured["response_format"])
        self.assertEqual(
            {tool.__name__ for tool in captured["tools"]},
            {"read_file", "fetch_source", "submit_fetch", "finish_fetch"},
        )
        self.assertEqual(runner.M3_MODELS["fetch"], ("deepseek_flash", "high"))
        self.assertEqual(runner.M3_MODELS["compare"], ("deepseek_pro", "max"))
        chain = runner._m45_selected_chain(
            self.database, self.workspace, self.case_id, "paper_round_001"
        )
        with self.assertRaisesRegex(runner.M2Error, "normalization_unavailable"):
            runner._m45_adapter_response(
                self._source_response(normalized_fulltext=FULLTEXT),
                {
                    "execution_profile": "formal",
                    "candidate": chain["candidate"],
                    "doi": chain["doi"],
                },
            )


if __name__ == "__main__":
    unittest.main()
