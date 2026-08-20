import json
import hashlib
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from patent_review import runner
from patent_review.cli import build_parser
from patent_review.db import BusinessRuleError, clear_selection, current_selection
from patent_review.runner import (
    M2Error,
    _m4_3_candidate_snapshot,
    _m4_3_states,
    create_case_from_identifier,
    run_case,
)
from tests.test_m3 import APPLICATION_ID, CASE_ID, CLAIM, TARGET_TEXT, identity, task_info
from tests.test_m4_1 import two_features


REJECTED_DOC_ID = "EP3416029A1"


def candidate(doc_id):
    return {
        "doc_id": doc_id,
        "title": f"Prior art {doc_id}",
        "abstract": f"Object data {doc_id}.",
        "publication_date": "20200102",
    }


def fetch_success(doc_id):
    return {
        "status": "success",
        "doc_id": doc_id,
        "source_format": "epo",
        "complete": True,
        "sections": {"description": "Classification.", "claims": "1. Claim."},
        "evidence_ref": f"fixture://{doc_id}",
        "raw_fulltext": f"Original {doc_id} fulltext.",
        "fulltext": (
            f"# {doc_id}\n\nAbstract\nObject data.\n\n"
            "Description\nClassification.\n\nClaims\n1. Claim."
        ),
    }


def patsnap_evidence(request, *, publication_number="EP1234567A1", total_results=1):
    role = "probe" if request["probe"] else "materialize"
    cutoff = datetime.strptime(request["pub_date_before"], "%Y%m%d").date()
    normalized_query = (
        f'{request["query_text"].strip()} AND PBDT:[* TO '
        f'{(cutoff - timedelta(days=1)):%Y%m%d}]'
    )
    query_sha256 = hashlib.sha256(normalized_query.encode()).hexdigest()
    results = [] if request["probe"] else [{"pn": publication_number}]
    body = json.dumps({
        "status": True,
        "error_code": 0,
        "data": {
            "results": results,
            "result_count": len(results),
            "total_search_result_count": total_results,
        },
    })
    return {
        "schema_version": "patsnap-mcp-evidence-v1",
        "evidence_schema_version": 3,
        "provider": "patsnap",
        "tool": "search_patents",
        "recorded_at": "2026-08-20T00:00:00Z",
        "query_sha256": query_sha256,
        "pub_date_before": request["pub_date_before"],
        "call_role": role,
        "call_receipt": f"receipt-{role}",
        "query_validation": {
            "normalized_query": normalized_query,
            "has_tacd": True,
        },
        "request": {
            "method": "POST",
            "path": "/search/patent/query-search-patent/v2",
            "body": json.dumps({
                "query_text": normalized_query,
                "limit": 1 if request["probe"] else 100,
                "offset": 0,
            }),
            "output_file": request["output_file"],
            "probe": request["probe"],
            "call_role": role,
        },
        "response": {"http_status": 200, "body": body},
    }


def patsnap_summary(request, *, total_results=1, returned_results=None):
    cutoff = datetime.strptime(request["pub_date_before"], "%Y%m%d").date()
    normalized_query = (
        f'{request["query_text"].strip()} AND PBDT:[* TO '
        f'{(cutoff - timedelta(days=1)):%Y%m%d}]'
    )
    result = {
        "status": "success",
        "provider": "patsnap",
        "tool": "search_patents",
        "probe": request["probe"],
        "total_results": total_results,
        "limit": 1 if request["probe"] else request["max_results"],
        "query_sha256": hashlib.sha256(normalized_query.encode()).hexdigest(),
        "saved_to": request["output_file"],
    }
    if not request["probe"]:
        result["returned_results"] = returned_results if returned_results is not None else 1
    return result


def patsnap_handoff_fixture(workspace, _attempt, calls, output):
    candidates = {}
    for call in calls:
        evidence = json.loads((workspace / call["evidence_file"]).read_text(encoding="utf-8"))
        results = json.loads(evidence["response"]["body"])["data"]["results"]
        for result_index, result in enumerate(results):
            publication_number = result["pn"].replace(" ", "").upper()
            provenance = {
                "language": call["language"],
                "query_id": call["query_id"],
                "evidence_file": call["evidence_file"],
                "result_index": result_index,
            }
            candidate = candidates.get(publication_number)
            if candidate is None:
                candidates[publication_number] = {
                    "candidate_key": f"pn:{publication_number.casefold()}",
                    "publication_number": publication_number,
                    "primary_provenance": provenance,
                    "supplemental_provenance": [],
                }
            elif call["language"] == "zh":
                candidate["supplemental_provenance"].insert(0, candidate["primary_provenance"])
                candidate["primary_provenance"] = provenance
            else:
                candidate["supplemental_provenance"].append(provenance)
    handoff = {
        "schema_version": "patsnap-publication-number-handoff-v1",
        "candidates": list(candidates.values()),
    }
    output.write_text(json.dumps(handoff, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return handoff


def agents(decide, *, selected_doc_id=None, observed=None, compare_hook=None):
    observed = observed if observed is not None else []

    def search(context):
        context["read_file"](context["task_info_path"])
        context["read_file"](context["feature_path"])
        receipt = context["epo_search"]("ti=object")
        return {"selected_doc_id": selected_doc_id or receipt["candidates"][0]["doc_id"]}

    def screen(context):
        context["read_file"](context["search_path"])
        doc_id = context["candidate"]["doc_id"]
        observed.append((context["candidate_position"], doc_id))
        decision = decide(doc_id)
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
        if compare_hook is not None:
            compare_hook(context["packet"]["doc_id"])
        return {"feature_comparisons": [
            {"feature_id": "F1", "conclusion": "disclosed", "evidence": "Object data."},
            {"feature_id": "F2", "conclusion": "disclosed", "evidence": "Classification."},
        ]}

    return {"search": search, "screen": screen, "fetch": fetch, "compare": compare}


class M43Test(unittest.TestCase):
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

    def run_m4_3(
        self, *, m3_agents, epo_search, compare_fetch_source,
        patsnap_search=None, epo_abstracts=None, patsnap_converter=None, resume=False,
    ):
        return run_case(
            self.workspace_root,
            CASE_ID,
            fetch_sources={},
            m3_agents=m3_agents,
            epo_search=epo_search,
            patsnap_search=patsnap_search,
            epo_abstracts=epo_abstracts,
            patsnap_converter=patsnap_converter or patsnap_handoff_fixture,
            compare_fetch_source=compare_fetch_source,
            m4_3=True,
            resume=resume,
        )

    def test_full_receipt_pipelines_selected_candidates_concurrently(self):
        self.assertTrue(build_parser().parse_args([
            "case", "run", CASE_ID, "--m4-3",
        ]).m4_3)
        selected = [f"US2022{index:07d}A1" for index in range(1, 12)]
        receipt = [candidate(" ep 3 416 029 a1 "), candidate(REJECTED_DOC_ID)] + [
            candidate(doc_id) for doc_id in selected
        ]
        observed, stages = [], {doc_id: [] for doc_id in selected}
        lock = threading.Lock()
        fetch_parallel, fetch_release = threading.Event(), threading.Event()
        compare_parallel, compare_release = threading.Event(), threading.Event()
        wait_timeout = 20
        active_fetch = active_compare = max_fetch = max_compare = 0

        def source(context):
            nonlocal active_fetch, max_fetch
            doc_id = context["doc_id"]
            with lock:
                active_fetch += 1
                max_fetch = max(max_fetch, active_fetch)
                if active_fetch > 1:
                    fetch_parallel.set()
            if not fetch_release.wait(wait_timeout):
                raise RuntimeError("fetch test release timed out")
            with lock:
                stages[doc_id].append("fetch")
                active_fetch -= 1
            return fetch_success(doc_id)

        def compare_hook(doc_id):
            nonlocal active_compare, max_compare
            with lock:
                active_compare += 1
                max_compare = max(max_compare, active_compare)
                if active_compare > 1:
                    compare_parallel.set()
            if not compare_release.wait(wait_timeout):
                raise RuntimeError("compare test release timed out")
            with lock:
                stages[doc_id].append("compare")
                active_compare -= 1

        outcome = {}

        def run_pipeline():
            try:
                outcome["result"] = self.run_m4_3(
                    m3_agents=agents(
                        lambda doc_id: "rejected" if doc_id == REJECTED_DOC_ID else "selected",
                        selected_doc_id=selected[-1], observed=observed, compare_hook=compare_hook,
                    ),
                    epo_search=lambda _request: {
                        "status": "success", "results": receipt, "total_results": len(receipt),
                    },
                    compare_fetch_source=source,
                )
            except BaseException as error:
                outcome["error"] = error

        thread = threading.Thread(target=run_pipeline)
        thread.start()
        try:
            self.assertTrue(fetch_parallel.wait(wait_timeout))
            fetch_release.set()
            self.assertTrue(compare_parallel.wait(wait_timeout))
            compare_release.set()
        finally:
            fetch_release.set()
            compare_release.set()
            thread.join(wait_timeout)
        self.assertFalse(thread.is_alive())
        if "error" in outcome:
            raise outcome["error"]
        result = outcome["result"]
        self.assertEqual((result["status"], result["next_state"]), ("m4_3_coverage_closed", None))
        self.assertEqual(observed, list(enumerate([REJECTED_DOC_ID, *selected], 1)))
        self.assertLessEqual(max_fetch, 10)
        self.assertLessEqual(max_compare, 10)
        self.assertGreater(max_fetch, 1)
        self.assertGreater(max_compare, 1)
        self.assertTrue(all(stages[doc_id] == ["fetch", "compare"] for doc_id in selected))

        queue = current_selection(self.database, CASE_ID, "candidate-state:m4-3:round_001")
        queue_value = json.loads((self.workspace / queue["artifact_path"]).read_text())
        self.assertEqual(queue_value["ordered_candidates"], [
            {"candidate_position": position, "doc_id": doc_id}
            for position, doc_id in enumerate([REJECTED_DOC_ID, *selected], 1)
        ])
        self.assertEqual(
            (queue_value["status"], queue_value["round_barrier"], len(queue_value["selected"])),
            ("complete", "closed", len(selected)),
        )
        search = current_selection(self.database, CASE_ID, "search:round_001")
        for position, doc_id in ((1, REJECTED_DOC_ID), (3, selected[1])):
            task_key = (
                "screen:round_001"
                if position == 1 else f"screen:round_001:candidate_{position:03d}"
            )
            screen = current_selection(self.database, CASE_ID, task_key)
            screen_value = json.loads((self.workspace / screen["artifact_path"]).read_text())
            self.assertEqual(
                (screen_value["schema_version"], screen_value["candidate_position"],
                 screen_value["candidate_doc_id"], screen_value["search_sha256"]),
                (5, position, doc_id, search["artifact_sha256"]),
            )
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key = ?", (f"fetch:{REJECTED_DOC_ID}",)
            ).fetchone()[0], 0)
        barrier = current_selection(self.database, CASE_ID, "barrier:patent-coverage:m4-3")
        barrier_value = json.loads((self.workspace / barrier["artifact_path"]).read_text())
        self.assertEqual(
            (barrier_value["status"], barrier_value["round_barriers"],
             {item["doc_id"] for item in barrier_value["selected_compare_evidence"]}),
            ("closed", {"round_001": "closed"}, set(selected)),
        )

    def test_resume_rejects_legacy_search_before_full_receipt_screen(self):
        doc_id = "US20220000001A1"

        def legacy_search(context):
            context["read_file"](context["task_info_path"])
            context["read_file"](context["feature_path"])
            selected = None
            for _ in range(24):
                receipt = context["epo_search"]("ti=object")
                if selected is None and receipt.get("candidates"):
                    selected = receipt["candidates"][0]["doc_id"]
            return {"selected_doc_id": selected}

        legacy_agents = agents(lambda _doc_id: "selected")
        legacy_agents["search"] = legacy_search
        first = run_case(
            self.workspace_root,
            CASE_ID,
            fetch_sources={},
            m3_agents=legacy_agents,
            epo_search=lambda _request: {
                "status": "success", "results": [candidate(doc_id)], "total_results": 1,
            },
            compare_fetch_source=lambda context: fetch_success(context["doc_id"]),
        )
        self.assertEqual(first["status"], "compare_selected")
        search = current_selection(self.database, CASE_ID, "search:round_001")
        search_value = json.loads((self.workspace / search["artifact_path"]).read_text())
        self.assertEqual((search_value["schema_version"], search_value["status"]), (1, "partial"))

        with self.assertRaisesRegex(M2Error, "selected Search result is invalid"):
            self.run_m4_3(
                m3_agents=agents(lambda _doc_id: self.fail("legacy M3 must not be reused")),
                epo_search=lambda _request: self.fail("Search should not be repeated"),
                compare_fetch_source=lambda _context: self.fail("Fetch should not be repeated"),
                resume=True,
            )

    def test_resume_recovers_round_002_from_coverage_confirmation_and_gap_docs(self):
        first_docs = ["US20220000001A1", "US20220000002A1"]
        first_agents = agents(lambda _doc_id: "selected")

        def first_compare(context):
            for path, _sha256 in context["packet"]["inputs"].values():
                context["read_file"](path)
            return {"feature_comparisons": [
                {"feature_id": "F1", "conclusion": "disclosed", "evidence": "Object data."},
                {"feature_id": "F2", "conclusion": "not_disclosed", "evidence": "No classification."},
            ]}

        first_agents["compare"] = first_compare
        initial = self.run_m4_3(
            m3_agents=first_agents,
            epo_search=lambda _request: {
                "status": "success", "results": [candidate(doc_id) for doc_id in first_docs],
                "total_results": len(first_docs),
            },
            compare_fetch_source=lambda context: fetch_success(context["doc_id"]),
        )
        self.assertEqual((initial["status"], initial["next_state"]), ("m4_3_round_complete", "round_002"))
        previous = current_selection(self.database, CASE_ID, "barrier:patent-coverage:m4-3")
        previous_value = json.loads((self.workspace / previous["artifact_path"]).read_text())
        observed = {}

        def search(context):
            self.assertEqual((context["round_id"], context["target_feature_ids"]), ("round_002", ["F2"]))
            observed["evidence"] = context["previous_compare_evidence"]
            for item in context["previous_compare_evidence"]:
                context["read_file"](item["artifact_path"])
            context["read_file"](context["previous_coverage_path"])
            receipt = context["epo_search"]("ti=classification")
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
            for key, value in context["packet"]["inputs"].items():
                if key == "previous_compares":
                    for path, _sha256 in value:
                        context["read_file"](path)
                else:
                    context["read_file"](value[0])
            self.assertEqual(
                context["packet"]["inputs"]["previous_compares"],
                [[item["artifact_path"], item["artifact_sha256"]] for item in observed["evidence"]],
            )
            return {"feature_comparisons": [
                {"feature_id": "F1", "conclusion": "disclosed", "evidence": "Object data."},
                {"feature_id": "F2", "conclusion": "disclosed", "evidence": "Classification."},
            ]}

        with mock.patch.object(runner, "run_m2_graph", side_effect=AssertionError("M2 was repeated")):
            partial = self.run_m4_3(
                m3_agents={"search": search, "screen": screen, "fetch": fetch, "compare": compare},
                epo_search=lambda _request: {
                    "status": "success", "results": [candidate("US20220000003A1")], "total_results": 1,
                },
                compare_fetch_source=lambda _context: {
                    "status": "failed", "error_class": "source_failed",
                },
                resume=True,
            )
            partial_barrier = current_selection(self.database, CASE_ID, "barrier:patent-coverage:m4-3")
            partial_value = json.loads((self.workspace / partial_barrier["artifact_path"]).read_text())
            resumed = self.run_m4_3(
                m3_agents={
                    "search": lambda _context: self.fail("round_002 Search was repeated"),
                    "screen": lambda _context: self.fail("round_002 Screen was repeated"),
                    "fetch": fetch,
                    "compare": compare,
                },
                epo_search=lambda _request: self.fail("round_002 Search was repeated"),
                compare_fetch_source=lambda context: fetch_success(context["doc_id"]),
                resume=True,
            )
        self.assertEqual(
            (partial["status"], partial["next_state"], partial["failed_doc_ids"]),
            ("m4_3_round_barrier_open", "fetch_compare", ["US20220000003A1"]),
        )
        self.assertEqual(
            (partial_value["status"], partial_value["round_barriers"], partial_value["next_state"]),
            ("open", {"round_001": "closed", "round_002": "open"}, "fetch_compare"),
        )
        self.assertEqual((resumed["status"], resumed["next_state"]), ("m4_3_coverage_closed", None))
        search_selection = current_selection(self.database, CASE_ID, "search:round_002")
        search_value = json.loads((self.workspace / search_selection["artifact_path"]).read_text())
        self.assertEqual(search_value["previous_compare_evidence"], previous_value["selected_compare_evidence"])
        with sqlite3.connect(self.database) as connection:
            counts = dict(connection.execute(
                "SELECT task_key, count(*) FROM attempts WHERE task_key IN (?, ?) GROUP BY task_key",
                ("search:round_001", "search:round_002"),
            ))
        self.assertEqual(counts, {"search:round_001": 1, "search:round_002": 1})

    def test_gap_search_registers_real_provider_evidence(self):
        base_doc, gap_doc = "EP2022000001A1", "EP1234567A1"
        provider_calls = []
        patsnap_requests = []
        patsnap_max_results = []
        epo_search_calls = []
        epo_handoff_numbers = []
        observed = []
        failed_wrapper_seen = []

        def patsnap_search(request):
            provider_calls.append("patsnap_search")
            patsnap_requests.append((request["query_text"], request["probe"]))
            patsnap_max_results.append(request["max_results"])
            self.assertFalse(Path(request["output_file"]).exists())
            Path(request["output_file"]).write_text(
                json.dumps(patsnap_evidence(request, publication_number=gap_doc)),
                encoding="utf-8",
            )
            if len(provider_calls) == 1:
                failed_wrapper_seen.append(True)
                return {"status": "failed", "error_class": "provider_failed"}
            return patsnap_summary(request)

        def epo_abstracts(request):
            provider_calls.append("epo_abstracts")
            epo_handoff_numbers.append(list(request["publication_numbers"]))
            self.assertFalse(Path(request["output_file"]).exists())
            number = request["publication_numbers"][0]
            Path(request["output_file"]).write_text(json.dumps({
                "provider": "epo", "tool": "get_patent_abstracts",
                "schema_version": "epo-patent-abstracts-evidence-v1",
                "evidence_schema_version": 1,
                "request": {"publication_numbers": [number]},
                "results": [{
                    "requested_publication_number": number, "status": "found",
                    "publication_number": number, "title": "Gap candidate",
                    "abstract": "Object data.", "publication_date": "20200102",
                }],
            }), encoding="utf-8")
            return {"status": "success", "saved_to": request["output_file"]}

        def search(context):
            context["read_file"](context["task_info_path"])
            context["read_file"](context["feature_path"])
            if context.get("search_goal") == "gap_search":
                for item in context["previous_compare_evidence"]:
                    context["read_file"](item["artifact_path"])
                context["read_file"](context["previous_coverage_path"])
                self.assertEqual(
                    context["gap_search"]({"zh_query": "bad", "en_query": "TACD=(object)"}),
                    {"status": "failed", "error_class": "invalid_tool_args"},
                )
                receipt = context["gap_search"]({
                    "zh_query": "TACD=(中文)", "en_query": "TACD=(object)",
                })
                self.assertEqual(
                    context["gap_search"]({
                        "zh_query": "TACD=(中文)", "en_query": "TACD=(object)",
                    }),
                    {"status": "failed", "error_class": "gap_search_already_attempted"},
                )
            else:
                receipt = context["epo_search"]("ti=object")
            return {"selected_doc_id": receipt["candidates"][0]["doc_id"]}

        def screen(context):
            context["read_file"](context["search_path"])
            for pointer in context.get("enrichment_manifest", {}).values():
                context["read_file"](pointer["path"])
            observed.append(context["candidate"]["doc_id"])
            return {"decision": "selected"}

        def fetch(context):
            context["read_file"](context["screen_path"])
            receipt = context["fetch_source"]("epo_fulltext", context["doc_id"])
            context["submit_fetch"](receipt["receipt_id"])
            return {"doc_id": context["doc_id"]}

        def compare(context):
            for key, value in context["packet"]["inputs"].items():
                values = value if key == "previous_compares" else [value]
                for path, _sha256 in values:
                    context["read_file"](path)
            gap_closed = context["packet"].get("round", {}).get("round_id") == "round_002"
            return {"feature_comparisons": [
                {"feature_id": "F1", "conclusion": "disclosed", "evidence": "Object data."},
                {"feature_id": "F2", "conclusion": "disclosed" if gap_closed else "not_disclosed",
                 "evidence": "Classification." if gap_closed else "No classification."},
            ]}

        m3_agents = {"search": search, "screen": screen, "fetch": fetch, "compare": compare}
        def epo_search(request):
            epo_search_calls.append(request)
            return {
                "status": "success", "results": [candidate(base_doc)], "total_results": 1,
            }

        kwargs = {
            "m3_agents": m3_agents,
            "epo_search": epo_search,
            "compare_fetch_source": lambda context: fetch_success(context["doc_id"]),
            "patsnap_search": patsnap_search,
            "epo_abstracts": epo_abstracts,
        }
        self.assertEqual(self.run_m4_3(**kwargs)["status"], "m4_3_round_complete")
        self.assertEqual(self.run_m4_3(**kwargs, resume=True)["status"], "m4_3_coverage_closed")
        self.assertEqual(observed, [base_doc, gap_doc])
        self.assertEqual(
            provider_calls,
            ["patsnap_search"] * 4 + ["epo_abstracts"],
        )
        self.assertEqual(failed_wrapper_seen, [True])
        self.assertEqual(patsnap_requests, [
            ("TACD=(中文)", True), ("TACD=(中文)", False),
            ("TACD=(object)", True), ("TACD=(object)", False),
        ])
        self.assertEqual(
            patsnap_max_results, [100] * 4
        )
        self.assertEqual(len(epo_search_calls), 1)
        self.assertEqual(epo_handoff_numbers, [[gap_doc]])
        search_selection = current_selection(self.database, CASE_ID, "search:round_002")
        search_value = json.loads((self.workspace / search_selection["artifact_path"]).read_text())
        self.assertEqual(search_value["candidate"]["doc_id"], gap_doc)
        screen_selection = current_selection(self.database, CASE_ID, "screen:round_002")
        screen_value = json.loads((self.workspace / screen_selection["artifact_path"]).read_text())
        self.assertEqual(screen_value["doc_id"], gap_doc)
        with sqlite3.connect(self.database) as connection:
            paths = [row[0] for row in connection.execute(
                "SELECT relative_path FROM artifacts WHERE task_key = 'search:round_002' "
                "AND relative_path LIKE '%/evidence/gap_%' ORDER BY relative_path"
            )]
            handoff = connection.execute(
                "SELECT relative_path, kind, sha256 FROM artifacts "
                "WHERE task_key = 'search:round_002' AND kind = 'publication_number_handoff'"
            ).fetchone()
            enriched = connection.execute(
                "SELECT relative_path, kind, sha256 FROM artifacts "
                "WHERE task_key = 'search:round_002' AND kind = 'enriched_candidate_log'"
            ).fetchone()
            tools = [row[0] for row in connection.execute(
                "SELECT tool_name FROM tool_calls WHERE task_key = 'search:round_002' "
                "AND tool_name IN ('patsnap_search', 'epo_abstracts') ORDER BY call_seq"
            )]
        self.assertEqual(len(paths), 5)
        self.assertTrue(all("gap_patsnap" in path or "gap_epo" in path for path in paths))
        self.assertIsNotNone(handoff)
        self.assertIsNotNone(enriched)
        handoff_path, handoff_kind, handoff_sha256 = handoff
        enriched_path, enriched_kind, enriched_sha256 = enriched
        self.assertEqual(handoff_kind, "publication_number_handoff")
        self.assertEqual(enriched_kind, "enriched_candidate_log")
        search_value = json.loads((self.workspace / search_selection["artifact_path"]).read_text())
        receipt_value = json.loads((self.workspace / search_value["receipt_path"]).read_text())
        manifest = receipt_value["enrichment_manifest"]
        self.assertEqual(search_value["enrichment_manifest"], manifest)
        self.assertEqual(manifest["publication_number_handoff"], {
            "path": handoff_path, "sha256": handoff_sha256,
        })
        self.assertEqual(manifest["enriched_candidate_log"], {
            "path": enriched_path, "sha256": enriched_sha256,
        })
        log = json.loads((self.workspace / enriched_path).read_text())
        self.assertEqual(log["schema_version"], "patsnap-enriched-candidate-log-v2")
        self.assertEqual(log["candidates"][0]["candidate_key"], f"pn:{gap_doc.casefold()}")
        self.assertEqual(log["candidates"][0]["epo_abstract"], {
            "evidence_file": manifest["epo_abstract_evidence_file"]["path"],
            "response_index": 0,
            "status": "found",
        })
        self.assertEqual(tools, provider_calls)
        self.assertFalse(any(self.workspace.rglob(".gap_*.json")))

    def test_gap_search_converter_failure_stops_without_epo_or_progress(self):
        base_doc, gap_doc = "EP2022000001A1", "EP1234567A1"
        provider_calls = []
        epo_search_calls = []

        def patsnap_search(request):
            provider_calls.append("patsnap_search")
            Path(request["output_file"]).write_text(
                json.dumps(patsnap_evidence(request, publication_number=gap_doc)),
                encoding="utf-8",
            )
            return patsnap_summary(request)

        def epo_abstracts(_request):
            self.fail("converter failure must not reach EPO abstracts")

        base_agents = agents(lambda _doc_id: "selected")

        def search(context):
            if context.get("search_goal") != "gap_search":
                return base_agents["search"](context)
            context["read_file"](context["task_info_path"])
            context["read_file"](context["feature_path"])
            failed = context["gap_search"]({
                "zh_query": "TACD=(中文)", "en_query": "TACD=(object)",
            })
            self.assertEqual(
                failed,
                {"status": "failed", "error_class": "publication_number_handoff_failed"},
            )
            self.assertEqual(
                context["epo_search"]("ti=classification"),
                {"status": "failed", "error_class": "gap_search_handoff_failed"},
            )
            return {"selected_doc_id": base_doc}

        def epo_search(request):
            epo_search_calls.append(request)
            return {
                "status": "success", "results": [candidate(base_doc)], "total_results": 1,
            }

        def compare(context):
            for key, value in context["packet"]["inputs"].items():
                values = value if key == "previous_compares" else [value]
                for path, _sha256 in values:
                    context["read_file"](path)
            gap_closed = context.get("round_id") == "round_002"
            return {"feature_comparisons": [
                {"feature_id": "F1", "conclusion": "disclosed", "evidence": "Object data."},
                {"feature_id": "F2", "conclusion": "disclosed" if gap_closed else "not_disclosed",
                 "evidence": "Classification." if gap_closed else "No classification."},
            ]}

        def malformed_converter(_workspace, _attempt, _calls, output):
            output.write_text("{}", encoding="utf-8")

        m3_agents = {**base_agents, "search": search, "compare": compare}
        kwargs = {
            "m3_agents": m3_agents,
            "epo_search": epo_search,
            "compare_fetch_source": lambda context: fetch_success(context["doc_id"]),
            "patsnap_search": patsnap_search,
            "epo_abstracts": epo_abstracts,
        }
        self.assertEqual(self.run_m4_3(**kwargs)["status"], "m4_3_round_complete")
        with self.assertRaisesRegex(M2Error, "selected no candidate"):
            self.run_m4_3(
                **kwargs, patsnap_converter=malformed_converter, resume=True,
            )
        self.assertEqual(len(epo_search_calls), 1)
        self.assertEqual(provider_calls, ["patsnap_search"] * 4)
        with sqlite3.connect(self.database) as connection:
            rows = connection.execute(
                "SELECT tool_name, status, error_class FROM tool_calls "
                "WHERE task_key = 'search:round_002' ORDER BY call_seq"
            ).fetchall()
            handoffs = connection.execute(
                "SELECT count(*) FROM artifacts WHERE task_key = 'search:round_002' "
                "AND kind = 'publication_number_handoff'"
            ).fetchone()[0]
        self.assertEqual(
            [row for row in rows if row[0] in {"patsnap_search", "epo_abstracts", "epo_search"}],
            [("patsnap_search", "completed", None)] * 4,
        )
        self.assertEqual(handoffs, 0)
        self.assertFalse(any(self.workspace.rglob(".gap_*.json")))

    def test_gap_search_wrapper_mismatch_falls_back_without_screening_bad_candidate(self):
        base_doc, fallback_doc, bad_doc = (
            "EP2022000001A1", "EP2022000002A1", "EP1234567A1",
        )
        observed = []
        base_agents = agents(lambda _doc_id: "selected", observed=observed)

        def patsnap_search(request):
            Path(request["output_file"]).write_text(
                json.dumps(patsnap_evidence(request, publication_number=bad_doc)),
                encoding="utf-8",
            )
            summary = patsnap_summary(request)
            summary["total_results"] = 2
            return summary

        def epo_abstracts(_request):
            self.fail("malformed PatSnap evidence must not reach EPO abstracts")

        def search(context):
            if context.get("search_goal") != "gap_search":
                return base_agents["search"](context)
            context["read_file"](context["task_info_path"])
            context["read_file"](context["feature_path"])
            failed = context["gap_search"]({
                "zh_query": "TACD=(object)", "en_query": "TACD=(object)",
            })
            self.assertEqual(failed, {"status": "failed", "error_class": "gap_search_failed"})
            receipt = context["epo_search"]("ti=classification")
            return {"selected_doc_id": receipt["candidates"][0]["doc_id"]}

        def compare(context):
            for key, value in context["packet"]["inputs"].items():
                values = value if key == "previous_compares" else [value]
                for path, _sha256 in values:
                    context["read_file"](path)
            gap_closed = context["packet"].get("round", {}).get("round_id") == "round_002"
            return {"feature_comparisons": [
                {"feature_id": "F1", "conclusion": "disclosed", "evidence": "Object data."},
                {"feature_id": "F2", "conclusion": "disclosed" if gap_closed else "not_disclosed",
                 "evidence": "Classification." if gap_closed else "No classification."},
            ]}

        m3_agents = {**base_agents, "search": search, "compare": compare}

        def epo_search(request):
            doc_id = fallback_doc if "classification" in request["keywords"] else base_doc
            return {"status": "success", "results": [candidate(doc_id)], "total_results": 1}

        first = self.run_m4_3(
            m3_agents=m3_agents, epo_search=epo_search,
            compare_fetch_source=lambda context: fetch_success(context["doc_id"]),
        )
        self.assertEqual(first["status"], "m4_3_round_complete")
        result = self.run_m4_3(
            m3_agents=m3_agents, epo_search=epo_search,
            compare_fetch_source=lambda context: fetch_success(context["doc_id"]),
            patsnap_search=patsnap_search, epo_abstracts=epo_abstracts, resume=True,
        )
        self.assertEqual(result["status"], "m4_3_coverage_closed")
        self.assertEqual([doc_id for _position, doc_id in observed], [base_doc, fallback_doc])
        self.assertNotIn(bad_doc, [doc_id for _position, doc_id in observed])

    def test_gap_search_patsnap_artifact_errors_close_telemetry_without_fallback(self):
        base_doc, gap_doc = "EP2022000001A1", "EP1234567A1"
        fallback_calls = []
        observed = []

        def patsnap_search(request):
            Path(request["output_file"]).write_text(
                json.dumps(patsnap_evidence(request, publication_number=gap_doc)),
                encoding="utf-8",
            )
            return patsnap_summary(request)

        def epo_abstracts(_request):
            self.fail("PatSnap artifact errors must not reach EPO abstracts")

        base_agents = agents(lambda _doc_id: "selected", observed=observed)

        def search(context):
            if context.get("search_goal") != "gap_search":
                return base_agents["search"](context)
            context["read_file"](context["task_info_path"])
            context["read_file"](context["feature_path"])
            for item in context["previous_compare_evidence"]:
                context["read_file"](item["artifact_path"])
            context["read_file"](context["previous_coverage_path"])
            receipt = context["gap_search"]({
                "zh_query": "TACD=(object)", "en_query": "TACD=(object)",
            })
            fallback_calls.append(receipt)
            fallback = context["epo_search"]("ti=classification")
            return {"selected_doc_id": fallback["candidates"][0]["doc_id"]}

        def compare(context):
            for key, value in context["packet"]["inputs"].items():
                values = value if key == "previous_compares" else [value]
                for path, _sha256 in values:
                    context["read_file"](path)
            gap_closed = context["packet"].get("round", {}).get("round_id") == "round_002"
            return {"feature_comparisons": [
                {"feature_id": "F1", "conclusion": "disclosed", "evidence": "Object data."},
                {"feature_id": "F2", "conclusion": "disclosed" if gap_closed else "not_disclosed",
                 "evidence": "Classification." if gap_closed else "No classification."},
            ]}

        m3_agents = {**base_agents, "search": search, "compare": compare}
        kwargs = {
            "m3_agents": m3_agents,
            "epo_search": lambda _request: {
                "status": "success", "results": [candidate(base_doc)], "total_results": 1,
            },
            "compare_fetch_source": lambda context: fetch_success(context["doc_id"]),
        }
        self.assertEqual(self.run_m4_3(**kwargs)["status"], "m4_3_round_complete")
        for error in (
            runner.ArtifactError("simulated artifact failure"),
            BusinessRuleError("simulated business-rule failure"),
            M2Error("simulated M2 failure"),
            sqlite3.OperationalError("simulated sqlite failure"),
        ):
            with self.subTest(error=type(error).__name__), mock.patch.object(
                runner, "_register_bytes", side_effect=error
            ):
                with self.assertRaises(type(error)):
                    self.run_m4_3(
                        **kwargs, patsnap_search=patsnap_search,
                        epo_abstracts=epo_abstracts, resume=True,
                    )
        self.assertEqual(fallback_calls, [])
        with sqlite3.connect(self.database) as connection:
            statuses = connection.execute(
                "SELECT tool_name, status FROM tool_calls "
                "WHERE task_key = 'search:round_002' AND tool_name = 'patsnap_search' "
                "ORDER BY rowid"
            ).fetchall()
        self.assertTrue(statuses)
        self.assertTrue(all(status == "failed" for _tool, status in statuses))
        self.assertFalse(any(self.workspace.rglob(".gap_*.json")))

    def test_gap_search_epo_artifact_error_closes_telemetry_without_fallback(self):
        base_doc, gap_doc = "EP2022000001A1", "EP1234567A1"
        fallback_calls = []
        observed = []

        def patsnap_search(request):
            Path(request["output_file"]).write_text(
                json.dumps(patsnap_evidence(request, publication_number=gap_doc)),
                encoding="utf-8",
            )
            return patsnap_summary(request)

        def epo_abstracts(request):
            number = request["publication_numbers"][0]
            Path(request["output_file"]).write_text(json.dumps({
                "provider": "epo", "tool": "get_patent_abstracts",
                "schema_version": "epo-patent-abstracts-evidence-v1",
                "evidence_schema_version": 1,
                "request": {"publication_numbers": [number]},
                "results": [{
                    "requested_publication_number": number, "status": "found",
                    "publication_number": number, "title": "Gap candidate",
                    "abstract": "Object data.", "publication_date": "20200102",
                }],
            }), encoding="utf-8")
            return {"status": "success", "saved_to": request["output_file"]}

        base_agents = agents(lambda _doc_id: "selected", observed=observed)

        def search(context):
            if context.get("search_goal") != "gap_search":
                return base_agents["search"](context)
            context["read_file"](context["task_info_path"])
            context["read_file"](context["feature_path"])
            for item in context["previous_compare_evidence"]:
                context["read_file"](item["artifact_path"])
            context["read_file"](context["previous_coverage_path"])
            receipt = context["gap_search"]({
                "zh_query": "TACD=(object)", "en_query": "TACD=(object)",
            })
            fallback_calls.append(receipt)
            fallback = context["epo_search"]("ti=classification")
            return {"selected_doc_id": fallback["candidates"][0]["doc_id"]}

        def compare(context):
            for key, value in context["packet"]["inputs"].items():
                values = value if key == "previous_compares" else [value]
                for path, _sha256 in values:
                    context["read_file"](path)
            gap_closed = context["packet"].get("round", {}).get("round_id") == "round_002"
            return {"feature_comparisons": [
                {"feature_id": "F1", "conclusion": "disclosed", "evidence": "Object data."},
                {"feature_id": "F2", "conclusion": "disclosed" if gap_closed else "not_disclosed",
                 "evidence": "Classification." if gap_closed else "No classification."},
            ]}

        m3_agents = {**base_agents, "search": search, "compare": compare}
        kwargs = {
            "m3_agents": m3_agents,
            "epo_search": lambda _request: {
                "status": "success", "results": [candidate(base_doc)], "total_results": 1,
            },
            "compare_fetch_source": lambda context: fetch_success(context["doc_id"]),
        }
        self.assertEqual(self.run_m4_3(**kwargs)["status"], "m4_3_round_complete")
        original_register_bytes = runner._register_bytes

        def fail_epo_register(*args):
            if args[6].startswith("evidence/gap_epo_"):
                raise runner.ArtifactError("simulated EPO artifact failure")
            return original_register_bytes(*args)

        with mock.patch.object(runner, "_register_bytes", side_effect=fail_epo_register):
            with self.assertRaisesRegex(runner.ArtifactError, "EPO artifact failure"):
                self.run_m4_3(
                    **kwargs, patsnap_search=patsnap_search,
                    epo_abstracts=epo_abstracts, resume=True,
                )
        self.assertEqual(fallback_calls, [])
        with sqlite3.connect(self.database) as connection:
            rows = connection.execute(
                "SELECT tool_name, status, error_class FROM tool_calls "
                "WHERE task_key = 'search:round_002' "
                "AND tool_name IN ('patsnap_search', 'epo_abstracts') ORDER BY call_seq"
            ).fetchall()
        self.assertEqual(
            rows,
            [("patsnap_search", "completed", None)] * 4
            + [("epo_abstracts", "failed", "gap_search_failed")],
        )
        self.assertFalse(any(self.workspace.rglob(".gap_*.json")))

    def test_gap_search_all_unavailable_abstracts_falls_back_to_epo_search(self):
        base_doc, fallback_doc, gap_doc = (
            "EP2022000001A1", "EP2022000002A1", "EP1234567A1",
        )
        observed = []
        fallback_calls = []

        def patsnap_search(request):
            self.assertTrue(request["probe"])
            Path(request["output_file"]).write_text(
                json.dumps(patsnap_evidence(request, publication_number=gap_doc, total_results=0)),
                encoding="utf-8",
            )
            return patsnap_summary(request, total_results=0, returned_results=0)

        def epo_abstracts(request):
            number = request["publication_numbers"][0]
            Path(request["output_file"]).write_text(json.dumps({
                "provider": "epo", "tool": "get_patent_abstracts",
                "schema_version": "epo-patent-abstracts-evidence-v1",
                "evidence_schema_version": 1,
                "request": {"publication_numbers": [number]},
                "results": [{
                    "requested_publication_number": number,
                    "status": "abstract_unavailable",
                    "publication_number": number,
                    "title": "Gap candidate",
                    "publication_date": "20200102",
                }],
            }), encoding="utf-8")
            return {"status": "success", "saved_to": request["output_file"]}

        base_agents = agents(lambda _doc_id: "selected", observed=observed)

        def search(context):
            if context.get("search_goal") != "gap_search":
                return base_agents["search"](context)
            context["read_file"](context["task_info_path"])
            context["read_file"](context["feature_path"])
            for item in context["previous_compare_evidence"]:
                context["read_file"](item["artifact_path"])
            context["read_file"](context["previous_coverage_path"])
            failed = context["gap_search"]({
                "zh_query": "TACD=(object)", "en_query": "TACD=(object)",
            })
            self.assertEqual(failed, {"status": "failed", "error_class": "gap_search_failed"})
            fallback_calls.append(failed)
            receipt = context["epo_search"]("ti=classification")
            return {"selected_doc_id": receipt["candidates"][0]["doc_id"]}

        def compare(context):
            for key, value in context["packet"]["inputs"].items():
                values = value if key == "previous_compares" else [value]
                for path, _sha256 in values:
                    context["read_file"](path)
            gap_closed = context["packet"].get("round", {}).get("round_id") == "round_002"
            return {"feature_comparisons": [
                {"feature_id": "F1", "conclusion": "disclosed", "evidence": "Object data."},
                {"feature_id": "F2", "conclusion": "disclosed" if gap_closed else "not_disclosed",
                 "evidence": "Classification." if gap_closed else "No classification."},
            ]}

        m3_agents = {**base_agents, "search": search, "compare": compare}
        kwargs = {
            "m3_agents": m3_agents,
            "epo_search": lambda request: {
                "status": "success",
                "results": [candidate(
                    fallback_doc if "classification" in request["keywords"] else base_doc
                )],
                "total_results": 1,
            },
            "compare_fetch_source": lambda context: fetch_success(context["doc_id"]),
        }
        self.assertEqual(self.run_m4_3(**kwargs)["status"], "m4_3_round_complete")
        result = self.run_m4_3(
            **kwargs, patsnap_search=patsnap_search,
            epo_abstracts=epo_abstracts, resume=True,
        )
        self.assertEqual(result["status"], "m4_3_coverage_closed")
        self.assertEqual(len(fallback_calls), 1)
        self.assertEqual([doc_id for _position, doc_id in observed], [base_doc, fallback_doc])
        with sqlite3.connect(self.database) as connection:
            rows = connection.execute(
                "SELECT tool_name, status, error_class FROM tool_calls "
                "WHERE task_key = 'search:round_002' ORDER BY call_seq"
            ).fetchall()
        self.assertEqual(
            [(tool, status, error) for tool, status, error in rows if tool in {
                "patsnap_search", "epo_abstracts",
            }],
            [("patsnap_search", "completed", None)] * 2,
        )
        self.assertFalse(any(self.workspace.rglob(".gap_*.json")))

    def test_gap_search_cap_stops_before_materialize_without_epo_fallback(self):
        base_doc, fallback_doc = "EP2022000001A1", "EP2022000002A1"
        patsnap_requests = []
        observed = []
        base_agents = agents(lambda _doc_id: "selected", observed=observed)

        def patsnap_search(request):
            patsnap_requests.append(request)
            Path(request["output_file"]).write_text(
                json.dumps(patsnap_evidence(request, publication_number=fallback_doc)),
                encoding="utf-8",
            )
            return patsnap_summary(request)

        def epo_abstracts(_request):
            self.fail("cap before materialize must not call EPO abstracts")

        def search(context):
            if context.get("search_goal") != "gap_search":
                return base_agents["search"](context)
            context["read_file"](context["task_info_path"])
            context["read_file"](context["feature_path"])
            for item in context["previous_compare_evidence"]:
                context["read_file"](item["artifact_path"])
            context["read_file"](context["previous_coverage_path"])
            capped = context["gap_search"]({
                "zh_query": "TACD=(中文)", "en_query": "TACD=(object)",
            })
            self.assertEqual(capped, {
                "status": "failed", "error_class": "P002_CALL_CAP_REACHED",
            })
            return {"selected_doc_id": fallback_doc}

        def compare(context):
            for key, value in context["packet"]["inputs"].items():
                values = value if key == "previous_compares" else [value]
                for path, _sha256 in values:
                    context["read_file"](path)
            gap_closed = context["packet"].get("round", {}).get("round_id") == "round_002"
            return {"feature_comparisons": [
                {"feature_id": "F1", "conclusion": "disclosed", "evidence": "Object data."},
                {"feature_id": "F2", "conclusion": "disclosed" if gap_closed else "not_disclosed",
                 "evidence": "Classification." if gap_closed else "No classification."},
            ]}

        m3_agents = {**base_agents, "search": search, "compare": compare}
        kwargs = {
            "m3_agents": m3_agents,
            "epo_search": lambda request: {
                "status": "success",
                "results": [candidate(
                    fallback_doc if "classification" in request["keywords"] else base_doc
                )],
                "total_results": 1,
            },
            "compare_fetch_source": lambda context: fetch_success(context["doc_id"]),
        }
        self.assertEqual(self.run_m4_3(**kwargs)["status"], "m4_3_round_complete")
        with mock.patch.object(runner, "PATSNAP_P002_CALL_CAP", 1):
            with self.assertRaisesRegex(M2Error, "selected no candidate"):
                self.run_m4_3(
                    **kwargs, patsnap_search=patsnap_search,
                    epo_abstracts=epo_abstracts, resume=True,
                )
        self.assertEqual(len(patsnap_requests), 1)
        self.assertTrue(patsnap_requests[0]["probe"])
        self.assertIsNone(current_selection(self.database, CASE_ID, "search:round_002"))
        with sqlite3.connect(self.database) as connection:
            rows = connection.execute(
                "SELECT status, error_class FROM tool_calls "
                "WHERE task_key = 'search:round_002' AND tool_name = 'patsnap_search' "
                "ORDER BY call_seq"
            ).fetchall()
        self.assertEqual(rows, [("completed", None), ("failed", "P002_CALL_CAP_REACHED")])

    def test_failed_selected_fetch_keeps_barrier_open_and_resume_fills_only_gap(self):
        good_doc, failed_doc = "US20220000001A1", "US20220000002A1"
        receipt = [candidate(REJECTED_DOC_ID), candidate(good_doc), candidate(failed_doc)]
        observed = []
        initial = self.run_m4_3(
            m3_agents=agents(
                lambda doc_id: "rejected" if doc_id == REJECTED_DOC_ID else "selected",
                observed=observed,
            ),
            epo_search=lambda _request: {
                "status": "success", "results": receipt, "total_results": len(receipt),
            },
            compare_fetch_source=lambda context: (
                {"status": "failed", "error_class": "source_failed"}
                if context["doc_id"] == failed_doc else fetch_success(context["doc_id"])
            ),
        )
        self.assertEqual(
            (initial["status"], initial["next_state"], initial["failed_doc_ids"]),
            ("m4_3_round_barrier_open", "fetch_compare", [failed_doc]),
        )
        queue = current_selection(self.database, CASE_ID, "candidate-state:m4-3:round_001")
        queue_value = json.loads((self.workspace / queue["artifact_path"]).read_text())
        self.assertEqual(
            (queue_value["status"], queue_value["round_barrier"], queue_value["pending"]),
            ("await_selected_compare", "open", [{
                "candidate_position": 3, "doc_id": failed_doc, "next_state": "fetch",
            }]),
        )
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(connection.execute(
                "SELECT status FROM attempts WHERE task_key = ? ORDER BY attempt_id",
                (f"fetch:{failed_doc}",),
            ).fetchall(), [("failed",)])

        resumed = self.run_m4_3(
            m3_agents=agents(
                lambda _doc_id: self.fail("selected or rejected Screen was repeated"),
                observed=[],
            ),
            epo_search=lambda _request: self.fail("selected Search was repeated"),
            compare_fetch_source=lambda context: (
                self.fail("selected pipeline was repeated")
                if context["doc_id"] == good_doc else fetch_success(context["doc_id"])
            ),
            resume=True,
        )
        self.assertEqual((resumed["status"], resumed["failed_doc_ids"]), ("m4_3_coverage_closed", []))
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(connection.execute(
                "SELECT status FROM attempts WHERE task_key = ? ORDER BY attempt_id",
                (f"fetch:{failed_doc}",),
            ).fetchall(), [("failed",), ("completed",)])
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key IN (?, ?)",
                (f"fetch:{good_doc}", f"compare:{good_doc}"),
            ).fetchone()[0], 2)
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key LIKE 'screen:round_001%'"
            ).fetchone()[0], 3)

    def test_failed_doc_ids_follow_receipt_order(self):
        first_doc, second_doc = "US20220000002A1", "US20220000001A1"
        result = self.run_m4_3(
            m3_agents=agents(lambda _doc_id: "selected"),
            epo_search=lambda _request: {
                "status": "success",
                "results": [candidate(first_doc), candidate(second_doc)],
                "total_results": 2,
            },
            compare_fetch_source=lambda _context: {
                "status": "failed", "error_class": "source_failed",
            },
        )
        self.assertEqual(
            (result["status"], result["failed_doc_ids"]),
            ("m4_3_round_barrier_open", [first_doc, second_doc]),
        )

    def test_selected_fetch_then_compare_failure_resumes_only_compare(self):
        doc_id = "US20220000001A1"

        def fail_compare(_doc_id):
            raise RuntimeError("simulated compare technical failure")

        initial = self.run_m4_3(
            m3_agents=agents(lambda _doc_id: "selected", compare_hook=fail_compare),
            epo_search=lambda _request: {
                "status": "success", "results": [candidate(doc_id)], "total_results": 1,
            },
            compare_fetch_source=lambda context: fetch_success(context["doc_id"]),
        )
        self.assertEqual(
            (initial["status"], initial["next_state"], initial["failed_doc_ids"]),
            ("m4_3_round_barrier_open", "fetch_compare", [doc_id]),
        )
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(connection.execute(
                "SELECT status FROM attempts WHERE task_key = ? ORDER BY attempt_id",
                (f"fetch:{doc_id}",),
            ).fetchall(), [("completed",)])
            self.assertEqual(connection.execute(
                "SELECT status FROM attempts WHERE task_key = ? ORDER BY attempt_id",
                (f"compare:{doc_id}",),
            ).fetchall(), [("failed",)])

        resumed = self.run_m4_3(
            m3_agents=agents(lambda _doc_id: self.fail("Screen was repeated")),
            epo_search=lambda _request: self.fail("Search was repeated"),
            compare_fetch_source=lambda _context: self.fail("Fetch was repeated"),
            resume=True,
        )
        self.assertEqual((resumed["status"], resumed["failed_doc_ids"]), ("m4_3_coverage_closed", []))
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(connection.execute(
                "SELECT status FROM attempts WHERE task_key = ? ORDER BY attempt_id",
                (f"fetch:{doc_id}",),
            ).fetchall(), [("completed",)])
            self.assertEqual(connection.execute(
                "SELECT status FROM attempts WHERE task_key = ? ORDER BY attempt_id",
                (f"compare:{doc_id}",),
            ).fetchall(), [("failed",), ("completed",)])

    def test_first_screen_failure_keeps_screening_open_and_resumes_only_screen(self):
        doc_id = "US20220000001A1"

        def fail_screen(_doc_id):
            raise RuntimeError("simulated screen technical failure")

        initial = self.run_m4_3(
            m3_agents=agents(fail_screen),
            epo_search=lambda _request: {
                "status": "success", "results": [candidate(doc_id)], "total_results": 1,
            },
            compare_fetch_source=lambda _context: self.fail("Fetch started before Screen"),
        )
        self.assertEqual(
            (initial["status"], initial["next_state"], initial["candidate_status"]),
            ("m4_3_round_barrier_open", "screen_candidate", "screening"),
        )
        queue = current_selection(self.database, CASE_ID, "candidate-state:m4-3:round_001")
        queue_value = json.loads((self.workspace / queue["artifact_path"]).read_text())
        self.assertEqual(queue_value["pending"], [{
            "candidate_position": 1, "doc_id": doc_id, "next_state": "screen",
        }])
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(connection.execute(
                "SELECT status FROM attempts WHERE task_key = ? ORDER BY attempt_id",
                ("search:round_001",),
            ).fetchall(), [("completed",)])
            self.assertEqual(connection.execute(
                "SELECT status FROM attempts WHERE task_key = ? ORDER BY attempt_id",
                ("screen:round_001",),
            ).fetchall(), [("failed",)])
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key = ?", (f"fetch:{doc_id}",)
            ).fetchone()[0], 0)

        observed = []
        resumed = self.run_m4_3(
            m3_agents=agents(lambda _doc_id: "selected", observed=observed),
            epo_search=lambda _request: self.fail("Search was repeated"),
            compare_fetch_source=lambda context: fetch_success(context["doc_id"]),
            resume=True,
        )
        self.assertEqual((resumed["status"], observed), ("m4_3_coverage_closed", [(1, doc_id)]))
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(connection.execute(
                "SELECT status FROM attempts WHERE task_key = ? ORDER BY attempt_id",
                ("search:round_001",),
            ).fetchall(), [("completed",)])
            self.assertEqual(connection.execute(
                "SELECT status FROM attempts WHERE task_key = ? ORDER BY attempt_id",
                ("screen:round_001",),
            ).fetchall(), [("failed",), ("completed",)])

    def test_extra_screen_doc_id_keeps_barrier_open_and_resumes_only_screen(self):
        doc_id, wrong_doc_id = "US20220000001A1", "US20220000002A1"
        fixture_agents = agents(lambda _doc_id: "selected")

        def invalid_screen(context):
            context["read_file"](context["search_path"])
            return {"decision": "selected", "doc_id": wrong_doc_id}

        fixture_agents["screen"] = invalid_screen
        initial = self.run_m4_3(
            m3_agents=fixture_agents,
            epo_search=lambda _request: {
                "status": "success", "results": [candidate(doc_id)], "total_results": 1,
            },
            compare_fetch_source=lambda _context: self.fail("Fetch started before valid Screen"),
        )
        self.assertEqual(
            (initial["status"], initial["next_state"], initial["candidate_status"]),
            ("m4_3_round_barrier_open", "screen_candidate", "screening"),
        )
        failure = json.loads((
            self.workspace / "attempts/screen_round_001/attempt_001/validation_failure.json"
        ).read_text())
        self.assertEqual(failure, {
            "schema_version": 1,
            "status": "failed",
            "error_class": "screen_validation_failed",
            "decision": "selected",
            "has_extra_fields": True,
        })
        self.assertIsNone(current_selection(self.database, CASE_ID, "screen:round_001"))
        barrier = current_selection(self.database, CASE_ID, "barrier:patent-coverage:m4-3")
        barrier_value = json.loads((self.workspace / barrier["artifact_path"]).read_text())
        self.assertEqual(
            (barrier_value["status"], barrier_value["next_state"],
             barrier_value["selected_compare_evidence"]),
            ("open", "screen_candidate", []),
        )
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key LIKE 'fetch:%'"
            ).fetchone()[0], 0)

        observed = []
        resumed = self.run_m4_3(
            m3_agents=agents(lambda _doc_id: "selected", observed=observed),
            epo_search=lambda _request: self.fail("Search was repeated"),
            compare_fetch_source=lambda context: fetch_success(context["doc_id"]),
            resume=True,
        )
        self.assertEqual(
            (resumed["status"], observed),
            ("m4_3_coverage_closed", [(1, doc_id)]),
        )
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(connection.execute(
                "SELECT status FROM attempts WHERE task_key = ? ORDER BY attempt_id",
                ("screen:round_001",),
            ).fetchall(), [("failed",), ("completed",)])

    def test_completed_but_unselected_fetch_or_compare_does_not_merge(self):
        first_doc, second_doc = "US20220000001A1", "US20220000002A1"
        receipt = [candidate(first_doc), candidate(second_doc)]
        result = self.run_m4_3(
            m3_agents=agents(lambda _doc_id: "selected"),
            epo_search=lambda _request: {
                "status": "success", "results": receipt, "total_results": len(receipt),
            },
            compare_fetch_source=lambda context: fetch_success(context["doc_id"]),
        )
        self.assertEqual(result["status"], "m4_3_coverage_closed")
        clear_selection(self.database, CASE_ID, f"fetch:{first_doc}", actor="user")
        clear_selection(self.database, CASE_ID, f"compare:{second_doc}", actor="user")
        snapshot = _m4_3_candidate_snapshot(
            CASE_ID, _m4_3_states(self.database, self.workspace, CASE_ID)
        )
        self.assertEqual(
            (snapshot["round_barrier"], snapshot["status"], snapshot["pending"]),
            ("open", "await_selected_compare", [
                {"candidate_position": 1, "doc_id": first_doc, "next_state": "fetch"},
                {"candidate_position": 2, "doc_id": second_doc, "next_state": "compare"},
            ]),
        )
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key = ? AND status = 'completed'",
                (f"fetch:{first_doc}",),
            ).fetchone()[0], 1)
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM attempts WHERE task_key = ? AND status = 'completed'",
                (f"compare:{second_doc}",),
            ).fetchone()[0], 1)

    def test_screen_selection_integrity_error_rethrows(self):
        first_doc, second_doc = "US20220000001A1", "US20220000002A1"
        original = runner.select_attempt

        def fail_second_screen(*args, **kwargs):
            if args[3] == "screen:round_001:candidate_002":
                raise BusinessRuleError("simulated screen selection integrity failure")
            return original(*args, **kwargs)

        with mock.patch.object(runner, "select_attempt", side_effect=fail_second_screen):
            with self.assertRaisesRegex(BusinessRuleError, "screen selection integrity"):
                self.run_m4_3(
                    m3_agents=agents(lambda _doc_id: "selected"),
                    epo_search=lambda _request: {
                        "status": "success",
                        "results": [candidate(first_doc), candidate(second_doc)],
                        "total_results": 2,
                    },
                    compare_fetch_source=lambda context: fetch_success(context["doc_id"]),
                )

    def test_worker_sqlite_error_rethrows(self):
        doc_id = "US20220000001A1"
        original = runner.select_attempt

        def fail_fetch_selection(*args, **kwargs):
            if args[3] == f"fetch:{doc_id}":
                raise sqlite3.OperationalError("simulated sqlite failure")
            return original(*args, **kwargs)

        with mock.patch.object(runner, "select_attempt", side_effect=fail_fetch_selection):
            with self.assertRaisesRegex(sqlite3.OperationalError, "simulated sqlite failure"):
                self.run_m4_3(
                    m3_agents=agents(lambda _doc_id: "selected"),
                    epo_search=lambda _request: {
                        "status": "success", "results": [candidate(doc_id)], "total_results": 1,
                    },
                    compare_fetch_source=lambda context: fetch_success(context["doc_id"]),
                )

    def test_selected_artifact_hash_mismatch_rethrows(self):
        doc_id = "US20220000001A1"
        self.assertEqual(
            self.run_m4_3(
                m3_agents=agents(lambda _doc_id: "selected"),
                epo_search=lambda _request: {
                    "status": "success", "results": [candidate(doc_id)], "total_results": 1,
                },
                compare_fetch_source=lambda context: fetch_success(context["doc_id"]),
            )["status"],
            "m4_3_coverage_closed",
        )
        selection = current_selection(self.database, CASE_ID, f"fetch:{doc_id}")
        artifact = self.workspace / selection["artifact_path"]
        artifact.chmod(0o600)
        artifact.write_text("{}\n")
        with self.assertRaisesRegex(M2Error, "artifact hash mismatch"):
            self.run_m4_3(
                m3_agents=agents(lambda _doc_id: self.fail("M4.3 reran after a hash mismatch")),
                epo_search=lambda _request: self.fail("M4.3 reran Search after a hash mismatch"),
                compare_fetch_source=lambda _context: self.fail("M4.3 reran Fetch after a hash mismatch"),
                resume=True,
            )


if __name__ == "__main__":
    unittest.main()
