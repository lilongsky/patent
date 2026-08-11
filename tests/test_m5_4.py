import asyncio
import sqlite3
import unittest
from pathlib import Path

from patent_review import runner
from patent_review.graph import read_checkpoint_state
from patent_review.db import case_status
from tests import test_m2


class M54Test(test_m2.M2Test):
    def _sources(self, calls):
        def failed(name):
            def invoke(_context):
                calls.append(name)
                return {"status": "failed"}

            return invoke

        return {
            name: failed(name)
            for name in ("google_patents_pdf", "google_patents_html", "public_official_pdf")
        }

    @staticmethod
    def _coordinator(events, message="请上传目标 PDF"):
        def invoke(context):
            events.append(context.get("user_input"))
            return {
                "status": "waiting",
                "waiting_input_type": context["waiting_input_type"],
                "task_id": context["task_id"],
                "doc_id": None,
                "node_position": "waiting",
                "message": message,
            }

        return invoke

    def test_wait_is_technical_only_and_answer_is_one_turn(self):
        self.create_confirmed_case()
        calls, events = [], []
        first = runner.run_case(
            self.workspace_root,
            test_m2.CASE_ID,
            fetch_sources=self._sources(calls),
            coordinator_agent=self._coordinator(events, "SENSITIVE-NOT-STORED"),
            m5_4=True,
        )
        self.assertEqual(first["status"], "waiting")
        self.assertEqual(first["waiting_input_type"], "user_pdf")
        self.assertEqual(events, [None])

        database = self.workspace_root / test_m2.CASE_ID / "workflow.sqlite"
        state = asyncio.run(read_checkpoint_state(database, test_m2.CASE_ID))
        self.assertEqual(state["waiting_input_type"], "user_pdf")
        self.assertNotIn(b"SENSITIVE-NOT-STORED", database.read_bytes())
        with sqlite3.connect(database) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM artifacts WHERE task_key = 'coordinator'"
                ).fetchone()[0],
                0,
            )
            self.assertFalse(
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name IN "
                    "('interaction', 'question', 'answer')"
                ).fetchone()
            )

        second = runner.run_case(
            self.workspace_root,
            test_m2.CASE_ID,
            fetch_sources=self._sources(calls),
            coordinator_agent=self._coordinator(events),
            m5_4=True,
            resume=True,
            user_input="用户原样回答，不应写入状态",
        )
        self.assertEqual(second["status"], "waiting")
        self.assertEqual(events, [None, "用户原样回答，不应写入状态"])
        self.assertEqual(
            calls,
            ["google_patents_pdf", "google_patents_html", "public_official_pdf"],
        )
        self.assertEqual(case_status(self.workspace_root, test_m2.CASE_ID)["status"], "waiting_user")

    def test_invalid_coordinator_output_preserves_wait(self):
        self.create_confirmed_case()
        calls = []

        def invalid(_context):
            return {
                "status": "waiting",
                "waiting_input_type": "unknown_wait",
                "task_id": "target-fetch",
                "doc_id": None,
                "node_position": "waiting",
                "message": "bad",
            }

        with self.assertRaisesRegex(runner.M2Error, "coordinator_output_waiting_type_mismatch|unknown"):
            runner.run_case(
                self.workspace_root,
                test_m2.CASE_ID,
                fetch_sources=self._sources(calls),
                coordinator_agent=invalid,
                m5_4=True,
            )
        database = self.workspace_root / test_m2.CASE_ID / "workflow.sqlite"
        state = asyncio.run(read_checkpoint_state(database, test_m2.CASE_ID))
        self.assertEqual(state["waiting_input_type"], "user_pdf")
        self.assertEqual(case_status(self.workspace_root, test_m2.CASE_ID)["status"], "waiting_user")

    def test_coordinator_route_contract_fails_before_calls(self):
        routes = runner._execution_routes("fixture", None)
        self.assertIs(runner._coordinator_route(routes), routes["coordinator"])
        bad = dict(routes["coordinator"])
        bad["candidates"] = [dict(candidate) for candidate in bad["candidates"]]
        bad["candidates"][-1]["reasoning_effort_requested"] = "low"
        bad_routes = {**routes, "coordinator": bad}
        self.create_confirmed_case()
        calls, coordinator_calls = [], []

        def source(_context):
            calls.append(1)
            return {"status": "failed"}

        with self.assertRaisesRegex(runner.M2Error, "M5.4 route contract mismatch"):
            runner.run_case(
                self.workspace_root,
                test_m2.CASE_ID,
                fetch_sources={"google_patents_pdf": source},
                coordinator_agent=lambda _context: coordinator_calls.append(1),
                m5_4=True,
                execution_profile="formal",
                routes=bad_routes,
            )
        self.assertEqual(calls, [])
        self.assertEqual(coordinator_calls, [])
        database = self.workspace_root / test_m2.CASE_ID / "workflow.sqlite"
        with sqlite3.connect(database) as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key = 'coordinator'"
            ).fetchone()[0], 0)
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM model_calls WHERE task_key = 'coordinator'"
            ).fetchone()[0], 0)

    def test_satisfied_pdf_resume_does_not_recall_coordinator_or_fetch(self):
        self.create_confirmed_case()
        calls, events = [], []
        coordinator = self._coordinator(events)
        runner.run_case(
            self.workspace_root,
            test_m2.CASE_ID,
            fetch_sources=self._sources(calls),
            coordinator_agent=coordinator,
            m5_4=True,
        )
        pdf = Path(self.temporary.name) / "target.pdf"
        pdf.write_bytes(b"%PDF-1.4\nfixture")
        processed = {
            "status": "confirmed",
            "method": "fixture_ocr",
            "publication_number": test_m2.CASE_ID,
            "application_number": test_m2.APPLICATION_ID,
            "extracted_text": test_m2.FULLTEXT,
            "fulltext": test_m2.FULLTEXT,
        }
        runner.provide_pdf(
            self.workspace_root,
            test_m2.CASE_ID,
            pdf,
            lambda _path: processed,
        )
        before = len(events)
        resumed = runner.run_case(
            self.workspace_root,
            test_m2.CASE_ID,
            fetch_sources=self._sources(calls),
            coordinator_agent=coordinator,
            m5_4=True,
            resume=True,
        )
        self.assertEqual(resumed["status"], "blocked_task_info_builder")
        self.assertEqual(len(events), before)
        with sqlite3.connect(self.workspace_root / test_m2.CASE_ID / "workflow.sqlite") as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM attempts WHERE task_key = 'target-fetch'"
                ).fetchone()[0],
                2,
            )


if __name__ == "__main__":
    unittest.main()
