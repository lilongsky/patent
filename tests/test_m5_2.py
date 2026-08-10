import json
import contextlib
import io
import unittest
from unittest import mock

from patent_review import runner
from patent_review import cli
from patent_review.db import case_status, current_selection
from tests.test_m4_1 import two_features
from tests import test_m4_11
from tests import test_m3


COMMON_DOCS = ("JP1234567A1", "JP1234568A1")


class M52Test(unittest.TestCase):
    def setUp(self):
        self.base = test_m4_11.M411Test()
        self.base.setUp()
        self.base.compare_mode = "full"
        self.base._baseline()
        self.assertEqual(
            self.base._run(m4_11=True)["status"], "m4_11_coverage_confirmed"
        )

    def tearDown(self):
        self.base.tearDown()

    def _defer_judge(self):
        def judge(context):
            packet = json.loads(context["read_file"](context["packet_path"]))
            for path, _sha256 in packet["inputs"].values():
                context["read_file"](path)
            return context["submit_judge"]({
                "claims": [],
                "needs_common_knowledge": {
                    "features": [{
                        "feature_id": "F1",
                        "request": "需要一篇独立公知常识文献确认该特征。",
                    }],
                    "reasoning": "Selected Compare evidence is insufficient.",
                },
            })

        result = runner.run_case(
            self.base.workspace_root, test_m3.CASE_ID, fetch_sources={},
            m5_1=True, judge_agent=judge,
        )
        self.assertEqual(result["status"], "deferred_common_knowledge")

    @staticmethod
    def _fetch(request):
        doc_id = request["doc_id"]
        fulltext = (
            f"# {doc_id}\n\nDescription\n\nObject data is obtained.\n\n"
            "Claims\n\n1. Object data is obtained and classified."
        )
        return {
            "status": "success",
            "doc_id": doc_id,
            "source_format": "epo",
            "complete": True,
            "sections": {
                "description": "Object data is obtained.",
                "claims": "1. Object data is obtained and classified.",
            },
            "evidence_ref": "fixture://m52-common-knowledge",
            "raw_fulltext": fulltext,
            "fulltext": fulltext,
        }

    @staticmethod
    def _complete_judge(context):
        packet = json.loads(context["read_file"](context["packet_path"]))
        for path, _sha256 in packet["inputs"].values():
            context["read_file"](path)
        compare = packet["compares"][-1]
        evidence = {
            "document_id": compare["document_id"],
            "compare_task_key": compare["task_key"],
            "fulltext_path": compare["fulltext"]["path"],
        }
        return context["submit_judge"]({
            "claims": [{
                "claim_number": claim_number,
                "novelty": "not_novel",
                "inventive_step": "not_inventive",
                "adopted_documents": [compare["document_id"]],
                "combinations": [],
                "reasoning": "The independently acquired evidence supports the conclusion.",
                "feature_conclusions": [{
                    "feature_id": feature_id,
                    "novelty": "not_novel",
                    "inventive_step": "not_inventive",
                    "reasoning": "The evidence discloses the selected Feature.",
                    "evidence_refs": [evidence],
                } for feature_id in packet["feature_order"]],
                "evidence_refs": [evidence],
            } for claim_number in packet["claim_numbers"]],
            "needs_common_knowledge": None,
        })

    def _agents(self, events, *, conclusions=None, selected_doc=None):
        conclusions = conclusions or {
            "F1": "disclosed", "F2": "disclosed",
        }

        def search(context):
            events.append(("search", context["round_id"]))
            context["read_file"](context["task_info_path"])
            context["read_file"](context["feature_path"])
            context["read_file"](context["previous_compare_path"])
            receipt = context["epo_search"]("common knowledge")
            return {
                "selected_doc_id": selected_doc or receipt["candidates"][0]["doc_id"]
            }

        def screen(context):
            events.append(("screen", context["round_id"]))
            context["read_file"](context["search_path"])
            return {"decision": "selected"}

        def fetch(context):
            events.append(("fetch", context.get("round_id", "fetch")))
            context["read_file"](context["screen_path"])
            result = context["fetch_source"](
                context["source_priority"][0], context["doc_id"]
            )
            if result["status"] == "success":
                return context["submit_fetch"](result["receipt_id"])
            return context["finish_fetch"]("needs_input", "source_unavailable")

        def compare(context):
            events.append(("compare", context["packet"]["round"]["round_id"]))
            for path, _sha256 in context["packet"]["inputs"].values():
                context["read_file"](path)
            return {"feature_comparisons": [{
                "feature_id": feature_id,
                "conclusion": conclusions[feature_id],
                "evidence": f"Evidence for {feature_id}.",
            } for feature_id in ("F1", "F2")]}

        return {
            "search": search,
            "screen": screen,
            "fetch": fetch,
            "compare": compare,
        }

    def _search(self, request):
        return {
            "status": "success",
            "results": [{
                "doc_id": COMMON_DOCS[0],
                "title": "Common knowledge object processing",
                "abstract": "Object data processing is known.",
                "publication_date": "20200102",
            }],
        }

    def _run_m52(self, agents, judge, *, search=None, resume=False):
        return runner.run_case(
            self.base.workspace_root, test_m3.CASE_ID, fetch_sources={},
            m5_2=True, judge_agent=judge, m3_agents=agents,
            epo_search=search or self._search,
            compare_fetch_source={"epo_fulltext": self._fetch},
            resume=resume,
        )

    def test_single_request_single_evidence_selects_new_judge(self):
        self._defer_judge()
        events = []
        result = self._run_m52(self._agents(events), self._complete_judge)
        self.assertEqual(result["status"], "m5_2_judge_selected")
        self.assertEqual([role for role, _round in events], [
            "search", "screen", "fetch", "compare",
        ])
        selected = current_selection(
            self.base.database, test_m3.CASE_ID, runner.M51_TASK_KEY
        )
        judge = json.loads((self.base.workspace / selected["artifact_path"]).read_text())
        self.assertEqual(judge["status"], "completed")
        self.assertIsNone(judge["needs_common_knowledge"])
        packet = json.loads(
            (self.base.workspace / judge["packet_path"]).read_text()
        )
        self.assertEqual(len(packet["common_knowledge"]["evidence"]), 1)
        self.assertEqual(packet["common_knowledge"]["evidence"][0]["document_id"], COMMON_DOCS[0])
        self.assertNotIn(COMMON_DOCS[0], {
            item["document_id"] for item in packet["compares"][:-1]
        })
        m52 = current_selection(self.base.database, test_m3.CASE_ID, runner.M52_TASK_KEY)
        snapshot = json.loads((self.base.workspace / m52["artifact_path"]).read_text())
        self.assertEqual(snapshot["status"], "judge_selected")
        self.assertEqual(snapshot["limits"]["max_rounds"], 2)

    def test_crash_after_m51_selection_recovers_pending_m52_without_calls(self):
        self._defer_judge()
        first_events = []
        persist = runner._persist_m4_1_snapshot

        def crash_before_terminal(*args, **kwargs):
            snapshot = args[4]
            if (
                snapshot.get("task_key") == runner.M52_TASK_KEY
                and snapshot.get("status") == "judge_selected"
            ):
                raise RuntimeError("crash before terminal M52 snapshot")
            return persist(*args, **kwargs)

        with mock.patch.object(
            runner, "_persist_m4_1_snapshot", side_effect=crash_before_terminal,
        ):
            with self.assertRaisesRegex(RuntimeError, "crash before terminal"):
                self._run_m52(self._agents(first_events), self._complete_judge)

        pending_selection = current_selection(
            self.base.database, test_m3.CASE_ID, runner.M52_TASK_KEY,
        )
        pending = json.loads(
            (self.base.workspace / pending_selection["artifact_path"]).read_text()
        )
        self.assertEqual(pending["status"], "judge_selection_pending")
        m51_selection = current_selection(
            self.base.database, test_m3.CASE_ID, runner.M51_TASK_KEY,
        )
        m51 = json.loads((self.base.workspace / m51_selection["artifact_path"]).read_text())
        self.assertEqual(m51["status"], "completed")
        self.assertEqual(
            pending["judge_result"]["attempt_id"], m51_selection["attempt_id"],
        )
        self.assertEqual(case_status(self.base.workspace_root, test_m3.CASE_ID)["status"], "active")

        resumed_events = []
        resumed = self._run_m52(
            self._agents(resumed_events),
            lambda _context: self.fail("recovery must not call Judge"),
            search=lambda _request: self.fail("recovery must not search"),
            resume=True,
        )
        self.assertEqual(resumed["status"], "m5_2_judge_selected")
        self.assertEqual(resumed_events, [])
        selected = current_selection(
            self.base.database, test_m3.CASE_ID, runner.M52_TASK_KEY,
        )
        terminal = json.loads((self.base.workspace / selected["artifact_path"]).read_text())
        self.assertEqual(terminal["status"], "judge_selected")
        self.assertEqual(
            case_status(self.base.workspace_root, test_m3.CASE_ID)["status"], "active"
        )

    def test_malformed_rejudge_is_controlled_and_keeps_old_judge_selected(self):
        self._defer_judge()
        events = []

        def malformed(context):
            packet = json.loads(context["read_file"](context["packet_path"]))
            for path, _sha256 in packet["inputs"].values():
                context["read_file"](path)
            compare = packet["compares"][-1]
            evidence = {
                "document_id": compare["document_id"],
                "compare_task_key": compare["task_key"],
                "fulltext_path": compare["fulltext"]["path"],
            }
            return context["submit_judge"]({
                "claims": [{
                    "claim_number": 1,
                    "novelty": "unknown_enum",
                    "inventive_step": "not_inventive",
                    "adopted_documents": [compare["document_id"]],
                    "combinations": [],
                    "reasoning": "Malformed output.",
                    "feature_conclusions": [{
                        "feature_id": feature_id,
                        "novelty": "not_novel",
                        "inventive_step": "not_inventive",
                        "reasoning": "Malformed output.",
                        "evidence_refs": [evidence],
                    } for feature_id in packet["feature_order"]],
                    "evidence_refs": [evidence],
                }],
                "needs_common_knowledge": None,
            })

        old = current_selection(self.base.database, test_m3.CASE_ID, runner.M51_TASK_KEY)
        with self.assertRaisesRegex(runner.M2Error, "m52_judge_failed"):
            self._run_m52(self._agents(events), malformed)
        self.assertEqual(
            current_selection(self.base.database, test_m3.CASE_ID, runner.M51_TASK_KEY), old
        )
        snapshot_selection = current_selection(
            self.base.database, test_m3.CASE_ID, runner.M52_TASK_KEY
        )
        snapshot = json.loads(
            (self.base.workspace / snapshot_selection["artifact_path"]).read_text()
        )
        self.assertEqual(snapshot["status"], "model_error")
        self.assertEqual(snapshot["error_class"], "m52_judge_failed")

    def test_same_input_resume_reuses_selected_m52_without_business_calls(self):
        self._defer_judge()
        first_events = []
        first = self._run_m52(self._agents(first_events), self._complete_judge)
        self.assertEqual(first["status"], "m5_2_judge_selected")
        before = list(first_events)
        second_events = []
        second = self._run_m52(
            self._agents(second_events),
            lambda _context: self.fail("same-input resume must not call Judge"),
        )
        self.assertEqual(second["status"], "m5_2_judge_selected")
        self.assertEqual(second_events, [])
        self.assertEqual(first_events, before)

    def test_changed_selected_m51_input_starts_a_new_m52_attempt(self):
        self._defer_judge()
        first_events = []
        first = self._run_m52(self._agents(first_events), self._complete_judge)
        self.assertEqual(first["status"], "m5_2_judge_selected")
        first_m52 = current_selection(
            self.base.database, test_m3.CASE_ID, runner.M52_TASK_KEY
        )

        def changed_feature(context):
            value = two_features(context)
            value["features"][0]["feature_text"] = "变更后的对象数据特征"
            return value

        runner.run_case(
            self.base.workspace_root, test_m3.CASE_ID, fetch_sources={},
            feature_only=True, feature_agent=changed_feature,
        )
        self._defer_judge()
        second_events = []
        second = self._run_m52(
            self._agents(second_events, selected_doc=COMMON_DOCS[1]),
            self._complete_judge,
            search=lambda _request: {
                "status": "success",
                "results": [{
                    "doc_id": COMMON_DOCS[1],
                    "title": "New common knowledge",
                    "abstract": "A changed input needs a new evidence attempt.",
                    "publication_date": "20200103",
                }],
            },
        )
        self.assertEqual(second["status"], "m5_2_judge_selected")
        second_m52 = current_selection(
            self.base.database, test_m3.CASE_ID, runner.M52_TASK_KEY
        )
        self.assertNotEqual(first_m52["attempt_id"], second_m52["attempt_id"])
        self.assertEqual([role for role, _round in second_events], [
            "search", "screen", "fetch", "compare",
        ])

    def test_two_rounds_without_disclosed_evidence_wait_and_resume_without_calls(self):
        self._defer_judge()
        events = []
        search_calls = 0

        def search(_request):
            nonlocal search_calls
            doc_id = COMMON_DOCS[search_calls]
            search_calls += 1
            return {
                "status": "success",
                "results": [{
                    "doc_id": doc_id,
                    "title": f"Insufficient evidence {doc_id}",
                    "abstract": "The requested common knowledge is not disclosed.",
                    "publication_date": "20200102",
                }],
            }

        result = self._run_m52(
            self._agents(events, conclusions={"F1": "not_disclosed", "F2": "disclosed"}),
            self._complete_judge,
            search=search,
        )
        self.assertEqual(result["status"], "common_knowledge_exhausted")
        self.assertEqual(search_calls, 2)
        self.assertEqual([role for role, _round in events], [
            "search", "screen", "fetch", "compare",
            "search", "screen", "fetch", "compare",
        ])
        m51 = current_selection(self.base.database, test_m3.CASE_ID, runner.M51_TASK_KEY)
        m51_value = json.loads((self.base.workspace / m51["artifact_path"]).read_text())
        self.assertEqual(m51_value["status"], "deferred")
        before = list(events)
        resumed = self._run_m52(
            self._agents([], conclusions={"F1": "not_disclosed", "F2": "disclosed"}),
            lambda _context: self.fail("exhausted resume must not call Judge"),
            search=lambda _request: self.fail("exhausted resume must not search"),
        )
        self.assertEqual(resumed["status"], "common_knowledge_exhausted")
        self.assertEqual(events, before)

    def test_cli_fixture_exposes_m52_chain(self):
        fixture = self.base.workspace_root.parent / "m5-2-fixture.json"
        fixture.write_text(json.dumps({
            "m3": {
                "query": "fixture common knowledge",
                "search_response": {
                    "status": "success",
                    "results": [{
                        "doc_id": COMMON_DOCS[0],
                        "title": "Fixture common knowledge",
                        "abstract": "Known object processing.",
                        "publication_date": "20200102",
                    }],
                },
                "fetch_response": self._fetch({"doc_id": COMMON_DOCS[0]}),
                "comparisons": [{
                    "feature_id": feature_id,
                    "conclusion": "disclosed",
                    "evidence": "Fixture evidence.",
                } for feature_id in ("F1", "F2")],
            },
            "m5_1": {
                "needs_common_knowledge": {
                    "features": [{
                        "feature_id": "F1",
                        "request": "需要独立公知常识证据。",
                    }],
                    "reasoning": "The selected Compare is insufficient.",
                },
            },
            "m5_2": {},
        }), encoding="utf-8")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(cli.main([
                "case", "run", test_m3.CASE_ID, "--m5-1",
                "--fixture", str(fixture),
                "--workspace-root", str(self.base.workspace_root),
            ]), 0)
            self.assertEqual(cli.main([
                "case", "run", test_m3.CASE_ID, "--m5-2",
                "--fixture", str(fixture),
                "--workspace-root", str(self.base.workspace_root),
            ]), 0)
        self.assertIn("m5_2_judge_selected", output.getvalue())


if __name__ == "__main__":
    unittest.main()
