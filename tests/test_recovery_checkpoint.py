import importlib.util
import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "recovery_checkpoint.py"
SPEC = importlib.util.spec_from_file_location("recovery_checkpoint_test", SCRIPT)
assert SPEC and SPEC.loader
RECOVERY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RECOVERY)
UPDATER_SCRIPT = ROOT / "scripts" / "update_workflow_state.py"
UPDATER_SPEC = importlib.util.spec_from_file_location("recovery_checkpoint_updater_test", UPDATER_SCRIPT)
assert UPDATER_SPEC and UPDATER_SPEC.loader
UPDATER = importlib.util.module_from_spec(UPDATER_SPEC)
UPDATER_SPEC.loader.exec_module(UPDATER)


class RecoveryCheckpointTest(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="recovery-checkpoint-"))
        self.root = self.temp / "CN123A"
        self.root.mkdir()
        (self.root / "task_info.json").write_text("{}\n", encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.temp, ignore_errors=True)

    def write_state(self, *, running=None, selected=None):
        attempt = {
            "attempt_id": "attempt_001",
            "status": "running" if running else "completed",
            "attempt_dir": "attempts/feature/attempt_001",
            "output_file": "attempts/feature/attempt_001/result.json",
            "input_files": ["task_info.json"],
        }
        task = {
            "agent": "feature",
            "status": "running" if running else "completed",
            "selected_attempt": selected,
            "attempts": [attempt],
        }
        state = {"revision": 7, "tasks": {"feature": task}, "running_tasks": running or []}
        (self.root / "workflow_state.json").write_text(json.dumps(state) + "\n", encoding="utf-8")

    def write_v7_state(self, *, mode="coordinator", status="interrupted", runtime=None, marker=False, marker_executor=None):
        executor = {"mode": mode, "execution_id": "exec-test-001"}
        attempt = {
            "attempt_id": "attempt_001",
            "status": status,
            "contract_version": 7,
            "executor": executor,
            "attempt_dir": "attempts/feature/attempt_001",
            "output_file": "attempts/feature/attempt_001/result.json",
            "input_files": ["task_info.json"],
        }
        if runtime is not None:
            attempt.update(runtime)
        task = {
            "agent": "feature",
            "status": "running" if status == "running" else status,
            "selected_attempt": None,
            "attempts": [attempt],
        }
        running_tasks = []
        if marker:
            running_marker = {
                "task_key": "feature",
                "agent": "feature",
                "attempt_id": "attempt_001",
                "attempt_dir": attempt["attempt_dir"],
                "output_file": attempt["output_file"],
                "input_files": attempt["input_files"],
                "status": "running",
                "contract_version": 7,
                "executor": marker_executor if marker_executor is not None else executor,
            }
            if runtime is not None:
                running_marker.update(runtime)
            running_tasks.append(running_marker)
        state = {
            "schema_version": 3,
            "contract_version": 7,
            "revision": 8,
            "tasks": {"feature": task},
            "running_tasks": running_tasks,
        }
        (self.root / "workflow_state.json").write_text(json.dumps(state) + "\n", encoding="utf-8")
        return state

    def test_continue_model_change_and_stage_failure_return_same_checkpoint(self):
        marker = {
            "task_key": "feature",
            "agent": "feature",
            "attempt_id": "attempt_001",
            "attempt_dir": "attempts/feature/attempt_001",
            "output_file": "attempts/feature/attempt_001/result.json",
            "input_files": ["task_info.json"],
            "status": "running",
        }
        self.write_state(running=[marker])
        results = [RECOVERY.recovery_decision(self.root, trigger=trigger) for trigger in RECOVERY.TRIGGERS]
        self.assertEqual({item["decision"] for item in results}, {"reconcile_running"})
        self.assertEqual(results[0]["checkpoint"], results[1]["checkpoint"])
        self.assertEqual(results[1]["checkpoint"], results[2]["checkpoint"])
        self.assertFalse(any(self.temp.glob(".history/**/run_*")))
        self.assertFalse(results[0]["restart_performed"])

    def test_selected_checkpoint_is_resumed_without_restart(self):
        self.write_state(selected="attempt_001")
        result = RECOVERY.recovery_decision(self.root, trigger="continue")
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["decision"], "resume_selected")
        self.assertIn("/tasks/feature/selected_attempt", result["selected_pointers"])
        self.assertFalse(result["restart_performed"])

    def test_no_running_or_selected_result_returns_same_root_checkpoint(self):
        self.write_state()
        result = RECOVERY.recovery_decision(self.root, trigger="stage-failure")
        self.assertEqual(result["decision"], "resume_checkpoint")
        self.assertEqual(result["revision"], 7)
        self.assertEqual(result["checkpoint"]["workspace_root"], str(self.root))

    def test_empty_root_with_archive_requires_manual_recovery(self):
        (self.root / "task_info.json").unlink()
        archive = self.temp / ".history" / self.root.name / "run_001"
        archive.mkdir(parents=True)
        (archive / "workflow_state.json").write_text("{}\n", encoding="utf-8")
        before = sorted(path.relative_to(self.temp).as_posix() for path in self.temp.rglob("*"))
        result = RECOVERY.recovery_decision(self.root, trigger="continue")
        after = sorted(path.relative_to(self.temp).as_posix() for path in self.temp.rglob("*"))
        self.assertEqual(result["status"], "manual_recovery_required")
        self.assertEqual(result["decision"], "manual_recovery_required")
        self.assertEqual(result["archive_runs"], ["run_001"])
        self.assertFalse(result["restart_performed"])
        self.assertEqual(before, after)

    def test_missing_state_requires_manual_recovery(self):
        result = RECOVERY.recovery_decision(self.root, trigger="model-change")
        self.assertEqual(result["status"], "manual_recovery_required")
        self.assertIn("missing", result["reason"])

    def test_interrupted_preflight_is_reported_before_generic_checkpoint(self):
        attempt_dir = self.root / "attempts" / "feature" / "attempt_001"
        attempt_dir.mkdir(parents=True)
        (attempt_dir / "result.preflight.json").write_text(
            '{"task_key":"feature","attempt_id":"attempt_001"}\n',
            encoding="utf-8",
        )
        (attempt_dir / "result.preflight.state.json").write_text(json.dumps({
            "schema": "codex-agent-result-preflight-state",
            "version": 1,
            "task_key": "feature",
            "attempt_id": "attempt_001",
            "terminal": None,
            "seen_hashes": ["a" * 64, "b" * 64],
            "repair_count": 1,
            "init_snapshot": {
                "runtime_binding": {
                    "runtime_task_id": "runtime-feature-001",
                    "runtime_generation": 1,
                },
            },
        }), encoding="utf-8")
        attempt = {
            "attempt_id": "attempt_001",
            "status": "interrupted",
            "attempt_dir": "attempts/feature/attempt_001",
            "output_file": "attempts/feature/attempt_001/result.json",
            "input_files": ["task_info.json"],
            "artifact_files": [],
            "runtime_task_id": "runtime-feature-001",
            "runtime_generation": 1,
        }
        state = {
            "revision": 8,
            "tasks": {"feature": {
                "agent": "feature", "status": "interrupted", "selected_attempt": None,
                "attempts": [attempt],
            }},
            "running_tasks": [],
        }
        (self.root / "workflow_state.json").write_text(json.dumps(state) + "\n", encoding="utf-8")

        results = [RECOVERY.recovery_decision(self.root, trigger=trigger) for trigger in RECOVERY.TRIGGERS]
        self.assertEqual({item["decision"] for item in results}, {"resume_interrupted"})
        candidate = results[0]["recovery_candidates"][0]
        self.assertEqual(candidate["action"], "resume_same_attempt")
        self.assertEqual(candidate["repair_count"], 1)
        self.assertEqual(candidate["seen_hashes"], ["a" * 64, "b" * 64])
        self.assertEqual(results[0]["checkpoint"], results[1]["checkpoint"])
        self.assertEqual(results[1]["checkpoint"], results[2]["checkpoint"])

    def test_interrupted_fetch_without_preflight_is_resumable(self):
        attempt_dir = self.root / "attempts" / "fetch_D1" / "attempt_001"
        attempt_dir.mkdir(parents=True)
        state = {
            "revision": 4,
            "tasks": {"fetch_D1": {
                "agent": "fetch", "status": "interrupted", "selected_attempt": None,
                "attempts": [{
                    "attempt_id": "attempt_001", "status": "interrupted",
                    "attempt_dir": "attempts/fetch_D1/attempt_001",
                    "output_file": "attempts/fetch_D1/attempt_001/result.json",
                    "input_files": ["task_info.json"], "artifact_files": [],
                    "runtime_task_id": "runtime-fetch-001", "runtime_generation": 1,
                }],
            }},
            "running_tasks": [],
        }
        (self.root / "workflow_state.json").write_text(json.dumps(state) + "\n", encoding="utf-8")

        result = RECOVERY.recovery_decision(self.root, trigger="continue")

        self.assertEqual(result["decision"], "resume_interrupted")
        candidate = result["recovery_candidates"][0]
        self.assertEqual(candidate["action"], "resume_same_attempt")
        self.assertTrue(candidate["recoverable"])
        self.assertNotIn("draft_file", candidate)

    def test_interrupted_published_output_without_state_hash_is_reused_by_gate(self):
        attempt_dir = self.root / "attempts" / "feature" / "attempt_001"
        attempt_dir.mkdir(parents=True)
        output = attempt_dir / "result.json"
        output.write_text(
            '{"task_key":"feature","attempt_id":"attempt_001"}\n', encoding="utf-8"
        )
        (attempt_dir / "result.preflight.state.json").write_text(json.dumps({
            "schema": "codex-agent-result-preflight-state",
            "version": 1,
            "task_key": "feature",
            "attempt_id": "attempt_001",
            "terminal": "published",
            "publish_sha256": "0" * 64,
        }), encoding="utf-8")
        state = {
            "revision": 5,
            "tasks": {"feature": {
                "agent": "feature", "status": "interrupted", "selected_attempt": None,
                "attempts": [{
                    "attempt_id": "attempt_001", "status": "interrupted",
                    "attempt_dir": "attempts/feature/attempt_001",
                    "output_file": "attempts/feature/attempt_001/result.json",
                    "input_files": ["task_info.json"], "artifact_files": [],
                    "runtime_task_id": "runtime-feature-001", "runtime_generation": 1,
                }],
            }},
            "running_tasks": [],
        }
        (self.root / "workflow_state.json").write_text(json.dumps(state) + "\n", encoding="utf-8")

        result = RECOVERY.recovery_decision(self.root, trigger="stage-failure")

        self.assertEqual(result["decision"], "resume_interrupted")
        candidate = result["recovery_candidates"][0]
        self.assertEqual(candidate["action"], "reuse_existing_output")
        self.assertTrue(candidate["recoverable"])
        self.assertFalse(candidate["hash_registered"])
        self.assertEqual(candidate["result_sha256"], RECOVERY.SECURITY.read_relative(
            self.root, "attempts/feature/attempt_001/result.json"
        ).digest)
        self.assertEqual(result["selected_pointers"], [])
        self.assertIsNone(state["tasks"]["feature"]["selected_attempt"])

    def test_registered_reply_markdown_resumes_without_selection_or_mutation(self):
        attempt_dir = self.root / "attempts" / "reply_oa_03" / "attempt_001"
        attempt_dir.mkdir(parents=True)
        output = attempt_dir / "office_action_response.md"
        output_bytes = "对申请人意见的答复\n\n针对（1）答复。\n".encode("utf-8")
        output.write_bytes(output_bytes)
        output_file = str(output.relative_to(self.root))
        state = {
            "revision": 9,
            "tasks": {"reply:oa_03": {
                "agent": "reply", "status": "interrupted", "selected_attempt": None,
                "reply_round_id": "oa_03_reply",
                "attempts": [{
                    "attempt_id": "attempt_001", "status": "interrupted",
                    "attempt_dir": str(attempt_dir.relative_to(self.root)),
                    "output_file": output_file,
                    "delivery_file": "reply_rounds/oa_03_reply/oa_03_office_action_response.md",
                    "input_files": ["task_info.json"], "artifact_files": [],
                    "result_sha256": hashlib.sha256(output_bytes).hexdigest(),
                    "runtime_task_id": "reply-runtime-001", "runtime_generation": 1,
                }],
            }},
            "running_tasks": [],
        }
        (self.root / "workflow_state.json").write_text(
            json.dumps(state) + "\n", encoding="utf-8"
        )

        checkpoint = RECOVERY.recovery_decision(self.root, trigger="continue")
        self.assertEqual(checkpoint["decision"], "resume_interrupted")
        candidate = checkpoint["recovery_candidates"][0]
        self.assertEqual(candidate["action"], "reuse_existing_output")
        self.assertTrue(candidate["recoverable"])

        revision = UPDATER.resume_interrupted_attempt(
            self.root / "workflow_state.json", 9, "reply:oa_03", "attempt_001",
            "reply-runtime-001", 1,
        )
        self.assertEqual(revision, 10)
        updated = json.loads((self.root / "workflow_state.json").read_text(encoding="utf-8"))
        task = updated["tasks"]["reply:oa_03"]
        self.assertIsNone(task["selected_attempt"])
        self.assertEqual(task["status"], "running")
        self.assertEqual(task["attempts"][0]["status"], "running")
        self.assertEqual(output.read_bytes(), output_bytes)
        self.assertEqual(updated["running_tasks"][0]["output_file"], output_file)

    def test_interrupted_without_recovery_files_explicitly_recommends_new_attempt(self):
        attempt_dir = self.root / "attempts" / "feature" / "attempt_001"
        attempt_dir.mkdir(parents=True)
        state = {
            "revision": 3,
            "tasks": {"feature": {
                "agent": "feature", "status": "interrupted", "selected_attempt": None,
                "attempts": [{
                    "attempt_id": "attempt_001", "status": "interrupted",
                    "attempt_dir": "attempts/feature/attempt_001",
                    "output_file": "attempts/feature/attempt_001/result.json",
                    "input_files": ["task_info.json"], "artifact_files": [],
                }],
            }},
            "running_tasks": [],
        }
        (self.root / "workflow_state.json").write_text(json.dumps(state) + "\n", encoding="utf-8")

        result = RECOVERY.recovery_decision(self.root, trigger="stage-failure")

        self.assertEqual(result["decision"], "start_next_attempt")
        candidate = result["interrupted_attempts"][0]
        self.assertFalse(candidate["recoverable"])
        self.assertIn("new attempt", candidate["recommendation"])

    def test_v7_local_coordinator_execution_id_is_not_a_resumable_runtime(self):
        attempt_dir = self.root / "attempts" / "feature" / "attempt_001"
        attempt_dir.mkdir(parents=True)
        (attempt_dir / "result.json").write_text(
            '{"task_key":"feature","attempt_id":"attempt_001"}\n', encoding="utf-8"
        )
        self.write_v7_state(mode="coordinator")

        result = RECOVERY.recovery_decision(self.root, trigger="continue")

        self.assertEqual(result["decision"], "start_next_attempt")
        candidate = result["interrupted_attempts"][0]
        self.assertFalse(candidate["recoverable"])
        self.assertIn("no resumable native session", candidate["reason"])
        self.assertNotIn("runtime_task_id", candidate)
        self.assertIn("new coordinator execution", candidate["recommendation"])

    def test_v7_specialist_interrupted_attempt_requires_and_reuses_real_runtime_tuple(self):
        attempt_dir = self.root / "attempts" / "feature" / "attempt_001"
        attempt_dir.mkdir(parents=True)
        runtime = {"runtime_task_id": "native-feature-001", "runtime_generation": 1}
        self.write_v7_state(mode="specialist", runtime=runtime)

        result = RECOVERY.recovery_decision(self.root, trigger="model-change")

        self.assertEqual(result["decision"], "resume_interrupted")
        candidate = result["recovery_candidates"][0]
        self.assertEqual(candidate["action"], "resume_same_attempt")
        self.assertEqual(candidate["runtime_task_id"], "native-feature-001")
        self.assertEqual(candidate["runtime_generation"], 1)

    def test_v7_coordinator_with_native_session_requires_exact_marker_executor(self):
        runtime = {"runtime_task_id": "native-coordinator-session", "runtime_generation": 2}
        self.write_v7_state(mode="coordinator", status="running", runtime=runtime, marker=True)

        result = RECOVERY.recovery_decision(self.root, trigger="continue")

        self.assertEqual(result["decision"], "reconcile_running")
        self.assertEqual(result["running_tasks"][0]["executor"], {
            "mode": "coordinator", "execution_id": "exec-test-001"
        })
        self.assertEqual(result["running_tasks"][0]["contract_version"], 7)

    def test_v7_local_coordinator_running_marker_allows_no_native_binding(self):
        self.write_v7_state(mode="coordinator", status="running", marker=True)

        result = RECOVERY.recovery_decision(self.root, trigger="continue")

        self.assertEqual(result["decision"], "reconcile_running")
        self.assertEqual(result["running_tasks"][0]["executor"]["mode"], "coordinator")
        self.assertNotIn("runtime_task_id", result["running_tasks"][0])

    def test_v7_running_marker_rejects_executor_mismatch(self):
        self.write_v7_state(
            mode="coordinator", status="running", marker=True,
            marker_executor={"mode": "specialist", "execution_id": "exec-test-001"},
        )

        result = RECOVERY.recovery_decision(self.root, trigger="continue")

        self.assertEqual(result["decision"], "manual_recovery_required")
        self.assertIn("executor identity", result["reason"])


if __name__ == "__main__":
    unittest.main()
