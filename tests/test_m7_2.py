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
from patent_review.db import create_case, current_selection  # noqa: E402
from patent_review.runner import (  # noqa: E402
    M2Error,
    REPLY_INPUT_ROLES,
    run_amendment_review,
    run_reply_review_precheck,
    prepare_reply_inputs,
)
from tests import test_m5_1  # noqa: E402


CASE_ID = "CN115600578A"


class M72Test(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.workspace_root = Path(self.temporary.name) / "workspace"
        create_case(self.workspace_root, CASE_ID, CASE_ID)
        self.input_root = Path(self.temporary.name) / "inputs"
        self.input_root.mkdir()
        self.inputs = {}
        for role in REPLY_INPUT_ROLES:
            path = self.input_root / f"{role}.md"
            path.write_text(role, encoding="utf-8")
            self.inputs[role] = path
        prepare_reply_inputs(
            self.workspace_root, CASE_ID, 2, self.inputs, execution_profile="fixture"
        )
        run_amendment_review(
            self.workspace_root, CASE_ID, 2,
            amendment_agent=self._amendment,
            execution_profile="fixture",
        )

    def tearDown(self):
        self.temporary.cleanup()

    @staticmethod
    def _amendment(context):
        context["read_file"](context["input_manifest_file"])
        for path in context["allowed_inputs"]:
            context["read_file"](path)
        return {
            "schema_version": 1,
            "case_id": context["case_id"],
            "task_key": context["task_key"],
            "attempt_id": context["_attempt_id"],
            "reply_round_id": context["reply_round_id"],
            "notice_round": context["notice_round"],
            "input_manifest_file": context["input_manifest_file"],
            "input_manifest_sha256": context["input_manifest_sha256"],
            "input_hashes": context["input_hashes"],
            "unchanged_declaration": "unchanged",
            "input_complete": True,
            "requires_full_review": False,
            "new_evidence_required": False,
            "reason": "fixture unchanged declaration",
        }

    @staticmethod
    def _review(context):
        context["read_file"](context["packet_path"])
        for path in context["allowed_inputs"]:
            context["read_file"](path)
        return {
            "schema_version": 2,
            "phase": "precheck",
            "case_id": context["case_id"],
            "task_key": context["task_key"],
            "attempt_id": context["_attempt_id"],
            "reply_round_id": context["reply_round_id"],
            "notice_round": context["notice_round"],
            "input_manifest_file": context["input_manifest_file"],
            "input_manifest_sha256": context["input_manifest_sha256"],
            "input_hashes": context["input_hashes"],
            "amendment_review_file": context["amendment_review_file"],
            "amendment_review_sha256": context["amendment_review_sha256"],
            "basis_ids": ["ck-1"],
            "points": [{
                "point_id": 1,
                "basis_id": "ck-1",
                "challenge_status": "none",
                "used_in_prior_office_action": True,
                "argument_summary": "selected evidence remains sufficient",
                "claim_basis": "explicit",
                "argument_merit": "unsupported",
                "outcome_impact": "none",
                "chain_coverage": "covered",
            }],
        }

    def test_clear_route_without_selected_chain(self):
        result = run_reply_review_precheck(
            self.workspace_root, CASE_ID, 2,
            reply_review_agent=self._review,
            execution_profile="fixture",
        )
        self.assertEqual(result["route"], "blocked_full_review")
        self.assertEqual(result["status"], "reply_review_precheck_selected")

    def test_malformed_output_is_not_selected(self):
        with self.assertRaisesRegex(M2Error, "structured_output_invalid"):
            def malformed(context):
                context["read_file"](context["packet_path"])
                for path in context["allowed_inputs"]:
                    context["read_file"](path)
                return "{bad"
            run_reply_review_precheck(
                self.workspace_root, CASE_ID, 2,
                reply_review_agent=malformed,
                execution_profile="fixture",
            )
        database = self.workspace_root / CASE_ID / "workflow.sqlite"
        self.assertIsNone(current_selection(database, CASE_ID, "reply-review-precheck:oa_02"))
        with sqlite3.connect(database) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT status FROM attempts WHERE task_key = ?",
                    ("reply-review-precheck:oa_02",),
                ).fetchall(),
                [("failed",)],
            )

    def test_model_error_is_not_selected(self):
        def failed(context):
            context["read_file"](context["packet_path"])
            for path in context["allowed_inputs"]:
                context["read_file"](path)
            raise RuntimeError("provider error")

        with self.assertRaisesRegex(M2Error, "reply_review_precheck_agent_failed"):
            run_reply_review_precheck(
                self.workspace_root, CASE_ID, 2,
                reply_review_agent=failed,
                execution_profile="fixture",
            )
        database = self.workspace_root / CASE_ID / "workflow.sqlite"
        self.assertIsNone(current_selection(database, CASE_ID, "reply-review-precheck:oa_02"))

    def test_incomplete_basis_mapping_is_not_selected(self):
        def incomplete(context):
            value = self._review(context)
            value["basis_ids"] = ["ck-1", "ck-2"]
            return value

        with self.assertRaisesRegex(M2Error, "basis order is incomplete"):
            run_reply_review_precheck(
                self.workspace_root, CASE_ID, 2,
                reply_review_agent=incomplete,
                execution_profile="fixture",
            )
        database = self.workspace_root / CASE_ID / "workflow.sqlite"
        self.assertIsNone(current_selection(database, CASE_ID, "reply-review-precheck:oa_02"))

    def test_same_input_reuses_without_new_attempt(self):
        first = run_reply_review_precheck(
            self.workspace_root, CASE_ID, 2,
            reply_review_agent=self._review,
            execution_profile="fixture",
        )
        second = run_reply_review_precheck(
            self.workspace_root, CASE_ID, 2,
            reply_review_agent=lambda _context: self.fail("replayed precheck"),
            execution_profile="fixture",
        )
        self.assertEqual(second["status"], "reply_review_precheck_reused")
        self.assertEqual(second["attempt_id"], first["attempt_id"])
        database = self.workspace_root / CASE_ID / "workflow.sqlite"
        with sqlite3.connect(database) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM attempts WHERE task_key = ?",
                    ("reply-review-precheck:oa_02",),
                ).fetchone()[0],
                1,
            )

    def test_selected_judge_chain_can_reuse(self):
        # Reuse the existing M5.1 fixture chain; M7.2 must not rerun it.
        chain = test_m5_1.M51Test()
        chain.setUp()
        try:
            chain._complete_m4()
            from patent_review import runner
            runner.run_case(
                chain.base.workspace_root, CASE_ID, fetch_sources={},
                m5_1=True, judge_agent=chain._judge,
            )
            source_root = Path(self.temporary.name) / "chain-inputs"
            source_root.mkdir()
            inputs = {}
            for role in REPLY_INPUT_ROLES:
                path = source_root / f"{role}.md"
                path.write_text(role, encoding="utf-8")
                inputs[role] = path
            prepare_reply_inputs(
                chain.base.workspace_root, CASE_ID, 2, inputs,
                execution_profile="fixture",
            )
            run_amendment_review(
                chain.base.workspace_root, CASE_ID, 2,
                amendment_agent=self._amendment,
                execution_profile="fixture",
            )
            result = run_reply_review_precheck(
                chain.base.workspace_root, CASE_ID, 2,
                reply_review_agent=self._review,
                execution_profile="fixture",
            )
            self.assertEqual(result["route"], "reuse_existing_chain")
            original_build_packet = runner._m51_build_packet

            def changed_packet(*args):
                packet, required = original_build_packet(*args)
                return {**packet, "compares": [*packet["compares"], {"task_key": "compare:new"}]}, required

            with mock.patch.object(runner, "_m51_build_packet", side_effect=changed_packet):
                with self.assertRaisesRegex(M2Error, "does not match current inputs"):
                    run_reply_review_precheck(
                        chain.base.workspace_root, CASE_ID, 2,
                        reply_review_agent=lambda _context: self.fail("replayed precheck"),
                        execution_profile="fixture",
                    )
        finally:
            chain.tearDown()

    def test_cli_smoke_and_formal_source_pin(self):
        fixture = self.input_root / "fixture.json"
        fixture.write_text(json.dumps({"m7_2_precheck": {}}), encoding="utf-8")
        argv = [
            "case", "run", CASE_ID, "--m7-2-precheck", "--notice-round", "2",
            "--fixture", str(fixture), "--workspace-root", str(self.workspace_root),
        ]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(cli.main(argv), 0)
        self.assertEqual(
            json.loads(output.getvalue())["status"],
            "reply_review_precheck_selected",
        )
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
            cli, "run_reply_review_precheck",
            return_value={"status": "reply_review_precheck_selected"},
        ) as run, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main([
                "case", "run", CASE_ID, "--m7-2-precheck", "--notice-round", "2",
                "--workspace-root", str(self.workspace_root),
            ]), 0)
        load_contracts.assert_called_once_with(Path("/source"))
        self.assertEqual(run.call_args.kwargs["source_contract_sha256"], "a" * 64)


if __name__ == "__main__":
    unittest.main()
