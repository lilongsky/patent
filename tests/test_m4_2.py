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
    _m4_2_candidate_snapshot,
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
from tests.test_m4_1 import SECOND_DOC_ID, two_features


THIRD_DOC_ID = "JP2023500001A"


def continuation_agents(decide, observed=None):
    observed = observed if observed is not None else []

    def search(context):
        context["read_file"](context["task_info_path"])
        context["read_file"](context["feature_path"])
        if context["round_id"] == "round_002":
            context["read_file"](context["previous_compare_path"])
        receipt = context["epo_search"]("ti=object")
        return {"selected_doc_id": receipt["candidates"][0]["doc_id"]}

    def screen(context):
        context["read_file"](context["search_path"])
        doc_id = context["candidate"]["doc_id"]
        observed.append((context["round_id"], context["candidate_position"], doc_id))
        decision = decide(context["round_id"], doc_id)
        return {"decision": decision}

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
        closes_gap = "round" in context["packet"]
        return {"feature_comparisons": [
            {"feature_id": "F1", "conclusion": "disclosed", "evidence": "Object data."},
            {
                "feature_id": "F2",
                "conclusion": "disclosed" if closes_gap else "not_disclosed",
                "evidence": "Classification." if closes_gap else "No classification.",
            },
        ]}

    return {"search": search, "screen": screen, "fetch": fetch, "compare": compare}


class M42Test(unittest.TestCase):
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
        self.search_calls = 0

    def tearDown(self):
        self.temporary.cleanup()

    def search(self, round_2_candidates):
        def invoke(_request):
            self.search_calls += 1
            results = ([{
                "doc_id": DOC_ID,
                "title": "First prior art",
                "abstract": "Object data.",
                "publication_date": "20200102",
            }] if self.search_calls == 1 else round_2_candidates)
            return {"status": "success", "results": results, "total_results": len(results)}

        return invoke

    @staticmethod
    def fetch(context):
        doc_id = context["doc_id"]
        return {
            "status": "success",
            "doc_id": doc_id,
            "source_format": "epo",
            "complete": True,
            "sections": {"description": "Classification.", "claims": "1. Claim."},
            "evidence_ref": f"fixture://{doc_id}",
            "raw_fulltext": f"Original {doc_id} fulltext.",
            "fulltext": f"# {doc_id}\n\nAbstract\nObject data.\n\nDescription\nClassification.\n\nClaims\n1. Claim.",
        }

    def run_m4_2(self, *, agents, search, resume=False):
        return run_case(
            self.workspace_root,
            CASE_ID,
            fetch_sources={},
            m3_agents=agents,
            epo_search=search,
            compare_fetch_source=self.fetch,
            m4_2=True,
            resume=resume,
        )

    @staticmethod
    def round_2_candidates():
        return [
            {
                "doc_id": " ep 3 416 029 a1 ",
                "title": "Duplicate alias",
                "abstract": "Same object data.",
                "publication_date": "20200102",
            },
            {
                "doc_id": SECOND_DOC_ID,
                "title": "Rejected candidate",
                "abstract": "Possible classification.",
                "publication_date": "20200103",
            },
            {
                "doc_id": THIRD_DOC_ID,
                "title": "Selected candidate",
                "abstract": "Object classification.",
                "publication_date": "20200104",
            },
        ]

    def round_2_context(self):
        selection = current_selection(self.database, CASE_ID, "search:round_002")
        value = json.loads((self.workspace / selection["artifact_path"]).read_text())
        return {key: value[key] for key in (
            "round_id", "search_goal", "source_round_id", "target_feature_ids",
            "known_doc_ids", "previous_compare_path", "previous_compare_sha256",
        )}

    def test_rejected_first_candidate_continues_to_selected_second(self):
        self.assertTrue(build_parser().parse_args([
            "case", "run", CASE_ID, "--m4-2",
        ]).m4_2)
        observed = []
        result = self.run_m4_2(
            agents=continuation_agents(
                lambda round_id, doc_id: (
                    "rejected" if round_id == "round_002" and doc_id == SECOND_DOC_ID
                    else "selected"
                ),
                observed,
            ),
            search=self.search(self.round_2_candidates()),
        )
        self.assertEqual((result["status"], self.search_calls), ("m4_2_coverage_closed", 2))
        self.assertEqual(observed[-2:], [
            ("round_002", 1, SECOND_DOC_ID),
            ("round_002", 2, THIRD_DOC_ID),
        ])
        queue = current_selection(self.database, CASE_ID, "candidate-state:round_002")
        value = json.loads((self.workspace / queue["artifact_path"]).read_text())
        self.assertEqual(value["ordered_candidates"], [
            {"candidate_position": 1, "doc_id": SECOND_DOC_ID},
            {"candidate_position": 2, "doc_id": THIRD_DOC_ID},
        ])
        self.assertEqual(
            [(item["doc_id"], item["decision"], item["screen"]["task_key"])
             for item in value["attempted"]],
            [
                (SECOND_DOC_ID, "rejected", "screen:round_002"),
                (THIRD_DOC_ID, "selected", "screen:round_002:candidate_002"),
            ],
        )
        self.assertEqual(
            (value["status"], value["next_state"], value["round_barrier"]),
            ("selected", "selected_compare", "closed"),
        )
        screen = current_selection(
            self.database, CASE_ID, "screen:round_002:candidate_002"
        )
        screen_value = json.loads((self.workspace / screen["artifact_path"]).read_text())
        self.assertEqual(
            (screen_value["schema_version"], screen_value["candidate_position"],
             screen_value["candidate_doc_id"]),
            (3, 2, THIRD_DOC_ID),
        )
        self.assertEqual(
            sha256_file(self.workspace / queue["artifact_path"])[0],
            queue["artifact_sha256"],
        )
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key = ?",
                (f"fetch:{SECOND_DOC_ID}",),
            ).fetchone()[0], 0)
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key IN (?, ?)",
                (f"fetch:{THIRD_DOC_ID}", f"compare:{THIRD_DOC_ID}"),
            ).fetchone()[0], 2)

    def test_resume_does_not_repeat_selected_rejection(self):
        candidates = self.round_2_candidates()

        def stop_on_second(round_id, doc_id):
            if round_id == "round_002" and doc_id == THIRD_DOC_ID:
                raise RuntimeError("simulated interruption")
            return "rejected" if doc_id == SECOND_DOC_ID else "selected"

        with self.assertRaisesRegex(RuntimeError, "simulated interruption"):
            self.run_m4_2(
                agents=continuation_agents(stop_on_second),
                search=self.search(candidates),
            )
        with sqlite3.connect(self.database) as connection:
            rejected_before = connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key = 'screen:round_002'"
            ).fetchone()[0]
        queue = current_selection(self.database, CASE_ID, "candidate-state:round_002")
        queue_value = json.loads((self.workspace / queue["artifact_path"]).read_text())
        self.assertEqual(
            (queue_value["status"], queue_value["next_candidate_position"]),
            ("open", 2),
        )
        observed = []
        result = self.run_m4_2(
            agents=continuation_agents(
                lambda round_id, doc_id: (
                    self.fail("rejected candidate repeated")
                    if round_id == "round_002" and doc_id == SECOND_DOC_ID
                    else "selected"
                ),
                observed,
            ),
            search=lambda _request: self.fail("selected Search repeated"),
            resume=True,
        )
        with sqlite3.connect(self.database) as connection:
            rejected_after = connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key = 'screen:round_002'"
            ).fetchone()[0]
        self.assertEqual((result["status"], rejected_before, rejected_after), (
            "m4_2_coverage_closed", 1, 1,
        ))
        self.assertEqual(observed, [("round_002", 2, THIRD_DOC_ID)])

    def test_exhausted_queue_keeps_round_and_coverage_open(self):
        result = self.run_m4_2(
            agents=continuation_agents(
                lambda round_id, _doc_id: "rejected" if round_id == "round_002" else "selected"
            ),
            search=self.search(self.round_2_candidates()),
        )
        queue = current_selection(self.database, CASE_ID, "candidate-state:round_002")
        queue_value = json.loads((self.workspace / queue["artifact_path"]).read_text())
        barrier = current_selection(self.database, CASE_ID, "barrier:patent-coverage")
        barrier_value = json.loads((self.workspace / barrier["artifact_path"]).read_text())
        round_state = current_selection(self.database, CASE_ID, "round-state:round_002")
        round_value = json.loads((self.workspace / round_state["artifact_path"]).read_text())
        self.assertEqual(result["status"], "m4_2_candidate_queue_exhausted")
        self.assertEqual(
            (queue_value["status"], queue_value["next_state"], queue_value["round_barrier"]),
            ("exhausted", "candidate_queue_exhausted", "open"),
        )
        self.assertEqual(
            (round_value["round_barrier"], round_value["advancement_evidence"]),
            ("open", None),
        )
        self.assertEqual(
            (barrier_value["status"], barrier_value["round_barriers"]["round_002"],
             barrier_value["next_state"], len(barrier_value["selected_compare_evidence"])),
            ("open", "open", "candidate_queue_exhausted", 1),
        )

    def successful_run(self):
        return self.run_m4_2(
            agents=continuation_agents(
                lambda round_id, doc_id: (
                    "rejected" if round_id == "round_002" and doc_id == SECOND_DOC_ID
                    else "selected"
                )
            ),
            search=self.search(self.round_2_candidates()),
        )

    def test_completed_but_unselected_screen_does_not_advance_queue(self):
        self.successful_run()
        clear_selection(
            self.database, CASE_ID, "screen:round_002:candidate_002", actor="user"
        )
        context = self.round_2_context()
        first = _m3_state(self.database, self.workspace, CASE_ID, "round_002", context, 1)
        second = _m3_state(self.database, self.workspace, CASE_ID, "round_002", context, 2)
        queue = _m4_2_candidate_snapshot(CASE_ID, [first, second])
        with sqlite3.connect(self.database) as connection:
            completed = connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key = ? AND status = 'completed'",
                ("screen:round_002:candidate_002",),
            ).fetchone()[0]
        self.assertEqual(completed, 1)
        self.assertIsNone(second["screen"])
        self.assertEqual(
            (queue["status"], queue["next_candidate_position"], queue["next_state"]),
            ("open", 2, "screen_candidate"),
        )

    def test_completed_but_unselected_compare_does_not_advance_coverage(self):
        self.successful_run()
        clear_selection(self.database, CASE_ID, f"compare:{THIRD_DOC_ID}", actor="user")
        context = self.round_2_context()
        round_1 = _m3_state(self.database, self.workspace, CASE_ID)
        round_2 = _m3_state(self.database, self.workspace, CASE_ID, "round_002", context, 2)
        coverage = _m4_1_coverage_snapshot(CASE_ID, [round_1, round_2])
        with sqlite3.connect(self.database) as connection:
            completed = connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key = ? AND status = 'completed'",
                (f"compare:{THIRD_DOC_ID}",),
            ).fetchone()[0]
        self.assertEqual(completed, 1)
        self.assertIsNone(round_2["compare"])
        self.assertEqual(
            (coverage["status"], coverage["round_barriers"]["round_002"],
             len(coverage["selected_compare_evidence"])),
            ("open", "open", 1),
        )


if __name__ == "__main__":
    unittest.main()
