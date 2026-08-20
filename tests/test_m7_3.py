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
from patent_review.db import case_status, current_selection  # noqa: E402
from patent_review.runner import (  # noqa: E402
    M2Error,
    REPLY_INPUT_ROLES,
    prepare_reply_inputs,
    run_amendment_review,
    run_reply,
    run_reply_review_final,
    run_reply_review_precheck,
    _reply_validate_markdown,
)
from tests import test_m5_1, test_m7_2, test_m7_2_final  # noqa: E402


CASE_ID = "CN115600578A"


class M73Test(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.temporary.cleanup()

    def _chain(self, outcome="negative"):
        chain = test_m5_1.M51Test()
        chain.setUp()
        chain._complete_m4()
        from patent_review import runner
        runner.run_case(
            chain.base.workspace_root, CASE_ID, fetch_sources={},
            m5_1=True, judge_agent=chain._judge,
        )
        input_root = Path(self.temporary.name) / "inputs"
        input_root.mkdir(exist_ok=True)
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
        review = test_m7_2.M72Test._review
        if outcome == "mixed":
            def review(context):
                value = test_m7_2.M72Test._review(context)
                value["points"][0]["challenge_status"] = "evidence_requested"
                return value
        run_reply_review_precheck(
            chain.base.workspace_root, CASE_ID, 2,
            reply_review_agent=review,
            execution_profile="fixture",
        )
        final = test_m7_2_final.M72FinalTest._final
        if outcome == "mixed":
            def final(context):
                value = test_m7_2_final.M72FinalTest._final(context)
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
        elif outcome == "overcome":
            def final(context):
                value = test_m7_2_final.M72FinalTest._final(context)
                value["outcome"] = "overcome"
                value["reply_plan"][0].update({
                    "disposition": "overcome",
                    "assessment": {"kind": "overcome_reason", "text": "existing reasoning is insufficient"},
                })
                return value
        run_reply_review_final(
            chain.base.workspace_root, CASE_ID, 2,
            reply_review_agent=final,
            execution_profile="fixture",
        )
        return chain

    @staticmethod
    def _markdown(outcome):
        assessment = {
            "negative": "selected chain",
            "mixed": "needs review",
            "overcome": "existing reasoning is insufficient",
        }[outcome]
        body = (
            "申请人认为：\n"
            "（1）selected evidence remains sufficient\n\n"
            "对此，审查员答复如下：\n"
        )
        if outcome == "mixed":
            body += f"针对（1）{assessment}。【复核注：该点需要复核。】\n"
        else:
            body += f"针对（1）{assessment}。\n"
        return body + (
            "综上，申请人的意见不具有说服力。"
            if outcome == "negative" else ""
        )

    def _agent(self, outcome):
        def invoke(context):
            context["read_file"](context["packet_path"])
            for path in context["allowed_inputs"]:
                if path != context["packet_path"]:
                    context["read_file"](path)
            return self._markdown(outcome)
        return invoke

    def test_negative_mixed_overcome_and_reuse(self):
        for outcome in ("negative", "mixed", "overcome"):
            chain = self._chain(outcome)
            try:
                result = run_reply(
                    chain.base.workspace_root, CASE_ID, 2,
                    reply_agent=self._agent(outcome),
                    execution_profile="fixture",
                )
                self.assertEqual(
                    result["status"],
                    "reply_draft_selected" if outcome == "mixed" else "reply_selected",
                )
                self.assertEqual(result["outcome"], outcome)
                self.assertTrue(result["delivery_path"].startswith("oa_02_"))
                self.assertEqual(
                    (chain.base.workspace_root / CASE_ID / result["delivery_path"]).read_bytes(),
                    (chain.base.workspace_root / CASE_ID / result["attempt_markdown_path"]).read_bytes(),
                )
                if outcome == "negative":
                    second = run_reply(
                        chain.base.workspace_root, CASE_ID, 2,
                        reply_agent=lambda _context: self.fail("replayed reply"),
                        execution_profile="fixture",
                    )
                    self.assertEqual(second["status"], "reply_reused")
                    from patent_review import runner
                    with mock.patch.object(
                        runner, "REPLY_PROMPT", runner.REPLY_PROMPT + "\nchanged",
                    ):
                        third = run_reply(
                            chain.base.workspace_root, CASE_ID, 2,
                            reply_agent=self._agent(outcome),
                            execution_profile="fixture",
                        )
                    self.assertNotEqual(third["attempt_id"], result["attempt_id"])
                    self.assertNotEqual(third["delivery_path"], result["delivery_path"])
                    with sqlite3.connect(chain.base.workspace_root / CASE_ID / "workflow.sqlite") as db:
                        self.assertEqual(
                            db.execute(
                                "SELECT count(*) FROM attempts WHERE task_key = ?",
                                ("reply:oa_02",),
                            ).fetchone()[0], 2,
                        )
                self.assertEqual(
                    case_status(chain.base.workspace_root, CASE_ID)["phase"],
                    "m7_3_reply_draft_selected" if outcome == "mixed" else "m7_3_reply_selected",
                )
            finally:
                chain.tearDown()

    def test_missing_invalid_and_model_error(self):
        chain = self._chain()
        try:
            database = chain.base.workspace_root / CASE_ID / "workflow.sqlite"
            with self.assertRaisesRegex(M2Error, "selected reply-review final"):
                run_reply(
                    chain.base.workspace_root, CASE_ID, 3,
                    reply_agent=lambda _context: self._markdown("negative"),
                    execution_profile="fixture",
                )
            with self.assertRaises(M2Error):
                run_reply(
                    chain.base.workspace_root, CASE_ID, 2,
                    reply_agent=lambda context: (
                        context["read_file"](context["packet_path"]),
                        context["read_file"](context["selected_final_result"]),
                        "bad",
                    )[2],
                    execution_profile="fixture",
                )
            with self.assertRaisesRegex(M2Error, "reply_agent_failed"):
                run_reply(
                    chain.base.workspace_root, CASE_ID, 2,
                    reply_agent=lambda _context: (_ for _ in ()).throw(RuntimeError("model")),
                    execution_profile="fixture",
                )
            self.assertIsNone(current_selection(database, CASE_ID, "reply:oa_02"))
            self.assertEqual(
                case_status(chain.base.workspace_root, CASE_ID)["phase"],
                "m7_2_reply_review_selected",
            )
        finally:
            chain.tearDown()

    def test_same_contract_packet_change_creates_new_attempt(self):
        chain = self._chain()
        try:
            first = run_reply(
                chain.base.workspace_root, CASE_ID, 2,
                reply_agent=self._agent("negative"), execution_profile="fixture",
            )
            from patent_review import runner
            original = runner._reply_packet

            def revised_packet(*args, **kwargs):
                packet = original(*args, **kwargs)
                packet["revision"] = 2
                return packet

            with mock.patch.object(runner, "_reply_packet", side_effect=revised_packet):
                second = run_reply(
                    chain.base.workspace_root, CASE_ID, 2,
                    reply_agent=self._agent("negative"), execution_profile="fixture",
                )
            self.assertNotEqual(second["attempt_id"], first["attempt_id"])
        finally:
            chain.tearDown()

    def test_mixed_review_note_must_be_in_its_own_point(self):
        final = {
            "outcome": "mixed",
            "points": [
                {"point_id": 1, "argument_summary": "argument one"},
                {"point_id": 2, "argument_summary": "argument two"},
            ],
            "reply_plan": [
                {"disposition": "review_note", "assessment": {"text": "review one"}},
                {"disposition": "review_note", "assessment": {"text": "review two"}},
            ],
        }
        markdown = (
            "申请人认为：\n（1）argument one\n（2）argument two\n\n"
            "对此，审查员答复如下：\n"
            "针对（1）review one\n"
            "针对（2）review two。【复核注：只标记第二点。】"
        )
        with self.assertRaisesRegex(M2Error, "review note is missing"):
            _reply_validate_markdown(markdown, final)

    def test_formal_cli_pins_source_contract(self):
        route = {"config_sha256": "b" * 64, "candidates": [{
            "provider": "fixture", "protocol": "openai_chat_completions",
            "model_alias": "gpt_5_6_luna", "model": "gpt_5_6_luna",
            "reasoning_effort_requested": "max", "tier": "pro",
            "compatibility_error": None,
        }]}
        with mock.patch.object(cli, "_runtime", return_value=(
            "formal", {"reply": route}, {"reply": []},
        )), mock.patch.object(
            cli, "_mcp_source_root", return_value=Path("/source")
        ), mock.patch.object(
            cli, "load_patent_contracts",
            return_value=mock.Mock(contract_sha256="a" * 64),
        ) as load_contracts, mock.patch.object(
            cli, "run_reply", return_value={"status": "reply_selected"},
        ) as run, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main([
                "case", "run", CASE_ID, "--m7-3", "--notice-round", "2",
                "--workspace-root", self.temporary.name,
            ]), 0)
        load_contracts.assert_called_once_with(Path("/source"))
        self.assertEqual(run.call_args.kwargs["source_contract_sha256"], "a" * 64)


if __name__ == "__main__":
    unittest.main()
