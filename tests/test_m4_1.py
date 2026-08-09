import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from patent_review.artifacts import sha256_file
from patent_review.cli import build_parser
from patent_review.db import clear_selection, current_selection
from patent_review.runner import (
    _m3_state,
    _m4_1_coverage_snapshot,
    create_case_from_identifier,
    run_case,
)
from tests.test_m3 import (
    APPLICATION_ID,
    CASE_ID,
    CLAIM,
    DOC_ID,
    TARGET_TEXT,
    identity,
    task_info,
)


SECOND_DOC_ID = "US20220342884A1"


def two_features(context):
    return {
        "schema_version": 1,
        "case_id": context["case_id"],
        "task_key": "feature",
        "selected_target_fulltext": context["target_fulltext_path"],
        "selected_task_info_file": "task_info.json",
        "task_info_sha256": context["task_info_sha256"],
        "features": [
            {
                "feature_id": "F1", "feature_text": "获取对象数据", "source_claim": 1,
                "source_claim_type": "independent", "source_claim_category": "method",
            },
            {
                "feature_id": "F2", "feature_text": "对对象分类", "source_claim": 1,
                "source_claim_type": "independent", "source_claim_category": "method",
            },
        ],
        "claim_relations": [],
    }


def round_agents(observed, *, close_round_2_gap=True):
    def search(context):
        context["read_file"](context["task_info_path"])
        context["read_file"](context["feature_path"])
        if context["round_id"] == "round_002":
            observed["round_2_context"] = {
                key: context[key] for key in (
                    "search_goal", "source_round_id", "target_feature_ids",
                    "known_doc_ids", "previous_compare_path", "previous_compare_sha256",
                )
            }
            context["read_file"](context["previous_compare_path"])
        receipt = context["epo_search"]("ti=object")
        return {"selected_doc_id": receipt["candidates"][0]["doc_id"]}

    def screen(context):
        context["read_file"](context["search_path"])
        return {"decision": "selected"}

    def fetch(context):
        context["read_file"](context["screen_path"])
        receipt = context["fetch_source"]("epo_fulltext", context["doc_id"])
        if receipt["status"] == "success":
            context["submit_fetch"](receipt["receipt_id"])
        else:
            context["finish_fetch"](
                "needs_input", receipt.get("reason_code", "source_unavailable")
            )
        return {"doc_id": context["doc_id"]}

    def compare(context):
        for path, _sha256 in context["packet"]["inputs"].values():
            context["read_file"](path)
        round_2 = "round" in context["packet"]
        return {"feature_comparisons": [
            {
                "feature_id": "F1", "conclusion": "disclosed",
                "evidence": "The document obtains object data.",
            },
            {
                "feature_id": "F2",
                "conclusion": (
                    "disclosed" if round_2 and close_round_2_gap else "not_disclosed"
                ),
                "evidence": (
                    "Classification is disclosed."
                    if round_2 and close_round_2_gap else "No classification."
                ),
            },
        ]}

    return {"search": search, "screen": screen, "fetch": fetch, "compare": compare}


class M41Test(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.workspace_root = Path(self.temporary.name) / "workspace"
        create_case_from_identifier(
            self.workspace_root, APPLICATION_ID,
            {"google_patents": lambda _value: identity()},
        )
        run_case(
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
            feature_agent=two_features,
        )
        self.workspace = self.workspace_root / CASE_ID
        self.database = self.workspace / "workflow.sqlite"

    def tearDown(self):
        self.temporary.cleanup()

    def run_rounds(self, *, agents, search, fetch, resume=False):
        return run_case(
            self.workspace_root,
            CASE_ID,
            fetch_sources={},
            m3_agents=agents,
            epo_search=search,
            compare_fetch_source=fetch,
            m4_1=True,
            resume=resume,
        )

    def test_gap_drives_round_two_dedup_barriers_and_resume(self):
        self.assertTrue(build_parser().parse_args([
            "case", "run", CASE_ID, "--m4-1",
        ]).m4_1)
        observed = {}
        search_calls = 0

        def search(_request):
            nonlocal search_calls
            search_calls += 1
            if search_calls == 1:
                results = [{
                    "doc_id": DOC_ID, "title": "First prior art",
                    "abstract": "Object data.", "publication_date": "20200102",
                }]
            else:
                results = [
                    {
                        "doc_id": " ep 3 416 029 a1 ", "title": "Duplicate alias",
                        "abstract": "Same object data.", "publication_date": "20200102",
                    },
                    {
                        "doc_id": "us 2022/0342884 a1", "title": "Classification prior art",
                        "abstract": "Object classification.", "publication_date": "20200103",
                    },
                ]
            return {"status": "success", "results": results, "total_results": len(results)}

        def fetch(context):
            doc_id = context["doc_id"]
            return {
                "status": "success", "doc_id": doc_id,
                "source_format": "epo", "complete": True,
                "sections": {
                    "description": "Object data and classification.",
                    "claims": "1. Claim.",
                },
                "evidence_ref": f"fixture://{doc_id}",
                "raw_fulltext": f"Original {doc_id} patent fulltext.",
                "fulltext": (
                    f"# {doc_id}\n\nDescription\nObject data and classification.\n\n"
                    "Claims\n1. Claim."
                ),
            }

        result = self.run_rounds(
            agents=round_agents(observed), search=search, fetch=fetch
        )
        self.assertEqual(
            (result["status"], result["rounds_completed"], search_calls),
            ("m4_1_coverage_closed", 2, 2),
        )
        self.assertEqual(observed["round_2_context"]["target_feature_ids"], ["F2"])
        self.assertIn(DOC_ID, observed["round_2_context"]["known_doc_ids"])
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key IN (?, ?)",
                (f"fetch:{DOC_ID}", f"compare:{DOC_ID}"),
            ).fetchone()[0], 2)
            routes = connection.execute(
                """SELECT task_key, model_alias, reasoning_effort_requested
                   FROM route_candidates
                   WHERE task_key IN (?, ?, ?, ?) AND position = 1
                   ORDER BY task_key""",
                ("search:round_002", "screen:round_002",
                 f"fetch:{SECOND_DOC_ID}", f"compare:{SECOND_DOC_ID}"),
            ).fetchall()
        self.assertEqual(routes, [
            (f"compare:{SECOND_DOC_ID}", "deepseek_pro", "max"),
            (f"fetch:{SECOND_DOC_ID}", "deepseek_flash", "high"),
            ("screen:round_002", "deepseek_pro", "max"),
            ("search:round_002", "deepseek_pro", "high"),
        ])

        second_search = current_selection(self.database, CASE_ID, "search:round_002")
        second_result = json.loads(
            (self.workspace / second_search["artifact_path"]).read_text(encoding="utf-8")
        )
        self.assertEqual(second_result["candidate"]["doc_id"], SECOND_DOC_ID)
        receipt = json.loads(
            (self.workspace / second_result["receipt_path"]).read_text(encoding="utf-8")
        )
        self.assertEqual(receipt["canonicalization"], [
            {
                "source_doc_id": " ep 3 416 029 a1 ",
                "canonical_doc_id": DOC_ID,
                "excluded_duplicate": True,
            },
            {
                "source_doc_id": "us 2022/0342884 a1",
                "canonical_doc_id": SECOND_DOC_ID,
                "excluded_duplicate": False,
            },
        ])

        barrier = current_selection(self.database, CASE_ID, "barrier:patent-coverage")
        barrier_value = json.loads(
            (self.workspace / barrier["artifact_path"]).read_text(encoding="utf-8")
        )
        self.assertEqual(
            (barrier_value["status"], barrier_value["gap_feature_ids"],
             barrier_value["round_barriers"]),
            ("closed", [], {"round_001": "closed", "round_002": "closed"}),
        )
        self.assertEqual(
            sha256_file(self.workspace / barrier["artifact_path"])[0],
            barrier["artifact_sha256"],
        )
        for round_id in ("round_001", "round_002"):
            selected = current_selection(self.database, CASE_ID, f"round-state:{round_id}")
            self.assertEqual(
                sha256_file(self.workspace / selected["artifact_path"])[0],
                selected["artifact_sha256"],
            )

        with sqlite3.connect(self.database) as connection:
            before = connection.execute("SELECT count(*) FROM attempts").fetchone()[0]
        resumed = self.run_rounds(
            agents={role: lambda _context: self.fail("completed round repeated") for role in (
                "search", "screen", "fetch", "compare",
            )},
            search=lambda _request: self.fail("completed search repeated"),
            fetch=lambda _context: self.fail("completed fetch repeated"),
            resume=True,
        )
        with sqlite3.connect(self.database) as connection:
            after = connection.execute("SELECT count(*) FROM attempts").fetchone()[0]
        self.assertEqual((resumed["status"], before, after), ("m4_1_coverage_closed", before, before))

    def test_two_round_limit_keeps_remaining_gap_open_for_m4_2(self):
        documents = iter((DOC_ID, SECOND_DOC_ID))

        def search(_request):
            doc_id = next(documents)
            return {"status": "success", "results": [{
                "doc_id": doc_id, "title": "Prior art",
                "abstract": "Object data only.", "publication_date": "20200102",
            }], "total_results": 1}

        def fetch(context):
            return {
                "status": "success", "doc_id": context["doc_id"],
                "source_format": "epo", "complete": True,
                "sections": {"description": "Object data only.", "claims": "1. Claim."},
                "evidence_ref": "fixture://fulltext", "raw_fulltext": "Original fulltext.",
                "fulltext": f"# {context['doc_id']}\n\nDescription\nObject data only.\n\nClaims\n1. Claim.",
            }

        result = self.run_rounds(
            agents=round_agents({}, close_round_2_gap=False), search=search, fetch=fetch
        )
        barrier = current_selection(self.database, CASE_ID, "barrier:patent-coverage")
        value = json.loads((self.workspace / barrier["artifact_path"]).read_text())
        self.assertEqual(result["status"], "m4_1_limit_reached")
        self.assertEqual(
            (value["status"], value["gap_feature_ids"], value["next_state"]),
            ("open", ["F2"], "m4_2"),
        )
        self.assertEqual(value["round_barriers"], {
            "round_001": "closed", "round_002": "closed",
        })

    def test_completed_but_unselected_compare_cannot_advance_barriers(self):
        def search(_request):
            return {"status": "success", "results": [{
                "doc_id": DOC_ID, "title": "First prior art",
                "abstract": "Object data.", "publication_date": "20200102",
            }], "total_results": 1}

        def fetch(context):
            return {
                "status": "success", "doc_id": context["doc_id"],
                "source_format": "epo", "complete": True,
                "sections": {"description": "Object data.", "claims": "1. Claim."},
                "evidence_ref": "fixture://fulltext", "raw_fulltext": "Original fulltext.",
                "fulltext": f"# {context['doc_id']}\n\nDescription\nObject data.\n\nClaims\n1. Claim.",
            }

        run_case(
            self.workspace_root, CASE_ID, fetch_sources={},
            m3_agents=round_agents({}), epo_search=search, compare_fetch_source=fetch,
        )
        clear_selection(self.database, CASE_ID, f"compare:{DOC_ID}", actor="user")
        state = _m3_state(self.database, self.workspace, CASE_ID)
        coverage = _m4_1_coverage_snapshot(CASE_ID, [state])
        with sqlite3.connect(self.database) as connection:
            completed = connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key = ? AND status = 'completed'",
                (f"compare:{DOC_ID}",),
            ).fetchone()[0]
        self.assertEqual(completed, 1)
        self.assertEqual(state["compare"], None)
        self.assertEqual(
            (coverage["status"], coverage["covered_feature_ids"],
             coverage["round_barriers"]["round_001"], coverage["selected_compare_evidence"]),
            ("open", [], "open", []),
        )
