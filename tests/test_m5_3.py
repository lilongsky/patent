import json
import sqlite3
import unittest
from pathlib import Path
from unittest import mock

from patent_review import runner
from patent_review.db import case_status, clear_selection, current_selection
from tests import test_m3, test_m4_1, test_m4_11, test_m5_1
from tests.test_m3 import NoopChatModel


REPORT = "# 专利审查报告\n\n" + "\n\n".join(
    f"{heading}\n\n报告内容。" for heading in runner.REPORT_REQUIRED_HEADINGS
)


class M53Test(unittest.TestCase):
    def setUp(self):
        self.base = test_m4_11.M411Test()
        self.base.setUp()
        self._prepare()

    def tearDown(self):
        self.base.tearDown()

    def _prepare(self):
        self.base.compare_mode = "full"
        self.base._baseline()
        self.assertEqual(self.base._run(m4_11=True)["status"], "m4_11_coverage_confirmed")
        result = runner.run_case(
            self.base.workspace_root, test_m3.CASE_ID, fetch_sources={},
            m5_1=True, judge_agent=test_m5_1.M51Test._judge,
        )
        self.assertEqual(result["status"], "m5_1_judge_selected")

    def _report(self, markdown=REPORT, calls=None):
        def report(context):
            if calls is not None:
                calls.append(1)
            packet = context["packet"]
            for path, _sha256 in packet["inputs"].values():
                context["read_file"](path)
            return context["submit_report"](markdown)

        return report

    def _run_report(self, agent, *, resume=False):
        return runner.run_case(
            self.base.workspace_root, test_m3.CASE_ID, fetch_sources={},
            m5_3=True, report_agent=agent, resume=resume,
        )

    def test_formal_report_contract_is_preflighted_and_bound_to_packet(self):
        routes, _runtime = test_m3.formal_routes()
        with sqlite3.connect(self.base.database) as connection:
            before = connection.execute(
                "SELECT count(*) FROM attempts WHERE case_id = ? AND task_key = ?",
                (test_m3.CASE_ID, runner.REPORT_TASK_KEY),
            ).fetchone()[0]
        with self.assertRaisesRegex(runner.M2Error, "source contract"):
            runner.run_case(
                self.base.workspace_root, test_m3.CASE_ID, fetch_sources={},
                m5_3=True, execution_profile="formal", routes=routes, runtime_candidates={},
            )
        with sqlite3.connect(self.base.database) as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM attempts WHERE case_id = ? AND task_key = ?",
                (test_m3.CASE_ID, runner.REPORT_TASK_KEY),
            ).fetchone()[0], before)

        captured = {}

        def build_packet(_database, _workspace, _case_id, contract_sha256=None):
            captured["packet_hash"] = contract_sha256
            return {
                "inputs": {}, "selection_bindings": {},
                "report_contract_sha256": contract_sha256,
            }, [], {}

        def capture_model(*args, **_kwargs):
            captured["prompt"] = args[10]
            captured["packet"] = args[11]["packet"]
            raise RuntimeError("stop before model")

        with mock.patch.object(runner, "_m51_gate", return_value=(True, None, "complete")), \
             mock.patch.object(runner, "_m53_selected_judge", return_value=({}, {}, {})), \
             mock.patch.object(runner, "_m53_build_packet", side_effect=build_packet), \
             mock.patch.object(runner, "current_selection", return_value=None), \
             mock.patch.object(runner, "_m53_recoverable_report", return_value=None), \
             mock.patch.object(runner, "_update_case"), \
             mock.patch.object(runner, "_report_route", return_value={}), \
             mock.patch.object(runner, "_m4_4_model", side_effect=capture_model):
            with self.assertRaisesRegex(RuntimeError, "stop before model"):
                runner._run_m5_3(
                    self.base.database, self.base.workspace, test_m3.CASE_ID,
                    "formal", {}, runner._m3_capacities(), None, {"report": []},
                    "a" * 64,
                )
        self.assertEqual(captured["prompt"], runner._report_prompt())
        self.assertEqual(captured["packet_hash"], "a" * 64)
        self.assertEqual(captured["packet"]["report_contract_sha256"], "a" * 64)

    def test_report_is_selected_as_root_immutable_markdown_and_same_input_reuses(self):
        first = self._run_report(self._report())
        self.assertEqual(first["status"], "m5_3_report_selected")
        self.assertEqual(first["report_path"], "report_attempt_001.md")
        report_path = self.base.workspace / first["report_path"]
        self.assertEqual(report_path.read_text(encoding="utf-8"), REPORT)
        selection = current_selection(self.base.database, test_m3.CASE_ID, runner.REPORT_TASK_KEY)
        self.assertEqual(selection["artifact_path"], first["report_path"])
        result, _ = runner._m53_read_report_result(
            self.base.database, self.base.workspace, test_m3.CASE_ID, selection,
        )
        self.assertEqual(result["report_path"], first["report_path"])
        self.assertFalse((self.base.workspace / "attempts" / "report" / selection["attempt_id"] / "report.md").exists())
        packet = json.loads(
            (self.base.workspace / result["packet_path"]).read_text(encoding="utf-8")
        )
        self.assertNotIn("report_contract_sha256", packet)
        self.assertTrue(packet["selected_judge"])
        self.assertTrue(packet["compares"])
        self.assertIn("retrieval_rounds", packet)
        self.assertIn("failed_fetches", packet)
        self.assertFalse(any(
            key.startswith(("fulltext_", "retrieval_"))
            for key in packet["inputs"]
        ))
        self.assertEqual(case_status(self.base.workspace_root, test_m3.CASE_ID)["status"], "completed")

        with sqlite3.connect(self.base.database) as connection:
            before_attempts = connection.execute(
                "SELECT count(*) FROM attempts WHERE case_id = ? AND task_key = ?",
                (test_m3.CASE_ID, runner.REPORT_TASK_KEY),
            ).fetchone()[0]
            before_selections = connection.execute(
                "SELECT count(*) FROM task_selections WHERE case_id = ? AND task_key = ?",
                (test_m3.CASE_ID, runner.REPORT_TASK_KEY),
            ).fetchone()[0]
        reused = self._run_report(lambda _context: self.fail("same input replayed Report"), resume=True)
        self.assertEqual(reused["status"], "m5_3_report_reused")
        self.assertEqual(reused["report_calls"], 0)
        with sqlite3.connect(self.base.database) as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM attempts WHERE case_id = ? AND task_key = ?",
                (test_m3.CASE_ID, runner.REPORT_TASK_KEY),
            ).fetchone()[0], before_attempts)
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM task_selections WHERE case_id = ? AND task_key = ?",
                (test_m3.CASE_ID, runner.REPORT_TASK_KEY),
            ).fetchone()[0], before_selections)

    def test_completed_report_attempt_recovers_without_model_replay(self):
        original = runner._m53_complete

        def crash(*_args, **_kwargs):
            raise RuntimeError("crash before Report selection")

        with mock.patch.object(runner, "_m53_complete", side_effect=crash):
            with self.assertRaisesRegex(RuntimeError, "crash before Report selection"):
                self._run_report(self._report())
        self.assertIsNone(current_selection(
            self.base.database, test_m3.CASE_ID, runner.REPORT_TASK_KEY
        ))
        with sqlite3.connect(self.base.database) as connection:
            self.assertEqual(connection.execute(
                "SELECT status FROM attempts WHERE case_id = ? AND task_key = ?",
                (test_m3.CASE_ID, runner.REPORT_TASK_KEY),
            ).fetchone(), ("completed",))

        calls = []
        with mock.patch.object(runner, "_m53_complete", side_effect=original):
            recovered = self._run_report(
                lambda _context: calls.append("unexpected"), resume=True
            )
        self.assertEqual(recovered["status"], "m5_3_report_recovered")
        self.assertEqual(recovered["report_calls"], 0)
        self.assertEqual(calls, [])
        self.assertEqual(case_status(self.base.workspace_root, test_m3.CASE_ID)["status"], "completed")

    def test_running_report_trio_is_finalized_before_resume_interrupt(self):
        with mock.patch.object(
            runner, "terminate_attempt", side_effect=SystemExit("crash before terminate")
        ):
            with self.assertRaisesRegex(SystemExit, "crash before terminate"):
                self._run_report(self._report())
        with sqlite3.connect(self.base.database) as connection:
            self.assertEqual(connection.execute(
                "SELECT status FROM attempts WHERE case_id = ? AND task_key = ?",
                (test_m3.CASE_ID, runner.REPORT_TASK_KEY),
            ).fetchone(), ("running",))

        recovered = self._run_report(
            lambda _context: self.fail("resume replayed Report"), resume=True
        )
        self.assertEqual(recovered["status"], "m5_3_report_recovered")
        self.assertEqual(recovered["report_calls"], 0)
        self.assertEqual(case_status(self.base.workspace_root, test_m3.CASE_ID)["status"], "completed")

    def test_changed_judge_packet_creates_new_report_and_keeps_old_file(self):
        first = self._run_report(self._report())
        old_path = self.base.workspace / first["report_path"]
        old_bytes = old_path.read_bytes()
        old_selection = current_selection(
            self.base.database, test_m3.CASE_ID, runner.REPORT_TASK_KEY
        )

        def changed_feature(context):
            value = test_m4_1.two_features(context)
            value["features"][0]["feature_text"] = "变更后的对象数据特征"
            return value

        clear_selection(self.base.database, test_m3.CASE_ID, "feature", actor="coordinator")
        runner.run_case(
            self.base.workspace_root, test_m3.CASE_ID, fetch_sources={},
            feature_only=True, feature_agent=changed_feature,
        )
        judged = runner.run_case(
            self.base.workspace_root, test_m3.CASE_ID, fetch_sources={},
            m5_1=True, judge_agent=test_m5_1.M51Test._judge,
        )
        self.assertEqual(judged["status"], "m5_1_judge_selected")
        calls = []
        second = self._run_report(self._report(calls=calls))
        self.assertEqual(second["status"], "m5_3_report_selected")
        self.assertEqual(second["report_path"], "report_attempt_002.md")
        self.assertEqual(calls, [1])
        self.assertEqual(old_path.read_bytes(), old_bytes)
        self.assertTrue((self.base.workspace / second["report_path"]).is_file())
        self.assertNotEqual(
            current_selection(self.base.database, test_m3.CASE_ID, runner.REPORT_TASK_KEY)["attempt_id"],
            old_selection["attempt_id"],
        )
        self.assertEqual(case_status(self.base.workspace_root, test_m3.CASE_ID)["status"], "completed")

    def test_invalid_report_content_is_controlled_and_never_selected(self):
        def read_all(context):
            packet = json.loads(context["read_file"](context["packet_path"]))
            for path, _sha256 in packet["inputs"].values():
                context["read_file"](path)

        cases = (
            ("nonstring", lambda context: context["submit_report"](123)),
            ("blank", lambda context: context["submit_report"](" \n\t")),
            ("nonmarkdown", lambda context: context["submit_report"]("plain text")),
            ("missing_section", lambda context: context["submit_report"](
                REPORT.replace("## 十二、最终结论\n\n报告内容。", "", 1)
            )),
            ("unread", lambda context: context["submit_report"](REPORT)),
            ("unsubmitted", lambda _context: None),
            ("duplicate_submit", lambda context: (
                read_all(context), context["submit_report"](REPORT), context["submit_report"](REPORT)
            )),
            ("attribute_error", lambda _context: (_ for _ in ()).throw(AttributeError("fixture bug"))),
        )
        for index, (name, callback) in enumerate(cases):
            if index:
                self.base.tearDown()
                self.base = test_m4_11.M411Test()
                self.base.setUp()
                self._prepare()

            def report(context, callback=callback):
                return callback(context)

            with self.subTest(name=name):
                with self.assertRaises(runner.M2Error):
                    self._run_report(report)
                self.assertIsNone(current_selection(
                    self.base.database, test_m3.CASE_ID, runner.REPORT_TASK_KEY
                ))
                self.assertNotEqual(
                    case_status(self.base.workspace_root, test_m3.CASE_ID)["status"],
                    "completed",
                )
                with sqlite3.connect(self.base.database) as connection:
                    self.assertEqual(connection.execute(
                        "SELECT status FROM attempts WHERE case_id = ? AND task_key = ?",
                        (test_m3.CASE_ID, runner.REPORT_TASK_KEY),
                    ).fetchone(), ("failed",))

    def test_formal_report_assembly_is_minimal_and_capacity_one(self):
        captured = []

        def create_graph(**kwargs):
            captured.append(kwargs)
            return lambda _payload, _config=None: {"messages": []}

        with mock.patch("langchain.agents.create_agent", side_effect=create_graph):
            runner.create_langchain_report_agent(
                NoopChatModel(), Path("/tmp"), "report prompt"
            )
        self.assertEqual(len(captured), 1)
        request = captured[0]
        self.assertEqual(
            [getattr(tool, "name", getattr(tool, "__name__", None)) for tool in request["tools"]],
            ["read_file", "submit_report"],
        )
        self.assertNotIn("response_format", request)
        self.assertEqual(runner._m3_capacities()["report"]._value, 1)

    def test_formal_report_accepts_repaired_submit_marker(self):
        class Graph:
            def __init__(self, tools):
                self.submit = tools[1]

            def invoke(self, _payload, _config=None):
                self.submit("invalid")
                self.submit(REPORT)
                return {"messages": []}

        with mock.patch(
            "langchain.agents.create_agent",
            side_effect=lambda **kwargs: Graph(kwargs["tools"]),
        ):
            agent = runner.create_langchain_report_agent(
                NoopChatModel(), Path("/tmp"), "report prompt",
            )
        submitted = []

        def submit(value):
            submitted.append(value)
            return (
                {"status": "rejected", "error": "missing required sections"}
                if len(submitted) == 1 else {"status": "submitted"}
            )

        result = agent({
            "case_id": test_m3.CASE_ID,
            "packet_path": "input_packet.json",
            "packet_sha256": "0" * 64,
            "packet": {},
            "read_file": lambda _path: "",
            "submit_report": submit,
        })
        self.assertTrue(result)
        self.assertEqual(submitted, ["invalid", REPORT])

    def test_formal_report_accepts_valid_final_markdown(self):
        class Message:
            content = [{"type": "text", "text": REPORT}]

        class Graph:
            def invoke(self, _payload, _config=None):
                return {"messages": [Message()]}

        with mock.patch(
            "langchain.agents.create_agent", return_value=Graph(),
        ):
            agent = runner.create_langchain_report_agent(
                NoopChatModel(), Path("/tmp"), "report prompt",
            )
        submitted = []
        result = agent({
            "case_id": test_m3.CASE_ID,
            "packet_path": "input_packet.json",
            "packet_sha256": "0" * 64,
            "packet": {},
            "read_file": lambda _path: "",
            "submit_report": lambda value: submitted.append(value) or {
                "status": "submitted",
            },
        })
        self.assertTrue(result)
        self.assertEqual(submitted, [REPORT])


if __name__ == "__main__":
    unittest.main()
