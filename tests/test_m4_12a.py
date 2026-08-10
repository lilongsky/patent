import json
import unittest
from unittest import mock

from patent_review import cli, runner
from patent_review.db import case_status, current_selection
from tests import test_m4_11


class M412aTest(unittest.TestCase):
    def setUp(self):
        self.base = test_m4_11.M411Test()
        self.base.setUp()

    def tearDown(self):
        self.base.tearDown()

    def _run_12a(self, compare=None):
        return runner.run_case(
            self.base.workspace_root,
            self.base.case_id,
            fetch_sources={},
            paper_agent=self.base._paper,
            pscreen_agent=self.base._pscreen,
            paper_tools=self.base._paper_tools(),
            m46_fetch_agent=self.base._fetch,
            m46_compare_agent=compare or self.base._compare,
            anna_tools={"fetch_source": self.base._anna},
            public_doi_tools={"fetch_source": self.base._public},
            pdf_tools={"mcp_pdf": self.base._pdf},
            m4_12a=True,
        )

    def _old_terminal(self):
        self.base._baseline()
        self.base.compare_mode = "round2_gap"
        return self.base._run(m4_11=True)

    def _add_round3_docs(self, *ids):
        candidates = []
        for paper_id in ids:
            candidate = {
                "paper_id": paper_id,
                "doi": f"10.1000/{paper_id}",
                "title": f"Object classification {paper_id}",
                "year": 2025,
                "venue": "Example Journal",
                "authors": [f"Author {paper_id}"],
                "abstract_slice": f"Object data {paper_id}.",
            }
            self.base.candidates.append(candidate)
            candidates.append(candidate)
        self.base.round2_candidates = candidates

    def _round3_compare(self, *, fill):
        original = self.base._compare

        def compare(context):
            self.base.compare_mode = "full" if fill else "round2_gap"
            return original(context)

        return compare

    def _prepare_round3_before_barrier(self, *, fill):
        self._old_terminal()
        self._add_round3_docs("paper-d")
        original = runner._m412a_persist_loop

        def crash(*args, **kwargs):
            snapshot = kwargs.get("snapshot", args[4])
            if snapshot["phase"] == "terminal":
                raise SystemExit("crash before M4.12a barrier")
            return original(*args, **kwargs)

        with mock.patch.object(runner, "_m412a_persist_loop", side_effect=crash):
            with self.assertRaises(SystemExit):
                self._run_12a(compare=self._round3_compare(fill=fill))
        old = runner._m412a_validate_old_m411(
            self.base.database, self.base.workspace, self.base.case_id, (), (),
        )
        round_three = runner._m411_round_state(
            self.base.database, self.base.workspace, self.base.case_id,
            "paper_round_003",
        )
        return old, [*old["rounds"], round_three]

    def _append_m412a_snapshot(self, value):
        route = runner._execution_routes("fixture", None)["coordinator"]
        attempt_id, attempt_dir = runner._start_attempt(
            self.base.database, self.base.workspace, self.base.case_id,
            runner.M412A_TASK_KEY, "coordinator", route,
        )
        artifact = runner._register_json(
            self.base.database, self.base.workspace, self.base.case_id,
            runner.M412A_TASK_KEY, attempt_id, attempt_dir,
            "result.json", "barrier_snapshot", value,
        )
        runner.terminate_attempt(
            self.base.database, self.base.case_id, runner.M412A_TASK_KEY,
            attempt_id, "completed",
        )
        return runner.select_attempt(
            self.base.database, self.base.workspace, self.base.case_id,
            runner.M412A_TASK_KEY, attempt_id, artifact["relative_path"],
            artifact["sha256"], actor="coordinator", expected_role="coordinator",
            required_task_keys=["paper-round:m4-10:paper_round_003"],
        )

    def _assert_hash_valid_barrier_attack(self, *, fill, phase, status, reason, next_state,
                                          mutate=None):
        old, rounds = self._prepare_round3_before_barrier(fill=fill)
        forged = runner._m412a_loop_snapshot(
            self.base.case_id, old["feature_ids"], rounds, old["pointer"],
            phase=phase, status=status, termination_reason=reason,
            next_state=next_state,
        )
        if mutate is not None:
            mutate(forged)
        self._append_m412a_snapshot(forged)
        before = self.base._loop_counts()
        self.base.paper_rounds.clear()
        self.base.pscreen_rounds.clear()
        self.base.fetch_rounds.clear()
        self.base.compare_rounds.clear()
        with self.assertRaisesRegex(runner.M2Error, "M4.12a terminal"):
            self._run_12a(compare=self._round3_compare(fill=fill))
        self.assertEqual(before, self.base._loop_counts())
        self.assertEqual(self.base.paper_rounds, [])
        self.assertEqual(self.base.pscreen_rounds, [])
        self.assertEqual(self.base.fetch_rounds, [])
        self.assertEqual(self.base.compare_rounds, [])

    def test_round3_uses_an_independent_barrier_after_m411(self):
        self.base.compare_mode = "round2_gap"
        self.base._baseline()
        self.base._run(m4_11=True)
        result = self._run_12a()
        self.assertEqual(
            result["paper_loop"]["task_key"], "barrier:paper-loop:m4-12a"
        )
        self.assertEqual(result["termination_reason"], "max_rounds")

    def test_m412a_requires_existing_m411_terminal_without_mutation(self):
        self.base._baseline()
        self.base.paper_rounds.clear()
        with self.assertRaisesRegex(runner.M2Error, "selected M4.11 terminal"):
            self._run_12a()
        self.assertIsNone(
            current_selection(self.base.database, self.base.case_id, "barrier:paper-loop")
        )
        self.assertEqual(self.base.paper_rounds, [])

    def test_round3_disclosed_feature_closes_coverage_without_old_history_growth(self):
        self._old_terminal()
        old_history = self.base._loop_rows()
        self._add_round3_docs("paper-d")
        result = self._run_12a(compare=self._round3_compare(fill=True))
        self.assertEqual(result["status"], "m4_12a_coverage_confirmed")
        self.assertEqual(result["termination_reason"], "coverage_confirmed")
        self.assertEqual(result["coverage_status"], "complete")
        self.assertEqual(result["gap_feature_ids"], [])
        self.assertEqual(result["round_count"], 3)
        self.assertEqual(old_history, self.base._loop_rows())
        self.assertEqual(
            current_selection(self.base.database, self.base.case_id,
                              runner.M412A_TASK_KEY)["selection_seq"], 2,
        )
        encoded = json.dumps(result["paper_loop"], ensure_ascii=False)
        for forbidden in ('"doi"', '"title"', '"authors"', '"query"', '10.1000/'):
            self.assertNotIn(forbidden, encoded)

    def test_round3_gap_uses_max_rounds_and_resume_replays_nothing(self):
        self._old_terminal()
        self._add_round3_docs("paper-d")
        result = self._run_12a(compare=self._round3_compare(fill=False))
        self.assertEqual(result["termination_reason"], "max_rounds")
        self.assertEqual(result["coverage_status"], "incomplete")
        self.assertEqual(result["next_state"], "manual_scheduling_deferred_m4_12b")
        self.assertEqual(case_status(self.base.workspace_root, self.base.case_id)["status"], "active")
        before = self.base._loop_counts()
        self.base.paper_rounds.clear()
        self.base.pscreen_rounds.clear()
        self.base.fetch_rounds.clear()
        self.base.compare_rounds.clear()
        resumed = self._run_12a(compare=self._round3_compare(fill=False))
        self.assertEqual(resumed["termination_reason"], "max_rounds")
        self.assertEqual(before, self.base._loop_counts())
        self.assertEqual(self.base.paper_rounds, [])
        self.assertEqual(self.base.pscreen_rounds, [])
        self.assertEqual(self.base.fetch_rounds, [])
        self.assertEqual(self.base.compare_rounds, [])

    def test_resume_after_m412a_barrier_before_case_update_repairs_case_only(self):
        self._old_terminal()
        self._add_round3_docs("paper-d")
        original = runner._update_case

        def crash(database, case_id, status, phase):
            if phase == "m4_12a_coverage_confirmed":
                raise SystemExit("crash before case update")
            return original(database, case_id, status, phase)

        with mock.patch.object(runner, "_update_case", side_effect=crash):
            with self.assertRaises(SystemExit):
                self._run_12a(compare=self._round3_compare(fill=True))
        self.assertEqual(
            runner._m412a_loop_selection_history(
                self.base.database, self.base.workspace, self.base.case_id
            )["value"]["phase"], "terminal",
        )
        self.base.paper_rounds.clear()
        self.base.pscreen_rounds.clear()
        self.base.fetch_rounds.clear()
        self.base.compare_rounds.clear()
        result = self._run_12a(compare=self._round3_compare(fill=True))
        self.assertEqual(result["termination_reason"], "coverage_confirmed")
        self.assertEqual(self.base.paper_rounds, [])
        self.assertEqual(self.base.pscreen_rounds, [])
        self.assertEqual(self.base.fetch_rounds, [])
        self.assertEqual(self.base.compare_rounds, [])
        case = case_status(self.base.workspace_root, self.base.case_id)
        self.assertEqual((case["status"], case["phase"]),
                         ("active", "m4_12a_coverage_confirmed"))

    def _assert_round3_document_count(self, count):
        self._old_terminal()
        self._add_round3_docs(*(f"paper-{letter}" for letter in "def"[:count]))
        result = self._run_12a(compare=self._round3_compare(fill=True))
        self.assertEqual(result["termination_reason"], "coverage_confirmed")
        self.assertCountEqual(
            [doc for round_id, doc in self.base.compare_rounds if round_id == "paper_round_003"],
            [f"paper-{letter}" for letter in "def"[:count]],
        )

    def test_round3_two_documents_fan_out_and_close(self):
        self._assert_round3_document_count(2)

    def test_round3_three_documents_fan_out_and_close(self):
        self._assert_round3_document_count(3)

    def test_round3_manual_waiting_stays_open_and_does_not_compare(self):
        self._old_terminal()
        self._add_round3_docs("paper-d")
        self.base.manual_docs = {"paper-d"}
        result = self._run_12a(compare=self._round3_compare(fill=True))
        self.assertEqual(result["status"], "m4_12a_manual_scheduling_deferred")
        self.assertEqual(result["paper_loop"]["phase"], "waiting")
        self.assertEqual(result["paper_loop"]["status"], "open")
        self.assertEqual(result["next_state"], "manual_scheduling_deferred_m4_12b")
        self.assertEqual(case_status(self.base.workspace_root, self.base.case_id)["status"], "waiting_user")
        self.assertEqual([item for item in self.base.compare_rounds if item[0] == "paper_round_003"], [])

    def test_round1_or_round2_manual_waiting_never_enters_round3(self):
        self.base.manual_docs = {"paper-c"}
        self.base._baseline()
        self.base.compare_mode = "round2_gap"
        old = self.base._run(m4_11=True)
        self.assertEqual(old["status"], "m4_11_manual_scheduling_deferred")
        self.base.paper_rounds.clear()
        result = self._run_12a()
        self.assertEqual(result["status"], "m4_12a_manual_scheduling_deferred")
        self.assertEqual(result["next_state"], "manual_scheduling_deferred_m4_12b")
        self.assertNotIn("paper_round_003", self.base.paper_rounds)
        self.assertIsNone(current_selection(self.base.database, self.base.case_id, runner.M412A_TASK_KEY))

    def test_cross_round_alias_is_deduplicated_before_round3_fulltext(self):
        self._old_terminal()
        alias = {**self.base.candidates[0], "paper_id": "paper-d"}
        self.base.candidates.append(alias)
        self.base.round2_candidates = [alias]
        self.base.paper_rounds.clear()
        result = self._run_12a(compare=self._round3_compare(fill=True))
        self.assertEqual(result["termination_reason"], "max_rounds")
        self.assertEqual([item for item in self.base.compare_rounds if item[0] == "paper_round_003"], [])

    def test_hash_valid_coverage_terminal_with_real_gap_fails_before_resume(self):
        self._assert_hash_valid_barrier_attack(
            fill=False, phase="terminal", status="closed",
            reason="coverage_confirmed", next_state=None,
        )

    def test_hash_valid_terminal_is_rejected_before_persist_side_effects(self):
        old, rounds = self._prepare_round3_before_barrier(fill=False)
        forged = runner._m412a_loop_snapshot(
            self.base.case_id, old["feature_ids"], rounds, old["pointer"],
            phase="terminal", status="closed",
            termination_reason="coverage_confirmed", next_state=None,
        )
        before = self.base._loop_counts()
        route = runner._execution_routes("fixture", None)["coordinator"]
        with self.assertRaisesRegex(runner.M2Error, "M4.12a terminal"):
            runner._m412a_persist_loop(
                self.base.database, self.base.workspace, self.base.case_id,
                route, forged, ["paper-round:m4-10:paper_round_003"],
                validated_rounds=rounds,
            )
        self.assertEqual(before, self.base._loop_counts())

    def test_hash_valid_complete_round_cannot_be_max_rounds(self):
        self._assert_hash_valid_barrier_attack(
            fill=True, phase="terminal", status="closed",
            reason="max_rounds", next_state=runner.M412A_MANUAL_STATE,
        )

    def test_hash_valid_complete_round_cannot_be_manual_waiting(self):
        self._assert_hash_valid_barrier_attack(
            fill=True, phase="waiting", status="open",
            reason=runner.M412A_MANUAL_STATE, next_state=runner.M412A_MANUAL_STATE,
        )

    def test_hash_valid_coverage_barrier_requires_complementary_feature_sets(self):
        self._assert_hash_valid_barrier_attack(
            fill=False, phase="terminal", status="closed",
            reason="max_rounds", next_state=runner.M412A_MANUAL_STATE,
            mutate=lambda value: value.update(
                covered_feature_ids=["F1", "F2"], gap_feature_ids=["F2"],
            ),
        )

    def test_round3_barrier_tamper_fails_before_next_callback(self):
        self._old_terminal()
        self._add_round3_docs("paper-d")
        self._run_12a(compare=self._round3_compare(fill=False))
        selection = current_selection(self.base.database, self.base.case_id, runner.M412A_TASK_KEY)
        path = self.base.workspace / selection["artifact_path"]
        original_mode = path.stat().st_mode
        path.chmod(0o644)
        try:
            value = json.loads(path.read_text())
            value["gap_feature_ids"] = []
            path.write_text(json.dumps(value), encoding="utf-8")
        finally:
            path.chmod(original_mode)
        self.base.paper_rounds.clear()
        self.base.pscreen_rounds.clear()
        self.base.compare_rounds.clear()
        with self.assertRaises(runner.M2Error):
            self._run_12a(compare=self._round3_compare(fill=False))
        self.assertEqual(self.base.paper_rounds, [])
        self.assertEqual(self.base.pscreen_rounds, [])
        self.assertEqual(self.base.compare_rounds, [])

    def test_round3_compare_tamper_fails_before_resume_callbacks(self):
        self._old_terminal()
        self._add_round3_docs("paper-d")
        self._run_12a(compare=self._round3_compare(fill=False))
        aggregate = current_selection(
            self.base.database, self.base.case_id,
            "paper-round:m4-10:paper_round_003",
        )
        path = self.base.workspace / aggregate["artifact_path"]
        original_mode = path.stat().st_mode
        path.chmod(0o644)
        try:
            value = json.loads(path.read_text())
            value["documents"][0]["compare"]["artifact_sha256"] = "0" * 64
            path.write_text(json.dumps(value), encoding="utf-8")
        finally:
            path.chmod(original_mode)
        self.base.paper_rounds.clear()
        with self.assertRaises(runner.M2Error):
            self._run_12a(compare=self._round3_compare(fill=False))
        self.assertEqual(self.base.paper_rounds, [])

    def test_m412a_history_rejects_repeated_terminal_selection(self):
        self._old_terminal()
        self._add_round3_docs("paper-d")
        self._run_12a(compare=self._round3_compare(fill=False))
        selection = current_selection(self.base.database, self.base.case_id, runner.M412A_TASK_KEY)
        runner.select_attempt(
            self.base.database, self.base.workspace, self.base.case_id,
            runner.M412A_TASK_KEY, selection["attempt_id"],
            selection["artifact_path"], selection["artifact_sha256"],
            actor="coordinator", expected_role="coordinator",
        )
        self.base.paper_rounds.clear()
        with self.assertRaisesRegex(runner.M2Error, "selection history integrity failure"):
            self._run_12a(compare=self._round3_compare(fill=False))
        self.assertEqual(self.base.paper_rounds, [])

    def test_crash_windows_resume_without_replaying_completed_round3_work(self):
        self._old_terminal()
        self._add_round3_docs("paper-d")
        original_paper = runner._paper_stage

        def crash_before_paper(*args, **kwargs):
            if kwargs.get("paper_round_id") == "paper_round_003":
                raise SystemExit("crash before paper3")
            return original_paper(*args, **kwargs)

        with mock.patch.object(runner, "_paper_stage", side_effect=crash_before_paper):
            with self.assertRaises(SystemExit):
                self._run_12a(compare=self._round3_compare(fill=True))
        self.assertEqual(
            runner._m412a_loop_selection_history(
                self.base.database, self.base.workspace, self.base.case_id
            )["value"]["phase"], "adopted",
        )
        paper_before = self.base.paper_rounds[:]
        result = self._run_12a(compare=self._round3_compare(fill=True))
        self.assertEqual(result["termination_reason"], "coverage_confirmed")
        self.assertEqual(self.base.paper_rounds.count("paper_round_003"), 1)
        self.assertEqual(self.base.paper_rounds[:len(paper_before)], paper_before)

    def test_crash_after_pscreen3_resumes_without_paper_or_pscreen_replay(self):
        self._old_terminal()
        self._add_round3_docs("paper-d")
        original = runner._pscreen_stage

        def crash(*args, **kwargs):
            result = original(*args, **kwargs)
            if kwargs.get("paper_round_id") == "paper_round_003":
                raise SystemExit("crash after pscreen3")
            return result

        with mock.patch.object(runner, "_pscreen_stage", side_effect=crash):
            with self.assertRaises(SystemExit):
                self._run_12a(compare=self._round3_compare(fill=True))
        self.base.paper_rounds.clear()
        self.base.pscreen_rounds.clear()
        self.base.compare_rounds.clear()
        result = self._run_12a(compare=self._round3_compare(fill=True))
        self.assertEqual(result["termination_reason"], "coverage_confirmed")
        self.assertEqual(self.base.paper_rounds, [])
        self.assertEqual(self.base.pscreen_rounds, [])

    def test_crash_after_one_compare3_resumes_without_compare_replay(self):
        self._old_terminal()
        self._add_round3_docs("paper-d")
        original = runner._m45_compare_stage

        def crash(*args, **kwargs):
            result = original(*args, **kwargs)
            chain = args[8]
            if chain["paper_round_id"] == "paper_round_003":
                raise SystemExit("crash after compare3")
            return result

        with mock.patch.object(runner, "_m45_compare_stage", side_effect=crash):
            with self.assertRaises(SystemExit):
                self._run_12a(compare=self._round3_compare(fill=True))
        self.base.paper_rounds.clear()
        self.base.pscreen_rounds.clear()
        self.base.compare_rounds.clear()
        result = self._run_12a(compare=self._round3_compare(fill=True))
        self.assertEqual(result["termination_reason"], "coverage_confirmed")
        self.assertEqual(self.base.compare_rounds, [])

    def test_crash_after_aggregate3_resumes_without_agent_replay(self):
        self._old_terminal()
        self._add_round3_docs("paper-d")
        original = runner._run_m4_8

        def crash(*args, **kwargs):
            result = original(*args, **kwargs)
            if kwargs.get("paper_round_id") == "paper_round_003":
                raise SystemExit("crash after aggregate3")
            return result

        with mock.patch.object(runner, "_run_m4_8", side_effect=crash):
            with self.assertRaises(SystemExit):
                self._run_12a(compare=self._round3_compare(fill=True))
        self.base.paper_rounds.clear()
        self.base.pscreen_rounds.clear()
        self.base.compare_rounds.clear()
        result = self._run_12a(compare=self._round3_compare(fill=True))
        self.assertEqual(result["termination_reason"], "coverage_confirmed")
        self.assertEqual(self.base.paper_rounds, [])
        self.assertEqual(self.base.pscreen_rounds, [])
        self.assertEqual(self.base.compare_rounds, [])

    def test_cli_has_explicit_m412a_switch_and_requires_public_fallback(self):
        args = cli.build_parser().parse_args(["case", "run", self.base.case_id, "--m4-12a"])
        self.assertTrue(args.m4_12a)
        with self.assertRaises(runner.M2Error):
            runner.run_case(
                self.base.workspace_root, self.base.case_id, fetch_sources={},
                m4_12a=True,
            )


if __name__ == "__main__":
    unittest.main()
