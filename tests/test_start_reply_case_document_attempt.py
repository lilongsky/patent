import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.reply_test_helpers import ensure_selection_snapshots


ROOT = Path(__file__).resolve().parents[1]


def tree_snapshot(root):
    snapshot = {}
    for path in sorted(root.rglob("*")):
        relative = str(path.relative_to(root))
        if path.is_symlink():
            snapshot[relative] = ("symlink", os.readlink(path))
        elif path.is_dir():
            snapshot[relative] = ("directory",)
        elif path.is_file():
            snapshot[relative] = ("file", path.read_bytes())
    return snapshot


def load_module(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


PREPARER = load_module("reply_case_document_preparer", "scripts/prepare_reply_inputs.py")
STARTER = load_module("reply_case_document_starter", "scripts/start_reply_case_document_attempt.py")
WORKFLOW = load_module("reply_case_document_workflow", "scripts/validate_workflow_contract.py")
CASE_START = load_module("reply_case_document_v7_case_start", "scripts/start_workflow_case.py")


class CaseDocumentAttemptStartTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = (Path(self.tempdir.name) / "workspace" / "CN2024000001A").resolve()
        self.root.mkdir(parents=True)
        self.source = self.root.parent / "source"
        self.source.mkdir()
        self.original_preparer_workspace = PREPARER.WORKSPACE
        self.original_starter_workspace = STARTER.WORKSPACE
        PREPARER.WORKSPACE = self.root.parent
        STARTER.WORKSPACE = self.root.parent
        imported = PREPARER.prepare_inputs(
            self.root,
            "CN2024000001A",
            3,
            {
                "previous_office_action": (self.write_source("oa.pdf", b"%PDF-1.7\nOA"), "user_file"),
                "applicant_statement": (self.write_source("statement.pdf", b"%PDF-1.7\nstatement"), "user_file"),
                "amended_claims": (self.write_source("claims.txt", b"1. device"), "user_file"),
                "original_publication": (self.write_source("publication.txt", b"publication"), "user_file"),
            },
        )
        self.state_path = self.root / "workflow_state.json"
        state = {
            "revision": 0,
            "contract_version": 5,
            "search_source_priority": {
                "status": "pending", "preferred": None, "fallback": None, "basis": None,
            },
            "search_gap_exists": False,
            "search_gap_source_files": [],
            "gap_source_routes": {},
            "search_loops": {"gap_search": {"status": "not_started"}},
            "paper_search_loops": {"gap_search": {"status": "not_started"}},
            "tasks": {},
            "running_tasks": [],
            "reply_rounds": {
                "oa_03_reply": {
                    "notice_round": 3,
                    "application_number": "CN2024000001A",
                    "status": "input_ready",
                    "input_manifest_file": imported["manifest_file"],
                    "input_manifest_sha256": imported["manifest_sha256"],
                    "selected_case_documents": {},
                },
            },
        }
        ensure_selection_snapshots(self.root, state, PREPARER.SECURITY)
        self.write_state(state)

    def tearDown(self):
        PREPARER.WORKSPACE = self.original_preparer_workspace
        STARTER.WORKSPACE = self.original_starter_workspace
        self.tempdir.cleanup()

    def write_source(self, name, payload):
        path = self.source / name
        path.write_bytes(payload)
        return path

    def read_state(self):
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def write_state(self, state):
        self.state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

    @staticmethod
    def task_key(role="previous_office_action"):
        return f"case-document:oa_03:{role}"

    @staticmethod
    def attempt_rel(role="previous_office_action", attempt_id="attempt_001"):
        return f"attempts/case_document_oa_03_{role}/{attempt_id}"

    def start(self, role="previous_office_action", attempt_id="attempt_001"):
        return STARTER.start_attempt(
            self.state_path, self.read_state()["revision"], 3, role, attempt_id
        )

    def test_start_registers_exact_running_attempt_before_agent_and_validator_accepts(self):
        context = self.start()
        state = self.read_state()
        task = state["tasks"][self.task_key()]
        attempt = task["attempts"][0]

        self.assertTrue((self.root / context["attempt_dir"]).is_dir())
        self.assertEqual(context["revision"], 1)
        self.assertEqual(task["status"], "running")
        self.assertEqual(attempt["status"], "running")
        self.assertEqual(attempt["attempt_dir"], self.attempt_rel())
        self.assertEqual(len(state["running_tasks"]), 1)
        self.assertEqual(WORKFLOW.validate_task_workspace(self.root), [])

        before = self.state_path.read_bytes()
        verified = STARTER.verify_attempt(self.state_path, 3, "previous_office_action", "attempt_001")
        self.assertEqual(verified["attempt_dir"], self.attempt_rel())
        self.assertEqual(before, self.state_path.read_bytes())

    def test_contract7_case_uses_explicit_legacy_reply_attempt_version(self):
        reply_rounds = self.read_state()["reply_rounds"]
        state = CASE_START._initial_state("CN2024000001A")
        state["reply_rounds"] = reply_rounds
        self.write_state(state)
        context = self.start()
        selected = self.read_state()
        task = selected["tasks"][self.task_key()]
        attempt = task["attempts"][0]
        marker = selected["running_tasks"][0]
        self.assertEqual(context["task_key"], self.task_key())
        self.assertEqual(attempt["contract_version"], 6)
        self.assertEqual(marker["contract_version"], 6)

    def test_first_office_action_starts_in_oa_01_case_document_namespace(self):
        imported = PREPARER.prepare_inputs(
            self.root,
            "CN2024000001A",
            1,
            {
                "previous_office_action": (
                    self.write_source("oa-first.pdf", b"%PDF-1.7\nfirst office action"),
                    "user_file",
                ),
                "applicant_statement": (
                    self.write_source("statement-first.pdf", b"%PDF-1.7\nstatement"),
                    "user_file",
                ),
                "amended_claims": (
                    self.write_source("claims-first.txt", b"1. device"),
                    "user_file",
                ),
                "original_publication": (
                    self.write_source("publication-first.txt", b"publication"),
                    "user_file",
                ),
            },
        )
        state = self.read_state()
        state["reply_rounds"]["oa_01_reply"] = {
            "notice_round": 1,
            "application_number": "CN2024000001A",
            "status": "input_ready",
            "input_manifest_file": imported["manifest_file"],
            "input_manifest_sha256": imported["manifest_sha256"],
            "selected_case_documents": {},
        }
        ensure_selection_snapshots(self.root, state, PREPARER.SECURITY)
        self.write_state(state)

        context = STARTER.start_attempt(
            self.state_path, state["revision"], 1, "previous_office_action", "attempt_001"
        )

        self.assertEqual(context["task_key"], "case-document:oa_01:previous_office_action")
        self.assertEqual(
            context["attempt_dir"],
            "attempts/case_document_oa_01_previous_office_action/attempt_001",
        )
        self.assertTrue((self.root / context["attempt_dir"]).is_dir())
        self.assertEqual(
            self.read_state()["running_tasks"][0]["task_key"],
            "case-document:oa_01:previous_office_action",
        )
        verified = STARTER.verify_attempt(
            self.state_path, 1, "previous_office_action", "attempt_001"
        )
        self.assertEqual(verified["input_file"].split("/")[1], "oa_01_reply")
        self.assertEqual(WORKFLOW.validate_task_workspace(self.root), [])

    def test_agent_before_registration_and_orphan_directory_are_rejected(self):
        orphan = self.root / self.attempt_rel()
        orphan.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "not registered"):
            STARTER.verify_attempt(self.state_path, 3, "previous_office_action", "attempt_001")
        errors = WORKFLOW.validate_task_workspace(self.root)
        self.assertTrue(any("unregistered case_document attempt directory" in error for error in errors))

    def test_duplicate_attempt_is_rejected_without_mutating_state(self):
        self.start()
        before = self.state_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "not restartable"):
            self.start()
        self.assertEqual(before, self.state_path.read_bytes())

    def test_existing_path_is_rejected_without_mutating_state(self):
        (self.root / self.attempt_rel()).mkdir(parents=True)
        before = self.state_path.read_bytes()
        with self.assertRaises(ValueError):
            self.start()
        self.assertEqual(before, self.state_path.read_bytes())

    def test_symlink_attempt_path_is_rejected_without_mutating_state(self):
        family = self.root / "attempts/case_document_oa_03_previous_office_action"
        family.parent.mkdir(parents=True)
        outside = self.root.parent / "outside"
        outside.mkdir()
        try:
            family.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlinks unavailable: {exc}")
        before = self.state_path.read_bytes()
        with self.assertRaises(ValueError):
            self.start()
        self.assertEqual(before, self.state_path.read_bytes())
        self.assertFalse((outside / "attempt_001").exists())

    def test_invalid_role_and_non_input_ready_round_do_not_create_attempt(self):
        before = self.state_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "role is invalid"):
            self.start(role="not-a-role")
        self.assertEqual(before, self.state_path.read_bytes())

        state = self.read_state()
        state["reply_rounds"]["oa_03_reply"]["status"] = "awaiting_input"
        self.write_state(state)
        before = self.state_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "input_ready"):
            self.start()
        self.assertEqual(before, self.state_path.read_bytes())
        self.assertFalse((self.root / self.attempt_rel()).exists())

    def test_mkdir_failure_leaves_state_unchanged(self):
        before = self.state_path.read_bytes()
        with mock.patch.object(STARTER, "create_attempt_dir", side_effect=OSError("mkdir failed")):
            with self.assertRaisesRegex(OSError, "mkdir failed"):
                self.start()
        state = self.read_state()
        self.assertEqual(before, self.state_path.read_bytes())
        self.assertEqual(state["revision"], 0)
        self.assertNotIn(self.task_key(), state["tasks"])
        self.assertEqual(state["running_tasks"], [])
        self.assertFalse((self.root / self.attempt_rel()).exists())
        self.assertEqual(WORKFLOW.validate_task_workspace(self.root), [])

    def test_parent_swap_does_not_create_attempt_outside_workspace(self):
        attempts = self.root / "attempts"
        attempts.mkdir()
        moved = self.root / "attempts-moved"
        outside = self.root.parent / "outside"
        outside.mkdir()
        before = self.state_path.read_bytes()
        real_make_directory = STARTER.SECURITY.make_directory
        swapped = False

        def swap_parent(root, relative, **kwargs):
            nonlocal swapped
            if not swapped:
                swapped = True
                attempts.rename(moved)
                attempts.symlink_to(outside, target_is_directory=True)
            return real_make_directory(root, relative, **kwargs)

        try:
            with mock.patch.object(STARTER.SECURITY, "make_directory", side_effect=swap_parent):
                with self.assertRaisesRegex(ValueError, "untrusted symlink|not safely openable"):
                    self.start()
        finally:
            if attempts.is_symlink():
                attempts.unlink()
            if moved.exists():
                moved.rename(attempts)
        self.assertTrue(swapped)
        self.assertEqual(before, self.state_path.read_bytes())
        self.assertFalse((outside / "case_document_oa_03_previous_office_action").exists())

    def test_state_commit_failure_removes_only_new_empty_attempt_directory(self):
        lock_path = self.state_path.with_name(".workflow_state.json.lock")
        before = self.state_path.read_bytes()
        entries = tree_snapshot(self.root)
        with mock.patch.object(STARTER.UPDATER, "_write_state", side_effect=OSError("state write failed")):
            with self.assertRaisesRegex(OSError, "state write failed"):
                self.start()
        self.assertEqual(before, self.state_path.read_bytes())
        self.assertEqual(entries, tree_snapshot(self.root))
        self.assertFalse(lock_path.exists())
        self.assertFalse((self.root / "attempts").exists())
        self.assertFalse((self.root / self.attempt_rel()).exists())

    def test_crash_recovery_marks_interrupted_without_deleting_registered_directory(self):
        context = self.start()
        revision = STARTER.mark_interrupted(
            self.state_path, context["revision"], context["task_key"], "attempt_001"
        )
        state = self.read_state()
        self.assertEqual(revision, 2)
        self.assertEqual(state["tasks"][context["task_key"]]["status"], "interrupted")
        self.assertEqual(state["running_tasks"], [])
        self.assertTrue((self.root / context["attempt_dir"]).is_dir())
        self.assertEqual(WORKFLOW.validate_task_workspace(self.root), [])

    def test_crash_recovery_rejects_runtime_binding_on_attempt_or_marker(self):
        context = self.start()
        base = self.read_state()

        for location in ("attempt", "marker"):
            with self.subTest(location=location):
                state = json.loads(json.dumps(base))
                record = (
                    state["tasks"][context["task_key"]]["attempts"][0]
                    if location == "attempt"
                    else state["running_tasks"][0]
                )
                record["runtime_task_id"] = "ses_live"
                record["runtime_generation"] = 1
                self.write_state(state)
                before = self.state_path.read_bytes()

                with self.assertRaisesRegex(ValueError, "terminalize-runtime"):
                    STARTER.mark_interrupted(
                        self.state_path, context["revision"], context["task_key"], "attempt_001"
                    )

                self.assertEqual(before, self.state_path.read_bytes())


if __name__ == "__main__":
    unittest.main()
