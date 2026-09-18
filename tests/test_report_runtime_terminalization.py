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
        match = re.search(r"```sh\npython3 - <<'PY'\n(?P<script>.*?)\nPY\n```", instructions, re.DOTALL)
        self.assertIsNotNone(match)
        script_template = match.group("script")
        self.assertNotIn("workflow_state", script_template)
        for valid in (False, True):
            with self.subTest(valid=valid):
                root, _state_path, report_path, _report_sha = self._case(valid_report=valid)
                script = script_template.replace("{workspace_root}", str(root)).replace(
                    "{output_file}", "attempts/report/attempt_001/report.md"
                )
                completed = subprocess.run(
                    ["python3", "-"],
                    cwd=Path(__file__).resolve().parents[1],
                    input=script,
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                )
                self.assertEqual(completed.returncode, 0 if valid else 1, completed.stdout)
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
