import contextlib
import hashlib
import io
import json
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from patent_review import cli  # noqa: E402
from patent_review.db import current_selection, terminate_attempt  # noqa: E402
from patent_review.runner import (  # noqa: E402
    M2Error,
    _route_candidates,
    _run_feature,
    _start_attempt,
    create_case_from_identifier,
    create_case_from_pdf,
    create_langchain_feature_agent,
    provide_pdf,
    run_case,
    validate_task_info,
)


CASE_ID = "CN115600578A"
APPLICATION_ID = "CN202211360506.7"
CLAIM_ONE = "1. 一种对象处理方法，包括：获取对象数据。"
CLAIM_TWO = "2. 根据权利要求1所述的方法，还包括：输出处理结果。"
FULLTEXT = f"""# 测试专利

Publication number: {CASE_ID}
Application number: {APPLICATION_ID}

## Abstract

用于测试的摘要。

## Description

这里是完整说明书。

## Claims

{CLAIM_ONE}

{CLAIM_TWO}
"""
FORMAL_ROUTES = {
    role: {
        "primary_provider": "test-provider",
        "primary_protocol": "openai_chat_completions",
        "primary_model": f"test-{role}",
        "config_sha256": "a" * 64,
    }
    for role in ("coordinator", "fetch", "feature")
}


def identity(publication=CASE_ID, application=APPLICATION_ID):
    return {
        "status": "confirmed",
        "publication_number": publication,
        "application_number": application,
        "evidence_ref": "fixture://opened-google-patent",
    }


def task_info():
    return {
        "schema_version": 1,
        "case_id": CASE_ID,
        "publication_number": CASE_ID,
        "application_number": APPLICATION_ID,
        "patent_title": "测试专利",
        "abstract": "用于测试的摘要。",
        "ipc_classifications": ["G06F1/00"],
        "applicants": ["测试公司"],
        "applicant_type": "enterprise",
        "claims": [
            {"claim_number": 1, "text": CLAIM_ONE.replace("，", "，\u3000")},
            {"claim_number": 2, "text": CLAIM_TWO},
        ],
        "priority_dates": ["20221108", "20220102"],
        "filing_date": "20221108",
        "publication_date": "20210101",
        "prior_art_cutoff_date": "20220102",
    }


def feature_agent(context):
    return {
        "schema_version": 1,
        "case_id": context["case_id"],
        "task_key": "feature",
        "selected_target_fulltext": context["target_fulltext_path"],
        "selected_task_info_file": "task_info.json",
        "task_info_sha256": context["task_info_sha256"],
        "features": [
            {
                "feature_id": "F1",
                "feature_text": "获取对象数据",
                "source_claim": 1,
                "source_claim_type": "independent",
                "source_claim_category": "method",
            },
            {
                "feature_id": "F2",
                "feature_text": "输出处理结果",
                "source_claim": 2,
                "source_claim_type": "dependent",
                "source_claim_category": "method",
            },
        ],
        "claim_relations": [],
    }


class M2Test(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.workspace_root = Path(self.temporary.name) / "workspace"

    def tearDown(self):
        self.temporary.cleanup()

    def create_confirmed_case(self):
        calls = []

        def google(identifier):
            calls.append(("google_patents", identifier))
            return identity()

        result = create_case_from_identifier(
            self.workspace_root,
            APPLICATION_ID,
            {"google_patents": google},
        )
        self.assertEqual(calls, [("google_patents", APPLICATION_ID)])
        self.assertEqual(result["case_id"], CASE_ID)
        return self.workspace_root / CASE_ID

    def test_offline_fixture_runs_from_case_create_to_selected_feature(self):
        case_workspace = self.create_confirmed_case()
        fetch_calls = []

        def source(name, result):
            def call(_context):
                fetch_calls.append(name)
                return result

            return call

        result = run_case(
            self.workspace_root,
            APPLICATION_ID,
            fetch_sources={
                "google_patents_pdf": source(
                    "google_patents_pdf", {"status": "failed", "error": "fixture miss"}
                ),
                "google_patents_html": source(
                    "google_patents_html",
                    {
                        "status": "success",
                        "publication_number": CASE_ID,
                        "application_number": APPLICATION_ID,
                        "source_format": "html",
                        "complete": True,
                        "sections": {
                            "abstract": "用于测试的摘要。",
                            "description": "这里是完整说明书。",
                            "claims": f"{CLAIM_ONE}\n\n{CLAIM_TWO}",
                        },
                        "fulltext": FULLTEXT,
                        "evidence_ref": "fixture://complete-google-html",
                    },
                ),
                "public_official_pdf": source(
                    "public_official_pdf", {"status": "failed"}
                ),
            },
            task_info_builder=lambda _context: task_info(),
            feature_agent=feature_agent,
        )

        self.assertEqual(fetch_calls, ["google_patents_pdf", "google_patents_html"])
        self.assertEqual(result["status"], "feature_selected")
        database = case_workspace / "workflow.sqlite"
        self.assertIsNotNone(current_selection(database, CASE_ID, "target-fetch"))
        self.assertIsNotNone(current_selection(database, CASE_ID, "task-info"))
        self.assertIsNotNone(current_selection(database, CASE_ID, "feature"))
        materialized = json.loads((case_workspace / "task_info.json").read_text(encoding="utf-8"))
        self.assertEqual(materialized["prior_art_cutoff_date"], "20220102")
        self.assertEqual(materialized["publication_date"], "20210101")
        with contextlib.closing(sqlite3.connect(database)) as connection:
            self.assertGreater(
                connection.execute("SELECT count(*) FROM checkpoints").fetchone()[0], 0
            )
            self.assertEqual(
                connection.execute(
                    "SELECT DISTINCT primary_provider FROM route_snapshots"
                ).fetchall(),
                [("local-fixture",)],
            )
            self.assertEqual(
                connection.execute(
                    "SELECT task_key, status FROM model_calls ORDER BY task_key"
                ).fetchall(),
                [("feature", "completed"), ("task-info", "completed")],
            )
            self.assertIsNotNone(
                connection.execute(
                    """
                    SELECT artifact_path FROM tool_calls
                    WHERE task_key = 'target-fetch' AND status = 'completed'
                    """
                ).fetchone()[0]
            )
        self.assertNotIn(CLAIM_ONE.encode(), database.read_bytes())

    def test_formal_adapter_barrier_is_recoverable_and_rejects_fixture_evidence(self):
        formal_root = Path(self.temporary.name) / "formal"
        with self.assertRaisesRegex(M2Error, "fixture evidence"):
            create_case_from_identifier(
                formal_root,
                APPLICATION_ID,
                {"google_patents": lambda _identifier: identity()},
                execution_profile="formal",
                routes=FORMAL_ROUTES,
            )

        formal_identity = {
            **identity(),
            "evidence_ref": f"https://patents.google.com/patent/{CASE_ID}/en",
        }
        create_case_from_identifier(
            formal_root,
            APPLICATION_ID,
            {"google_patents": lambda _identifier: formal_identity},
            execution_profile="formal",
            routes=FORMAL_ROUTES,
        )
        blocked = run_case(
            formal_root,
            CASE_ID,
            fetch_sources={},
            execution_profile="formal",
            routes=FORMAL_ROUTES,
        )
        database = formal_root / CASE_ID / "workflow.sqlite"
        self.assertEqual(blocked["status"], "blocked_configuration")
        self.assertEqual(blocked["barrier"], "fetch_adapter:google_patents_pdf")
        with contextlib.closing(sqlite3.connect(database)) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM attempts WHERE task_key = 'target-fetch'"
                ).fetchone()[0],
                0,
            )

        resumed = run_case(
            formal_root,
            CASE_ID,
            fetch_sources={
                "google_patents_pdf": lambda _context: {"status": "failed"},
                "google_patents_html": lambda _context: {
                    "status": "success",
                    "publication_number": CASE_ID,
                    "application_number": APPLICATION_ID,
                    "source_format": "html",
                    "complete": True,
                    "sections": {
                        "abstract": "用于测试的摘要。",
                        "description": "这里是完整说明书。",
                        "claims": f"{CLAIM_ONE}\n\n{CLAIM_TWO}",
                    },
                    "fulltext": FULLTEXT,
                    "evidence_ref": f"https://patents.google.com/patent/{CASE_ID}/en",
                },
            },
            resume=True,
            execution_profile="formal",
            routes=FORMAL_ROUTES,
        )
        self.assertEqual(resumed["status"], "blocked_task_info_builder")
        self.assertIsNotNone(current_selection(database, CASE_ID, "target-fetch"))

    def test_new_formal_route_gets_next_execution_version_without_mutating_old_records(self):
        formal_root = Path(self.temporary.name) / "route-versions"
        formal_identity = {
            **identity(),
            "evidence_ref": f"https://patents.google.com/patent/{CASE_ID}/en",
        }
        create_case_from_identifier(
            formal_root,
            APPLICATION_ID,
            {"google_patents": lambda _identifier: formal_identity},
            execution_profile="formal",
            routes=FORMAL_ROUTES,
        )
        case_workspace = formal_root / CASE_ID
        database = case_workspace / "workflow.sqlite"
        route_a = FORMAL_ROUTES["feature"]
        for snapshot in (route_a, dict(route_a)):
            attempt_id, _ = _start_attempt(
                database, case_workspace, CASE_ID, "feature", "feature", snapshot
            )
            terminate_attempt(database, CASE_ID, "feature", attempt_id, "cancelled")
        with contextlib.closing(sqlite3.connect(database)) as connection:
            old_route = connection.execute(
                "SELECT * FROM route_snapshots WHERE task_key = 'feature'"
            ).fetchone()
            old_attempts = connection.execute(
                "SELECT * FROM attempts WHERE task_key = 'feature' ORDER BY attempt_id"
            ).fetchall()

        route_b = {**route_a, "primary_model": "test-feature-v2", "config_sha256": "b" * 64}
        attempt_id, _ = _start_attempt(
            database, case_workspace, CASE_ID, "feature", "feature", route_b
        )
        terminate_attempt(database, CASE_ID, "feature", attempt_id, "cancelled")
        with contextlib.closing(sqlite3.connect(database)) as connection:
            routes = connection.execute(
                "SELECT * FROM route_snapshots WHERE task_key = 'feature' ORDER BY execution_version"
            ).fetchall()
            attempts = connection.execute(
                "SELECT * FROM attempts WHERE task_key = 'feature' ORDER BY attempt_id"
            ).fetchall()

        self.assertEqual(routes[0], old_route)
        self.assertEqual(attempts[:2], old_attempts)
        self.assertEqual([row[2] for row in routes], [1, 2])
        self.assertEqual([row[3] for row in attempts], [1, 1, 2])

    def test_case_identity_uses_contract_order_and_never_creates_on_conflict(self):
        calls = []

        def result(source, value):
            def resolve(_identifier):
                calls.append(source)
                return value

            return resolve

        created = create_case_from_identifier(
            self.workspace_root,
            APPLICATION_ID,
            {
                "opened_web_source": result("opened_web_source", identity()),
                "epo_bibliographic": result("epo_bibliographic", {"status": "failed"}),
                "google_patents": result("google_patents", {"status": "failed"}),
            },
        )
        self.assertEqual(
            calls, ["google_patents", "epo_bibliographic", "opened_web_source"]
        )
        self.assertEqual(created["case_id"], CASE_ID)

        conflicting_root = Path(self.temporary.name) / "conflicting"
        with self.assertRaisesRegex(M2Error, "exactly one match"):
            create_case_from_identifier(
                conflicting_root,
                APPLICATION_ID,
                {"google_patents": lambda _identifier: {
                    **identity(), "matches": [CASE_ID, "CN999999999A"]
                }},
            )
        self.assertFalse(any(conflicting_root.glob("*/workflow.sqlite")))

    def test_online_fetch_exhaustion_waits_for_pdf_and_does_not_repeat(self):
        case_workspace = self.create_confirmed_case()
        calls = []

        def failed(name):
            def call(_context):
                calls.append(name)
                return {"status": "failed", "error": "offline fixture miss"}

            return call

        sources = {name: failed(name) for name in (
            "google_patents_pdf", "google_patents_html", "public_official_pdf", "epo_fulltext"
        )}
        first = run_case(self.workspace_root, CASE_ID, fetch_sources=sources)
        second = run_case(self.workspace_root, CASE_ID, fetch_sources=sources, resume=True)

        self.assertEqual(first["status"], "waiting_user_pdf")
        self.assertEqual(second["status"], "waiting_user_pdf")
        self.assertEqual(
            calls,
            ["google_patents_pdf", "google_patents_html", "public_official_pdf"],
        )
        self.assertNotIn("epo_fulltext", calls)
        with contextlib.closing(sqlite3.connect(case_workspace / "workflow.sqlite")) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM attempts WHERE task_key = 'target-fetch'"
                ).fetchone()[0],
                1,
            )

    def test_online_fetch_resume_skips_sources_called_before_crash(self):
        case_workspace = self.create_confirmed_case()
        calls = []

        class SimulatedCrash(BaseException):
            pass

        def crashing_pdf(_context):
            calls.append("google_patents_pdf")
            raise SimulatedCrash()

        def complete_html(_context):
            calls.append("google_patents_html")
            return {
                "status": "success",
                "publication_number": CASE_ID,
                "application_number": APPLICATION_ID,
                "source_format": "html",
                "complete": True,
                "sections": {
                    "abstract": "用于测试的摘要。",
                    "description": "这里是完整说明书。",
                    "claims": f"{CLAIM_ONE}\n\n{CLAIM_TWO}",
                },
                "fulltext": FULLTEXT,
                "evidence_ref": "fixture://complete-google-html",
            }

        sources = {
            "google_patents_pdf": crashing_pdf,
            "google_patents_html": complete_html,
        }
        with self.assertRaises(SimulatedCrash):
            run_case(self.workspace_root, CASE_ID, fetch_sources=sources)
        result = run_case(
            self.workspace_root,
            CASE_ID,
            fetch_sources=sources,
            task_info_builder=lambda _context: task_info(),
            feature_agent=feature_agent,
            resume=True,
        )

        self.assertEqual(result["status"], "feature_selected")
        self.assertEqual(calls, ["google_patents_pdf", "google_patents_html"])
        with contextlib.closing(sqlite3.connect(case_workspace / "workflow.sqlite")) as connection:
            attempts = connection.execute(
                """
                SELECT status, error_class FROM attempts
                WHERE task_key = 'target-fetch' ORDER BY started_at, attempt_id
                """
            ).fetchall()
            tools = connection.execute(
                """
                SELECT tool_name, status, error_class FROM tool_calls
                WHERE task_key = 'target-fetch' ORDER BY started_at, tool_call_id
                """
            ).fetchall()
            checkpoints = connection.execute("SELECT count(*) FROM checkpoints").fetchone()[0]
        self.assertEqual(attempts, [("failed", "runner_interrupted"), ("completed", None)])
        self.assertEqual(tools[0], ("google_patents_pdf", "interrupted", "runner_interrupted"))
        self.assertEqual(tools[1], ("google_patents_html", "completed", None))
        self.assertGreater(checkpoints, 0)

    def test_fetch_validator_failure_marks_tool_call_failed(self):
        case_workspace = self.create_confirmed_case()
        result = run_case(
            self.workspace_root,
            CASE_ID,
            fetch_sources={
                "google_patents_html": lambda _context: {
                    "status": "success",
                    "publication_number": CASE_ID,
                    "application_number": APPLICATION_ID,
                    "source_format": "html",
                    "complete": True,
                    "sections": {"abstract": "只有摘要"},
                    "fulltext": FULLTEXT,
                    "evidence_ref": "fixture://invalid-google-html",
                }
            },
        )

        self.assertEqual(result["status"], "waiting_user_pdf")
        with contextlib.closing(sqlite3.connect(case_workspace / "workflow.sqlite")) as connection:
            tool = connection.execute(
                """
                SELECT status, error_class, result_summary_json FROM tool_calls
                WHERE task_key = 'target-fetch' AND tool_name = 'google_patents_html'
                """
            ).fetchone()
        self.assertEqual(tool[:2], ("failed", "fetch_validation_failed"))
        self.assertEqual(json.loads(tool[2])["status"], "failed")

    def test_pdf_bootstrap_is_temporary_and_same_hash_creates_reuse_attempt(self):
        pdf = Path(self.temporary.name) / "user secret path.pdf"
        pdf.write_bytes(f"%PDF-1.4\n{CASE_ID}\n{APPLICATION_ID}\n%%EOF".encode())
        processor_calls = []

        def processor(path):
            processor_calls.append(path)
            self.assertNotEqual(path, pdf)
            self.assertFalse(path.is_symlink())
            return {
                **identity(),
                "method": "fixture_ocr",
                "extracted_text": FULLTEXT,
                "fulltext": FULLTEXT,
            }

        created = create_case_from_pdf(
            self.workspace_root, APPLICATION_ID, pdf, processor
        )
        self.assertEqual(created["case_id"], CASE_ID)
        self.assertEqual(len(processor_calls), 1)
        self.assertFalse(processor_calls[0].exists())

        reused = provide_pdf(self.workspace_root, CASE_ID, pdf, processor)
        self.assertEqual(reused["status"], "target_fetch_selected")
        self.assertEqual(len(processor_calls), 1)

        replacement = Path(self.temporary.name) / "replacement.pdf"
        replacement.write_bytes(
            f"%PDF-1.4\n{CASE_ID}\n{APPLICATION_ID}\nreplacement\n%%EOF".encode()
        )
        provided = provide_pdf(self.workspace_root, CASE_ID, replacement, processor)
        self.assertEqual(provided["status"], "target_fetch_selected")
        self.assertEqual(len(processor_calls), 2)
        self.assertNotEqual(processor_calls[1], replacement)
        self.assertFalse(processor_calls[1].exists())

        symlink = Path(self.temporary.name) / "link.pdf"
        symlink.symlink_to(pdf)
        with self.assertRaisesRegex(M2Error, "regular non-symlink"):
            provide_pdf(self.workspace_root, CASE_ID, symlink, processor)
        with self.assertRaisesRegex(M2Error, "regular non-symlink"):
            create_case_from_pdf(
                Path(self.temporary.name) / "symlink-bootstrap",
                APPLICATION_ID,
                symlink,
                processor,
            )
        self.assertEqual(len(processor_calls), 2)

        database = self.workspace_root / CASE_ID / "workflow.sqlite"
        with contextlib.closing(sqlite3.connect(database)) as connection:
            attempts = connection.execute(
                """
                SELECT attempt_id, execution_mode, source_attempt_id
                FROM attempts WHERE task_key = 'target-fetch' ORDER BY attempt_id
                """
            ).fetchall()
        self.assertEqual(attempts[0][1:], ("run", None))
        self.assertEqual(attempts[1][1:], ("reuse", attempts[0][0]))
        self.assertNotIn(str(pdf).encode(), database.read_bytes())
        self.assertNotIn(str(replacement).encode(), database.read_bytes())

        failed_root = Path(self.temporary.name) / "failed-bootstrap"
        with self.assertRaisesRegex(M2Error, "normalized fulltext"):
            create_case_from_pdf(
                failed_root,
                APPLICATION_ID,
                pdf,
                lambda _path: {
                    **identity(),
                    "extracted_text": FULLTEXT,
                    "fulltext": "",
                },
            )
        self.assertFalse((failed_root / CASE_ID).exists())

    def test_task_info_and_feature_gates_fail_closed(self):
        valid = task_info()
        validated = validate_task_info(CASE_ID, {CASE_ID, APPLICATION_ID}, valid, FULLTEXT)
        self.assertEqual(validated["prior_art_cutoff_date"], "20220102")

        invalid = task_info()
        invalid["claims"] = [
            {"claim_number": 2, "text": CLAIM_TWO},
            {"claim_number": 1, "text": CLAIM_ONE},
        ]
        with self.assertRaisesRegex(M2Error, "strictly increasing"):
            validate_task_info(CASE_ID, {CASE_ID, APPLICATION_ID}, invalid, FULLTEXT)

        wrong_cutoff = task_info()
        wrong_cutoff["prior_art_cutoff_date"] = wrong_cutoff["publication_date"]
        with self.assertRaisesRegex(M2Error, "prior_art_cutoff_date"):
            validate_task_info(CASE_ID, {CASE_ID, APPLICATION_ID}, wrong_cutoff, FULLTEXT)

        case_workspace = self.create_confirmed_case()
        with self.assertRaisesRegex(M2Error, "selected target fulltext"):
            run_case(
                self.workspace_root,
                CASE_ID,
                fetch_sources={},
                task_info_builder=lambda _context: task_info(),
                feature_agent=feature_agent,
                feature_only=True,
            )
        self.assertFalse((case_workspace / "task_info.json").exists())

    def test_feature_agent_failure_leaves_failed_attempt(self):
        case_workspace = self.create_confirmed_case()

        def complete_html(_context):
            return {
                "status": "success",
                "publication_number": CASE_ID,
                "application_number": APPLICATION_ID,
                "source_format": "html",
                "complete": True,
                "sections": {
                    "abstract": "用于测试的摘要。",
                    "description": "这里是完整说明书。",
                    "claims": f"{CLAIM_ONE}\n\n{CLAIM_TWO}",
                },
                "fulltext": FULLTEXT,
                "evidence_ref": "fixture://complete-google-html",
            }

        prepared = run_case(
            self.workspace_root,
            CASE_ID,
            fetch_sources={"google_patents_html": complete_html},
            task_info_builder=lambda _context: task_info(),
        )
        self.assertEqual(prepared["status"], "blocked_feature_agent")

        def failed_agent(_context):
            raise RuntimeError("fixture provider failure")

        with self.assertRaisesRegex(RuntimeError, "fixture provider failure"):
            run_case(
                self.workspace_root,
                CASE_ID,
                fetch_sources={},
                feature_agent=failed_agent,
                feature_only=True,
            )
        with contextlib.closing(sqlite3.connect(case_workspace / "workflow.sqlite")) as connection:
            attempts = connection.execute(
                """
                SELECT status, error_class FROM attempts
                WHERE task_key = 'feature' ORDER BY started_at, attempt_id
                """
            ).fetchall()
            model_call = connection.execute(
                """
                SELECT status, error_class, config_sha256 FROM model_calls
                WHERE task_key = 'feature'
                """
            ).fetchone()
        self.assertEqual(attempts, [("failed", "feature_agent_failed")])
        self.assertEqual(model_call[:2], ("failed", "model_invocation_failed"))
        self.assertRegex(model_call[2], r"^[0-9a-f]{64}$")
        self.assertIsNone(current_selection(case_workspace / "workflow.sqlite", CASE_ID, "feature"))

        validator_calls = []

        def invalid_agent(context):
            validator_calls.append(context["_candidate"]["provider"])
            return {"invalid": True}

        with self.assertRaisesRegex(M2Error, "fields do not exactly match"):
            _run_feature(
                case_workspace / "workflow.sqlite",
                case_workspace,
                CASE_ID,
                invalid_agent,
                FORMAL_ROUTES["feature"],
                "fixture",
            )
        self.assertEqual(validator_calls, ["test-provider"])
        with contextlib.closing(sqlite3.connect(case_workspace / "workflow.sqlite")) as connection:
            validation_attempts = connection.execute(
                """
                SELECT candidate_position, status, error_class FROM attempts
                WHERE task_key = 'feature' ORDER BY attempt_id
                """
            ).fetchall()
        self.assertEqual(validation_attempts[-1], (1, "failed", "feature_validation_failed"))

    def test_fixed_feature_agent_does_not_fake_provider_fallback(self):
        case_workspace = self.create_confirmed_case()
        prepared = run_case(
            self.workspace_root,
            CASE_ID,
            fetch_sources={"google_patents_html": lambda _context: {
                "status": "success",
                "publication_number": CASE_ID,
                "application_number": APPLICATION_ID,
                "source_format": "html",
                "complete": True,
                "sections": {
                    "abstract": "用于测试的摘要。",
                    "description": "这里是完整说明书。",
                    "claims": f"{CLAIM_ONE}\n\n{CLAIM_TWO}",
                },
                "fulltext": FULLTEXT,
                "evidence_ref": "fixture://complete-google-html",
            }},
            task_info_builder=lambda _context: task_info(),
        )
        self.assertEqual(prepared["status"], "blocked_feature_agent")
        database = case_workspace / "workflow.sqlite"
        route = json.loads(json.dumps(FORMAL_ROUTES["feature"]))
        candidate = _route_candidates(route)[0]
        route["configured_provider_priority"] = ["one", "two", "three"]
        route["candidates"] = [
            {**candidate, "provider": provider, "model": f"model-{provider}"}
            for provider in route["configured_provider_priority"]
        ]
        route["primary_provider"] = "one"
        route["primary_model"] = "model-one"
        route["fallback_provider"] = "two"
        route["fallback_protocol"] = route["primary_protocol"]
        route["fallback_model"] = "model-two"
        route["config_sha256"] = hashlib.sha256(b"fixed-model-no-fake-fallback").hexdigest()
        fixed_model = object()
        calls = []

        def failed_agent(context):
            calls.append((fixed_model, context["_candidate"]["provider"]))
            raise RuntimeError("technical call failed")

        with self.assertRaisesRegex(RuntimeError, "technical call failed"):
            _run_feature(database, case_workspace, CASE_ID, failed_agent, route, "fixture")

        with contextlib.closing(sqlite3.connect(database)) as connection:
            model_calls = connection.execute(
                """
                SELECT provider, model, candidate_position, route_step
                FROM model_calls WHERE task_key = 'feature'
                """
            ).fetchall()
        self.assertEqual(calls, [(fixed_model, "one")])
        self.assertEqual(model_calls, [("one", "model-one", 1, "primary")])

    def test_feature_factory_uses_create_agent_without_checkpoint(self):
        captured = {}

        class Graph:
            def invoke(self, value, config=None):
                captured["invoke"] = value
                captured["tool_result"] = captured["tools"][0]("task_info.json")
                return {"structured_response": {"schema_version": 1}}

        def create_agent(**kwargs):
            captured.update(kwargs)
            return Graph()

        @contextlib.contextmanager
        def tracing_context(**kwargs):
            captured["tracing"] = kwargs
            yield

        langchain = types.ModuleType("langchain")
        langchain.__path__ = []
        agents = types.ModuleType("langchain.agents")
        agents.create_agent = create_agent
        langsmith = types.ModuleType("langsmith")
        langsmith.tracing_context = tracing_context
        case_workspace = self.create_confirmed_case()
        private_text = "private feature input"
        (case_workspace / "task_info.json").write_text(private_text, encoding="utf-8")
        database = case_workspace / "workflow.sqlite"
        route = FORMAL_ROUTES["feature"]
        attempt_id, _ = _start_attempt(
            database, case_workspace, CASE_ID, "feature", "feature", route
        )
        with mock.patch.dict(sys.modules, {
            "langchain": langchain,
            "langchain.agents": agents,
            "langsmith": langsmith,
        }):
            agent = create_langchain_feature_agent("fake-model", case_workspace)
            result = agent({
                "case_id": CASE_ID,
                "task_info_path": "task_info.json",
                "task_info_sha256": "a" * 64,
                "target_fulltext_path": "attempts/target/fulltext.md",
                "target_fulltext_sha256": "b" * 64,
                "execution_profile": "fixture",
                "_database": database,
                "_attempt_id": attempt_id,
                "_route_snapshot": route,
            })
        terminate_attempt(database, CASE_ID, "feature", attempt_id, "cancelled")
        with contextlib.closing(sqlite3.connect(database)) as connection:
            tool_call = connection.execute(
                """
                SELECT args_json, result_summary_json, artifact_path, artifact_sha256
                FROM tool_calls WHERE task_key = 'feature' AND tool_name = 'read_file'
                """
            ).fetchone()

        self.assertEqual(result, {"schema_version": 1})
        self.assertEqual(captured["tool_result"], private_text)
        self.assertIs(captured["checkpointer"], False)
        self.assertIsNone(captured["store"])
        self.assertEqual(captured["tracing"], {"enabled": False})
        self.assertEqual(captured["invoke"]["messages"][0]["role"], "user")
        self.assertEqual(json.loads(tool_call[0])["relative_path"], "task_info.json")
        self.assertEqual(json.loads(tool_call[1])["size_bytes"], len(private_text.encode()))
        self.assertEqual(tool_call[2], "task_info.json")
        self.assertEqual(tool_call[3], hashlib.sha256(private_text.encode()).hexdigest())
        self.assertNotIn(private_text.encode(), database.read_bytes())

    def test_cli_create_run_resume_and_provide_pdf_are_available(self):
        fixture = Path(self.temporary.name) / "fixture.json"
        fixture.write_text(json.dumps({
            "identity": {"google_patents": identity()},
            "fetch": {
                "google_patents_pdf": {"status": "failed"},
                "google_patents_html": {
                    "status": "success",
                    "publication_number": CASE_ID,
                    "application_number": APPLICATION_ID,
                    "source_format": "html",
                    "complete": True,
                    "sections": {
                        "abstract": "用于测试的摘要。",
                        "description": "这里是完整说明书。",
                        "claims": f"{CLAIM_ONE}\n\n{CLAIM_TWO}",
                    },
                    "fulltext": FULLTEXT,
                    "evidence_ref": "fixture://complete-google-html",
                },
            },
            "task_info": task_info(),
            "feature": {
                "features": feature_agent({
                    "case_id": CASE_ID,
                    "target_fulltext_path": "unused",
                    "task_info_sha256": "a" * 64,
                })["features"],
                "claim_relations": [],
            },
            "pdf": {
                **identity(),
                "method": "fixture_ocr",
                "extracted_text": FULLTEXT,
                "fulltext": FULLTEXT,
            },
        }), encoding="utf-8")
        output = io.StringIO()
        common = ["--fixture", str(fixture), "--workspace-root", str(self.workspace_root)]
        with contextlib.redirect_stdout(output):
            self.assertEqual(cli.main(["case", "create", APPLICATION_ID, *common]), 0)
            self.assertEqual(cli.main(["case", "run", CASE_ID, *common]), 0)
            self.assertEqual(cli.main(["case", "resume", CASE_ID, *common]), 0)
        lines = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(lines[0]["case_id"], CASE_ID)
        self.assertEqual(lines[1]["status"], "feature_selected")
        self.assertEqual(lines[2]["status"], "feature_selected")

        pdf = Path(self.temporary.name) / "target.pdf"
        pdf.write_bytes(f"%PDF-1.4\n{CASE_ID}\n{APPLICATION_ID}\n%%EOF".encode())
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                cli.main(["case", "provide-pdf", CASE_ID, str(pdf), *common]), 0
            )

    def test_cli_formal_default_fails_closed_on_missing_secret(self):
        error = io.StringIO()
        with mock.patch.dict("os.environ", {}, clear=True), contextlib.redirect_stderr(error):
            with self.assertRaises(SystemExit) as status:
                cli.main(
                    [
                        "case",
                        "create",
                        APPLICATION_ID,
                        "--workspace-root",
                        str(self.workspace_root),
                    ]
                )
        self.assertEqual(status.exception.code, 2)
        self.assertIn("cannot load configuration file: config/secrets.local.toml", error.getvalue())


if __name__ == "__main__":
    unittest.main()
