import json
import contextlib
import io
import unittest
from pathlib import Path
from unittest import mock

from patent_review import runner
from patent_review.db import case_status, current_selection
from patent_review import cli
from tests import test_m3
from tests import test_m4_11
from tests import test_m4_12b1
from tests.test_m3 import NoopChatModel


class M51Test(unittest.TestCase):
    def setUp(self):
        self.base = test_m4_11.M411Test()
        self.base.setUp()

    def tearDown(self):
        self.base.tearDown()

    def test_judge_prompt_states_exact_submit_shape(self):
        prompt = runner._judge_prompt()
        for required in (
            '"claims"', '"needs_common_knowledge"', '"feature_conclusions"',
            '"document_ids"', '"evidence_refs"', "with no extra keys",
            "use its validation error to correct the object",
            "otherwise `not_novel` only if every Feature is `not_novel`",
        ):
            self.assertIn(required, prompt)

    def _complete_m4(self):
        self.base.compare_mode = "full"
        self.base._baseline()
        result = self.base._run(m4_11=True)
        self.assertEqual(result["status"], "m4_11_coverage_confirmed")

    def test_complete_single_compare_is_read_and_submitted(self):
        self._complete_m4()
        reads = []

        def judge(context):
            packet = json.loads(context["read_file"](context["packet_path"]))
            self.assertFalse(any(key.startswith("fulltext_") for key in packet["inputs"]))
            for path, _sha256 in packet["inputs"].values():
                context["read_file"](path)
                reads.append(path)
            compare = next(iter(packet["compares"]))
            context["submit_judge"]({
                "claims": [{
                    "claim_number": 1,
                    "novelty": "not_novel",
                    "inventive_step": "not_inventive",
                    "adopted_documents": [compare["document_id"]],
                    "combinations": [],
                    "reasoning": "The selected document discloses the feature.",
                    "feature_conclusions": [{
                        "feature_id": feature_id,
                        "novelty": "not_novel",
                        "inventive_step": "not_inventive",
                        "reasoning": "The selected document discloses the Feature.",
                        "evidence_refs": [{
                            "document_id": compare["document_id"],
                            "compare_task_key": compare["task_key"],
                            "fulltext_path": compare["fulltext"]["path"],
                        }],
                    } for feature_id in packet["feature_order"]],
                    "evidence_refs": [{
                        "document_id": compare["document_id"],
                        "compare_task_key": compare["task_key"],
                        "fulltext_path": compare["fulltext"]["path"],
                    }],
                }],
                "needs_common_knowledge": None,
            })

        result = runner.run_case(
            self.base.workspace_root,
            test_m3.CASE_ID,
            fetch_sources={},
            m5_1=True,
            judge_agent=judge,
        )

        self.assertEqual(result["status"], "m5_1_judge_selected")
        self.assertEqual(len(reads), 4)
        self.assertIsNotNone(
            current_selection(self.base.database, test_m3.CASE_ID, runner.M51_TASK_KEY)
        )

    def test_injected_packet_does_not_require_duplicate_tool_read(self):
        self._complete_m4()

        def judge(context):
            read_file = context["read_file"]
            return self._judge({
                **context,
                "read_file": lambda path: (
                    json.dumps(context["packet"])
                    if path == context["packet_path"]
                    else read_file(path)
                ),
            })

        result = runner.run_case(
            self.base.workspace_root, test_m3.CASE_ID, fetch_sources={},
            m5_1=True, judge_agent=judge,
        )
        self.assertEqual(result["status"], "m5_1_judge_selected")

    def _judge_request(self, calls):
        def judge(context):
            calls.append(1)
            packet = json.loads(context["read_file"](context["packet_path"]))
            for path, _sha256 in packet["inputs"].values():
                context["read_file"](path)
            return context["submit_judge"]({
                "claims": [],
                "needs_common_knowledge": {
                    "features": [{"feature_id": "F1", "request": "需要确认该特征的通常技术常识。"}],
                    "reasoning": "Compare evidence is insufficient for this feature.",
                },
            })

        return judge

    @staticmethod
    def _judge(context):
        packet = json.loads(context["read_file"](context["packet_path"]))
        for path, _sha256 in packet["inputs"].values():
            context["read_file"](path)
        compare = packet["compares"][0]
        return context["submit_judge"]({
            "claims": [{
                "claim_number": packet["claim_numbers"][0],
                "novelty": "not_novel",
                "inventive_step": "not_inventive",
                "adopted_documents": [compare["document_id"]],
                "combinations": [],
                "reasoning": "The selected document discloses the feature.",
                "feature_conclusions": [{
                    "feature_id": feature_id,
                    "novelty": "not_novel",
                    "inventive_step": "not_inventive",
                    "reasoning": "The selected document discloses the Feature.",
                    "evidence_refs": [{
                        "document_id": compare["document_id"],
                        "compare_task_key": compare["task_key"],
                        "fulltext_path": compare["fulltext"]["path"],
                    }],
                } for feature_id in packet["feature_order"]],
                "evidence_refs": [{
                    "document_id": compare["document_id"],
                    "compare_task_key": compare["task_key"],
                    "fulltext_path": compare["fulltext"]["path"],
                }],
            }],
            "needs_common_knowledge": None,
        })

    def test_needs_common_knowledge_is_deferred_without_selection(self):
        self._complete_m4()
        calls = []
        result = runner.run_case(
            self.base.workspace_root, test_m3.CASE_ID, fetch_sources={},
            m5_1=True, judge_agent=self._judge_request(calls),
        )
        self.assertEqual(result["status"], "deferred_common_knowledge")
        self.assertEqual(len(calls), 1)
        self.assertIsNotNone(
            current_selection(self.base.database, test_m3.CASE_ID, runner.M51_TASK_KEY)
        )

    def test_same_input_deferred_resume_reuses_without_judge(self):
        self._complete_m4()
        calls = []
        first = runner.run_case(
            self.base.workspace_root, test_m3.CASE_ID, fetch_sources={},
            m5_1=True, judge_agent=self._judge_request(calls),
        )
        second = runner.run_case(
            self.base.workspace_root, test_m3.CASE_ID, fetch_sources={},
            m5_1=True, judge_agent=lambda _context: calls.append("unexpected"),
            resume=True,
        )
        self.assertEqual(first["status"], "deferred_common_knowledge")
        self.assertEqual(second["status"], "deferred_common_knowledge")
        self.assertEqual(second["judge_calls"], 0)
        self.assertEqual(calls, [1])
        self.assertEqual(
            case_status(self.base.workspace_root, test_m3.CASE_ID)["status"],
            "waiting_user",
        )
        self.assertEqual(
            case_status(self.base.workspace_root, test_m3.CASE_ID)["phase"],
            "m5_1_common_knowledge",
        )

    def test_same_input_resume_reuses_selected_judge(self):
        self._complete_m4()
        calls = []
        first = runner.run_case(
            self.base.workspace_root, test_m3.CASE_ID, fetch_sources={},
            m5_1=True, judge_agent=self._judge,
        )
        second = runner.run_case(
            self.base.workspace_root, test_m3.CASE_ID, fetch_sources={},
            m5_1=True, judge_agent=lambda _context: calls.append("unexpected"),
            resume=True,
        )
        self.assertEqual(first["status"], "m5_1_judge_selected")
        self.assertEqual(second["status"], "m5_1_judge_reused")

    def test_m3_compare_without_m4_terminal_does_not_start_judge(self):
        m3 = test_m3.M3Test()
        m3.setUp()
        try:
            m3.run_m3()
            calls = []
            result = runner.run_case(
                m3.workspace_root, test_m3.CASE_ID, fetch_sources={},
                m5_1=True, judge_agent=lambda _context: calls.append(1),
            )
            self.assertEqual(result["status"], "waiting_m4_terminal")
            self.assertEqual(result["judge_calls"], 0)
            self.assertEqual(calls, [])
            self.assertIsNone(
                current_selection(m3.database, test_m3.CASE_ID, runner.M51_TASK_KEY)
            )
        finally:
            m3.tearDown()

    def test_semantically_inconsistent_claim_is_rejected_before_selection(self):
        self._complete_m4()

        def contradictory(context):
            packet = json.loads(context["read_file"](context["packet_path"]))
            for path, _sha256 in packet["inputs"].values():
                context["read_file"](path)
            compare = packet["compares"][0]
            evidence = {
                "document_id": compare["document_id"],
                "compare_task_key": compare["task_key"],
                "fulltext_path": compare["fulltext"]["path"],
            }
            return context["submit_judge"]({
                "claims": [{
                    "claim_number": packet["claim_numbers"][0],
                    "novelty": "not_novel",
                    "inventive_step": "not_inventive",
                    "adopted_documents": [compare["document_id"]],
                    "combinations": [],
                    "reasoning": "Contradictory claim-level novelty.",
                    "feature_conclusions": [{
                        "feature_id": feature_id,
                        "novelty": "novel" if index == 0 else "not_novel",
                        "inventive_step": "not_inventive",
                        "reasoning": "The first necessary feature is novel.",
                        "evidence_refs": [evidence],
                    } for index, feature_id in enumerate(packet["feature_order"])],
                    "evidence_refs": [evidence],
                }],
                "needs_common_knowledge": None,
            })

        with self.assertRaisesRegex(runner.M2Error, "Judge novelty conclusion is inconsistent"):
            runner.run_case(
                self.base.workspace_root, test_m3.CASE_ID, fetch_sources={},
                m5_1=True, judge_agent=contradictory,
            )
        self.assertIsNone(
            current_selection(self.base.database, test_m3.CASE_ID, runner.M51_TASK_KEY)
        )

    def test_fixture_judge_agent_attribute_error_is_controlled(self):
        self._complete_m4()

        for error_type in (AttributeError, KeyError, TypeError, ValueError):
            with self.subTest(error_type=error_type.__name__):
                def broken(_context, error_type=error_type):
                    raise error_type("fixture judge bug")

                with self.assertRaisesRegex(runner.M2Error, "judge_agent_failed"):
                    runner.run_case(
                        self.base.workspace_root, test_m3.CASE_ID, fetch_sources={},
                        m5_1=True, judge_agent=broken,
                    )
                self.assertIsNone(
                    current_selection(
                        self.base.database, test_m3.CASE_ID, runner.M51_TASK_KEY
                    )
                )

    def test_packet_external_document_is_rejected_before_selection(self):
        self._complete_m4()

        def outside_document(context):
            packet = json.loads(context["read_file"](context["packet_path"]))
            for path, _sha256 in packet["inputs"].values():
                context["read_file"](path)
            compare = packet["compares"][0]
            evidence = {
                "document_id": compare["document_id"],
                "compare_task_key": compare["task_key"],
                "fulltext_path": compare["fulltext"]["path"],
            }
            return context["submit_judge"]({
                "claims": [{
                    "claim_number": packet["claim_numbers"][0],
                    "novelty": "not_novel",
                    "inventive_step": "not_inventive",
                    "adopted_documents": ["OUTSIDE-D"],
                    "combinations": [{"document_id": "OUTSIDE-D"}],
                    "reasoning": "The selected document discloses the feature.",
                    "feature_conclusions": [{
                        "feature_id": feature_id,
                        "novelty": "not_novel",
                        "inventive_step": "not_inventive",
                        "reasoning": "The selected document discloses the Feature.",
                        "evidence_refs": [evidence],
                    } for feature_id in packet["feature_order"]],
                    "evidence_refs": [evidence],
                }],
                "needs_common_knowledge": None,
            })

        with self.assertRaisesRegex(runner.M2Error, "outside input packet"):
            runner.run_case(
                self.base.workspace_root, test_m3.CASE_ID, fetch_sources={},
                m5_1=True, judge_agent=outside_document,
            )
        self.assertIsNone(
            current_selection(self.base.database, test_m3.CASE_ID, runner.M51_TASK_KEY)
        )

    def test_invalid_combination_shapes_are_rejected(self):
        self._complete_m4()
        variants = (
            ("empty", lambda base: {}),
            ("missing_ids", lambda base: {
                "feature_ids": base["feature_ids"], "reasoning": base["reasoning"],
            }),
            ("empty_ids", lambda base: {**base, "document_ids": []}),
            ("outside_ids", lambda base: {**base, "document_ids": ["OUTSIDE-D"]}),
            ("duplicate_ids", lambda base: {
                **base, "document_ids": [base["document_ids"][0]] * 2,
            }),
            ("missing_reasoning", lambda base: {
                key: value for key, value in base.items() if key != "reasoning"
            }),
            ("unknown_key", lambda base: {**base, "extra": True}),
            ("wrong_type", lambda base: {**base, "document_ids": base["document_ids"][0]}),
        )

        for name, make_variant in variants:
            with self.subTest(name=name):
                def judge(context, make_variant=make_variant):
                    packet = json.loads(context["read_file"](context["packet_path"]))
                    for path, _sha256 in packet["inputs"].values():
                        context["read_file"](path)
                    compare = packet["compares"][0]
                    evidence = {
                        "document_id": compare["document_id"],
                        "compare_task_key": compare["task_key"],
                        "fulltext_path": compare["fulltext"]["path"],
                    }
                    base = {
                        "document_ids": [compare["document_id"]],
                        "feature_ids": list(packet["feature_order"]),
                        "reasoning": "The valid combination supports the conclusion.",
                    }
                    return context["submit_judge"]({
                        "claims": [{
                            "claim_number": packet["claim_numbers"][0],
                            "novelty": "not_novel",
                            "inventive_step": "inventive",
                            "adopted_documents": [compare["document_id"]],
                            "combinations": [make_variant(base)],
                            "reasoning": "The combination supports the claim conclusion.",
                            "feature_conclusions": [{
                                "feature_id": feature_id,
                                "novelty": "not_novel",
                                "inventive_step": "not_inventive",
                                "reasoning": "The feature is not inventive alone.",
                                "evidence_refs": [evidence],
                            } for feature_id in packet["feature_order"]],
                            "evidence_refs": [evidence],
                        }],
                        "needs_common_knowledge": None,
                    })

                with self.assertRaises(runner.M2Error):
                    runner.run_case(
                        self.base.workspace_root, test_m3.CASE_ID, fetch_sources={},
                        m5_1=True, judge_agent=judge,
                    )
                self.assertIsNone(
                    current_selection(
                        self.base.database, test_m3.CASE_ID, runner.M51_TASK_KEY
                    )
                )

    def test_valid_combination_supports_inventive_claim(self):
        self._complete_m4()

        def judge(context):
            packet = json.loads(context["read_file"](context["packet_path"]))
            for path, _sha256 in packet["inputs"].values():
                context["read_file"](path)
            compare = packet["compares"][0]
            evidence = {
                "document_id": compare["document_id"],
                "compare_task_key": compare["task_key"],
                "fulltext_path": compare["fulltext"]["path"],
            }
            document_ids = [item["document_id"] for item in packet["compares"]]
            return context["submit_judge"]({
                "claims": [{
                    "claim_number": packet["claim_numbers"][0],
                    "novelty": "not_novel",
                    "inventive_step": "inventive",
                    "adopted_documents": document_ids,
                    "combinations": [{
                        "document_ids": document_ids,
                        "feature_ids": list(packet["feature_order"]),
                        "reasoning": "The bound combination supports the claim conclusion.",
                    }],
                    "reasoning": "The valid combination supports the claim conclusion.",
                    "feature_conclusions": [{
                        "feature_id": feature_id,
                        "novelty": "not_novel",
                        "inventive_step": "not_inventive",
                        "reasoning": "The feature is not inventive alone.",
                        "evidence_refs": [evidence],
                    } for feature_id in packet["feature_order"]],
                    "evidence_refs": [evidence],
                }],
                "needs_common_knowledge": None,
            })

        result = runner.run_case(
            self.base.workspace_root, test_m3.CASE_ID, fetch_sources={},
            m5_1=True, judge_agent=judge,
        )
        self.assertEqual(result["status"], "m5_1_judge_selected")

    def test_cli_fixture_smoke_uses_offline_judge(self):
        self._complete_m4()
        fixture = self.base.workspace_root.parent / "m5-1-fixture.json"
        fixture.write_text(json.dumps({"m5_1": {}}), encoding="utf-8")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cli.main([
                "case", "run", test_m3.CASE_ID, "--m5-1",
                "--fixture", str(fixture),
                "--workspace-root", str(self.base.workspace_root),
            ])
        self.assertEqual(code, 0)
        self.assertIn("m5_1_judge_selected", output.getvalue())

    def test_formal_judge_assembly_is_minimal_and_capacity_one(self):
        captured = []

        def create_graph(**kwargs):
            captured.append(kwargs)
            return lambda _payload, _config=None: {"messages": []}

        with mock.patch("langchain.agents.create_agent", side_effect=create_graph):
            runner.create_langchain_judge_agent(
                NoopChatModel(), Path("/tmp"), "judge prompt"
            )
        self.assertEqual(len(captured), 1)
        request = captured[0]
        self.assertEqual(
            [getattr(tool, "name", getattr(tool, "__name__", None)) for tool in request["tools"]],
            ["read_file", "submit_judge"],
        )
        self.assertNotIn("response_format", request)
        self.assertEqual(runner._m3_capacities()["judge"]._value, 1)

    def test_formal_judge_accepts_successful_submit_marker(self):
        class Graph:
            def __init__(self, tools):
                self.submit = tools[1]

            def invoke(self, _payload, _config=None):
                self.submit({"invalid": True})
                self.submit({})
                return {"messages": []}

        with mock.patch(
            "langchain.agents.create_agent",
            side_effect=lambda **kwargs: Graph(kwargs["tools"]),
        ):
            agent = runner.create_langchain_judge_agent(
                NoopChatModel(), Path("/tmp"), "judge prompt",
            )
        submitted = []
        def submit(value):
            submitted.append(value)
            return (
                {"status": "rejected", "error": "Judge result schema is invalid"}
                if len(submitted) == 1 else {"status": "submitted"}
            )

        result = agent({
            "case_id": test_m3.CASE_ID,
            "packet_path": "input_packet.json",
            "packet_sha256": "0" * 64,
            "packet": {},
            "read_file": lambda _path: "",
            "submit_judge": submit,
        })
        self.assertTrue(result)
        self.assertEqual(submitted, [{"invalid": True}, {}])


class M51IncompleteTest(unittest.TestCase):
    def setUp(self):
        self.base = test_m4_12b1.M412b1Test()
        self.base.setUp()

    def tearDown(self):
        self.base.tearDown()

    def test_completed_paper_search_without_candidates_runs_judge(self):
        runner.run_case(
            self.base.base.workspace_root,
            self.base.base.case_id,
            fetch_sources={},
            m3_agents=test_m3.agents(comparisons=[
                {
                    "feature_id": feature_id,
                    "conclusion": "disclosed",
                    "evidence": f"Evidence for {feature_id}.",
                }
                for feature_id in ("F1", "F2")
            ]),
            epo_search=test_m3.M3Test.search_success,
            compare_fetch_source=test_m3.M3Test.fetch_success,
        )
        self.base.base.candidates = []
        self.base.base.round2_candidates = []
        self.base.base._baseline()
        self.assertEqual(
            self.base.base._run(m4_11=True)["status"],
            "m4_11_no_relevant_candidates",
        )
        calls = []

        def judge(context):
            calls.append(1)
            return M51Test._judge(context)

        result = runner.run_case(
            self.base.base.workspace_root,
            self.base.base.case_id,
            fetch_sources={},
            m5_1=True,
            judge_agent=judge,
        )
        self.assertEqual(result["status"], "m5_1_judge_selected")
        self.assertEqual(calls, [1])

    def test_manual_barrier_returns_waiting_without_judge_call(self):
        self.base.base.manual_docs = {"paper-b"}
        self.base.base.compare_mode = "round2_gap"
        self.base.base._baseline()
        self.base.base._run(m4_11=True)
        self.base._run_b1()
        self.assertIsNotNone(
            current_selection(
                self.base.base.database,
                self.base.base.case_id,
                runner.M412B1_MANUAL_TASK_KEY,
            )
        )
        calls = []
        result = runner.run_case(
            self.base.base.workspace_root,
            self.base.base.case_id,
            fetch_sources={},
            m5_1=True,
            judge_agent=lambda _context: calls.append(1),
        )
        self.assertEqual(result["status"], "waiting_incomplete")
        self.assertEqual(result["waiting_input_type"], "manual_paper_pdf")
        self.assertEqual(calls, [])

    def test_user_declined_manual_exhausted_runs_judge(self):
        self.base.base.manual_docs = {"paper-b"}
        self.base.base.compare_mode = "round2_gap"
        self.base.base._baseline()
        self.base.base._run(m4_11=True)
        self.base._run_b1()
        barrier = current_selection(
            self.base.base.database, self.base.base.case_id,
            runner.M412B1_MANUAL_TASK_KEY,
        )
        self.assertIsNotNone(barrier)
        runner.decline_manual_fulltext(
            self.base.base.workspace_root,
            self.base.base.case_id,
            "paper-b",
            "user_declined",
            barrier_path=barrier["artifact_path"],
            barrier_sha256=barrier["artifact_sha256"],
        )
        calls = []
        def judge(context):
            calls.append(1)
            return M51Test._judge(context)

        result = runner.run_case(
            self.base.base.workspace_root,
            self.base.base.case_id,
            fetch_sources={},
            m5_1=True,
            judge_agent=judge,
        )
        self.assertEqual(result["status"], "m5_1_judge_selected")
        self.assertEqual(calls, [1])


class M51M4Test(unittest.TestCase):
    def setUp(self):
        self.base = test_m4_11.M411Test()
        self.base.setUp()

    def tearDown(self):
        self.base.tearDown()

    def test_complete_m4_terminal_orders_multiple_compare_inputs(self):
        self.base.compare_mode = "full"
        self.base._baseline()
        terminal = self.base._run(m4_11=True)
        self.assertEqual(terminal["status"], "m4_11_coverage_confirmed")
        calls = []

        def judge(context):
            calls.append(1)
            packet = json.loads(context["read_file"](context["packet_path"]))
            for path, _sha256 in packet["inputs"].values():
                context["read_file"](path)
            self.assertEqual(
                [item["document_id"] for item in packet["compares"]],
                sorted(item["document_id"] for item in packet["compares"]),
            )
            compare = packet["compares"][0]
            return context["submit_judge"]({
                "claims": [{
                    "claim_number": 1,
                    "novelty": "uncertain",
                    "inventive_step": "uncertain",
                    "adopted_documents": [compare["document_id"]],
                    "combinations": [],
                    "reasoning": "The packet contains the selected Compare evidence.",
                    "feature_conclusions": [{
                        "feature_id": feature_id,
                        "novelty": "uncertain",
                        "inventive_step": "uncertain",
                        "reasoning": "Requires the complete cited record.",
                        "evidence_refs": [{
                            "document_id": compare["document_id"],
                            "compare_task_key": compare["task_key"],
                            "fulltext_path": compare["fulltext"]["path"],
                        }],
                    } for feature_id in packet["feature_order"]],
                    "evidence_refs": [{
                        "document_id": compare["document_id"],
                        "compare_task_key": compare["task_key"],
                        "fulltext_path": compare["fulltext"]["path"],
                    }],
                }],
                "needs_common_knowledge": None,
            })

        result = runner.run_case(
            self.base.workspace_root, self.base.case_id, fetch_sources={},
            m5_1=True, judge_agent=judge,
        )
        self.assertEqual(result["status"], "m5_1_judge_selected")
        self.assertEqual(calls, [1])


if __name__ == "__main__":
    unittest.main()
