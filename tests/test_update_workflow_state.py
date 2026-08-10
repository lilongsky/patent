import importlib.util
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "update_workflow_state.py"
SPEC = importlib.util.spec_from_file_location("update_workflow_state", SCRIPT)
UPDATER = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(UPDATER)


class WorkflowStateUpdateTest(unittest.TestCase):
    def test_concurrent_stale_revision_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text(
                '{"revision": 7, "left": 0, "right": 0}',
                encoding="utf-8",
            )
            first_locked = threading.Event()
            second_waiting = threading.Event()
            release_first = threading.Event()
            call_guard = threading.Lock()
            flock_calls = 0
            real_flock = UPDATER.fcntl.flock
            real_replace = UPDATER.os.replace

            def observed_flock(descriptor, operation):
                nonlocal flock_calls
                with call_guard:
                    flock_calls += 1
                    call_number = flock_calls
                if call_number == 1:
                    result = real_flock(descriptor, operation)
                    first_locked.set()
                    return result
                second_waiting.set()
                return real_flock(descriptor, operation)

            def delayed_replace(source, destination):
                self.assertTrue(release_first.wait(2))
                return real_replace(source, destination)

            with (
                mock.patch.object(UPDATER.fcntl, "flock", side_effect=observed_flock),
                mock.patch.object(UPDATER.os, "replace", side_effect=delayed_replace),
                ThreadPoolExecutor(max_workers=2) as pool,
            ):
                first = pool.submit(
                    UPDATER.update_state,
                    state_path,
                    7,
                    [{"op": "replace", "path": "/left", "value": 1}],
                )
                self.assertTrue(first_locked.wait(2))
                second = pool.submit(
                    UPDATER.update_state,
                    state_path,
                    7,
                    [{"op": "replace", "path": "/right", "value": 1}],
                )
                self.assertTrue(second_waiting.wait(2))
                release_first.set()
                self.assertEqual(first.result(), 8)
                with self.assertRaisesRegex(ValueError, "expected revision 7, found 8"):
                    second.result()

            self.assertEqual(
                json.loads(state_path.read_text(encoding="utf-8")),
                {"revision": 8, "left": 1, "right": 0},
            )

    def test_interruption_before_replace_preserves_entire_state(self):
        original = {
            "revision": 7,
            "tasks": {"search": {"status": "running"}},
            "running_tasks": [{"task_key": "search"}],
            "paper_rounds": {"round_001": {"status": "running"}},
        }
        operations = [
            {"op": "replace", "path": "/tasks/search/status", "value": "completed"},
            {"op": "remove", "path": "/running_tasks/0"},
            {"op": "replace", "path": "/paper_rounds/round_001/status", "value": "completed"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text(json.dumps(original), encoding="utf-8")
            original_bytes = state_path.read_bytes()

            with mock.patch.object(UPDATER.os, "replace", side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    UPDATER.update_state(state_path, 7, operations)

            self.assertEqual(state_path.read_bytes(), original_bytes)
            self.assertEqual(list(state_path.parent.glob(".workflow_state.json.*.tmp")), [])

            self.assertEqual(UPDATER.update_state(state_path, 7, operations), 8)
            updated = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(updated["revision"], 8)
            self.assertEqual(updated["tasks"]["search"]["status"], "completed")
            self.assertEqual(updated["running_tasks"], [])
            self.assertEqual(updated["paper_rounds"]["round_001"]["status"], "completed")

    def test_revision_conflict_preserves_state(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text('{"revision": 3, "phase": "search"}', encoding="utf-8")
            original_bytes = state_path.read_bytes()

            with self.assertRaisesRegex(ValueError, "expected revision 2"):
                UPDATER.update_state(
                    state_path,
                    2,
                    [{"op": "replace", "path": "/phase", "value": "judge"}],
                )

            self.assertEqual(state_path.read_bytes(), original_bytes)

    def test_invalid_path_preserves_state(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text('{"revision": 3, "tasks": {}}', encoding="utf-8")
            original_bytes = state_path.read_bytes()

            with self.assertRaisesRegex(ValueError, "path does not exist"):
                UPDATER.update_state(
                    state_path,
                    3,
                    [{"op": "replace", "path": "/tasks/missing/status", "value": "running"}],
                )

            self.assertEqual(state_path.read_bytes(), original_bytes)

    def test_checked_callback_cannot_mutate_or_partially_write_state(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text('{"revision": 3, "phase": "search"}', encoding="utf-8")
            before = state_path.read_bytes()

            def invalid_builder(snapshot):
                snapshot["phase"] = "judge"
                raise ValueError("candidate rejected")

            with self.assertRaisesRegex(ValueError, "candidate rejected"):
                UPDATER.update_state_checked(state_path, 3, invalid_builder)
            self.assertEqual(before, state_path.read_bytes())

    def test_generic_cli_guard_reserves_reply_selection_transitions(self):
        forbidden = [
            {"op": "replace", "path": "/tasks", "value": {}},
            {"op": "replace", "path": "/tasks/reply~1oa_03/status", "value": "completed"},
            {"op": "add", "path": "/tasks/reply-review~1oa_03/selected_attempt", "value": "attempt_001"},
            {"op": "add", "path": "/tasks/reply-review-precheck~1oa_03/selected_attempt", "value": "attempt_001"},
            {"op": "replace", "path": "/tasks/amendment-review~1oa_03/attempts/0/status", "value": "completed"},
            {"op": "add", "path": "/reply_rounds/oa_03_reply/selected_reply", "value": {}},
            {"op": "add", "path": "/reply_rounds/oa_03_reply/selected_reply_precheck", "value": {}},
            {"op": "add", "path": "/reply_rounds/oa_03_reply/selected_case_documents", "value": {}},
            {"op": "add", "path": "/reply_rounds/oa_03_reply/selected_evidence_recheck", "value": {}},
            {"op": "replace", "path": "/reply_rounds/oa_03_reply/status", "value": "reply_prechecked"},
            {"op": "replace", "path": "/reply_rounds/oa_03_reply/status", "value": "drafted"},
            {"op": "add", "path": "/reply_rounds/oa_03_reply", "value": {"status": "completed"}},
            {"op": "replace", "path": "/reply_rounds", "value": {}},
        ]
        for operation in forbidden:
            with self.subTest(path=operation["path"]):
                with self.assertRaisesRegex(ValueError, "reserved for validate_reply_candidate --apply"):
                    UPDATER.reject_cli_reply_selection_operations([operation])

        UPDATER.reject_cli_reply_selection_operations([
            {"op": "add", "path": "/tasks/amendment-review~1oa_03/attempts/0/input_files/-", "value": "anchor.json"},
            {"op": "replace", "path": "/tasks/amendment-review~1oa_03/attempts/0/claim_anchor_sha256", "value": "0" * 64},
            {"op": "replace", "path": "/reply_rounds/oa_03_reply/status", "value": "input_ready"},
            {"op": "add", "path": "/reply_rounds/oa_03_reply", "value": {"status": "input_ready"}},
        ])

    def test_generic_cli_guard_rejects_overlapping_paths_and_terminal_round_rewrites(self):
        state = {
            "tasks": {"reply-review:oa_03": {"status": "completed", "attempts": [{"status": "completed"}]}},
            "reply_rounds": {"oa_03_reply": {
                "status": "completed",
                "selected_case_documents": {"current_claims": {"result_file": "old"}},
                "selected_evidence_recheck": {"judge": {"result_file": "old"}},
                "selected_reply": {"result_file": "old"},
            }},
        }
        forbidden = [
            {"op": "replace", "path": "/tasks/reply-review:oa_03/status/child", "value": "running"},
            {"op": "replace", "path": "/tasks/reply-review:oa_03/selected_attempt/child", "value": "attempt_002"},
            {"op": "replace", "path": "/tasks/reply-review:oa_03/attempts/0/status/child", "value": "running"},
            {"op": "replace", "path": "/reply_rounds/oa_03_reply/selected_reply/result_file", "value": "new"},
            {"op": "replace", "path": "/reply_rounds/oa_03_reply/selected_case_documents", "value": {}},
            {"op": "replace", "path": "/reply_rounds/oa_03_reply/selected_case_documents/current_claims/result_file", "value": "new"},
            {"op": "replace", "path": "/reply_rounds/oa_03_reply/selected_evidence_recheck/judge/result_file", "value": "new"},
            {"op": "remove", "path": "/reply_rounds/oa_03_reply/status"},
            {"op": "replace", "path": "/reply_rounds/oa_03_reply/status", "value": "input_ready"},
            {"op": "replace", "path": "/reply_rounds/oa_03_reply", "value": {"status": "input_ready"}},
        ]
        for operation in forbidden:
            with self.subTest(path=operation["path"]):
                with tempfile.TemporaryDirectory() as directory:
                    state_path = Path(directory) / "workflow_state.json"
                    state_path.write_text(json.dumps({"revision": 1, **state}), encoding="utf-8")
                    before = state_path.read_bytes()
                    with self.assertRaisesRegex(ValueError, "reserved for validate_reply_candidate --apply"):
                        UPDATER.update_state(state_path, 1, [operation], protect_reply_selection=True)
                    self.assertEqual(state_path.read_bytes(), before)
                    self.assertEqual(json.loads(state_path.read_text(encoding="utf-8"))["revision"], 1)


if __name__ == "__main__":
    unittest.main()
