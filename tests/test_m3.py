import contextlib
import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from patent_review import cli  # noqa: E402
from patent_review.artifacts import sha256_file  # noqa: E402
from patent_review.db import current_selection  # noqa: E402
from patent_review.runner import (  # noqa: E402
    M2Error,
    SafetyCircuitBreaker,
    _execution_routes,
    _invoke_candidate_model,
    _record_model_end,
    _record_model_start,
    create_case_from_identifier,
    run_case,
)


CASE_ID = "CN115600578A"
APPLICATION_ID = "CN202211394832.7"
DOC_ID = "EP3416029A1"
CLAIM = "1. 一种对象处理方法，包括：获取对象数据。"
TARGET_TEXT = f"""# 测试专利

Publication number: {CASE_ID}
Application number: {APPLICATION_ID}

## Abstract

用于测试的摘要。

## Description

这里是完整说明书。

## Claims

{CLAIM}
"""
CANDIDATE = {
    "doc_id": DOC_ID,
    "title": "Prior object processing",
    "abstract": "Obtaining and processing object data.",
    "publication_date": "20200102",
}


def identity():
    return {
        "status": "confirmed",
        "publication_number": CASE_ID,
        "application_number": APPLICATION_ID,
        "evidence_ref": "fixture://identity",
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
        "claims": [{"claim_number": 1, "text": CLAIM}],
        "priority_dates": ["20220102"],
        "filing_date": "20221108",
        "publication_date": "20230113",
        "prior_art_cutoff_date": "20220102",
    }


def feature(context):
    return {
        "schema_version": 1,
        "case_id": context["case_id"],
        "task_key": "feature",
        "selected_target_fulltext": context["target_fulltext_path"],
        "selected_task_info_file": "task_info.json",
        "task_info_sha256": context["task_info_sha256"],
        "features": [{
            "feature_id": "F1",
            "feature_text": "获取对象数据",
            "source_claim": 1,
            "source_claim_type": "independent",
            "source_claim_category": "method",
        }],
        "claim_relations": [],
    }


def agents(*, search_calls=1, fetch_calls=1, selected_doc=DOC_ID, comparisons=None,
           screen_decision="selected"):
    comparisons = comparisons or [{
        "feature_id": "F1", "conclusion": "disclosed", "evidence": "Object data is obtained."
    }]

    def search(context):
        context["read_file"](context["task_info_path"])
        context["read_file"](context["feature_path"])
        first = None
        for index in range(search_calls):
            receipt = context["epo_search"](f"ti=object-{index}")
            if first is None and receipt.get("candidates"):
                first = receipt["candidates"][0]["doc_id"]
        return {"selected_doc_id": selected_doc if selected_doc is not None else first}

    def screen(context):
        context["read_file"](context["search_path"])
        return {
            "decision": screen_decision,
            "doc_id": (
                context["search_result"]["candidate"]["doc_id"]
                if screen_decision == "selected" else None
            ),
        }

    def fetch(context):
        context["read_file"](context["screen_path"])
        for _ in range(fetch_calls):
            context["fetch"](context["doc_id"])
        return {"doc_id": context["doc_id"]}

    def compare(context):
        for path, _sha256 in context["packet"]["inputs"].values():
            context["read_file"](path)
        return {"feature_comparisons": comparisons}

    return {"search": search, "screen": screen, "fetch": fetch, "compare": compare}


class M3Test(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.workspace_root = Path(self.temporary.name) / "workspace"
        create_case_from_identifier(
            self.workspace_root, APPLICATION_ID, {"google_patents": lambda _value: identity()}
        )
        result = run_case(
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
                    "claims": CLAIM,
                },
                "fulltext": TARGET_TEXT,
                "evidence_ref": "fixture://target",
            }},
            task_info_builder=lambda _context: task_info(),
            feature_agent=feature,
        )
        self.assertEqual(result["status"], "feature_selected")
        self.workspace = self.workspace_root / CASE_ID
        self.database = self.workspace / "workflow.sqlite"

    def tearDown(self):
        self.temporary.cleanup()

    @staticmethod
    def search_success(_query):
        return {"status": "success", "results": [CANDIDATE], "total_results": 1}

    @staticmethod
    def fetch_success(_context):
        return {
            "status": "success",
            "doc_id": DOC_ID,
            "evidence_ref": "fixture://epo-fulltext",
            "raw_fulltext": "Original patent fulltext for object data.",
            "fulltext": "# Fulltext\n\nObject data is obtained and processed.",
        }

    def run_m3(self, **overrides):
        values = {
            "m3_agents": agents(),
            "epo_search": self.search_success,
            "compare_fetch_source": self.fetch_success,
        }
        values.update(overrides)
        return run_case(
            self.workspace_root, CASE_ID, fetch_sources={}, **values
        )

    def test_single_candidate_vertical_chain_binds_artifacts_selections_and_telemetry(self):
        result = self.run_m3()
        self.assertEqual(result, {
            "case_id": CASE_ID,
            "status": "compare_selected",
            "task_key": f"compare:{DOC_ID}",
        })
        for task_key in (
            "search:round_001", "screen:round_001", f"fetch:{DOC_ID}", f"compare:{DOC_ID}"
        ):
            selected = current_selection(self.database, CASE_ID, task_key)
            self.assertIsNotNone(selected)
            self.assertEqual(
                sha256_file(self.workspace / selected["artifact_path"])[0],
                selected["artifact_sha256"],
            )
        compare_selection = current_selection(self.database, CASE_ID, f"compare:{DOC_ID}")
        compare = json.loads(
            (self.workspace / compare_selection["artifact_path"]).read_text(encoding="utf-8")
        )
        packet = json.loads((self.workspace / compare["packet_path"]).read_text(encoding="utf-8"))
        self.assertEqual(compare["source_doc_id"], DOC_ID)
        self.assertEqual(
            compare["input_hashes"],
            {key: value[1] for key, value in packet["inputs"].items()},
        )
        search_selection = current_selection(self.database, CASE_ID, "search:round_001")
        search = json.loads(
            (self.workspace / search_selection["artifact_path"]).read_text(encoding="utf-8")
        )
        self.assertEqual(search["coverage_barrier"], "open")
        with contextlib.closing(sqlite3.connect(self.database)) as connection:
            calls = connection.execute(
                """
                SELECT t.role, m.model, m.reasoning_effort_requested, m.provider,
                       a.execution_version
                FROM model_calls AS m
                JOIN tasks AS t USING(case_id, task_key)
                JOIN attempts AS a USING(case_id, task_key, attempt_id)
                WHERE t.role IN ('search', 'screen', 'fetch', 'compare')
                ORDER BY CASE t.role WHEN 'search' THEN 1 WHEN 'screen' THEN 2
                                      WHEN 'fetch' THEN 3 ELSE 4 END
                """
            ).fetchall()
            tool_rows = connection.execute(
                """SELECT tool_name, status, result_summary_json FROM tool_calls
                   WHERE task_key LIKE 'search:%' OR task_key LIKE 'screen:%'
                      OR task_key LIKE 'fetch:%' OR task_key LIKE 'compare:%'"""
            ).fetchall()
        tools = [(name, status) for name, status, _summary in tool_rows]
        summaries = {
            name: json.loads(summary) for name, _status, summary in tool_rows
            if name in {"epo_search", "fetch"}
        }
        self.assertEqual(calls, [
            ("search", "deepseek_pro", "high", "local-fixture", 1),
            ("screen", "deepseek_pro", "max", "local-fixture", 1),
            ("fetch", "deepseek_flash", "high", "local-fixture", 1),
            ("compare", "deepseek_pro", "max", "local-fixture", 1),
        ])
        self.assertIn(("epo_search", "completed"), tools)
        self.assertIn(("fetch", "completed"), tools)
        self.assertGreaterEqual(tools.count(("read_file", "completed")), 9)
        self.assertEqual(set(summaries["epo_search"]), {
            "status", "candidate_count", "receipt_path", "receipt_sha256",
        })
        self.assertEqual(set(summaries["fetch"]), {
            "status", "doc_id", "receipt_path", "receipt_sha256",
        })
        self.assertEqual(summaries["epo_search"]["candidate_count"], 1)
        self.assertEqual(summaries["fetch"]["doc_id"], DOC_ID)
        for summary in summaries.values():
            self.assertEqual(
                sha256_file(self.workspace / summary["receipt_path"])[0],
                summary["receipt_sha256"],
            )
        persisted_summary = json.dumps(summaries, ensure_ascii=False)
        for raw_value in (
            "ti=object-0", CANDIDATE["title"], CANDIDATE["abstract"], "fixture://epo-fulltext",
        ):
            self.assertNotIn(raw_value, persisted_summary)

    def test_search_24th_call_is_partial_and_keeps_coverage_open(self):
        source_calls = 0

        def source(query):
            nonlocal source_calls
            source_calls += 1
            return self.search_success(query) if source_calls == 1 else {
                "status": "failed", "error": "offline_miss"
            }

        result = self.run_m3(m3_agents=agents(search_calls=24), epo_search=source)
        self.assertEqual(result["status"], "compare_selected")
        selected = current_selection(self.database, CASE_ID, "search:round_001")
        value = json.loads((self.workspace / selected["artifact_path"]).read_text(encoding="utf-8"))
        self.assertEqual((source_calls, value["status"], value["coverage_barrier"]), (24, "partial", "open"))
        with contextlib.closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM tool_calls WHERE task_key = 'search:round_001' AND tool_name = 'epo_search'"
            ).fetchone()[0], 24)

    def test_search_24_failures_create_no_selection(self):
        with self.assertRaisesRegex(M2Error, "selected no candidate"):
            self.run_m3(
                m3_agents=agents(search_calls=24),
                epo_search=lambda _query: {"status": "failed", "error": "offline_miss"},
            )
        self.assertIsNone(current_selection(self.database, CASE_ID, "search:round_001"))
        with contextlib.closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM tool_calls WHERE task_key = 'search:round_001' AND tool_name = 'epo_search'"
            ).fetchone()[0], 24)

    def test_search_non_string_doc_id_is_ignored_and_tool_ends(self):
        invalid = {**CANDIDATE, "doc_id": 123}
        with self.assertRaisesRegex(M2Error, "selected no candidate"):
            self.run_m3(epo_search=lambda _query: {"status": "success", "results": [invalid]})
        with contextlib.closing(sqlite3.connect(self.database)) as connection:
            status, raw_summary = connection.execute(
                """SELECT status, result_summary_json FROM tool_calls
                   WHERE task_key = 'search:round_001' AND tool_name = 'epo_search'"""
            ).fetchone()
        summary = json.loads(raw_summary)
        self.assertEqual(status, "completed")
        self.assertEqual(summary["candidate_count"], 0)
        self.assertEqual(set(summary), {
            "status", "candidate_count", "receipt_path", "receipt_sha256",
        })

    def test_screen_rejection_is_selected_without_starting_fetch(self):
        result = self.run_m3(m3_agents=agents(screen_decision="rejected"))
        self.assertEqual(result["status"], "screen_rejected")
        self.assertIsNotNone(current_selection(self.database, CASE_ID, "screen:round_001"))
        with contextlib.closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key LIKE 'fetch:%'"
            ).fetchone()[0], 0)

    def test_fetch_eight_failures_block_compare_and_redact_error_body(self):
        secret = "sk-private https://private.example.invalid/internal third party body"
        source_calls = 0

        def failed(_context):
            nonlocal source_calls
            source_calls += 1
            return {"status": "failed", "error": secret}

        with self.assertRaisesRegex(M2Error, "no valid exact-match fulltext"):
            self.run_m3(
                m3_agents=agents(fetch_calls=8), compare_fetch_source=failed
            )
        self.assertEqual(source_calls, 8)
        self.assertIsNone(current_selection(self.database, CASE_ID, f"fetch:{DOC_ID}"))
        self.assertIsNone(current_selection(self.database, CASE_ID, f"compare:{DOC_ID}"))
        with contextlib.closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM tool_calls WHERE task_key = ? AND tool_name = 'fetch'",
                (f"fetch:{DOC_ID}",),
            ).fetchone()[0], 8)
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key = ?",
                (f"compare:{DOC_ID}",),
            ).fetchone()[0], 0)
            summaries = connection.execute(
                "SELECT result_summary_json FROM tool_calls WHERE task_key = ? AND tool_name = 'fetch'",
                (f"fetch:{DOC_ID}",),
            ).fetchall()
        self.assertNotIn(secret, "".join(row[0] for row in summaries))
        persisted = b"".join(path.read_bytes() for path in self.workspace.rglob("*") if path.is_file())
        self.assertNotIn(secret.encode(), persisted)

    def test_resume_skips_calls_and_tampered_fulltext_fails_closed(self):
        counts = {"search": 0, "fetch": 0}

        def search(query):
            counts["search"] += 1
            return self.search_success(query)

        def fetch(context):
            counts["fetch"] += 1
            return self.fetch_success(context)

        self.run_m3(epo_search=search, compare_fetch_source=fetch)
        resumed = run_case(
            self.workspace_root, CASE_ID, fetch_sources={}, resume=True,
            m3_agents=agents(), epo_search=search, compare_fetch_source=fetch,
        )
        self.assertEqual(resumed["status"], "compare_selected")
        self.assertEqual(counts, {"search": 1, "fetch": 1})
        fetch_selection = current_selection(self.database, CASE_ID, f"fetch:{DOC_ID}")
        fetch_result = json.loads(
            (self.workspace / fetch_selection["artifact_path"]).read_text(encoding="utf-8")
        )
        fulltext = self.workspace / fetch_result["fulltext_path"]
        os.chmod(fulltext, 0o644)
        fulltext.write_text("tampered", encoding="utf-8")
        with self.assertRaisesRegex(M2Error, "hash mismatch"):
            run_case(
                self.workspace_root, CASE_ID, fetch_sources={}, resume=True,
                m3_agents=agents(), epo_search=search, compare_fetch_source=fetch,
            )
        self.assertEqual(counts, {"search": 1, "fetch": 1})

    def test_invalid_search_selection_and_capacity_wait_create_no_attempt(self):
        with self.assertRaisesRegex(M2Error, "selected no candidate"):
            self.run_m3(m3_agents=agents(selected_doc="EP9999999A1"))
        self.assertIsNone(current_selection(self.database, CASE_ID, "search:round_001"))

        semaphore = threading.BoundedSemaphore(1)
        semaphore.acquire()
        capacities = {
            "search": semaphore,
            "screen": threading.BoundedSemaphore(3),
            "fetch": threading.BoundedSemaphore(10),
            "compare": threading.BoundedSemaphore(10),
        }
        outcome = {}

        def run():
            try:
                outcome["result"] = self.run_m3()
            except BaseException as error:
                outcome["error"] = error

        with mock.patch("patent_review.runner._m3_capacities", return_value=capacities):
            worker = threading.Thread(target=run)
            worker.start()
            for _ in range(100):
                with contextlib.closing(sqlite3.connect(self.database)) as connection:
                    attempts = connection.execute(
                        "SELECT count(*) FROM attempts WHERE task_key = 'search:round_001'"
                    ).fetchone()[0]
                if worker.is_alive():
                    break
                time.sleep(0.001)
            self.assertTrue(worker.is_alive())
            self.assertEqual(attempts, 1)  # only the earlier failed validation attempt
            semaphore.release()
            worker.join(10)
        self.assertNotIn("error", outcome)
        self.assertEqual(outcome["result"]["status"], "compare_selected")

    def test_100_model_call_breaker_terminates_without_fallback(self):
        routes = _execution_routes("fixture", None)
        route = routes["search"]

        def invoke(context):
            for call_seq in range(1, 102):
                started = _record_model_start(
                    self.database, CASE_ID, "search:breaker", context["_attempt_id"],
                    call_seq, route, "a" * 64,
                )
                _record_model_end(
                    self.database, CASE_ID, "search:breaker", context["_attempt_id"],
                    call_seq, started,
                )

        invoke._records_model_calls = True
        with self.assertRaises(SafetyCircuitBreaker):
            _invoke_candidate_model(
                self.database, self.workspace, CASE_ID, "search:breaker", "search",
                route, "a" * 64, {"case_id": CASE_ID}, fixed_invoke=invoke,
                runtime_candidates=None, factory=lambda _model, _workspace: invoke,
            )
        with contextlib.closing(sqlite3.connect(self.database)) as connection:
            attempt = connection.execute(
                "SELECT status, error_class FROM attempts WHERE task_key = 'search:breaker'"
            ).fetchone()
            calls = connection.execute(
                "SELECT count(*), count(DISTINCT provider) FROM model_calls WHERE task_key = 'search:breaker'"
            ).fetchone()
        self.assertEqual(attempt, ("failed", "safety_circuit_breaker"))
        self.assertEqual(calls, (100, 1))

    def test_cli_run_and_resume_continue_the_same_offline_chain(self):
        fixture = Path(self.temporary.name) / "m3.json"
        fixture.write_text(json.dumps({"m3": {
            "query": "ti=object",
            "search_response": self.search_success("ti=object"),
            "fetch_response": self.fetch_success({"doc_id": DOC_ID}),
            "comparisons": [{
                "feature_id": "F1", "conclusion": "disclosed", "evidence": "Object data."
            }],
        }}), encoding="utf-8")
        output = io.StringIO()
        common = [
            CASE_ID, "--fixture", str(fixture),
            "--workspace-root", str(self.workspace_root),
        ]
        with contextlib.redirect_stdout(output):
            self.assertEqual(cli.main(["case", "run", *common]), 0)
            self.assertEqual(cli.main(["case", "resume", *common]), 0)
        self.assertEqual(
            [json.loads(line)["status"] for line in output.getvalue().splitlines()],
            ["compare_selected", "compare_selected"],
        )


if __name__ == "__main__":
    unittest.main()
