import contextlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from patent_review import cli  # noqa: E402
from patent_review.db import case_status, current_selection, create_case  # noqa: E402
from patent_review.runner import (  # noqa: E402
    M2Error,
    REPLY_INPUT_ROLES,
    prepare_reply_inputs,
    run_amendment_review,
    run_reply_review_final,
    run_reply_review_precheck,
)
from tests import test_m5_1, test_m7_2  # noqa: E402


CASE_ID = "CN115600578A"


class M72FinalTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.temporary.cleanup()

    def _chain(self, review=None):
        chain = test_m5_1.M51Test()
        chain.setUp()
        chain._complete_m4()
        from patent_review import runner
        runner.run_case(
            chain.base.workspace_root, CASE_ID, fetch_sources={},
            m5_1=True, judge_agent=chain._judge,
        )
        input_root = Path(self.temporary.name) / "inputs"
        input_root.mkdir()
        inputs = {}
        for role in REPLY_INPUT_ROLES:
            path = input_root / f"{role}.md"
            path.write_text(role, encoding="utf-8")
            inputs[role] = path
        prepare_reply_inputs(
            chain.base.workspace_root, CASE_ID, 2, inputs, execution_profile="fixture"
        )
        run_amendment_review(
            chain.base.workspace_root, CASE_ID, 2,
            amendment_agent=test_m7_2.M72Test._amendment,
            execution_profile="fixture",
        )
        run_reply_review_precheck(
            chain.base.workspace_root, CASE_ID, 2,
            reply_review_agent=review or test_m7_2.M72Test._review,
            execution_profile="fixture",
        )
        return chain

    @staticmethod
    def _final(context):
        context["read_file"](context["packet_path"])
        for path in context["allowed_inputs"]:
            context["read_file"](path)
        precheck = json.loads(context["read_file"](context["precheck_file"]))
        evidence = context["packet"]["selected_evidence"]
        points = precheck["points"]
        return {
            "schema_version": 2,
            "phase": "final",
            "route": "reuse_existing_chain",
            "case_id": context["case_id"],
            "task_key": context["task_key"],
            "attempt_id": context["_attempt_id"],
            "reply_round_id": context["reply_round_id"],
            "notice_round": context["notice_round"],
            "input_manifest_file": context["input_manifest_file"],
            "input_manifest_sha256": context["input_manifest_sha256"],
            "input_hashes": context["input_hashes"],
            "precheck_file": context["precheck_file"],
            "precheck_sha256": context["precheck_sha256"],
            "basis_ids": precheck["basis_ids"],
            "amendment_review_file": context["amendment_review_file"],
            "amendment_review_sha256": context["amendment_review_sha256"],
            "prior_art_fulltext_files": [
                compare["fulltext"]["path"] for compare in evidence["compares"]
            ],
            "outcome": "negative",
            "points": points,
            "reply_plan": [{
                "point_id": point["point_id"],
                "basis_id": point["basis_id"],
                "disposition": "negative",
                "assessment": {"kind": "negative_reason", "text": "selected chain"},
                "evidence_files": [evidence["selected_judge"]["artifact_path"]],
            } for point in points],
            "common_knowledge": {
                "used_in_prior_office_action": True,
                "evidence_status": "presumed_established",
            },
            "common_knowledge_basis_results": [{
                "basis_id": point["basis_id"],
                "used_in_prior_office_action": True,
                "challenge_status": point["challenge_status"],
                "evidence_status": "presumed_established",
                "evidence_files": [],
            } for point in points],
            "uses_new_prior_art": False,
            "automatic_search": False,
            "existing_evidence_rechecked": False,
            "full_review_handoff": False,
        }

    def test_selected_and_same_packet_reuses_without_attempt(self):
        chain = self._chain()
        try:
            first = run_reply_review_final(
                chain.base.workspace_root, CASE_ID, 2,
                reply_review_agent=self._final, execution_profile="fixture",
            )
            second = run_reply_review_final(
                chain.base.workspace_root, CASE_ID, 2,
                reply_review_agent=lambda _context: self.fail("replayed final"),
                execution_profile="fixture",
            )
            self.assertEqual(first["status"], "reply_review_selected")
            self.assertEqual(second["status"], "reply_review_reused")
            self.assertEqual(second["attempt_id"], first["attempt_id"])
            database = chain.base.workspace_root / CASE_ID / "workflow.sqlite"
            self.assertEqual(
                current_selection(database, CASE_ID, "reply-review:oa_02")["attempt_id"],
                first["attempt_id"],
            )
            with sqlite3.connect(database) as connection:
                self.assertEqual(
                    connection.execute(
                        "SELECT count(*) FROM attempts WHERE task_key = ?",
                        ("reply-review:oa_02",),
                    ).fetchone()[0], 1
                )
            self.assertEqual(
                case_status(chain.base.workspace_root, CASE_ID)["phase"],
                "m7_2_reply_review_selected",
            )
        finally:
            chain.tearDown()

    def test_malformed_final_fails_without_selection(self):
        chain = self._chain()
        try:
            def malformed(context):
                context["read_file"](context["packet_path"])
                for path in context["allowed_inputs"]:
                    context["read_file"](path)
                return "{bad"
            with self.assertRaisesRegex(M2Error, "structured_output_invalid"):
                run_reply_review_final(
                    chain.base.workspace_root, CASE_ID, 2,
                    reply_review_agent=malformed, execution_profile="fixture",
                )
            database = chain.base.workspace_root / CASE_ID / "workflow.sqlite"
            self.assertIsNone(current_selection(database, CASE_ID, "reply-review:oa_02"))
            self.assertEqual(case_status(chain.base.workspace_root, CASE_ID)["phase"],
                             "m7_2_reply_review_precheck_selected")
        finally:
            chain.tearDown()

    def test_model_error_fails_without_selection(self):
        chain = self._chain()
        try:
            with self.assertRaisesRegex(M2Error, "reply_review_final_agent_failed"):
                run_reply_review_final(
                    chain.base.workspace_root, CASE_ID, 2,
                    reply_review_agent=lambda _context: (_ for _ in ()).throw(
                        RuntimeError("provider failed")
                    ),
                    execution_profile="fixture",
                )
            database = chain.base.workspace_root / CASE_ID / "workflow.sqlite"
            self.assertIsNone(current_selection(database, CASE_ID, "reply-review:oa_02"))
        finally:
            chain.tearDown()

    def test_challenged_basis_can_use_selected_evidence(self):
        def challenged(context):
            value = test_m7_2.M72Test._review(context)
            value["points"][0]["challenge_status"] = "denied"
            return value

        chain = self._chain(challenged)
        try:
            def sufficient(context):
                value = self._final(context)
                evidence = context["packet"]["selected_evidence"]
                value["common_knowledge"]["evidence_status"] = "sufficient"
                value["common_knowledge_basis_results"][0].update({
                    "evidence_status": "sufficient",
                    "evidence_files": [evidence["selected_judge"]["artifact_path"]],
                })
                return value

            result = run_reply_review_final(
                chain.base.workspace_root, CASE_ID, 2,
                reply_review_agent=sufficient, execution_profile="fixture",
            )
            self.assertEqual(result["outcome"], "negative")
        finally:
            chain.tearDown()

    def test_final_can_reassess_point_as_mixed_review_note(self):
        def challenged(context):
            value = test_m7_2.M72Test._review(context)
            value["points"][0]["challenge_status"] = "evidence_requested"
            return value

        chain = self._chain(challenged)
        try:
            def needs_review(context):
                value = self._final(context)
                value["points"][0].update({
                    "argument_merit": "needs_recheck",
                    "outcome_impact": "may_change",
                    "chain_coverage": "uncertain",
                })
                value["outcome"] = "mixed"
                value["reply_plan"][0].update({
                    "disposition": "review_note",
                    "assessment": {"kind": "review_reason", "text": "needs review"},
                    "evidence_files": [],
                })
                value["common_knowledge"]["evidence_status"] = "needs_review"
                value["common_knowledge_basis_results"][0]["evidence_status"] = "needs_review"
                return value

            result = run_reply_review_final(
                chain.base.workspace_root, CASE_ID, 2,
                reply_review_agent=needs_review, execution_profile="fixture",
            )
            self.assertEqual(result["outcome"], "mixed")
        finally:
            chain.tearDown()

    def test_final_cannot_change_precheck_claim_basis(self):
        chain = self._chain()
        try:
            def changed(context):
                value = self._final(context)
                value["points"][0]["claim_basis"] = "absent"
                return value

            with self.assertRaisesRegex(M2Error, "point identity changed"):
                run_reply_review_final(
                    chain.base.workspace_root, CASE_ID, 2,
                    reply_review_agent=changed, execution_profile="fixture",
                )
        finally:
            chain.tearDown()

    def test_non_reuse_route_stops_before_final_attempt(self):
        def needs_evidence(context):
            value = test_m7_2.M72Test._review(context)
            value["points"][0]["chain_coverage"] = "not_covered"
            return value
        chain = self._chain(needs_evidence)
        try:
            database = chain.base.workspace_root / CASE_ID / "workflow.sqlite"
            with self.assertRaisesRegex(M2Error, "reuse_existing_chain"):
                run_reply_review_final(
                    chain.base.workspace_root, CASE_ID, 2,
                    reply_review_agent=lambda _context: self.fail("final was invoked"),
                    execution_profile="fixture",
                )
            self.assertIsNone(current_selection(database, CASE_ID, "reply-review:oa_02"))
            with sqlite3.connect(database) as connection:
                self.assertEqual(
                    connection.execute(
                        "SELECT count(*) FROM attempts WHERE task_key = ?",
                        ("reply-review:oa_02",),
                    ).fetchone()[0], 0
                )
            self.assertEqual(case_status(chain.base.workspace_root, CASE_ID)["phase"],
                             "m7_2_reply_review_precheck_selected")
        finally:
            chain.tearDown()

    def test_cli_smoke_and_formal_source_pin(self):
        chain = self._chain()
        try:
            fixture = Path(self.temporary.name) / "fixture.json"
            fixture.write_text(json.dumps({"m7_2_final": {}}), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main([
                    "case", "run", CASE_ID, "--m7-2-final", "--notice-round", "2",
                    "--fixture", str(fixture),
                    "--workspace-root", str(chain.base.workspace_root),
                ]), 0)
            self.assertEqual(json.loads(output.getvalue())["status"], "reply_review_selected")
        finally:
            chain.tearDown()

        route = {"config_sha256": "b" * 64, "candidates": [{
            "provider": "fixture", "protocol": "openai_chat_completions",
            "model_alias": "gpt_5_6_luna", "model": "gpt_5_6_luna",
            "reasoning_effort_requested": "max", "tier": "pro",
            "compatibility_error": None,
        }]}
        with mock.patch.object(cli, "_runtime", return_value=(
            "formal", {"reply_review": route}, {"reply_review": []},
        )), mock.patch.object(
            cli, "_mcp_source_root", return_value=Path("/source")
        ), mock.patch.object(
            cli, "load_patent_contracts",
            return_value=mock.Mock(contract_sha256="a" * 64),
        ) as load_contracts, mock.patch.object(
            cli, "run_reply_review_final",
            return_value={"status": "reply_review_selected"},
        ) as run, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main([
                "case", "run", CASE_ID, "--m7-2-final", "--notice-round", "2",
                "--workspace-root", str(Path(self.temporary.name) / "workspace"),
            ]), 0)
        load_contracts.assert_called_once_with(Path("/source"))
        self.assertEqual(run.call_args.kwargs["source_contract_sha256"], "a" * 64)


if __name__ == "__main__":
    unittest.main()
