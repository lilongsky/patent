import contextlib
import hashlib
import io
import json
import sqlite3
import sys
import tempfile
import types
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from patent_review import cli  # noqa: E402
from patent_review.config import RuntimeCandidate  # noqa: E402
from patent_review.db import current_selection, terminate_attempt  # noqa: E402
from patent_review.model_client import ModelTechnicalError, build_model  # noqa: E402
from patent_review.runner import (  # noqa: E402
    M2Error,
    TaskInfoSchema,
    _materialize_task_info,
    _route_candidates,
    _run_feature,
    _runtime_candidate_pairs,
    _start_attempt,
    create_case_from_identifier,
    create_case_from_pdf,
    create_langchain_feature_agent,
    create_langchain_task_info_builder,
    provide_pdf,
    run_case,
    validate_task_info,
)


CASE_ID = "CN115600578A"
APPLICATION_ID = "CN202211394832.7"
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


def candidate_routes():
    providers = (
        ("opencodeGO", "openai_chat_completions"),
        ("volcengine_coding_plan", "openai_responses"),
        ("packyapi", "openai_responses"),
    )
    routes = {}
    runtime = {}
    for role in ("coordinator", "fetch", "feature"):
        requested = "max" if role == "feature" else "high"
        config_sha256 = hashlib.sha256(f"candidate-route-{role}".encode()).hexdigest()
        private = [
            RuntimeCandidate(
                provider=provider,
                protocol=protocol,
                model_alias="deepseek_pro",
                model=f"{role}-{provider}-model",
                kind="chat",
                tier="reasoning",
                reasoning_effort_requested=requested,
                reasoning_effort_applied=None,
                effort_mode="model_tier_only",
                capabilities=("text", "tool_calling", "structured_output"),
                transport=(
                    "langchain_openai_responses"
                    if protocol == "openai_responses"
                    else "langchain_openai_chat_completions"
                ),
                base_url=f"https://private-{provider.lower()}.invalid/v1",
                api_key=f"private-{provider}-key",
                store=False if protocol == "openai_responses" else None,
                supports_reasoning_effort=False,
                compatibility_error=None,
                config_sha256=config_sha256,
            )
            for provider, protocol in providers
        ]
        candidates = [
            {
                "provider": value.provider,
                "protocol": value.protocol,
                "model_alias": value.model_alias,
                "model": value.model,
                "kind": value.kind,
                "tier": value.tier,
                "reasoning_effort_requested": value.reasoning_effort_requested,
                "reasoning_effort_applied": value.reasoning_effort_applied,
                "effort_mode": value.effort_mode,
                "capabilities": list(value.capabilities),
                "transport": value.transport,
                "compatibility_error": value.compatibility_error,
            }
            for value in private
        ]
        routes[role] = {
            "agent": role,
            "model_alias": "deepseek_pro",
            "reasoning_effort_requested": requested,
            "configured_provider_priority": [provider for provider, _ in providers],
            "candidates": candidates,
            "primary_provider": candidates[0]["provider"],
            "primary_protocol": candidates[0]["protocol"],
            "primary_model": candidates[0]["model"],
            "fallback_provider": candidates[1]["provider"],
            "fallback_protocol": candidates[1]["protocol"],
            "fallback_model": candidates[1]["model"],
            "config_sha256": config_sha256,
        }
        runtime[role] = private
    return routes, runtime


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


class ScriptedChatModel(BaseChatModel):
    responses: list[AIMessage]
    seen_messages: list[list[object]] = []

    @property
    def _llm_type(self):
        return "scripted"

    def bind_tools(self, _tools, **_kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen_messages.append(messages)
        return ChatResult(generations=[ChatGeneration(message=self.responses.pop(0))])


def scripted_task_info_model(*outputs):
    responses = []
    for index, output in enumerate(outputs, 1):
        responses.extend([
            AIMessage(content="", tool_calls=[{
                "name": "read_file",
                "args": {"relative_path": "attempts/target-fetch/attempt_001/fulltext.md"},
                "id": f"read-{index}",
                "type": "tool_call",
            }]),
            AIMessage(content="", tool_calls=[{
                "name": TaskInfoSchema.__name__,
                "args": output,
                "id": f"task-info-{index}",
                "type": "tool_call",
            }]),
        ])
    return ScriptedChatModel(responses=responses)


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

    def create_formal_target(self, workspace_root, routes):
        create_case_from_identifier(
            workspace_root,
            APPLICATION_ID,
            {"google_patents": lambda _identifier: {
                **identity(),
                "evidence_ref": f"https://patents.google.com/patent/{CASE_ID}/en",
            }},
            execution_profile="formal",
            routes=routes,
        )
        result = run_case(
            workspace_root,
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
            execution_profile="formal",
            routes=routes,
        )
        self.assertEqual(result["status"], "blocked_task_info_builder")
        return workspace_root / CASE_ID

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

        tampered = task_info()
        tampered["claims"][0]["text"] = "篡改后的权利要求"
        with self.assertRaisesRegex(M2Error, "claim 1 is not a continuous match"):
            validate_task_info(CASE_ID, {CASE_ID, APPLICATION_ID}, tampered, FULLTEXT)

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

    def test_task_info_schema_feedback_repairs_once_on_same_candidate(self):
        routes, runtime = candidate_routes()
        case_workspace = self.create_formal_target(self.workspace_root, routes)
        invalid = {**task_info(), "applicant_type": "company"}
        invalid["claims"][0]["source"] = "model-extra"
        model = scripted_task_info_model(invalid, task_info())

        with mock.patch("patent_review.runner.build_model", return_value=model):
            result = _materialize_task_info(
                case_workspace / "workflow.sqlite",
                case_workspace,
                CASE_ID,
                None,
                routes["coordinator"],
                "formal",
                runtime["coordinator"],
            )

        self.assertEqual(result["applicant_type"], "enterprise")
        feedback = json.loads(
            (case_workspace / "attempts/task-info/attempt_001/validation_feedback_001.json")
            .read_text(encoding="utf-8")
        )
        self.assertEqual(feedback["fields"], ["applicant_type", "claims.0.source"])
        self.assertIn("university, research_institute, enterprise, individual, unknown", feedback["feedback"])
        self.assertIn("one lowercase string", feedback["feedback"])
        self.assertRegex(feedback["output_sha256"], r"^[0-9a-f]{64}$")
        self.assertIn("validation_feedback", model.seen_messages[2][-1].content)
        with contextlib.closing(sqlite3.connect(case_workspace / "workflow.sqlite")) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT DISTINCT candidate_position FROM model_calls WHERE task_key = 'task-info'"
                ).fetchall(),
                [(1,)],
            )
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM model_calls WHERE task_key = 'task-info' AND status = 'completed'"
                ).fetchone()[0],
                4,
            )

    def test_task_info_claim_continuity_repairs_once_on_same_candidate(self):
        routes, runtime = candidate_routes()
        case_workspace = self.create_formal_target(self.workspace_root, routes)
        private = "private-api-key https://private.invalid"
        invalid = task_info()
        invalid["claims"][0]["text"] = private
        model = scripted_task_info_model(invalid, task_info())

        with mock.patch("patent_review.runner.build_model", return_value=model):
            result = _materialize_task_info(
                case_workspace / "workflow.sqlite",
                case_workspace,
                CASE_ID,
                None,
                routes["coordinator"],
                "formal",
                runtime["coordinator"],
            )

        self.assertEqual(result["claims"][0]["text"], task_info()["claims"][0]["text"])
        self.assertIsNotNone(current_selection(case_workspace / "workflow.sqlite", CASE_ID, "task-info"))
        feedback = json.loads(
            (case_workspace / "attempts/task-info/attempt_001/validation_feedback_001.json")
            .read_text(encoding="utf-8")
        )
        self.assertEqual(feedback["error_class"], "task_info_business_validation_failed")
        self.assertEqual(feedback["error_code"], "claim_text_not_continuous")
        self.assertEqual(feedback["field"], "claims[].text")
        self.assertEqual(feedback["claim_number"], 1)
        self.assertIn("selected target_fulltext_path", feedback["feedback"])
        self.assertIn("headers, footers, or parser noise", feedback["feedback"])
        repair_message = json.loads(model.seen_messages[2][-1].content)
        self.assertEqual(repair_message["validation_feedback"]["claim_number"], 1)
        self.assertNotIn(private, repair_message["validation_feedback"].values())
        self.assertNotIn(private.encode(), b"".join(
            path.read_bytes() for path in case_workspace.rglob("*") if path.is_file()
        ))
        with contextlib.closing(sqlite3.connect(case_workspace / "workflow.sqlite")) as connection:
            self.assertEqual(
                connection.execute(
                    """
                    SELECT attempt_id, candidate_position, provider, model, reasoning_effort_requested
                    FROM model_calls WHERE task_key = 'task-info'
                    GROUP BY attempt_id, candidate_position, provider, model, reasoning_effort_requested
                    """
                ).fetchall(),
                [("attempt_001", 1, "opencodeGO", "coordinator-opencodeGO-model", "high")],
            )
            self.assertEqual(
                connection.execute(
                    "SELECT status FROM attempts WHERE task_key = 'task-info'"
                ).fetchall(),
                [("completed",)],
            )
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM model_calls WHERE task_key = 'task-info'"
                ).fetchone()[0],
                4,
            )

    def test_task_info_repairs_two_different_business_errors(self):
        routes, runtime = candidate_routes()
        case_workspace = self.create_formal_target(self.workspace_root, routes)
        invalid_claim = task_info()
        invalid_claim["claims"][0]["text"] = "not continuous"
        missing_title = task_info()
        missing_title["patent_title"] = ""
        model = scripted_task_info_model(invalid_claim, missing_title, task_info())

        with mock.patch("patent_review.runner.build_model", return_value=model):
            result = _materialize_task_info(
                case_workspace / "workflow.sqlite",
                case_workspace,
                CASE_ID,
                None,
                routes["coordinator"],
                "formal",
                runtime["coordinator"],
            )

        self.assertEqual(result["patent_title"], task_info()["patent_title"])
        feedback = json.loads(
            (case_workspace / "attempts/task-info/attempt_001/validation_feedback_002.json")
            .read_text(encoding="utf-8")
        )
        self.assertEqual(feedback["error_code"], "required_text_empty")
        self.assertEqual(feedback["field"], "patent_title")
        self.assertIsNone(feedback["claim_number"])
        repair_message = json.loads(model.seen_messages[4][-1].content)
        self.assertEqual(
            repair_message["validation_feedback"]["error_code"],
            "required_text_empty",
        )
        self.assertEqual(len(model.seen_messages), 6)

    def test_task_info_claim_continuity_second_failure_stops_without_downstream_or_leak(self):
        routes, runtime = candidate_routes()
        case_workspace = self.create_formal_target(self.workspace_root, routes)
        private = "private-api-key https://private.invalid"
        invalid = task_info()
        invalid["claims"][0]["text"] = private
        model = scripted_task_info_model(invalid, invalid)

        with mock.patch("patent_review.runner.build_model", return_value=model):
            with self.assertRaisesRegex(M2Error, "business repair remained invalid"):
                _materialize_task_info(
                    case_workspace / "workflow.sqlite",
                    case_workspace,
                    CASE_ID,
                    None,
                    routes["coordinator"],
                    "formal",
                    runtime["coordinator"],
                )

        database = case_workspace / "workflow.sqlite"
        self.assertIsNone(current_selection(database, CASE_ID, "task-info"))
        self.assertIsNone(current_selection(database, CASE_ID, "feature"))
        self.assertFalse((case_workspace / "task_info.json").exists())
        self.assertNotIn(private.encode(), b"".join(
            path.read_bytes() for path in case_workspace.rglob("*") if path.is_file()
        ))
        with contextlib.closing(sqlite3.connect(database)) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT candidate_position, status, error_class FROM attempts WHERE task_key = 'task-info'"
                ).fetchall(),
                [(1, "failed", "task_info_validation_failed")],
            )
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM artifacts WHERE task_key = 'task-info' AND kind = 'validation_summary'"
                ).fetchone()[0],
                2,
            )

    def test_task_info_alias_conflict_does_not_trigger_business_repair(self):
        routes, runtime = candidate_routes()
        case_workspace = self.create_formal_target(self.workspace_root, routes)
        invalid = {**task_info(), "publication_number": "CN999999999A"}
        model = scripted_task_info_model(invalid)

        with mock.patch("patent_review.runner.build_model", return_value=model):
            with self.assertRaisesRegex(M2Error, "registered alias"):
                _materialize_task_info(
                    case_workspace / "workflow.sqlite",
                    case_workspace,
                    CASE_ID,
                    None,
                    routes["coordinator"],
                    "formal",
                    runtime["coordinator"],
                )

        database = case_workspace / "workflow.sqlite"
        self.assertIsNone(current_selection(database, CASE_ID, "task-info"))
        self.assertEqual(len(model.seen_messages), 2)
        with contextlib.closing(sqlite3.connect(database)) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT candidate_position, status, error_class FROM attempts WHERE task_key = 'task-info'"
                ).fetchall(),
                [(1, "failed", "task_info_validation_failed")],
            )
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM artifacts WHERE task_key = 'task-info' AND kind = 'validation_summary'"
                ).fetchone()[0],
                0,
            )

    def test_task_info_second_schema_failure_stops_without_selection_or_leak(self):
        routes, runtime = candidate_routes()
        case_workspace = self.create_formal_target(self.workspace_root, routes)
        private = "private-api-key https://private.invalid"
        invalid = {**task_info(), "applicant_type": private}
        model = scripted_task_info_model(invalid, invalid)

        with mock.patch("patent_review.runner.build_model", return_value=model):
            with self.assertRaisesRegex(M2Error, "repair remained invalid"):
                _materialize_task_info(
                    case_workspace / "workflow.sqlite",
                    case_workspace,
                    CASE_ID,
                    None,
                    routes["coordinator"],
                    "formal",
                    runtime["coordinator"],
                )

        database = case_workspace / "workflow.sqlite"
        self.assertIsNone(current_selection(database, CASE_ID, "task-info"))
        self.assertNotIn(private.encode(), b"".join(
            path.read_bytes() for path in case_workspace.rglob("*") if path.is_file()
        ))
        with contextlib.closing(sqlite3.connect(database)) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT candidate_position, status, error_class FROM attempts WHERE task_key = 'task-info'"
                ).fetchall(),
                [(1, "failed", "task_info_validation_failed")],
            )
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM artifacts WHERE task_key = 'task-info' AND kind = 'validation_summary'"
                ).fetchone()[0],
                2,
            )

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

    def test_formal_task_info_and_feature_use_real_candidate_objects_and_fallback_order(self):
        routes, runtime = candidate_routes()
        case_workspace = self.create_formal_target(self.workspace_root, routes)
        provider_by_model = {}
        constructed = []
        invoked = []

        def fake_build(candidate):
            model = object()
            provider_by_model[id(model)] = candidate.provider
            constructed.append((candidate.provider, id(model)))
            return model

        def task_info_factory(model, _workspace):
            provider = provider_by_model[id(model)]

            def invoke(_context):
                invoked.append(("task-info", provider))
                if provider == "opencodeGO":
                    raise ModelTechnicalError("model_timeout")
                return task_info()

            return invoke

        def feature_factory(model, _workspace):
            provider = provider_by_model[id(model)]

            def invoke(context):
                invoked.append(("feature", provider))
                if provider == "opencodeGO":
                    raise ModelTechnicalError("model_connection_failed")
                if provider == "volcengine_coding_plan":
                    raise ModelTechnicalError("model_server_failed")
                return feature_agent(context)

            return invoke

        with mock.patch("patent_review.runner.build_model", side_effect=fake_build), mock.patch(
            "patent_review.runner.create_langchain_task_info_builder",
            side_effect=task_info_factory,
        ), mock.patch(
            "patent_review.runner.create_langchain_feature_agent",
            side_effect=feature_factory,
        ):
            result = run_case(
                self.workspace_root,
                CASE_ID,
                fetch_sources={},
                execution_profile="formal",
                routes=routes,
                runtime_candidates=runtime,
            )

        self.assertEqual(result["status"], "feature_selected")
        self.assertEqual(invoked, [
            ("task-info", "opencodeGO"),
            ("task-info", "opencodeGO"),
            ("task-info", "volcengine_coding_plan"),
            ("feature", "opencodeGO"),
            ("feature", "opencodeGO"),
            ("feature", "volcengine_coding_plan"),
            ("feature", "packyapi"),
        ])
        self.assertEqual(len({model_id for _, model_id in constructed}), 7)
        database = case_workspace / "workflow.sqlite"
        with contextlib.closing(sqlite3.connect(database)) as connection:
            attempts = connection.execute(
                """
                SELECT task_key, attempt_id, candidate_position, status, error_class
                FROM attempts WHERE task_key IN ('task-info', 'feature')
                ORDER BY task_key DESC, attempt_id
                """
            ).fetchall()
            calls = connection.execute(
                """
                SELECT task_key, provider, candidate_position, route_step, status, error_class
                FROM model_calls WHERE task_key IN ('task-info', 'feature')
                ORDER BY task_key DESC, attempt_id, call_seq
                """
            ).fetchall()
            selected = connection.execute(
                """
                SELECT s.task_key, s.attempt_id, a.candidate_position, c.provider
                FROM task_selections AS s
                JOIN attempts AS a USING(case_id, task_key, attempt_id)
                JOIN route_candidates AS c
                  ON c.case_id = a.case_id AND c.task_key = a.task_key
                 AND c.execution_version = a.execution_version
                 AND c.position = a.candidate_position
                WHERE s.task_key IN ('task-info', 'feature') AND s.action = 'select'
                ORDER BY s.task_key DESC
                """
            ).fetchall()
        self.assertEqual(attempts, [
            ("task-info", "attempt_001", 1, "failed", "model_timeout"),
            ("task-info", "attempt_002", 1, "failed", "model_timeout"),
            ("task-info", "attempt_003", 2, "completed", None),
            ("feature", "attempt_001", 1, "failed", "model_connection_failed"),
            ("feature", "attempt_002", 1, "failed", "model_connection_failed"),
            ("feature", "attempt_003", 2, "failed", "model_server_failed"),
            ("feature", "attempt_004", 3, "completed", None),
        ])
        self.assertEqual(calls, [
            ("task-info", "opencodeGO", 1, "primary", "failed", "model_timeout"),
            ("task-info", "opencodeGO", 1, "retry", "failed", "model_timeout"),
            ("task-info", "volcengine_coding_plan", 2, "fallback", "completed", None),
            ("feature", "opencodeGO", 1, "primary", "failed", "model_connection_failed"),
            ("feature", "opencodeGO", 1, "retry", "failed", "model_connection_failed"),
            ("feature", "volcengine_coding_plan", 2, "fallback", "failed", "model_server_failed"),
            ("feature", "packyapi", 3, "fallback", "completed", None),
        ])
        self.assertEqual(selected, [
            ("task-info", "attempt_003", 2, "volcengine_coding_plan"),
            ("feature", "attempt_004", 3, "packyapi"),
        ])
        persisted = b"".join(
            path.read_bytes() for path in case_workspace.rglob("*") if path.is_file()
        )
        for values in runtime.values():
            for private in values:
                self.assertNotIn(private.api_key.encode(), persisted)
                self.assertNotIn(private.base_url.encode(), persisted)
                self.assertNotIn(private.api_key, json.dumps(routes))
                self.assertNotIn(private.base_url, json.dumps(routes))

    def test_unavailable_model_alias_is_failed_then_falls_back_without_running_rows(self):
        def configured(*, all_unavailable: bool):
            routes, runtime = candidate_routes()
            route = routes["coordinator"]
            unavailable = range(3) if all_unavailable else (0,)
            for position in unavailable:
                route["candidates"][position]["model"] = None
                route["candidates"][position]["compatibility_error"] = (
                    "model_alias_unavailable"
                )
            route["primary_model"] = route["candidates"][0]["model_alias"]
            route["fallback_model"] = (
                route["candidates"][1]["model"]
                or route["candidates"][1]["model_alias"]
            )
            route["config_sha256"] = hashlib.sha256(
                f"unavailable-{all_unavailable}".encode()
            ).hexdigest()
            runtime["coordinator"] = [
                replace(
                    candidate,
                    model=None if position in unavailable else candidate.model,
                    compatibility_error=(
                        "model_alias_unavailable"
                        if position in unavailable
                        else candidate.compatibility_error
                    ),
                    config_sha256=route["config_sha256"],
                )
                for position, candidate in enumerate(runtime["coordinator"])
            ]
            return routes, runtime

        routes, runtime = configured(all_unavailable=False)
        case_workspace = self.create_formal_target(self.workspace_root, routes)
        built = []

        def fake_build(candidate):
            built.append(candidate.provider)
            return build_model(candidate) if candidate.model is None else object()

        with mock.patch(
            "patent_review.runner.build_model", side_effect=fake_build
        ), mock.patch(
            "patent_review.runner.create_langchain_task_info_builder",
            return_value=lambda _context: task_info(),
        ):
            result = run_case(
                self.workspace_root,
                CASE_ID,
                fetch_sources={},
                execution_profile="formal",
                routes=routes,
                runtime_candidates={"coordinator": runtime["coordinator"]},
            )
        self.assertEqual(result["status"], "blocked_feature_agent")
        self.assertEqual(built, ["opencodeGO", "volcengine_coding_plan"])
        with contextlib.closing(
            sqlite3.connect(case_workspace / "workflow.sqlite")
        ) as connection:
            attempts = connection.execute(
                """
                SELECT attempt_id, candidate_position, status, error_class
                FROM attempts WHERE task_key = 'task-info' ORDER BY attempt_id
                """
            ).fetchall()
            calls = connection.execute(
                """
                SELECT provider, model, candidate_position, status, error_class
                FROM model_calls WHERE task_key = 'task-info' ORDER BY attempt_id
                """
            ).fetchall()
            selected = connection.execute(
                """
                SELECT attempt_id FROM task_selections
                WHERE task_key = 'task-info' AND action = 'select'
                """
            ).fetchone()
            compatibility = connection.execute(
                """
                SELECT compatibility_error FROM route_candidates
                WHERE task_key = 'task-info' AND position = 1
                """
            ).fetchone()
        self.assertEqual(attempts, [
            ("attempt_001", 1, "failed", "model_configuration_failed"),
            ("attempt_002", 2, "completed", None),
        ])
        self.assertEqual(calls, [
            ("opencodeGO", "deepseek_pro", 1, "failed", "model_configuration_failed"),
            ("volcengine_coding_plan", "coordinator-volcengine_coding_plan-model", 2, "completed", None),
        ])
        self.assertEqual(selected, ("attempt_002",))
        self.assertEqual(compatibility, ("model_alias_unavailable",))

        all_root = Path(self.temporary.name) / "all-unavailable"
        routes, runtime = configured(all_unavailable=True)
        case_workspace = self.create_formal_target(all_root, routes)
        with mock.patch(
            "patent_review.runner.build_model", side_effect=fake_build
        ), mock.patch(
            "patent_review.runner.create_langchain_task_info_builder"
        ) as factory:
            with self.assertRaisesRegex(M2Error, "all task-info model candidates"):
                run_case(
                    all_root,
                    CASE_ID,
                    fetch_sources={},
                    execution_profile="formal",
                    routes=routes,
                    runtime_candidates={"coordinator": runtime["coordinator"]},
                )
        factory.assert_not_called()
        with contextlib.closing(
            sqlite3.connect(case_workspace / "workflow.sqlite")
        ) as connection:
            self.assertEqual(
                connection.execute(
                    """
                    SELECT count(*) FROM attempts
                    WHERE task_key = 'task-info' AND status = 'running'
                    """
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                connection.execute(
                    """
                    SELECT model, candidate_position, status, error_class
                    FROM model_calls WHERE task_key = 'task-info' ORDER BY attempt_id
                    """
                ).fetchall(),
                [
                    ("deepseek_pro", 1, "failed", "model_configuration_failed"),
                    ("deepseek_pro", 2, "failed", "model_configuration_failed"),
                    ("deepseek_pro", 3, "failed", "model_configuration_failed"),
                ],
            )

    def test_private_candidates_are_bound_to_frozen_config_before_attempt(self):
        routes, runtime = candidate_routes()
        rotated_key = "rotated-private-key"
        rotated = [
            replace(candidate, api_key=rotated_key)
            for candidate in runtime["coordinator"]
        ]
        self.assertEqual(
            [position for position, _, _ in _runtime_candidate_pairs(
                routes["coordinator"], rotated
            )],
            [1, 2, 3],
        )

        case_workspace = self.create_formal_target(self.workspace_root, routes)
        endpoint = "https://different-private-endpoint.invalid/v1"
        endpoint_key = "different-private-key"
        changed_hash = hashlib.sha256(b"different private endpoint").hexdigest()
        mismatched = [
            replace(
                candidate,
                base_url=endpoint,
                api_key=endpoint_key,
                config_sha256=changed_hash,
            )
            for candidate in runtime["coordinator"]
        ]
        with mock.patch("patent_review.runner.build_model") as constructor:
            with self.assertRaisesRegex(
                M2Error, "private model candidates do not match the frozen route"
            ) as error:
                run_case(
                    self.workspace_root,
                    CASE_ID,
                    fetch_sources={},
                    execution_profile="formal",
                    routes=routes,
                    runtime_candidates={"coordinator": mismatched},
                )
        constructor.assert_not_called()
        self.assertNotIn(endpoint, str(error.exception))
        self.assertNotIn(endpoint_key, str(error.exception))
        with contextlib.closing(
            sqlite3.connect(case_workspace / "workflow.sqlite")
        ) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM attempts WHERE task_key = 'task-info'"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM model_calls WHERE task_key = 'task-info'"
                ).fetchone()[0],
                0,
            )
        persisted = b"".join(
            path.read_bytes() for path in case_workspace.rglob("*") if path.is_file()
        )
        self.assertNotIn(endpoint.encode(), persisted)
        self.assertNotIn(endpoint_key.encode(), persisted)

    def test_candidate_aware_schema_validator_and_business_failures_never_fallback(self):
        routes, runtime = candidate_routes()
        cases = {
            "schema": lambda _context: (_ for _ in ()).throw(
                ValueError("private response body from https://private.invalid")
            ),
            "business": lambda _context: (_ for _ in ()).throw(
                M2Error("business contract failed")
            ),
            "validator": lambda _context: {"invalid": True},
        }
        for name, invoke in cases.items():
            with self.subTest(name=name):
                workspace_root = Path(self.temporary.name) / name
                case_workspace = self.create_formal_target(workspace_root, routes)
                built = []

                def fake_build(candidate):
                    built.append(candidate.provider)
                    return object()

                with mock.patch(
                    "patent_review.runner.build_model", side_effect=fake_build
                ), mock.patch(
                    "patent_review.runner.create_langchain_task_info_builder",
                    return_value=invoke,
                ):
                    with self.assertRaises(M2Error) as error:
                        run_case(
                            workspace_root,
                            CASE_ID,
                            fetch_sources={},
                            execution_profile="formal",
                            routes=routes,
                            runtime_candidates=runtime,
                        )
                self.assertEqual(built, ["opencodeGO"])
                self.assertNotIn("private response body", str(error.exception))
                self.assertNotIn("https://private.invalid", str(error.exception))
                with contextlib.closing(
                    sqlite3.connect(case_workspace / "workflow.sqlite")
                ) as connection:
                    attempts = connection.execute(
                        """
                        SELECT candidate_position, status, error_class
                        FROM attempts WHERE task_key = 'task-info'
                        """
                    ).fetchall()
                    calls = connection.execute(
                        """
                        SELECT candidate_position, status, error_class
                        FROM model_calls WHERE task_key = 'task-info'
                        """
                    ).fetchall()
                expected_attempt_error = (
                    "task_info_validation_failed" if name == "validator" else "model_output_failed"
                )
                expected_call = (
                    (1, "completed", None)
                    if name == "validator" else (1, "failed", "model_output_failed")
                )
                self.assertEqual(attempts, [(1, "failed", expected_attempt_error)])
                self.assertEqual(calls, [expected_call])

    def test_all_technical_candidates_fail_without_switching_model_alias(self):
        routes, runtime = candidate_routes()
        case_workspace = self.create_formal_target(self.workspace_root, routes)
        built = []

        def fake_build(candidate):
            built.append((candidate.provider, candidate.model_alias))
            return object()

        def failed_factory(_model, _workspace):
            return lambda _context: (_ for _ in ()).throw(
                ModelTechnicalError("model_connection_failed")
            )

        with mock.patch(
            "patent_review.runner.build_model", side_effect=fake_build
        ), mock.patch(
            "patent_review.runner.create_langchain_task_info_builder",
            side_effect=failed_factory,
        ):
            with self.assertRaisesRegex(M2Error, "all task-info model candidates"):
                run_case(
                    self.workspace_root,
                    CASE_ID,
                    fetch_sources={},
                    execution_profile="formal",
                    routes=routes,
                    runtime_candidates=runtime,
                )
        self.assertEqual(built, [
            ("opencodeGO", "deepseek_pro"),
            ("opencodeGO", "deepseek_pro"),
            ("volcengine_coding_plan", "deepseek_pro"),
            ("packyapi", "deepseek_pro"),
        ])
        database = case_workspace / "workflow.sqlite"
        self.assertIsNone(current_selection(database, CASE_ID, "task-info"))
        with contextlib.closing(sqlite3.connect(database)) as connection:
            self.assertEqual(
                connection.execute(
                    """
                    SELECT candidate_position, status, error_class
                    FROM attempts WHERE task_key = 'task-info' ORDER BY attempt_id
                    """
                ).fetchall(),
                [
                    (1, "failed", "model_connection_failed"),
                    (1, "failed", "model_connection_failed"),
                    (2, "failed", "model_connection_failed"),
                    (3, "failed", "model_connection_failed"),
                ],
            )

    def test_formal_cli_resume_passes_private_candidates_into_model_path(self):
        routes, runtime = candidate_routes()
        self.create_formal_target(self.workspace_root, routes)
        provider_by_model = {}
        models = []

        def fake_build(candidate):
            model = object()
            provider_by_model[id(model)] = candidate.provider
            models.append(model)
            return model

        def task_info_factory(model, _workspace):
            self.assertEqual(provider_by_model[id(model)], "opencodeGO")
            return lambda _context: task_info()

        def feature_factory(model, _workspace):
            self.assertEqual(provider_by_model[id(model)], "opencodeGO")
            return feature_agent

        output = io.StringIO()
        with mock.patch(
            "patent_review.cli.load_runtime_config", return_value=(routes, runtime)
        ), mock.patch(
            "patent_review.runner.build_model", side_effect=fake_build
        ), mock.patch(
            "patent_review.runner.create_langchain_task_info_builder",
            side_effect=task_info_factory,
        ), mock.patch(
            "patent_review.runner.create_langchain_feature_agent",
            side_effect=feature_factory,
        ), contextlib.redirect_stdout(output):
            self.assertEqual(cli.main([
                "case", "resume", CASE_ID,
                "--workspace-root", str(self.workspace_root),
            ]), 0)
        self.assertEqual(json.loads(output.getvalue())["status"], "feature_selected")
        self.assertEqual(len(models), 2)
        self.assertIsNot(models[0], models[1])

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

    def test_task_info_factory_uses_selected_file_without_checkpoint(self):
        captured = {}

        class Graph:
            def invoke(self, value, config=None):
                captured["invoke"] = value
                captured["tool_result"] = captured["tools"][0](
                    "attempts/target/fulltext.md"
                )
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
        fulltext = case_workspace / "attempts" / "target" / "fulltext.md"
        fulltext.parent.mkdir(parents=True)
        fulltext.write_text("private target text", encoding="utf-8")
        database = case_workspace / "workflow.sqlite"
        route = FORMAL_ROUTES["coordinator"]
        attempt_id, _ = _start_attempt(
            database, case_workspace, CASE_ID, "task-info", "coordinator", route
        )
        with mock.patch.dict(sys.modules, {
            "langchain": langchain,
            "langchain.agents": agents,
            "langsmith": langsmith,
        }):
            builder = create_langchain_task_info_builder("fake-model", case_workspace)
            result = builder({
                "case_id": CASE_ID,
                "aliases": [CASE_ID, APPLICATION_ID],
                "target_fetch_result": {"status": "success"},
                "target_fulltext_path": "attempts/target/fulltext.md",
                "target_fulltext_sha256": "b" * 64,
                "execution_profile": "fixture",
                "_candidate_position": 1,
                "_database": database,
                "_attempt_id": attempt_id,
                "_route_snapshot": route,
            })
        terminate_attempt(database, CASE_ID, "task-info", attempt_id, "cancelled")

        self.assertEqual(result, {"schema_version": 1})
        self.assertEqual(captured["tool_result"], "private target text")
        self.assertIs(captured["checkpointer"], False)
        self.assertIsNone(captured["store"])
        self.assertEqual(captured["tracing"], {"enabled": False})
        schema = captured["response_format"].schema_specs[0].json_schema
        self.assertFalse(schema["additionalProperties"])
        self.assertFalse(schema["$defs"]["ClaimSchema"]["additionalProperties"])
        self.assertEqual(
            schema["properties"]["applicant_type"]["enum"],
            ["university", "research_institute", "enterprise", "individual", "unknown"],
        )
        self.assertNotIn(b"private target text", database.read_bytes())

    def test_feature_and_task_info_factories_parse_only_strict_json_text(self):
        feature = {
            "retrieval_contract_version": 3,
            "feature_scope": "claim_only",
            "task_id": CASE_ID,
            "task_key": "feature",
            "attempt_id": "attempt_001",
            "publication_number": CASE_ID,
            "task_info_file": "task_info.json",
            "task_info_sha256": "a" * 64,
            "claims_sha256": "b" * 64,
            "atomic_features": [],
            "claim_feature_sets": [],
        }
        cases = (
            (
                create_langchain_feature_agent,
                feature,
                {"case_id": CASE_ID, "task_info_path": "task_info.json"},
            ),
            (
                create_langchain_task_info_builder,
                task_info(),
                {
                    "case_id": CASE_ID,
                    "aliases": [CASE_ID, APPLICATION_ID],
                    "target_fetch_result": {"status": "success"},
                    "target_fulltext_path": "attempts/target/fulltext.md",
                    "target_fulltext_sha256": "b" * 64,
                },
            ),
        )

        @contextlib.contextmanager
        def tracing_context(**_kwargs):
            yield

        def invoke(factory, context, content):
            class Graph:
                def invoke(self, *_args, **_kwargs):
                    return {"messages": [AIMessage(content=content)]}

            with mock.patch(
                "langchain.agents.create_agent", return_value=Graph()
            ), mock.patch("langsmith.tracing_context", tracing_context):
                return factory("fake-model", self.workspace_root)(context)

        for factory, value, context in cases:
            payload = json.dumps(value, ensure_ascii=False)
            version_field = (
                "retrieval_contract_version"
                if "retrieval_contract_version" in value else "schema_version"
            )
            for content in (payload, f"```json\n{payload}\n```"):
                with self.subTest(factory=factory.__name__, valid=content[:8]):
                    self.assertEqual(invoke(factory, context, content), value)
            for content in (
                "[]",
                f"prefix {payload}",
                json.dumps({**value, "extra": True}, ensure_ascii=False),
                json.dumps({**value, version_field: "bad"}, ensure_ascii=False),
            ):
                with self.subTest(factory=factory.__name__, invalid=content[:8]):
                    with self.assertRaises(M2Error):
                        invoke(factory, context, content)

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
        missing = Path(self.temporary.name) / "missing-secrets.toml"
        with mock.patch.dict("os.environ", {}, clear=True), contextlib.redirect_stderr(error):
            with self.assertRaises(SystemExit) as status:
                cli.main(
                    [
                        "case",
                        "create",
                        APPLICATION_ID,
                        "--workspace-root",
                        str(self.workspace_root),
                        "--secrets-file",
                        str(missing),
                    ]
                )
        self.assertEqual(status.exception.code, 2)
        self.assertIn(f"cannot load configuration file: {missing}", error.getvalue())


if __name__ == "__main__":
    unittest.main()
