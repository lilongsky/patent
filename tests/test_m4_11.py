import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from patent_review import runner
from patent_review import cli
from patent_review.db import case_status, current_selection
from tests import test_m4_4


class M411Test(unittest.TestCase):
    def setUp(self):
        self.base = test_m4_4.M44Test()
        self.base.setUp()
        self.workspace_root = self.base.workspace_root
        self.workspace = self.base.workspace
        self.database = self.base.database
        self.case_id = "CN115600578A"
        self.docs = ("paper-a", "paper-b", "paper-c")
        self.candidates = [
            {
                "paper_id": doc,
                "doi": f"10.1000/{doc}",
                "title": f"Object classification {doc}",
                "year": 2020 + index,
                "venue": "Example Journal",
                "authors": [f"Author {doc}"],
                "abstract_slice": f"Object data {doc}.",
            }
            for index, doc in enumerate(self.docs)
        ]
        self.round2_candidates = self.candidates[2:]
        self.paper_rounds = []
        self.pscreen_rounds = []
        self.fetch_rounds = []
        self.fetch_debug = []
        self.compare_rounds = []
        self.manual_docs = set()
        self.compare_mode = "gap"

    def tearDown(self):
        self.base.tearDown()

    def _paper(self, context):
        round_id = context["paper_round_id"]
        self.paper_rounds.append(round_id)
        for path in context["_paper_required_paths"]:
            context["read_file"](path)
        context["search_papers"]("fixture novelty search")
        selected = self.candidates[:2] if round_id == "paper_round_001" else self.round2_candidates
        return {"schema_version": 1, "status": "completed", "candidates": selected}

    def _pscreen(self, context):
        round_id = context["paper_round_id"]
        self.pscreen_rounds.append(round_id)
        for key in (
            "task_info_path", "feature_path", "paper_result_path",
            "enriched_candidates_path",
        ):
            context["read_file"](context[key])
        selected = json.loads(
            context["read_file"](context["enriched_candidates_path"])
        )["candidates"]
        items = [
            {
                "external_doc_id": item["paper_id"],
                "npl_id": item["paper_id"].replace("paper-", "NPL:paper-"),
                "doi": item["doi"],
                "matched_feature_ids": ["F1", "F2"],
                "reason_code": "high_relevance",
            }
            for item in selected
        ]
        return {
            "schema_version": 1, "status": "completed",
            "high_relevance": items, "not_relevant": [],
            "blocked_fulltext": [], "need_fulltext": items,
        }

    def _fetch(self, context):
        round_id = context["source_round_id"]
        doc = context["external_doc_id"]
        self.fetch_rounds.append((round_id, doc))
        context["read_file"](context["pscreen_path"])
        context["read_file"](context["input_packet_path"])
        result = context["fetch_source"]("anna", context["doc_id"])
        self.fetch_debug.append((round_id, doc, dict(result)))
        if result["status"] == "failed":
            result = context["fetch_source"]("public_doi", context["doc_id"])
            self.fetch_debug.append((round_id, doc, dict(result)))
            if result["status"] != "success":
                return context["finish_fetch"]("needs_input", "sources_exhausted")
        if result["status"] == "needs_normalization":
            result = context["fetch_source"]("mcp_pdf", context["doc_id"])
            self.fetch_debug.append((round_id, doc, dict(result)))
        return context["submit_fetch"](result["receipt_id"])

    def _compare(self, context):
        round_id = context["packet"]["source_round_id"]
        doc = context["packet"]["external_doc_id"]
        self.compare_rounds.append((round_id, doc))
        for path, _sha256 in context["packet"]["inputs"].values():
            context["read_file"](path)
        if self.compare_mode == "full":
            conclusions = {"F1": "disclosed", "F2": "disclosed"}
        elif round_id == "paper_round_002" and self.compare_mode == "gap":
            conclusions = {"F1": "not_disclosed", "F2": "disclosed"}
        elif round_id == "paper_round_002" and self.compare_mode == "round2_gap":
            conclusions = {"F1": "not_disclosed", "F2": "not_disclosed"}
        else:
            conclusions = {"F1": "disclosed", "F2": "not_disclosed"}
        return {"feature_comparisons": [
            {"feature_id": feature_id, "conclusion": conclusions[feature_id],
             "evidence": f"evidence {feature_id}"}
            for feature_id in ("F1", "F2")
        ]}

    def _anna(self, request):
        doc = request["doi"].rsplit("/", 1)[-1]
        if doc in self.manual_docs:
            return {"status": "failed", "error_class": "anna_no_exact_match"}
        path = Path(request["download_root"]) / "paper.pdf"
        path.write_bytes(f"%PDF-{doc}".encode())
        candidate = next(item for item in self.candidates if item["paper_id"] == doc)
        return {
            "schema_version": runner.M45_ANNA_RESPONSE_SCHEMA_VERSION,
            "status": "success", "doi": candidate["doi"],
            "title": candidate["title"], "year": candidate["year"],
            "authors": candidate["authors"], "file_path": str(path),
        }

    def _public(self, _request):
        return {"status": "failed", "error_class": "public_doi_unavailable"}

    def _pdf(self, request):
        doc = Path(request["file_path"]).read_bytes().decode().removeprefix("%PDF-")
        return {"status": "success", "text": f"Object classification {doc}\n10.1000/{doc}\nNPL:{doc}"}

    def _paper_tools(self):
        return {"search_papers": lambda _request: {
            "status": "success", "results": [*self.candidates, *self.round2_candidates],
        }}

    def _run(self, *, m4_10=False, m4_11=False):
        return runner.run_case(
            self.workspace_root, self.case_id, fetch_sources={},
            paper_agent=self._paper, pscreen_agent=self._pscreen,
            paper_tools=self._paper_tools(),
            m46_fetch_agent=self._fetch, m46_compare_agent=self._compare,
            anna_tools={"fetch_source": self._anna},
            public_doi_tools={"fetch_source": self._public},
            pdf_tools={"mcp_pdf": self._pdf},
            m4_10=m4_10, m4_11=m4_11,
        )

    def _baseline(self):
        runner.run_case(
            self.workspace_root, self.case_id, fetch_sources={},
            paper_agent=self._paper, pscreen_agent=self._pscreen,
            paper_tools=self._paper_tools(), m4_4=True,
        )
        return self._run(m4_10=True)

    def _task_counts(self, pattern):
        with sqlite3.connect(self.database) as connection:
            return tuple(
                connection.execute(
                    f"SELECT count(*) FROM {table} WHERE case_id = ? AND task_key LIKE ?",
                    (self.case_id, pattern),
                ).fetchone()[0]
                for table in ("attempts", "model_calls", "tool_calls", "artifacts")
            )

    def _loop_counts(self):
        with sqlite3.connect(self.database) as connection:
            return tuple(
                connection.execute(
                    f"SELECT count(*) FROM {table} WHERE case_id = ?",
                    (self.case_id,),
                ).fetchone()[0]
                for table in (
                    "attempts", "model_calls", "tool_calls", "artifacts",
                    "task_selections",
                )
            )

    def _loop_rows(self):
        with sqlite3.connect(self.database) as connection:
            return connection.execute(
                "SELECT selection_seq, action, attempt_id, artifact_path, "
                "artifact_sha256 FROM task_selections "
                "WHERE case_id = ? AND task_key = ? ORDER BY selection_seq",
                (self.case_id, "barrier:paper-loop"),
            ).fetchall()

    def _append_loop_selection(self, selection_seq):
        row = next(item for item in self._loop_rows() if item[0] == selection_seq)
        return runner.select_attempt(
            self.database, self.workspace, self.case_id,
            "barrier:paper-loop", row[2], row[3], row[4],
            actor="coordinator", expected_role="coordinator",
        )

    def _append_loop_status(self, selection_seq, status):
        row = next(item for item in self._loop_rows() if item[0] == selection_seq)
        path = self.workspace / row[3]
        value = json.loads(path.read_text())
        value["status"] = status
        route = runner._execution_routes("fixture", None)["coordinator"]
        attempt_id, attempt_dir = runner._start_attempt(
            self.database, self.workspace, self.case_id,
            "barrier:paper-loop", "coordinator", route,
        )
        artifact = runner._register_json(
            self.database, self.workspace, self.case_id,
            "barrier:paper-loop", attempt_id, attempt_dir,
            "result.json", "barrier_snapshot", value,
        )
        runner.terminate_attempt(
            self.database, self.case_id, "barrier:paper-loop",
            attempt_id, "completed",
        )
        return runner.select_attempt(
            self.database, self.workspace, self.case_id,
            "barrier:paper-loop", attempt_id, artifact["relative_path"],
            artifact["sha256"], actor="coordinator", expected_role="coordinator",
        )

    def _crash_before_round2_paper(self):
        original = runner._paper_stage

        def crash(*args, **kwargs):
            if kwargs.get("paper_round_id") == "paper_round_002":
                raise SystemExit("crash before round2 Paper")
            return original(*args, **kwargs)

        with mock.patch.object(runner, "_paper_stage", side_effect=crash):
            with self.assertRaises(SystemExit):
                self._run(m4_11=True)

    def _tamper_selected(self, task_key, mutate):
        selection = current_selection(self.database, self.case_id, task_key)
        path = self.workspace / selection["artifact_path"]
        original_mode = path.stat().st_mode
        path.chmod(0o644)
        try:
            value = json.loads(path.read_text())
            mutate(value)
            path.write_text(json.dumps(value), encoding="utf-8")
        finally:
            path.chmod(original_mode)

    def test_round2_success_binds_prior_compare_and_confirms_coverage(self):
        self._baseline()
        before = self._task_counts("%paper_round_001%")
        result = self._run(m4_11=True)
        self.assertEqual(result["status"], "m4_11_coverage_confirmed")
        self.assertEqual(result["paper_loop"]["status"], "closed")
        loop_json = json.dumps(result["paper_loop"])
        for forbidden in ('"doi"', '"title"', '"authors"', '"query"', '10.1000/'):
            self.assertNotIn(forbidden, loop_json)
        self.assertEqual(result["covered_feature_ids"], ["F1", "F2"])
        self.assertEqual(result["round_count"], 2)
        self.assertEqual(before, self._task_counts("%paper_round_001%"))
        self.assertEqual(self.paper_rounds, ["paper_round_001", "paper_round_002"])
        self.assertEqual(self.pscreen_rounds, ["paper_round_001", "paper_round_002"])
        selected = current_selection(self.database, self.case_id, "paper:paper_round_002")
        paper = json.loads((self.workspace / selected["artifact_path"]).read_text())
        loop = paper["input_contract"]["paper_loop"]
        self.assertEqual(loop["source_round_id"], "paper_round_001")
        self.assertEqual(paper["input_contract"]["paper_search_goal"], "novelty_search")
        self.assertIsNone(paper["input_contract"]["gap"])
        self.assertEqual(
            paper["input_contract"]["known_paper_ids"],
            {"count": 2, "sha256": runner._m411_ids_hash(["paper-a", "paper-b"])},
        )
        self.assertEqual(
            paper["input_contract"]["known_dois"],
            {"count": 2, "sha256": runner._m411_ids_hash(
                ["10.1000/paper-a", "10.1000/paper-b"], doi=True
            )},
        )
        self.assertEqual(loop["gap_feature_ids"], ["F2"])
        self.assertEqual(
            [item["task_key"] for item in loop["previous_a_result_files"]],
            [item["compare"]["task_key"] for item in json.loads(
                (self.workspace / current_selection(
                    self.database, self.case_id,
                    "paper-round:m4-10:paper_round_001",
                )["artifact_path"]).read_text()
            )["documents"]],
        )
        aggregate = json.loads((self.workspace / current_selection(
            self.database, self.case_id, "paper-round:m4-10:paper_round_002"
        )["artifact_path"]).read_text())
        self.assertEqual([item["order"] for item in aggregate["documents"]], [0])
        before_resume = self._loop_counts()
        self.paper_rounds.clear()
        self.pscreen_rounds.clear()
        self.fetch_rounds.clear()
        self.compare_rounds.clear()
        resumed = self._run(m4_11=True)
        self.assertEqual(resumed["status"], "m4_11_coverage_confirmed")
        self.assertEqual(before_resume, self._loop_counts())
        self.assertEqual(self.paper_rounds, [])
        self.assertEqual(self.pscreen_rounds, [])
        self.assertEqual(self.fetch_rounds, [])
        self.assertEqual(self.compare_rounds, [])

    def test_full_round1_coverage_does_not_call_round2(self):
        self.compare_mode = "full"
        self._baseline()
        self.paper_rounds.clear()
        self.pscreen_rounds.clear()
        self.compare_rounds.clear()
        result = self._run(m4_11=True)
        self.assertEqual(result["termination_reason"], "coverage_confirmed")
        self.assertEqual(result["round_count"], 1)
        self.assertIsNone(current_selection(self.database, self.case_id, "paper:paper_round_002"))
        self.assertEqual(self.paper_rounds, [])
        self.assertEqual(self.pscreen_rounds, [])
        self.assertEqual(self.compare_rounds, [])

    def test_manual_round1_waiting_stops_before_round2(self):
        self.manual_docs = {"paper-b"}
        self._baseline()
        self.paper_rounds.clear()
        result = self._run(m4_11=True)
        self.assertEqual(result["status"], "m4_11_manual_scheduling_deferred")
        self.assertEqual(result["paper_loop"]["status"], "open")
        self.assertEqual(result["next_state"], "manual_scheduling_deferred_m4_12")
        self.assertIsNone(current_selection(self.database, self.case_id, "paper:paper_round_002"))
        self.assertEqual(self.paper_rounds, [])
        self.assertEqual(case_status(self.workspace_root, self.case_id)["status"], "waiting_user")

    def test_manual_round1_compare_refreshes_deferred_loop(self):
        self.manual_docs = {"paper-b"}
        self._baseline()
        self._run(m4_11=True)

        def fetch(context):
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            receipt = context["fetch_source"]("mcp_pdf", context["doc_id"])
            return context["submit_fetch"](receipt["receipt_id"])

        with tempfile.TemporaryDirectory() as directory:
            pdf = Path(directory) / "paper-b.pdf"
            pdf.write_bytes(b"%PDF-paper-b")
            runner.provide_paper_pdf(
                self.workspace_root, self.case_id, pdf,
                paper_round_id="paper_round_001", doc_id="paper-b",
                m46_fetch_agent=fetch, m46_compare_agent=self._compare,
                pdf_tools={"mcp_pdf": self._pdf},
            )

        result = self._run(m4_11=True)
        self.assertEqual(result["status"], "m4_11_coverage_confirmed")
        self.assertEqual(
            [row[1] for row in self._loop_rows()],
            ["select", "clear", "select", "select"],
        )

    def test_manual_round2_waiting_keeps_loop_open(self):
        self._baseline()
        self.manual_docs = {"paper-c"}
        result = self._run(m4_11=True)
        self.assertEqual(result["status"], "m4_11_manual_scheduling_deferred")
        self.assertEqual(result["round_count"], 2)
        self.assertEqual(result["next_state"], "manual_scheduling_deferred_m4_12")
        self.assertEqual(case_status(self.workspace_root, self.case_id)["status"], "waiting_user")
        self.assertEqual(
            [item for item in self.compare_rounds if item[0] == "paper_round_002"],
            [],
        )

    def test_round2_gap_is_explicitly_deferred(self):
        self._baseline()
        self.compare_mode = "round2_gap"
        result = self._run(m4_11=True)
        self.assertEqual(result["status"], "m4_11_round_003_deferred")
        self.assertEqual(result["paper_loop"]["status"], "open")
        self.assertEqual(result["next_state"], "paper_round_003_deferred_m4_12")
        self.assertNotIn(result["termination_reason"], {"stagnation", "max_rounds", "complete"})
        self.assertEqual(case_status(self.workspace_root, self.case_id)["status"], "active")

    def test_round2_cross_round_aliases_are_excluded_before_fulltext(self):
        self._baseline()
        self.round2_candidates = [
            dict(self.candidates[0]),
            {**self.candidates[1], "paper_id": "paper-b-alias"},
            {
                **self.candidates[2],
                "paper_id": "paper-c-alias",
                "doi": "10.1000/paper-c-alias",
                "title": self.candidates[0]["title"],
            },
        ]
        result = self._run(m4_11=True)
        self.assertEqual(result["status"], "m4_11_no_relevant_candidates")
        self.assertEqual(result["termination_reason"], "no_relevant_candidates")
        self.assertEqual(result["gap_feature_ids"], ["F2"])
        self.assertCountEqual(self.compare_rounds, [
            ("paper_round_001", "paper-a"),
            ("paper_round_001", "paper-b"),
        ])

    def test_round_aggregate_tamper_fails_before_round2_callbacks(self):
        self._baseline()
        selection = current_selection(
            self.database, self.case_id, "paper-round:m4-10:paper_round_001"
        )
        path = self.workspace / selection["artifact_path"]
        original_mode = path.stat().st_mode
        path.chmod(0o644)
        try:
            value = json.loads(path.read_text())
            value["documents"][0]["compare"]["artifact_sha256"] = "0" * 64
            path.write_text(json.dumps(value), encoding="utf-8")
        finally:
            path.chmod(original_mode)
        self.paper_rounds.clear()
        with self.assertRaises(runner.M2Error):
            self._run(m4_11=True)
        self.assertEqual(self.paper_rounds, [])
        self.assertIsNone(current_selection(self.database, self.case_id, "paper:paper_round_002"))

    def test_loop_coverage_tamper_fails_before_next_model(self):
        self._baseline()
        self._run(m4_11=True)
        self._tamper_selected(
            "barrier:paper-loop",
            lambda value: value.update(covered_feature_ids=["F1"]),
        )
        self.paper_rounds.clear()
        with self.assertRaises(runner.M2Error):
            self._run(m4_11=True)
        self.assertEqual(self.paper_rounds, [])

    def test_closed_loop_rejects_stale_pending_append_without_growth(self):
        self._baseline()
        self._run(m4_11=True)
        self._append_loop_selection(1)
        before = self._loop_counts()
        self.paper_rounds.clear()
        self.pscreen_rounds.clear()
        self.fetch_rounds.clear()
        self.compare_rounds.clear()
        with self.assertRaisesRegex(
            runner.M2Error, "selection history integrity failure"
        ):
            self._run(m4_11=True)
        self.assertEqual(before, self._loop_counts())
        self.assertEqual(self.paper_rounds, [])
        self.assertEqual(self.pscreen_rounds, [])
        self.assertEqual(self.fetch_rounds, [])
        self.assertEqual(self.compare_rounds, [])

    def test_pending_only_crash_resumes_terminal_without_replay(self):
        self._baseline()
        before_round1 = self._task_counts("%paper_round_001%")
        self.paper_rounds.clear()
        self.pscreen_rounds.clear()
        self.fetch_rounds.clear()
        self.compare_rounds.clear()
        self._crash_before_round2_paper()
        self.assertEqual([row[1] for row in self._loop_rows()], ["select"])
        resumed = self._run(m4_11=True)
        self.assertEqual(resumed["status"], "m4_11_coverage_confirmed")
        self.assertEqual(before_round1, self._task_counts("%paper_round_001%"))
        self.assertEqual(self.paper_rounds, ["paper_round_002"])
        self.assertEqual(self.pscreen_rounds, ["paper_round_002"])
        self.assertEqual(self.fetch_rounds, [("paper_round_002", "paper-c")])
        self.assertEqual(self.compare_rounds, [("paper_round_002", "paper-c")])

    def test_loop_history_table_driven_integrity_failures(self):
        attacks = (
            ("repeated_terminal", lambda: self._append_loop_selection(2)),
            ("unknown_status", lambda: self._append_loop_status(2, "mystery")),
            ("clear", lambda: runner.clear_selection(
                self.database, self.case_id, "barrier:paper-loop", actor="coordinator"
            )),
        )
        for index, (name, attack) in enumerate(attacks):
            if index:
                self.tearDown()
                self.setUp()
            with self.subTest(name=name):
                self._baseline()
                self._run(m4_11=True)
                attack()
                before = self._loop_counts()
                self.paper_rounds.clear()
                self.pscreen_rounds.clear()
                self.fetch_rounds.clear()
                self.compare_rounds.clear()
                with self.assertRaisesRegex(
                    runner.M2Error, "selection history integrity failure"
                ):
                    self._run(m4_11=True)
                self.assertEqual(before, self._loop_counts())
                self.assertEqual(self.paper_rounds, [])
                self.assertEqual(self.pscreen_rounds, [])
                self.assertEqual(self.fetch_rounds, [])
                self.assertEqual(self.compare_rounds, [])

    def test_repeated_pending_selection_fails_before_round2_agent(self):
        self._baseline()
        self._crash_before_round2_paper()
        self._append_loop_selection(1)
        before = self._loop_counts()
        self.paper_rounds.clear()
        with self.assertRaisesRegex(
            runner.M2Error, "selection history integrity failure"
        ):
            self._run(m4_11=True)
        self.assertEqual(before, self._loop_counts())
        self.assertEqual(self.paper_rounds, [])

    def test_compare_feature_order_tamper_fails_before_round2_callbacks(self):
        self._baseline()
        aggregate = json.loads((self.workspace / current_selection(
            self.database, self.case_id, "paper-round:m4-10:paper_round_001"
        )["artifact_path"]).read_text())
        compare_task = aggregate["documents"][0]["compare"]["task_key"]
        self._tamper_selected(
            compare_task,
            lambda value: value["feature_comparisons"].reverse(),
        )
        self.paper_rounds.clear()
        with self.assertRaises(runner.M2Error):
            self._run(m4_11=True)
        self.assertEqual(self.paper_rounds, [])

    def test_round2_known_identity_summary_tamper_fails_before_resume_model(self):
        self._baseline()
        self._run(m4_11=True)
        self._tamper_selected(
            "paper:paper_round_002",
            lambda value: value["input_contract"]["known_dois"].update(
                sha256="0" * 64
            ),
        )
        self.paper_rounds.clear()
        with self.assertRaises(runner.M2Error):
            self._run(m4_11=True)
        self.assertEqual(self.paper_rounds, [])

    def test_round2_loop_contract_rejects_source_and_previous_pointer_tamper(self):
        self._baseline()
        round_one = runner._m411_round_state(
            self.database, self.workspace, self.case_id, "paper_round_001"
        )
        known_ids, known_dois = runner._m411_known_candidates(
            self.database, self.workspace, self.case_id, [], []
        )
        loop = {
            "source_round_id": "paper_round_001",
            "selected_paper": runner._m4_4_pointer(
                round_one["paper_selection"], round_one["paper_result"]
            ),
            "selected_pscreen": runner._m4_4_pointer(
                round_one["pscreen_selection"], round_one["pscreen_result"]
            ),
            "selected_round_aggregate": round_one["aggregate_pointer"],
            "previous_a_result_files": round_one["selected_compare_evidence"],
            "covered_feature_ids": round_one["coverage"]["covered_feature_ids"],
            "gap_feature_ids": round_one["coverage"]["gap_feature_ids"],
        }
        wrong_source = {**loop, "source_round_id": "paper_round_999"}
        with self.assertRaises(runner.M2Error):
            runner._paper_inputs(
                self.database, self.workspace, self.case_id,
                "paper_round_002", "novelty_search", known_ids, known_dois,
                None, wrong_source,
            )
        wrong_pointer = json.loads(json.dumps(loop))
        wrong_pointer["previous_a_result_files"][0]["task_key"] = (
            "compare_NPL:paper_round_002:paper-a"
        )
        with self.assertRaises(runner.M2Error):
            runner._paper_inputs(
                self.database, self.workspace, self.case_id,
                "paper_round_002", "novelty_search", known_ids, known_dois,
                None, wrong_pointer,
            )

    def test_resume_after_round2_aggregate_does_not_replay_completed_agents(self):
        self._baseline()
        original = runner._run_m4_8

        def crash_after_round2(*args, **kwargs):
            result = original(*args, **kwargs)
            if kwargs.get("paper_round_id") == "paper_round_002":
                raise SystemExit("crash after round2 aggregate")
            return result

        with mock.patch.object(runner, "_run_m4_8", side_effect=crash_after_round2):
            with self.assertRaises(SystemExit):
                self._run(m4_11=True)
        counts = self._task_counts("%paper_round_002%")
        self.paper_rounds.clear()
        self.pscreen_rounds.clear()
        self.fetch_rounds.clear()
        self.compare_rounds.clear()
        result = self._run(m4_11=True)
        self.assertEqual(result["status"], "m4_11_coverage_confirmed")
        self.assertEqual(counts, self._task_counts("%paper_round_002%"))
        self.assertEqual(self.paper_rounds, [])
        self.assertEqual(self.pscreen_rounds, [])
        self.assertEqual(self.fetch_rounds, [])
        self.assertEqual(self.compare_rounds, [])

    def test_cli_exposes_only_the_explicit_m411_switch(self):
        args = cli.build_parser().parse_args(["case", "run", self.case_id, "--m4-11"])
        self.assertTrue(args.m4_11)


if __name__ == "__main__":
    unittest.main()
