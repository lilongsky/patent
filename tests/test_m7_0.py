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
from patent_review.db import case_status, create_case, current_selection  # noqa: E402
from patent_review.runner import (  # noqa: E402
    M2Error,
    REPLY_INPUT_ROLES,
    prepare_reply_inputs,
)


CASE_ID = "CN115600578A"


class M70Test(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.workspace_root = Path(self.temporary.name) / "workspace"
        create_case(self.workspace_root, CASE_ID, CASE_ID)
        self.source_root = Path(self.temporary.name) / "inputs"
        self.source_root.mkdir()

    def tearDown(self):
        self.temporary.cleanup()

    def input_paths(self):
        result = {}
        for role in REPLY_INPUT_ROLES:
            path = self.source_root / f"{role}.md"
            path.write_text(role, encoding="utf-8")
            result[role] = path
        return result

    def prepare(self, inputs=None):
        return prepare_reply_inputs(
            self.workspace_root,
            CASE_ID,
            2,
            self.input_paths() if inputs is None else inputs,
            execution_profile="fixture",
        )

    def test_import_and_same_input_reuses_without_new_attempt(self):
        inputs = self.input_paths()
        first = self.prepare(inputs)
        second = self.prepare(inputs)
        self.assertEqual(first["status"], "reply_inputs_prepared")
        self.assertEqual(second["status"], "reply_inputs_reused")
        self.assertEqual(
            case_status(self.workspace_root, CASE_ID)["phase"],
            "m7_0_reply_inputs_selected",
        )
        with sqlite3.connect(self.workspace_root / CASE_ID / "workflow.sqlite") as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM attempts WHERE task_key = ?",
                    ("reply-inputs:oa_02",),
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM artifacts WHERE task_key = ?",
                    ("reply-inputs:oa_02",),
                ).fetchone()[0],
                7,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM task_selections WHERE task_key = ?",
                    ("reply-inputs:oa_02",),
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM model_calls WHERE task_key = ?",
                    ("reply-inputs:oa_02",),
                ).fetchone()[0],
                0,
            )

    def test_different_input_creates_attempt_and_updates_selection(self):
        inputs = self.input_paths()
        first = self.prepare(inputs)
        inputs["current_claims"].write_text("changed", encoding="utf-8")
        second = self.prepare(inputs)
        self.assertEqual(first["attempt_id"], "attempt_001")
        self.assertEqual(second["attempt_id"], "attempt_002")
        selection = current_selection(
            self.workspace_root / CASE_ID / "workflow.sqlite",
            CASE_ID,
            "reply-inputs:oa_02",
        )
        self.assertEqual(selection["attempt_id"], "attempt_002")
        with sqlite3.connect(self.workspace_root / CASE_ID / "workflow.sqlite") as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT attempt_id, status FROM attempts WHERE task_key = ? ORDER BY attempt_id",
                    ("reply-inputs:oa_02",),
                ).fetchall(),
                [("attempt_001", "completed"), ("attempt_002", "completed")],
            )
            self.assertEqual(
                connection.execute(
                    "SELECT attempt_id FROM task_selections WHERE task_key = ? ORDER BY selection_seq",
                    ("reply-inputs:oa_02",),
                ).fetchall(),
                [("attempt_001",), ("attempt_002",)],
            )

    def test_invalid_inputs_fail_before_selection(self):
        inputs = self.input_paths()
        inputs.pop("original_description")
        with self.assertRaises(M2Error):
            self.prepare(inputs)
        inputs = self.input_paths()
        inputs["unknown"] = inputs.pop("original_description")
        with self.assertRaises(M2Error):
            self.prepare(inputs)
        inputs = self.input_paths()
        inputs["current_claims"].write_bytes(b"\xff")
        with self.assertRaises(M2Error):
            self.prepare(inputs)
        inputs = self.input_paths()
        inputs["current_claims"].write_bytes(b"")
        with self.assertRaises(M2Error):
            self.prepare(inputs)
        database = self.workspace_root / CASE_ID / "workflow.sqlite"
        self.assertIsNone(current_selection(database, CASE_ID, "reply-inputs:oa_02"))
        with sqlite3.connect(database) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM attempts WHERE task_key = ?",
                    ("reply-inputs:oa_02",),
                ).fetchone()[0],
                0,
            )

    def test_cli_smoke(self):
        inputs = self.input_paths()
        argv = ["case", "prepare-reply-inputs", CASE_ID, "--notice-round", "2"]
        for role, path in inputs.items():
            argv.extend(("--input", f"{role}={path}"))
        argv.extend(("--fixture", str(self.source_root / "fixture.json"), "--workspace-root", str(self.workspace_root)))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(cli.main(argv), 0)
        self.assertEqual(json.loads(output.getvalue())["status"], "reply_inputs_prepared")

    def test_cleanup_failure_is_a_fixed_business_error(self):
        with mock.patch(
            "patent_review.runner._register_bytes", side_effect=OSError("write failed")
        ), mock.patch(
            "patent_review.runner.terminate_attempt", side_effect=OSError("cleanup failed")
        ):
            with self.assertRaisesRegex(M2Error, "reply input preparation failed"):
                self.prepare()


if __name__ == "__main__":
    unittest.main()
