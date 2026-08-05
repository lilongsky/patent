import contextlib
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
from patent_review.db import current_selection  # noqa: E402
from patent_review.runner import (  # noqa: E402
    M2Error,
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
        self.assertEqual(attempts, [("failed", "runner_interrupted"), ("completed", None)])
        self.assertEqual(tools[0], ("google_patents_pdf", "interrupted", "runner_interrupted"))
        self.assertEqual(tools[1], ("google_patents_html", "completed", None))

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
        self.assertEqual(attempts, [("failed", "feature_agent_failed")])
        self.assertIsNone(current_selection(case_workspace / "workflow.sqlite", CASE_ID, "feature"))

    def test_feature_factory_uses_create_agent_without_checkpoint(self):
        captured = {}

        class Graph:
            def invoke(self, value):
                captured["invoke"] = value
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
        case_workspace = Path(self.temporary.name) / "case"
        case_workspace.mkdir()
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
            })

        self.assertEqual(result, {"schema_version": 1})
        self.assertIs(captured["checkpointer"], False)
        self.assertIsNone(captured["store"])
        self.assertEqual(captured["tracing"], {"enabled": False})
        self.assertEqual(captured["invoke"]["messages"][0]["role"], "user")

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


if __name__ == "__main__":
    unittest.main()
