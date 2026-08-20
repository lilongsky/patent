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
    prepare_reply_inputs,
    run_amendment_review,
)


CASE_ID = "CN115600578A"


class M71Test(unittest.TestCase):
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

    def tearDown(self):
        self.temporary.cleanup()

    def unchanged_agent(self, context):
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
            "reason": "selected inputs contain no material change",
        }

    def test_proceed_and_same_input_resume_reuses_attempt(self):
        first = run_amendment_review(
            self.workspace_root, CASE_ID, 2,
            amendment_agent=self.unchanged_agent,
            execution_profile="fixture",
        )
        second = run_amendment_review(
            self.workspace_root, CASE_ID, 2,
            amendment_agent=self.unchanged_agent,
            execution_profile="fixture",
            resume=True,
        )
        self.assertEqual(first["gate_status"], "proceed")
        self.assertEqual(second["status"], "amendment_review_reused")
        self.assertEqual(second["attempt_id"], first["attempt_id"])
        persisted = json.loads(
            (self.workspace_root / CASE_ID / first["result_path"]).read_text(encoding="utf-8")
        )
        self.assertEqual(set(persisted["execution_contract"]), {
            "source_contract_sha256", "prompt_sha256", "route_config_sha256",
        })
        self.assertIsNone(persisted["execution_contract"]["source_contract_sha256"])
        database = self.workspace_root / CASE_ID / "workflow.sqlite"
        self.assertEqual(
            current_selection(database, CASE_ID, "amendment-review:oa_02")["attempt_id"],
            "attempt_001",
        )
        with sqlite3.connect(database) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM attempts WHERE task_key = ?",
                    ("amendment-review:oa_02",),
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT role FROM tasks WHERE task_key = ?",
                    ("amendment-review:oa_02",),
                ).fetchone()[0],
                "amendment-review",
            )

    def test_malformed_json_fails_closed_without_selection(self):
        def malformed_agent(context):
            context["read_file"](context["input_manifest_file"])
            for path in context["allowed_inputs"]:
                context["read_file"](path)
            return "{not-json}"

        with self.assertRaisesRegex(M2Error, "structured_output_invalid"):
            run_amendment_review(
                self.workspace_root, CASE_ID, 2,
                amendment_agent=malformed_agent,
                execution_profile="fixture",
            )
        database = self.workspace_root / CASE_ID / "workflow.sqlite"
        self.assertIsNone(current_selection(database, CASE_ID, "amendment-review:oa_02"))
        with sqlite3.connect(database) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT status FROM attempts WHERE task_key = ?",
                    ("amendment-review:oa_02",),
                ).fetchall(),
                [("failed",)],
            )

    def test_formal_cli_validates_and_binds_source_contract(self):
        contract = mock.Mock(contract_sha256="a" * 64)
        with mock.patch.object(
            cli, "_runtime", return_value=("formal", {}, {})
        ), mock.patch.object(
            cli, "_mcp_source_root", return_value=Path("/source")
        ), mock.patch.object(
            cli, "load_patent_contracts", return_value=contract
        ) as load_contracts, mock.patch.object(
            cli, "run_amendment_review",
            return_value={"status": "amendment_review_selected"},
        ) as run, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main([
                "case", "run", CASE_ID, "--m7-1", "--notice-round", "2",
                "--workspace-root", str(self.workspace_root),
            ]), 0)
        load_contracts.assert_called_once_with(Path("/source"))
        self.assertEqual(
            run.call_args.kwargs["amendment_contract_sha256"], "a" * 64,
        )


if __name__ == "__main__":
    unittest.main()
