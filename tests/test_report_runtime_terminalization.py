import hashlib
import importlib.util
import json
import re
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "update_workflow_state.py"
SPEC = importlib.util.spec_from_file_location("report_runtime_terminalization_updater", SCRIPT)
UPDATER = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(UPDATER)


class ReportRuntimeTerminalizationTest(unittest.TestCase):
    @staticmethod
    def _write_json(path: Path, payload: object) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def _case(self, *, valid_report: bool = False, registered_hash: str | None = None):
        root = Path(tempfile.mkdtemp())
        judge_path = root / "attempts/judge/attempt_001/result.json"
        judge_payload = {
            "task_key": "judge",
            "attempt_id": "attempt_001",
            "claims_allowable": None,
            "rejection_type": "none",
            "novelty_conclusion": "provisional",
            "inventive_step_conclusion": "provisional",
        }
        self._write_json(judge_path, judge_payload)
        judge_sha = hashlib.sha256(judge_path.read_bytes()).hexdigest()

        report_dir = root / "attempts/report/attempt_001"
        report_path = report_dir / "report.md"
        report_path.parent.mkdir(parents=True, exist_ok=True)
        conclusion = "\n## 最终结论\n" if valid_report else ""
        report_path.write_text(
            "# 新颖性\n## 创造性\n## 检索\n" + conclusion + "<!-- REPORT_END -->\n",
            encoding="utf-8",
        )
        manifest = {
            "failed_paper_fulltexts": [],
            "selected_judge": {
                "path": "attempts/judge/attempt_001/result.json",
                "sha256": judge_sha,
            },
            "judge_summary": {
                "claims_allowable": None,
                "rejection_type": "none",
                "novelty_conclusion": "provisional",
                "inventive_step_conclusion": "provisional",
            },
            "evidence_manifest": [{
                "path": "attempts/judge/attempt_001/result.json",
                "sha256": judge_sha,
            }],
        }
        self._write_json(report_dir / "report.json", manifest)
        report_sha = hashlib.sha256(report_path.read_bytes()).hexdigest()
        attempt = {
            "attempt_id": "attempt_001",
            "status": "running",
            "attempt_dir": "attempts/report/attempt_001",
            "output_file": "attempts/report/attempt_001/report.md",
            "input_files": ["attempts/judge/attempt_001/result.json"],
            "artifact_files": ["attempts/report/attempt_001/report.json"],
            "runtime_task_id": "runtime-report-1",
            "runtime_generation": 1,
        }
        if registered_hash is not None:
            attempt["result_sha256"] = registered_hash
        marker = {
            "task_key": "report",
            "agent": "report",
            "attempt_id": "attempt_001",
            "attempt_dir": attempt["attempt_dir"],
            "output_file": attempt["output_file"],
            "input_files": attempt["input_files"],
            "status": "running",
            "runtime_task_id": "runtime-report-1",
            "runtime_generation": 1,
        }
        state = {
            "revision": 1,
            "tasks": {
                "judge": {
                    "agent": "judge",
                    "status": "completed",
                    "selected_attempt": "attempt_001",
                    "attempts": [{
                        "attempt_id": "attempt_001",
                        "status": "completed",
                        "attempt_dir": "attempts/judge/attempt_001",
                        "output_file": "attempts/judge/attempt_001/result.json",
                        "result_sha256": judge_sha,
                    }],
                },
                "report": {
                    "agent": "report",
                    "status": "running",
                    "selected_attempt": None,
                    "attempts": [attempt],
                },
            },
            "running_tasks": [marker],
        }
        state_path = root / "workflow_state.json"
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return root, state_path, report_path, report_sha

    @staticmethod
    def _register_hash(state_path: Path, report_sha: str) -> None:
        argv = [
            "update_workflow_state.py",
            "--state", str(state_path),
            "--expected-revision", "1",
            "--ops-json", json.dumps([{
                "op": "add",
                "path": "/tasks/report/attempts/0/result_sha256",
                "value": report_sha,
            }]),
        ]
        with (
            mock.patch.object(UPDATER, "state_path", side_effect=Path),
            mock.patch.object(UPDATER.sys, "argv", argv),
            mock.patch("builtins.print"),
        ):
            if UPDATER.main() != 0:
                raise AssertionError("existing --ops-json hash registration failed")
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if state["revision"] != 2 or state["tasks"]["report"]["attempts"][0].get("result_sha256") != report_sha:
            raise AssertionError("unexpected hash-registration state")

    def _interrupted_report_case(self):
        root, state_path, report_path, _report_sha = self._case()
        state = json.loads(state_path.read_text(encoding="utf-8"))
        task = state["tasks"]["report"]
        attempt = task["attempts"][0]
        saved_marker = json.loads(json.dumps(state["running_tasks"][0]))
        task["status"] = "interrupted"
        attempt["status"] = "interrupted"
        attempt.pop("result_sha256", None)
        attempt[UPDATER.RECOVERY_MARKER_FIELD] = saved_marker
        state["running_tasks"] = []
        state_path.write_text(
            json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        manifest_path = root / attempt["artifact_files"][0]
        manifest_bytes = manifest_path.read_bytes()
        report_path.unlink()
        return root, state_path, report_path, manifest_path, saved_marker, manifest_bytes

    def test_terminalize_interrupted_report_role_failure_preserves_marker_and_artifact(self):
        (
            root,
            state_path,
            report_path,
            manifest_path,
            saved_marker,
            manifest_bytes,
        ) = self._interrupted_report_case()

        revision = UPDATER.terminalize_interrupted_report_failure(
            state_path,
            1,
            "report",
            "attempt_001",
            "runtime-report-1",
            1,
            UPDATER.REPORT_ROLE_RECOVERY_REASON,
        )

        self.assertEqual(revision, 2)
        updated = json.loads(state_path.read_text(encoding="utf-8"))
        task = updated["tasks"]["report"]
        attempt = task["attempts"][0]
        self.assertEqual(task["status"], "failed")
        self.assertEqual(attempt["status"], "failed")
        self.assertIsNone(task["selected_attempt"])
        self.assertEqual(updated["running_tasks"], [])
        self.assertEqual(attempt[UPDATER.RECOVERY_MARKER_FIELD], saved_marker)
        self.assertEqual(
            attempt[UPDATER.REPORT_ROLE_RECOVERY_FAILURE_FIELD],
            {
                "reason_code": UPDATER.REPORT_ROLE_RECOVERY_REASON,
                "coordinator_assertion": "native_runtime_terminated_role_not_recoverable",
            },
        )
        self.assertIsNone(attempt.get("result_sha256"))
        self.assertFalse(report_path.exists())
        self.assertEqual(manifest_path.read_bytes(), manifest_bytes)

    def test_cli_terminalize_interrupted_report_role_failure_route(self):
        _root, state_path, _report_path, _manifest_path, _marker, _manifest_bytes = (
            self._interrupted_report_case()
        )
        argv = [
            "update_workflow_state.py",
            "--state",
            str(state_path),
            "--expected-revision",
            "1",
            "--terminalize-interrupted-report",
            "--task-key",
            "report",
            "--attempt-id",
            "attempt_001",
            "--runtime-task-id",
            "runtime-report-1",
            "--runtime-generation",
            "1",
            "--report-role-failure-reason",
            UPDATER.REPORT_ROLE_RECOVERY_REASON,
        ]
        with (
            mock.patch.object(UPDATER, "state_path", side_effect=Path),
            mock.patch.object(UPDATER.sys, "argv", argv),
            mock.patch("builtins.print"),
        ):
            self.assertEqual(UPDATER.main(), 0)
        updated = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(updated["tasks"]["report"]["status"], "failed")
        self.assertEqual(updated["tasks"]["report"]["attempts"][0]["status"], "failed")

    def test_terminalize_interrupted_report_role_failure_rejects_unsafe_states(self):
        cases = (
            "selected",
            "running_marker",
            "marker_runtime",
            "marker_output",
            "marker_status",
            "attempt_runtime",
            "argument_runtime",
            "registered_hash",
            "existing_output",
            "missing_marker",
            "wrong_reason",
            "wrong_revision",
            "non_report",
        )
        for case in cases:
            with self.subTest(case=case):
                (
                    _root,
                    state_path,
                    report_path,
                    manifest_path,
                    _saved_marker,
                    _manifest_bytes,
                ) = self._interrupted_report_case()
                state_before = state_path.read_bytes()
                manifest_before = manifest_path.read_bytes()
                state = json.loads(state_before)
                task = state["tasks"]["report"]
                attempt = task["attempts"][0]
                if case == "selected":
                    task["selected_attempt"] = "attempt_001"
                elif case == "running_marker":
                    state["running_tasks"].append(attempt[UPDATER.RECOVERY_MARKER_FIELD])
                elif case == "marker_runtime":
                    attempt[UPDATER.RECOVERY_MARKER_FIELD]["runtime_task_id"] = "other-runtime"
                elif case == "marker_output":
                    attempt[UPDATER.RECOVERY_MARKER_FIELD]["output_file"] = (
                        "attempts/report/attempt_001/other.md"
                    )
                elif case == "marker_status":
                    attempt[UPDATER.RECOVERY_MARKER_FIELD]["status"] = "interrupted"
                elif case == "attempt_runtime":
                    attempt["runtime_task_id"] = "other-runtime"
                elif case == "registered_hash":
                    attempt["result_sha256"] = "0" * 64
                elif case == "existing_output":
                    report_path.write_text("draft\n", encoding="utf-8")
                elif case == "missing_marker":
                    attempt.pop(UPDATER.RECOVERY_MARKER_FIELD)
                elif case == "wrong_reason":
                    pass
                elif case == "wrong_revision":
                    pass
                elif case == "non_report":
                    task["agent"] = "paper"
                    attempt[UPDATER.RECOVERY_MARKER_FIELD]["agent"] = "paper"
                state_path.write_text(
                    json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
                state_before_call = state_path.read_bytes()
                expected_revision = 2 if case == "wrong_revision" else 1
                reason = "wrong" if case == "wrong_reason" else UPDATER.REPORT_ROLE_RECOVERY_REASON
                runtime_id = "other-runtime" if case == "argument_runtime" else "runtime-report-1"
                with self.assertRaises(ValueError):
                    UPDATER.terminalize_interrupted_report_failure(
                        state_path,
                        expected_revision,
                        "report",
                        "attempt_001",
                        runtime_id,
                        1,
                        reason,
                    )
                self.assertEqual(state_path.read_bytes(), state_before_call)
                self.assertEqual(manifest_path.read_bytes(), manifest_before)

    def test_two_step_hash_registration_then_report_rejection_preserves_bytes(self):
        root, state_path, report_path, report_sha = self._case()
        self._register_hash(state_path, report_sha)
        before_state = state_path.read_bytes()
        before_report = report_path.read_bytes()

        revision = UPDATER.terminalize_runtime_task(
            state_path,
            2,
            "report",
            "attempt_001",
            "runtime-report-1",
            1,
            "failed",
            True,
        )

        self.assertEqual(revision, 3)
        updated = json.loads(state_path.read_text(encoding="utf-8"))
        task = updated["tasks"]["report"]
        self.assertEqual(task["status"], "failed")
        self.assertEqual(task["attempts"][0]["status"], "failed")
        self.assertIsNone(task["selected_attempt"])
        self.assertEqual(updated["running_tasks"], [])
        self.assertEqual(task["attempts"][0]["result_sha256"], report_sha)
        self.assertEqual(task["attempts"][0]["recovery_marker"]["runtime_task_id"], "runtime-report-1")
        self.assertEqual(report_path.read_bytes(), before_report)
        self.assertNotEqual(state_path.read_bytes(), before_state)

    def test_valid_report_is_rejected_by_existing_output_exception(self):
        root, state_path, report_path, report_sha = self._case(valid_report=True)
        self._register_hash(state_path, report_sha)
        before_state = state_path.read_bytes()
        before_report = report_path.read_bytes()

        with self.assertRaisesRegex(ValueError, "output_file"):
            UPDATER.terminalize_runtime_task(
                state_path, 2, "report", "attempt_001", "runtime-report-1", 1,
                "failed", True,
            )

        self.assertEqual(state_path.read_bytes(), before_state)
        self.assertEqual(report_path.read_bytes(), before_report)

    def test_report_toml_strict_self_check_rejects_and_accepts_real_drafts(self):
        instructions = tomllib.loads(
            (Path(__file__).resolve().parents[1] / ".codex/agents/report.toml").read_text(encoding="utf-8")
        )["developer_instructions"]
        match = re.search(r"```sh\n(?P<command>python3 scripts/check_report_draft\.py[^\n]+)\n```", instructions)
        self.assertIsNotNone(match)
        command_template = match.group("command")
        self.assertNotIn("--with-state", command_template)
        for valid in (False, True):
            with self.subTest(valid=valid):
                root, _state_path, report_path, _report_sha = self._case(valid_report=valid)
                command = command_template.replace("{workspace_root}", str(root)).replace(
                    "{output_file}", "attempts/report/attempt_001/report.md"
                )
                import shlex
                completed = subprocess.run(
                    shlex.split(command),
                    cwd=Path(__file__).resolve().parents[1],
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                )
                self.assertEqual(completed.returncode, 0 if valid else 1, completed.stdout)
                self.assertEqual(json.loads(completed.stdout)["valid"], valid)
                self.assertTrue(report_path.is_file())

    def test_report_rejection_requires_registered_matching_hash(self):
        for label, registered_hash in (
            ("missing", None),
            ("wrong", "0" * 64),
        ):
            with self.subTest(label=label):
                _root, state_path, report_path, report_sha = self._case(registered_hash=registered_hash)
                before_state = state_path.read_bytes()
                before_report = report_path.read_bytes()
                with self.assertRaisesRegex(ValueError, "output_file"):
                    UPDATER.terminalize_runtime_task(
                        state_path, 1, "report", "attempt_001", "runtime-report-1", 1,
                        "failed", True,
                    )
                self.assertEqual(state_path.read_bytes(), before_state)
                self.assertEqual(report_path.read_bytes(), before_report)

    def test_report_rejection_requires_exact_runtime_and_unselected_task(self):
        for label in ("runtime", "unbound", "selected", "agent"):
            with self.subTest(label=label):
                _root, state_path, report_path, _report_sha = self._case()
                self._register_hash(state_path, hashlib.sha256(report_path.read_bytes()).hexdigest())
                state = json.loads(state_path.read_text(encoding="utf-8"))
                if label == "selected":
                    state["tasks"]["report"]["selected_attempt"] = "attempt_001"
                    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    revision = 2
                elif label == "unbound":
                    state["tasks"]["report"]["attempts"][0].pop("runtime_task_id")
                    state["tasks"]["report"]["attempts"][0].pop("runtime_generation")
                    state["running_tasks"][0].pop("runtime_task_id")
                    state["running_tasks"][0].pop("runtime_generation")
                    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    revision = 2
                elif label == "agent":
                    state["tasks"]["report"]["agent"] = "paper"
                    state["running_tasks"][0]["agent"] = "paper"
                    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    revision = 2
                else:
                    revision = 2
                before_state = state_path.read_bytes()
                before_report = report_path.read_bytes()
                runtime_id = "other-runtime" if label == "runtime" else "runtime-report-1"
                with self.assertRaises(ValueError):
                    UPDATER.terminalize_runtime_task(
                        state_path, revision, "report", "attempt_001", runtime_id, 1,
                        "failed", True,
                    )
                self.assertEqual(state_path.read_bytes(), before_state)
                self.assertEqual(report_path.read_bytes(), before_report)


if __name__ == "__main__":
    unittest.main()
