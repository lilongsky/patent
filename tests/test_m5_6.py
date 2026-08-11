import json
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from patent_review import cli, runner
from patent_review.db import terminate_attempt
from tests import test_m2


class M56Test(test_m2.M2Test):
    def _model_context(self, capture: bool):
        workspace = self.create_confirmed_case()
        database = workspace / "workflow.sqlite"
        route = runner._execution_routes("fixture", None)["coordinator"]
        attempt_id, attempt_dir = runner._start_attempt(
            database, workspace, test_m2.CASE_ID, "m5-6-model", "coordinator", route
        )
        return workspace, database, route, attempt_id, attempt_dir, {
            "case_id": test_m2.CASE_ID,
            "_database": database,
            "_case_workspace": workspace,
            "_attempt_id": attempt_id,
            "_attempt_dir": attempt_dir,
            "_route_snapshot": route,
            "_candidate": route["candidates"][0],
            "_candidate_position": 1,
            "_route_step": "primary",
            "_capture_model_io": capture,
        }

    def test_default_is_body_free_and_explicit_capture_is_redacted_and_bound(self):
        workspace, database, route, attempt_id, _attempt_dir, context = self._model_context(False)
        handler = runner._model_callbacks(context, "m5-6-model", "a" * 64)[0]
        handler.on_chat_model_start(
            {"name": "ChatOpenAI"},
            [{"role": "user", "content": "专利正文"}],
            run_id="default",
            invocation_params={
                "api_key": "private-api-key",
                "base_url": "https://user:password@provider.invalid/v1",
                "headers": {"Authorization": "Bearer private-token"},
            },
        )
        handler.on_llm_end(
            {"generations": [[{"text": "模型结果"}]]}, run_id="default"
        )
        terminate_attempt(database, test_m2.CASE_ID, "m5-6-model", attempt_id, "completed")
        self.assertEqual(list(workspace.rglob("model_io_capture_*.json")), [])

        attempt_id, attempt_dir = runner._start_attempt(
            database, workspace, test_m2.CASE_ID, "m5-6-model", "coordinator", route
        )
        context.update(
            _attempt_id=attempt_id,
            _attempt_dir=attempt_dir,
            _capture_model_io=True,
        )
        handler = runner._model_callbacks(context, "m5-6-model", "b" * 64)[0]
        handler.on_chat_model_start(
            {"name": "ChatOpenAI"},
            [{"role": "user", "content": "专利正文"}],
            run_id="captured",
            invocation_params={
                "api_key": "private-api-key",
                "base_url": "https://user:password@provider.invalid/v1",
                "headers": {"Authorization": "Bearer private-token"},
            },
        )
        handler.on_llm_end(
            {"generations": [[{"text": "模型结果"}]]}, run_id="captured"
        )
        terminate_attempt(database, test_m2.CASE_ID, "m5-6-model", attempt_id, "completed")

        captures = list(workspace.rglob("model_io_capture_*.json"))
        self.assertEqual([path.name for path in captures], ["model_io_capture_001.json"])
        raw = captures[0].read_text(encoding="utf-8")
        self.assertIn("专利正文", raw)
        for secret in ("private-api-key", "user:password@", "private-token"):
            self.assertNotIn(secret, raw)
        value = json.loads(raw)
        self.assertEqual(
            {
                value["case_id"], value["task_key"], value["attempt_id"],
                value["call_seq"], value["provider"], value["protocol"],
                value["model"], value["config_sha256"], value["prompt_sha256"],
            },
            {
                test_m2.CASE_ID, "m5-6-model", attempt_id, 1,
                route["primary_provider"], route["primary_protocol"],
                route["primary_model"], route["config_sha256"], "b" * 64,
            },
        )
        with sqlite3.connect(database) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT kind, relative_path FROM artifacts "
                    "WHERE task_key = 'm5-6-model' ORDER BY relative_path"
                ).fetchall(),
                [("model_io_capture", f"{attempt_dir}/model_io_capture_001.json")],
            )

    def test_capture_write_failure_is_a_controlled_m2_error(self):
        workspace = self.create_confirmed_case()
        database = workspace / "workflow.sqlite"
        route = runner._execution_routes("fixture", None)["coordinator"]

        def invoke(context):
            runner._capture_model_call(
                context,
                "m5-6-model",
                "c" * 64,
                1,
                {"messages": [{"content": "正文"}]},
                {"content": "结果"},
                status="completed",
            )

        with mock.patch.object(runner, "_register_bytes", side_effect=OSError("disk full")):
            with runner._model_io_capture_scope(True):
                with self.assertRaisesRegex(runner.M2Error, "model_io_capture_write_failed"):
                    runner._invoke_candidate_model(
                        database,
                        workspace,
                        test_m2.CASE_ID,
                        "m5-6-model",
                        "coordinator",
                        route,
                        "c" * 64,
                        {"case_id": test_m2.CASE_ID},
                        fixed_invoke=invoke,
                        runtime_candidates=None,
                        factory=lambda _model, _workspace: invoke,
                    )
        with sqlite3.connect(database) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT status, error_code FROM model_calls WHERE task_key = 'm5-6-model'"
                ).fetchone(),
                ("failed", "model_io_capture_write_failed"),
            )
            self.assertEqual(
                connection.execute(
                    "SELECT status, error_class FROM attempts WHERE task_key = 'm5-6-model'"
                ).fetchone(),
                ("failed", "model_io_capture_write_failed"),
            )
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM task_selections WHERE task_key = 'm5-6-model'"
                ).fetchone()[0],
                0,
            )

    def test_capture_scope_reaches_fanout_workers(self):
        workspace = self.create_confirmed_case()
        database = workspace / "workflow.sqlite"
        route = runner._execution_routes("fixture", None)["coordinator"]

        def invoke(context):
            runner._capture_model_call(
                context,
                "m5-6-worker",
                "d" * 64,
                1,
                {"messages": [{"content": "worker request"}]},
                {"content": "worker response"},
                status="completed",
            )
            return {"status": "ok"}

        def run_worker():
            return runner._invoke_candidate_model(
                database,
                workspace,
                test_m2.CASE_ID,
                "m5-6-worker",
                "coordinator",
                route,
                "d" * 64,
                {"case_id": test_m2.CASE_ID},
                fixed_invoke=invoke,
                runtime_candidates=None,
                factory=lambda _model, _workspace: invoke,
            )

        with runner._model_io_capture_scope(True):
            with ThreadPoolExecutor(max_workers=1) as executor:
                runner._submit_with_context(executor, run_worker).result()

        self.assertEqual(
            [path.name for path in workspace.rglob("model_io_capture_*.json")],
            ["model_io_capture_001.json"],
        )

    def test_flag_is_only_on_case_run_and_resume(self):
        args = cli.build_parser().parse_args(
            ["case", "run", test_m2.CASE_ID, "--capture-model-io"]
        )
        self.assertTrue(args.capture_model_io)
        with self.assertRaises(SystemExit):
            cli.build_parser().parse_args(
                ["case", "create", test_m2.CASE_ID, "--capture-model-io"]
            )


if __name__ == "__main__":
    unittest.main()
