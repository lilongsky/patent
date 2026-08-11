import httpx
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from patent_review import runner  # noqa: E402
from patent_review.model_client import ModelTechnicalError, invoke_model  # noqa: E402
from tests import test_m2  # noqa: E402


class M55Test(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.workspace_root = Path(self.temporary.name) / "workspace"
        self.workspace = test_m2.M2Test.create_confirmed_case(self)
        self.database = self.workspace / "workflow.sqlite"
        self.case_id = test_m2.CASE_ID

    def tearDown(self):
        self.temporary.cleanup()

    @staticmethod
    def _two_candidate_route():
        routes, runtime = test_m2.candidate_routes()
        route = dict(routes["coordinator"])
        candidates = [dict(value) for value in route["candidates"][:2]]
        route.update(
            candidates=candidates,
            configured_provider_priority=[value["provider"] for value in candidates],
            fallback_provider=candidates[1]["provider"],
            fallback_protocol=candidates[1]["protocol"],
            fallback_model=candidates[1]["model"],
        )
        return route, runtime["coordinator"][:2]

    def _invoke(self, route, runtime, factory, *, sleeper=lambda _seconds: None):
        with mock.patch("patent_review.runner.build_model", side_effect=lambda value: value):
            return runner._invoke_candidate_model(
                self.database,
                self.workspace,
                self.case_id,
                "m5-5-model",
                "coordinator",
                route,
                "a" * 64,
                {"case_id": self.case_id},
                fixed_invoke=None,
                runtime_candidates=runtime,
                factory=factory,
                sleeper=sleeper,
            )

    def test_transient_failure_is_primary_retry_then_fallback(self):
        route, runtime = self._two_candidate_route()
        events = []
        waits = []

        def factory(model, _workspace):
            def invoke(context):
                events.append((context["_route_step"], model.provider))
                if model.provider == runtime[0].provider:
                    raise ModelTechnicalError("model_timeout")
                return {"status": "ok"}

            return invoke

        value, attempt_id, _attempt_dir = self._invoke(
            route, runtime, factory, sleeper=waits.append
        )
        runner.terminate_attempt(
            self.database, self.case_id, "m5-5-model", attempt_id, "completed"
        )
        self.assertEqual(value, {"status": "ok"})
        self.assertEqual(
            events,
            [
                ("primary", runtime[0].provider),
                ("retry", runtime[0].provider),
                ("fallback", runtime[1].provider),
            ],
        )
        self.assertEqual(waits, [2.0])
        with sqlite3.connect(self.database) as connection:
            attempts = connection.execute(
                "SELECT attempt_id, candidate_position, status, error_class "
                "FROM attempts WHERE task_key = 'm5-5-model' ORDER BY attempt_id"
            ).fetchall()
            calls = connection.execute(
                "SELECT provider, protocol, model, candidate_position, route_step, "
                "status, error_class, error_code FROM model_calls "
                "WHERE task_key = 'm5-5-model' ORDER BY attempt_id, call_seq"
            ).fetchall()
        self.assertEqual(
            attempts,
            [
                ("attempt_001", 1, "failed", "model_timeout"),
                ("attempt_002", 1, "failed", "model_timeout"),
                ("attempt_003", 2, "completed", None),
            ],
        )
        self.assertEqual(
            [(row[0], row[3], row[4], row[5], row[6], row[7]) for row in calls],
            [
                (runtime[0].provider, 1, "primary", "failed", "model_timeout", "model_timeout"),
                (runtime[0].provider, 1, "retry", "failed", "model_timeout", "model_timeout"),
                (runtime[1].provider, 2, "fallback", "completed", None, None),
            ],
        )
        self.assertEqual(
            [(row[1], row[2]) for row in calls],
            [(runtime[0].protocol, runtime[0].model), (runtime[0].protocol, runtime[0].model),
             (runtime[1].protocol, runtime[1].model)],
        )

    def test_configuration_failure_skips_primary_retry(self):
        route, runtime = self._two_candidate_route()
        events = []
        waits = []

        def factory(model, _workspace):
            def invoke(context):
                events.append((context["_route_step"], model.provider))
                if model.provider == runtime[0].provider:
                    raise ModelTechnicalError("model_configuration_failed")
                return {"status": "ok"}

            return invoke

        value, attempt_id, _attempt_dir = self._invoke(
            route, runtime, factory, sleeper=waits.append
        )
        runner.terminate_attempt(
            self.database, self.case_id, "m5-5-model", attempt_id, "completed"
        )
        self.assertEqual(value, {"status": "ok"})
        self.assertEqual(
            events,
            [("primary", runtime[0].provider), ("fallback", runtime[1].provider)],
        )
        self.assertEqual(waits, [])

    def test_retry_after_over_limit_skips_retry(self):
        route, runtime = self._two_candidate_route()
        events = []
        waits = []

        def factory(model, _workspace):
            def invoke(context):
                events.append((context["_route_step"], model.provider))
                if model.provider == runtime[0].provider:
                    raise ModelTechnicalError("model_rate_limited", retry_after=31)
                return {"status": "ok"}

            return invoke

        value, attempt_id, _attempt_dir = self._invoke(
            route, runtime, factory, sleeper=waits.append
        )
        runner.terminate_attempt(
            self.database, self.case_id, "m5-5-model", attempt_id, "completed"
        )
        self.assertEqual(value, {"status": "ok"})
        self.assertEqual(events, [("primary", runtime[0].provider), ("fallback", runtime[1].provider)])
        self.assertEqual(waits, [])

    def test_retry_after_under_limit_waits_exact_seconds(self):
        route, runtime = self._two_candidate_route()
        waits = []

        def factory(model, _workspace):
            def invoke(_context):
                if model.provider == runtime[0].provider:
                    raise ModelTechnicalError("model_rate_limited", retry_after=7)
                return {"status": "ok"}

            return invoke

        value, attempt_id, _attempt_dir = self._invoke(
            route, runtime, factory, sleeper=waits.append
        )
        runner.terminate_attempt(
            self.database, self.case_id, "m5-5-model", attempt_id, "completed"
        )
        self.assertEqual(value, {"status": "ok"})
        self.assertEqual(waits, [7.0])

    def test_model_error_header_is_redacted_and_preserved_as_retry_metadata(self):
        request = httpx.Request("POST", "https://private.invalid/v1")
        response = httpx.Response(429, headers={"Retry-After": "7"}, request=request)

        def call():
            raise httpx.HTTPStatusError("private response body", request=request, response=response)

        with self.assertRaises(ModelTechnicalError) as raised:
            invoke_model(call)
        self.assertEqual(raised.exception.error_class, "model_rate_limited")
        self.assertEqual(raised.exception.retry_after, 7.0)
        self.assertNotIn("private response body", str(raised.exception))

    def test_schema_failure_does_not_retry_or_fallback(self):
        route, _runtime = self._two_candidate_route()
        waits = []

        def invalid(_context):
            raise runner._M3StructuredOutputValidationError("invalid")

        with self.assertRaisesRegex(runner.M2Error, "structured output validation"):
            runner._invoke_candidate_model(
                self.database,
                self.workspace,
                self.case_id,
                "m5-5-schema",
                "coordinator",
                route,
                "b" * 64,
                {"case_id": self.case_id},
                fixed_invoke=invalid,
                runtime_candidates=None,
                factory=lambda _model, _workspace: invalid,
                sleeper=waits.append,
            )
        self.assertEqual(waits, [])
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM attempts WHERE task_key = 'm5-5-schema'"
                ).fetchone()[0],
                1,
            )

    def test_interrupted_model_attempt_is_terminal_and_resume_uses_new_attempt(self):
        route, _runtime = self._two_candidate_route()

        def interrupted(context):
            runner._register_json(
                self.database,
                self.workspace,
                self.case_id,
                "m5-5-interrupt",
                context["_attempt_id"],
                context["_attempt_dir"],
                "orphan.json",
                "test_artifact",
                {"status": "orphan"},
            )
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            runner._invoke_candidate_model(
                self.database,
                self.workspace,
                self.case_id,
                "m5-5-interrupt",
                "coordinator",
                route,
                "c" * 64,
                {"case_id": self.case_id},
                fixed_invoke=interrupted,
                runtime_candidates=None,
                factory=lambda _model, _workspace: interrupted,
                sleeper=lambda _seconds: None,
            )

        def completed(_context):
            return {"status": "resumed"}

        value, attempt_id, _attempt_dir = runner._invoke_candidate_model(
            self.database,
            self.workspace,
            self.case_id,
            "m5-5-interrupt",
            "coordinator",
            route,
            "c" * 64,
            {"case_id": self.case_id},
            fixed_invoke=completed,
            runtime_candidates=None,
            factory=lambda _model, _workspace: completed,
            sleeper=lambda _seconds: None,
        )
        runner.terminate_attempt(
            self.database, self.case_id, "m5-5-interrupt", attempt_id, "completed"
        )
        self.assertEqual(value, {"status": "resumed"})
        with sqlite3.connect(self.database) as connection:
            attempts = connection.execute(
                "SELECT attempt_id, status, error_class FROM attempts "
                "WHERE task_key = 'm5-5-interrupt' ORDER BY attempt_id"
            ).fetchall()
            tool_calls = connection.execute(
                "SELECT count(*) FROM tool_calls WHERE task_key = 'm5-5-interrupt'"
            ).fetchone()[0]
            selections = connection.execute(
                "SELECT count(*) FROM task_selections WHERE task_key = 'm5-5-interrupt'"
            ).fetchone()[0]
        self.assertEqual(
            attempts,
            [("attempt_001", "failed", "runner_interrupted"), ("attempt_002", "completed", None)],
        )
        self.assertEqual((tool_calls, selections), (0, 0))


if __name__ == "__main__":
    unittest.main()
