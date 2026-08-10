import unittest
import json
from pathlib import Path
from unittest import mock

from patent_review import cli, runner
from patent_review.db import case_status, clear_selection, current_selection
from tests import test_m4_11


class M412b1Test(unittest.TestCase):
    def setUp(self):
        self.base = test_m4_11.M411Test()
        self.base.setUp()

    def tearDown(self):
        self.base.tearDown()

    def _run_b1(
        self, compare=None, *, fetch=None, anna=None, public=None, pdf=None,
        known_paper_ids=(), known_dois=(),
    ):
        return runner.run_case(
            self.base.workspace_root,
            self.base.case_id,
            fetch_sources={},
            paper_agent=self.base._paper,
            pscreen_agent=self.base._pscreen,
            paper_tools=self.base._paper_tools(),
            m46_fetch_agent=fetch or self.base._fetch,
            m46_compare_agent=compare or self.base._compare,
            anna_tools={"fetch_source": anna or self.base._anna},
            public_doi_tools={"fetch_source": public or self.base._public},
            pdf_tools={"mcp_pdf": pdf or self.base._pdf},
            known_paper_ids=known_paper_ids,
            known_dois=known_dois,
            m4_12b1=True,
        )

    def _run_m411(self, known_paper_ids=(), known_dois=()):
        return runner.run_case(
            self.base.workspace_root, self.base.case_id, fetch_sources={},
            paper_agent=self.base._paper, pscreen_agent=self.base._pscreen,
            paper_tools=self.base._paper_tools(),
            m46_fetch_agent=self.base._fetch, m46_compare_agent=self.base._compare,
            anna_tools={"fetch_source": self.base._anna},
            public_doi_tools={"fetch_source": self.base._public},
            pdf_tools={"mcp_pdf": self.base._pdf},
            known_paper_ids=known_paper_ids, known_dois=known_dois,
            m4_11=True,
        )

    def _tamper_selected(self, task_key, mutate):
        selection = current_selection(self.base.database, self.base.case_id, task_key)
        path = self.base.workspace / selection["artifact_path"]
        mode = path.stat().st_mode
        path.chmod(0o644)
        try:
            value = json.loads(path.read_text())
            mutate(value)
            path.write_text(json.dumps(value), encoding="utf-8")
        finally:
            path.chmod(mode)

    def _add_round3_doc(self):
        deferred = {
            "paper_id": "paper-d", "doi": "10.1000/paper-d",
            "title": "Object classification paper-d", "year": 2025,
            "venue": "Example Journal", "authors": ["Author paper-d"],
            "abstract_slice": "Object data paper-d.",
        }
        self.base.candidates.append(deferred)
        self.base.round2_candidates = [deferred]
        return deferred

    def _run_public_pdf_normalization_chain(self, mode="valid"):
        self.base._baseline()
        self.base.compare_mode = "round2_gap"
        self.base._run(m4_11=True)
        deferred = self._add_round3_doc()
        original_anna = self.base._anna
        original_fetch = self.base._fetch
        original_pdf = self.base._pdf
        payload = b"%PDF-paper-d-public"

        def anna(request):
            if request["doi"] == deferred["doi"]:
                return {"status": "failed", "error_class": "anna_no_exact_match"}
            return original_anna(request)

        def public(request):
            if request["doi"] != deferred["doi"]:
                return self.base._public(request)
            path = Path(request["download_root"]) / "paper.pdf"
            path.write_bytes(payload)
            return {
                "schema_version": 1, "status": "success",
                "doi": deferred["doi"], "title": deferred["title"],
                "year": deferred["year"], "authors": deferred["authors"],
                "file_path": str(path),
                "content_sha256": runner.hashlib.sha256(payload).hexdigest(),
                "content_size": len(payload),
            }

        def pdf(request):
            if b"paper-d-public" in Path(request["file_path"]).read_bytes():
                return {"status": "no_text"}
            return original_pdf(request)

        def fetch(context):
            if context["external_doc_id"] != deferred["paper_id"]:
                return original_fetch(context)
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            context["fetch_source"]("anna", context["doc_id"])
            if mode != "out_of_order":
                context["fetch_source"]("public_doi", context["doc_id"])
            if mode != "missing_mcp_pdf":
                context["fetch_source"]("mcp_pdf", context["doc_id"])
            if mode == "repeated":
                context["fetch_source"]("mcp_pdf", context["doc_id"])
            return context["finish_fetch"]("needs_input", "no_text")

        return self._run_b1(fetch=fetch, anna=anna, public=public, pdf=pdf)

    def _run_pre_receipt_fatal(self, mode):
        self.base._baseline()
        self.base.compare_mode = "round2_gap"
        self.base._run(m4_11=True)
        deferred = self._add_round3_doc()
        calls = {"anna": 0, "public": 0}
        original_fetch = self.base._fetch

        def anna(request):
            calls["anna"] += 1
            return self.base._anna(request)

        def public(request):
            calls["public"] += 1
            return self.base._public(request)

        def fetch(context):
            if context["external_doc_id"] != deferred["paper_id"]:
                return original_fetch(context)
            if mode != "missing_read":
                context["read_file"](context["pscreen_path"])
                context["read_file"](context["input_packet_path"])
            if mode == "bad_order":
                context["fetch_source"]("public_doi", context["doc_id"])
            elif mode == "missing_read":
                context["fetch_source"]("anna", context["doc_id"])
            elif mode == "bad_doc":
                context["fetch_source"]("anna", "wrong-doc-id")
            elif mode == "repeat":
                context["fetch_source"]("public_doi", context["doc_id"])
                context["fetch_source"]("public_doi", context["doc_id"])
            else:
                raise AssertionError(mode)
            return context["finish_fetch"]("needs_input", "sources_exhausted")

        with self.assertRaises(runner.M2Error):
            self._run_b1(fetch=fetch, anna=anna, public=public)
        self.assertIsNone(
            current_selection(
                self.base.database, self.base.case_id,
                "paper-round:m4-12b1:paper_round_003",
            )
        )
        self.assertIsNone(
            current_selection(
                self.base.database, self.base.case_id,
                runner.M412B1_MANUAL_TASK_KEY,
            )
        )
        self.assertNotEqual(
            case_status(self.base.workspace_root, self.base.case_id)["status"],
            "waiting_user",
        )
        return calls

    def test_manual_round1_continues_to_round2_without_consolidated_barrier(self):
        self.base.manual_docs = {"paper-b"}
        self.base._baseline()
        old = self.base._run(m4_11=True)
        self.assertEqual(old["status"], "m4_11_manual_scheduling_deferred")

        result = self._run_b1()

        self.assertEqual(result["status"], "m4_12b1_coverage_confirmed")
        self.assertIsNone(
            current_selection(
                self.base.database,
                self.base.case_id,
                runner.M412B1_MANUAL_TASK_KEY,
            )
        )
        self.assertEqual(
            (case_status(self.base.workspace_root, self.base.case_id)["status"],
             case_status(self.base.workspace_root, self.base.case_id)["phase"]),
            ("active", "m4_12b1_coverage_confirmed"),
        )
        self.assertEqual(self.base.paper_rounds, ["paper_round_001", "paper_round_002"])

    def test_terminal_gap_consolidates_one_manual_candidate_without_replay(self):
        self.base.manual_docs = {"paper-b"}
        self.base.compare_mode = "round2_gap"
        self.base._baseline()
        self.base._run(m4_11=True)
        before = self.base._task_counts("fetch_NPL:paper_round_001:paper-b")
        result = self._run_b1()
        self.assertEqual(result["status"], "m4_12b1_manual_paper_fulltext")
        self.assertEqual(result["paper_loop"]["termination_reason"], "max_rounds")
        self.assertEqual(result["paper_loop"]["coverage_status"], "incomplete")
        barrier = current_selection(
            self.base.database, self.base.case_id, runner.M412B1_MANUAL_TASK_KEY
        )
        self.assertIsNotNone(barrier)
        value = json.loads((self.base.workspace / barrier["artifact_path"]).read_text())
        self.assertEqual(value["candidate_count"], 1)
        self.assertEqual(before, self.base._task_counts("fetch_NPL:paper_round_001:paper-b"))
        self.assertEqual(
            case_status(self.base.workspace_root, self.base.case_id)["status"],
            "waiting_user",
        )

    def test_technical_fetch_errors_fail_before_deferred_barrier(self):
        self.base._baseline()
        self.base.compare_mode = "round2_gap"
        self.base._run(m4_11=True)
        deferred = self._add_round3_doc()
        original_anna = self.base._anna
        original_public = self.base._public

        def anna(request):
            if request["doi"] == deferred["doi"]:
                return {"status": "failed", "error_class": "anna_mcp_unavailable"}
            return original_anna(request)

        def public(request):
            if request["doi"] == deferred["doi"]:
                return {"status": "failed", "error_class": "public_doi_timeout"}
            return original_public(request)

        with self.assertRaises(runner.M2Error):
            self._run_b1(anna=anna, public=public)
        self.assertIsNone(
            current_selection(
                self.base.database, self.base.case_id,
                "paper-round:m4-12b1:paper_round_003",
            )
        )
        self.assertIsNone(
            current_selection(
                self.base.database, self.base.case_id,
                runner.M412B1_MANUAL_TASK_KEY,
            )
        )
        self.assertNotEqual(
            case_status(self.base.workspace_root, self.base.case_id)["status"],
            "waiting_user",
        )

    def test_verified_pdf_no_text_still_defers_and_rebuilds(self):
        self.base._baseline()
        self.base.compare_mode = "round2_gap"
        self.base._run(m4_11=True)
        deferred = self._add_round3_doc()
        original_anna = self.base._anna
        original_fetch = self.base._fetch
        original_pdf = self.base._pdf

        def anna(request):
            if request["doi"] == deferred["doi"]:
                path = Path(request["download_root"]) / "paper.pdf"
                path.write_bytes(b"%PDF-paper-d")
                return {
                    "schema_version": runner.M45_ANNA_RESPONSE_SCHEMA_VERSION,
                    "status": "success", "doi": deferred["doi"],
                    "title": deferred["title"], "year": deferred["year"],
                    "authors": deferred["authors"], "file_path": str(path),
                }
            return original_anna(request)

        def pdf(request):
            if b"paper-d" in Path(request["file_path"]).read_bytes():
                return {"status": "no_text"}
            return original_pdf(request)

        def fetch(context):
            if context["external_doc_id"] != deferred["paper_id"]:
                return original_fetch(context)
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            context["fetch_source"]("anna", context["doc_id"])
            context["fetch_source"]("mcp_pdf", context["doc_id"])
            return context["finish_fetch"]("needs_input", "no_text")

        result = self._run_b1(fetch=fetch, anna=anna, pdf=pdf)
        self.assertEqual(result["status"], "m4_12b1_manual_paper_fulltext")
        self.assertIsNotNone(
            current_selection(
                self.base.database, self.base.case_id,
                runner.M412B1_MANUAL_TASK_KEY,
            )
        )
        self.assertEqual(
            case_status(self.base.workspace_root, self.base.case_id)["status"],
            "waiting_user",
        )

    def test_anna_no_exact_public_pdf_mcp_pdf_no_text_defers(self):
        result = self._run_public_pdf_normalization_chain()
        self.assertEqual(result["status"], "m4_12b1_manual_paper_fulltext")
        self.assertIsNotNone(
            current_selection(
                self.base.database, self.base.case_id,
                runner.M412B1_MANUAL_TASK_KEY,
            )
        )
        self.assertEqual(
            case_status(self.base.workspace_root, self.base.case_id)["status"],
            "waiting_user",
        )

    def test_extra_mcp_pdf_is_rejected_before_deferred_barrier(self):
        with self.assertRaises(runner.M2Error):
            self._run_public_pdf_normalization_chain("repeated")
        self.assertIsNone(
            current_selection(
                self.base.database, self.base.case_id,
                runner.M412B1_MANUAL_TASK_KEY,
            )
        )

    def test_out_of_order_pdf_chain_is_rejected_before_deferred_barrier(self):
        with self.assertRaises(runner.M2Error):
            self._run_public_pdf_normalization_chain("out_of_order")
        self.assertIsNone(
            current_selection(
                self.base.database, self.base.case_id,
                runner.M412B1_MANUAL_TASK_KEY,
            )
        )

    def test_missing_mcp_pdf_is_rejected_before_deferred_barrier(self):
        with self.assertRaises(runner.M2Error):
            self._run_public_pdf_normalization_chain("missing_mcp_pdf")
        self.assertIsNone(
            current_selection(
                self.base.database, self.base.case_id,
                runner.M412B1_MANUAL_TASK_KEY,
            )
        )

    def test_public_first_terminal_is_fixed_m2error_without_adapter_call(self):
        calls = self._run_pre_receipt_fatal("bad_order")
        self.assertEqual(calls, {"anna": 0, "public": 0})
        with runner.sqlite3.connect(self.base.database) as connection:
            error_class = connection.execute(
                "SELECT error_class FROM tool_calls "
                "WHERE case_id = ? AND task_key = ? AND tool_name = 'fetch_source' "
                "ORDER BY call_seq LIMIT 1",
                (
                    self.base.case_id,
                    "fetch_NPL:paper_round_003:paper-d",
                ),
            ).fetchone()[0]
        self.assertEqual(error_class, "source_phase_not_allowed")

    def test_prior_receipt_none_fatal_terminal_matrix_is_m2error(self):
        cases = ("missing_read", "bad_doc", "repeat")
        for index, mode in enumerate(cases):
            if index:
                self.tearDown()
                self.setUp()
            with self.subTest(mode=mode):
                calls = self._run_pre_receipt_fatal(mode)
                self.assertEqual(calls, {"anna": 0, "public": 0})

    def test_nonempty_input_known_identities_are_reused_on_resume(self):
        known_ids = ["known-seed"]
        known_dois = ["10.1000/known-seed"]
        self.base.compare_mode = "round2_gap"
        self.base._baseline()
        old = self._run_m411(known_ids, known_dois)
        self.assertEqual(old["status"], "m4_11_round_003_deferred")
        self._add_round3_doc()

        result = self._run_b1(
            known_paper_ids=known_ids, known_dois=known_dois,
        )
        self.assertEqual(result["status"], "m4_12b1_max_rounds")
        before = self.base._loop_counts()
        self.base.paper_rounds.clear()
        self.base.pscreen_rounds.clear()
        self.base.fetch_rounds.clear()
        self.base.compare_rounds.clear()
        resumed = self._run_b1(
            known_paper_ids=known_ids, known_dois=known_dois,
        )
        self.assertEqual(resumed["status"], "m4_12b1_max_rounds")
        self.assertEqual(before, self.base._loop_counts())
        self.assertEqual(self.base.paper_rounds, [])
        self.assertEqual(self.base.pscreen_rounds, [])
        self.assertEqual(self.base.fetch_rounds, [])
        self.assertEqual(self.base.compare_rounds, [])

    def test_strict_single_anna_no_exact_early_finish_fails_closed(self):
        self.base.compare_mode = "round2_gap"
        self.base._baseline()
        self.base._run(m4_11=True)
        deferred = self._add_round3_doc()
        original_fetch = self.base._fetch
        original_anna = self.base._anna

        def anna(request):
            if request["doi"] == deferred["doi"]:
                return {"status": "failed", "error_class": "anna_no_exact_match"}
            return original_anna(request)

        def fetch(context):
            if context["external_doc_id"] != deferred["paper_id"]:
                return original_fetch(context)
            context["read_file"](context["pscreen_path"])
            context["read_file"](context["input_packet_path"])
            context["fetch_source"]("anna", context["doc_id"])
            return context["finish_fetch"]("needs_input", "sources_exhausted")

        with self.assertRaises(runner.M2Error):
            self._run_b1(fetch=fetch, anna=anna)
        self.assertIsNone(
            current_selection(
                self.base.database, self.base.case_id,
                "paper-round:m4-12b1:paper_round_003",
            )
        )
        self.assertIsNone(
            current_selection(
                self.base.database, self.base.case_id,
                runner.M412B1_MANUAL_TASK_KEY,
            )
        )
        self.assertNotEqual(
            case_status(self.base.workspace_root, self.base.case_id)["status"],
            "waiting_user",
        )

    def test_two_manual_candidates_keep_stable_relevant_order(self):
        original_paper = self.base._paper
        original_pscreen = self.base._pscreen
        original_compare = self.base._compare
        self.base.manual_docs = {"paper-a", "paper-b"}
        self.base.round2_candidates = []

        def paper(context):
            value = original_paper(context)
            if context["paper_round_id"] == "paper_round_001":
                value["candidates"] = self.base.candidates[:3]
            return value

        def pscreen(context):
            value = original_pscreen(context)
            if context["paper_round_id"] == "paper_round_001":
                for item in value["high_relevance"]:
                    item["matched_feature_ids"] = [
                        "F2" if item["external_doc_id"] == "paper-b" else "F1"
                    ]
                for item in value["need_fulltext"]:
                    item["matched_feature_ids"] = [
                        "F2" if item["external_doc_id"] == "paper-b" else "F1"
                    ]
            return value

        def compare(context):
            value = original_compare(context)
            external = context["packet"]["external_doc_id"]
            feature_id = "F2" if external == "paper-b" else "F1"
            value["feature_comparisons"] = [
                item for item in value["feature_comparisons"]
                if item["feature_id"] == feature_id
            ]
            return value

        self.base._paper = paper
        self.base._pscreen = pscreen
        self.base._compare = compare
        self.base._baseline()
        self.base._run(m4_11=True)
        result = self._run_b1()
        self.assertEqual(result["status"], "m4_12b1_manual_paper_fulltext")
        barrier = current_selection(
            self.base.database, self.base.case_id, runner.M412B1_MANUAL_TASK_KEY
        )
        value = json.loads((self.base.workspace / barrier["artifact_path"]).read_text())
        self.assertEqual([item["external_doc_id"] for item in value["selected"]], ["paper-b"])
        self.assertEqual(value["candidate_order_sha256"], runner._m412a_order_hash(["paper-b"]))
        self.assertNotIn('"title"', json.dumps(value))

    def test_cli_exposes_the_deferred_manual_switch(self):
        args = cli.build_parser().parse_args(
            ["case", "run", self.base.case_id, "--m4-12b1"]
        )
        self.assertTrue(args.m4_12b1)

    def test_consolidated_barrier_tamper_fails_before_replay(self):
        self.base.manual_docs = {"paper-b"}
        self.base.compare_mode = "round2_gap"
        self.base._baseline()
        self.base._run(m4_11=True)
        self._run_b1()
        before = self.base._task_counts("fetch_NPL:paper_round_001:paper-b")
        self._tamper_selected(
            runner.M412B1_MANUAL_TASK_KEY,
            lambda value: value.update(candidate_order_sha256="0" * 64),
        )
        with self.assertRaises(runner.M2Error):
            self._run_b1()
        self.assertEqual(before, self.base._task_counts("fetch_NPL:paper_round_001:paper-b"))

    def test_consolidated_barrier_clear_history_fails_before_reselection(self):
        self.base.manual_docs = {"paper-b"}
        self.base.compare_mode = "round2_gap"
        self.base._baseline()
        self.base._run(m4_11=True)
        self._run_b1()
        clear_selection(
            self.base.database, self.base.case_id,
            runner.M412B1_MANUAL_TASK_KEY, actor="coordinator",
        )
        before = self.base._task_counts("fetch_NPL:paper_round_001:paper-b")
        with self.assertRaises(runner.M2Error):
            self._run_b1()
        with runner.sqlite3.connect(self.base.database) as connection:
            rows = connection.execute(
                "SELECT selection_seq, action FROM task_selections "
                "WHERE case_id = ? AND task_key = ? ORDER BY selection_seq",
                (self.base.case_id, runner.M412B1_MANUAL_TASK_KEY),
            ).fetchall()
        self.assertEqual(rows, [(1, "select"), (2, "clear")])
        self.assertEqual(before, self.base._task_counts("fetch_NPL:paper_round_001:paper-b"))

    def test_terminal_reason_cannot_override_real_gap_on_resume(self):
        self.base._baseline()
        self.base.compare_mode = "round2_gap"
        self.base._run(m4_11=True)
        deferred = {
            "paper_id": "paper-d", "doi": "10.1000/paper-d",
            "title": "Object classification paper-d", "year": 2025,
            "venue": "Example Journal", "authors": ["Author paper-d"],
            "abstract_slice": "Object data paper-d.",
        }
        self.base.candidates.append(deferred)
        self.base.round2_candidates = [deferred]
        original = runner._m412b1_persist_loop

        def crash(*args, **kwargs):
            snapshot = kwargs.get("snapshot")
            if snapshot is None:
                snapshot = args[4]
            if snapshot["phase"] == "terminal":
                raise SystemExit("crash before b1 terminal")
            return original(*args, **kwargs)

        with mock.patch.object(runner, "_m412b1_persist_loop", side_effect=crash):
            with self.assertRaises(SystemExit):
                self._run_b1()
        source = runner._m412b1_source(
            self.base.database, self.base.workspace, self.base.case_id, (), (),
        )
        round_three = runner._m411_round_state(
            self.base.database, self.base.workspace, self.base.case_id,
            "paper_round_003", known_paper_ids=source["known_ids"],
            known_dois=source["known_dois"],
            aggregate_namespace=runner.M412B1_NAMESPACE,
            defer_manual_barrier=True,
        )
        forged = runner._m412b1_loop_snapshot(
            self.base.case_id, source["feature_ids"],
            [*source["rounds"], round_three], source["source_pointer"],
            phase="terminal", status="closed",
            termination_reason="coverage_confirmed", next_state=None,
        )
        self.assertEqual(forged["gap_feature_ids"], ["F2"])
        route = runner._execution_routes("fixture", None)["coordinator"]
        runner._persist_m4_1_snapshot(
            self.base.database, self.base.workspace, self.base.case_id,
            route, forged, [],
        )
        self.base.paper_rounds.clear()
        self.base.pscreen_rounds.clear()
        self.base.fetch_rounds.clear()
        self.base.compare_rounds.clear()
        before = current_selection(
            self.base.database, self.base.case_id, runner.M412B1_TASK_KEY,
        )
        with self.assertRaises(runner.M2Error):
            self._run_b1()
        after = current_selection(
            self.base.database, self.base.case_id, runner.M412B1_TASK_KEY,
        )
        self.assertEqual(before["selection_seq"], after["selection_seq"])
        self.assertEqual(self.base.paper_rounds, [])
        self.assertEqual(self.base.pscreen_rounds, [])
        self.assertEqual(self.base.fetch_rounds, [])
        self.assertEqual(self.base.compare_rounds, [])

    def test_case_update_crash_resumes_without_barrier_or_fetch_replay(self):
        self.base.manual_docs = {"paper-b"}
        self.base.compare_mode = "round2_gap"
        self.base._baseline()
        self.base._run(m4_11=True)
        original_update = runner._update_case
        crashed = False

        def crash(database, case_id, status, phase):
            nonlocal crashed
            if phase == "manual_paper_pdf" and not crashed:
                crashed = True
                raise SystemExit("case update crash")
            return original_update(database, case_id, status, phase)

        with mock.patch.object(runner, "_update_case", side_effect=crash):
            with self.assertRaises(SystemExit):
                self._run_b1()
        before = self.base._task_counts("fetch_NPL:paper_round_001:paper-b")
        barrier = current_selection(
            self.base.database, self.base.case_id, runner.M412B1_MANUAL_TASK_KEY
        )
        result = self._run_b1()
        self.assertEqual(result["status"], "m4_12b1_manual_paper_fulltext")
        self.assertEqual(before, self.base._task_counts("fetch_NPL:paper_round_001:paper-b"))
        self.assertEqual(
            barrier["selection_seq"],
            current_selection(
                self.base.database, self.base.case_id, runner.M412B1_MANUAL_TASK_KEY
            )["selection_seq"],
        )


if __name__ == "__main__":
    unittest.main()
