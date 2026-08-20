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

from patent_review import cli, runner  # noqa: E402
from patent_review.db import case_status, current_selection  # noqa: E402
from patent_review.runner import M2Error, run_reply_review_handoff  # noqa: E402
from tests import test_m7_2, test_m7_2_final  # noqa: E402


CASE_ID = "CN115600578A"


class M74Test(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.fixture_chain = test_m7_2_final.M72FinalTest()
        self.fixture_chain.setUp()

    def tearDown(self):
        self.fixture_chain.tearDown()
        self.temporary.cleanup()

    def _chain(self, *, non_reuse=True):
        review = None
        if non_reuse:
            def review(context):
                value = test_m7_2.M72Test._review(context)
                value["points"][0]["chain_coverage"] = "not_covered"
                return value
        chain = self.fixture_chain._chain(review=review)
        self.addCleanup(chain.tearDown)
        return chain

    def test_non_reuse_route_is_persisted_as_waiting_handoff(self):
        chain = self._chain()
        result = run_reply_review_handoff(
            chain.base.workspace_root, CASE_ID, 2, execution_profile="fixture"
        )
        self.assertEqual(result["status"], "reply_review_handoff_selected")
        self.assertEqual(result["route"], "needs_new_evidence")
        self.assertEqual(result["affected_point_ids"], [1])
        self.assertEqual(result["waiting_input_type"], "reply_review_handoff")
        self.assertEqual(result["waiting_phase"], "m7_4_reply_review_handoff")
        self.assertIn("new evidence", result["message"])
        self.assertEqual(
            case_status(chain.base.workspace_root, CASE_ID)["status"], "waiting_user"
        )
        self.assertEqual(
            case_status(chain.base.workspace_root, CASE_ID)["phase"],
            "m7_4_reply_review_handoff",
        )
        database = chain.base.workspace_root / CASE_ID / "workflow.sqlite"
        self.assertIsNotNone(
            current_selection(database, CASE_ID, "reply-review-handoff:oa_02")
        )
        self.assertIsNone(current_selection(database, CASE_ID, "reply-review:oa_02"))
        self.assertIsNone(current_selection(database, CASE_ID, "reply:oa_02"))
        with sqlite3.connect(database) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM attempts WHERE task_key = ?",
                    ("reply-review-handoff:oa_02",),
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM model_calls WHERE task_key = ?",
                    ("reply-review-handoff:oa_02",),
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM tool_calls WHERE task_key = ?",
                    ("reply-review-handoff:oa_02",),
                ).fetchone()[0],
                0,
            )

    def test_same_packet_and_contract_reuses_without_attempt(self):
        chain = self._chain()
        first = run_reply_review_handoff(
            chain.base.workspace_root, CASE_ID, 2, execution_profile="fixture"
        )
        second = run_reply_review_handoff(
            chain.base.workspace_root, CASE_ID, 2, execution_profile="fixture"
        )
        self.assertEqual(second["status"], "reply_review_handoff_reused")
        self.assertEqual(second["attempt_id"], first["attempt_id"])
        with sqlite3.connect(chain.base.workspace_root / CASE_ID / "workflow.sqlite") as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM attempts WHERE task_key = ?",
                    ("reply-review-handoff:oa_02",),
                ).fetchone()[0],
                1,
            )

    def test_contract_change_creates_new_attempt(self):
        chain = self._chain()
        first = run_reply_review_handoff(
            chain.base.workspace_root, CASE_ID, 2, execution_profile="fixture"
        )
        with mock.patch.object(runner, "REPLY_REVIEW_HANDOFF_CONTRACT_SHA256", "a" * 64):
            second = run_reply_review_handoff(
                chain.base.workspace_root, CASE_ID, 2, execution_profile="fixture"
            )
        self.assertNotEqual(second["attempt_id"], first["attempt_id"])
        with sqlite3.connect(chain.base.workspace_root / CASE_ID / "workflow.sqlite") as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM attempts WHERE task_key = ?",
                    ("reply-review-handoff:oa_02",),
                ).fetchone()[0],
                2,
            )

    def test_changed_current_evidence_requires_a_new_precheck(self):
        chain = self._chain()
        run_reply_review_handoff(
            chain.base.workspace_root, CASE_ID, 2, execution_profile="fixture"
        )
        original = runner._reply_review_selected_evidence

        def changed_evidence(*args):
            return {**original(*args), "revision": 2}

        with mock.patch.object(
            runner, "_reply_review_selected_evidence", side_effect=changed_evidence,
        ), self.assertRaisesRegex(M2Error, "precheck packet is invalid"):
            run_reply_review_handoff(
                chain.base.workspace_root, CASE_ID, 2, execution_profile="fixture"
            )
        with sqlite3.connect(chain.base.workspace_root / CASE_ID / "workflow.sqlite") as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM attempts WHERE task_key = ?",
                    ("reply-review-handoff:oa_02",),
                ).fetchone()[0],
                1,
            )

    def test_reuse_route_is_rejected_without_handoff(self):
        chain = self._chain(non_reuse=False)
        with self.assertRaisesRegex(M2Error, "not required"):
            run_reply_review_handoff(
                chain.base.workspace_root, CASE_ID, 2, execution_profile="fixture"
            )
        database = chain.base.workspace_root / CASE_ID / "workflow.sqlite"
        self.assertIsNone(
            current_selection(database, CASE_ID, "reply-review-handoff:oa_02")
        )

    def test_each_non_reuse_route_derives_affected_points(self):
        points = [{
            "point_id": 1,
            "used_in_prior_office_action": False,
            "claim_basis": "explicit",
            "chain_coverage": "covered",
            "argument_merit": "unsupported",
            "outcome_impact": "none",
        }, {
            "point_id": 2,
            "used_in_prior_office_action": True,
            "claim_basis": "explicit",
            "chain_coverage": "not_covered",
            "argument_merit": "needs_recheck",
            "outcome_impact": "may_change",
        }]
        value = {"points": points}
        self.assertEqual(
            runner._reply_review_handoff_affected_points(
                value, "blocked_full_review", {"selected": True},
            ), [1],
        )
        self.assertEqual(
            runner._reply_review_handoff_affected_points(
                value, "needs_new_evidence", {"selected": True},
            ), [2],
        )
        self.assertEqual(
            runner._reply_review_handoff_affected_points(
                value, "needs_recheck", {"selected": True},
            ), [2],
        )

    def test_formal_cli_pins_source_contract_without_model_candidates(self):
        route = {
            "config_sha256": "b" * 64,
            "candidates": [{
                "provider": "fixture",
                "protocol": "openai_chat_completions",
                "model_alias": "coordinator",
                "model": "coordinator",
                "reasoning_effort_requested": "high",
                "tier": "pro",
                "compatibility_error": None,
            }],
        }
        with mock.patch.object(cli, "_runtime", return_value=(
            "formal",
            {"coordinator": route, "fetch": route, "feature": route},
            {"reply_review": []},
        )), mock.patch.object(
            cli, "_mcp_source_root", return_value=Path("/source")
        ), mock.patch.object(
            cli,
            "load_patent_contracts",
            return_value=mock.Mock(contract_sha256="a" * 64),
        ) as load_contracts, mock.patch.object(
            cli,
            "run_reply_review_handoff",
            return_value={"status": "reply_review_handoff_selected"},
        ) as run, contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main([
                "case", "run", CASE_ID, "--m7-4", "--notice-round", "2",
                "--workspace-root", str(Path(self.temporary.name) / "workspace"),
            ]), 0)
        self.assertEqual(
            json.loads(output.getvalue())["status"],
            "reply_review_handoff_selected",
        )
        load_contracts.assert_called_once_with(Path("/source"))
        self.assertEqual(run.call_args.kwargs["source_contract_sha256"], "a" * 64)
        self.assertNotIn("runtime_candidates", run.call_args.kwargs)


if __name__ == "__main__":
    unittest.main()
