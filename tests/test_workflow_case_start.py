import importlib.util
import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "start_workflow_case.py"
VALIDATOR_PATH = ROOT / "scripts" / "validate_workflow_contract.py"
BUILDER_PATH = ROOT / "scripts" / "build_task_info.py"
SPEC = importlib.util.spec_from_file_location("start_workflow_case", SCRIPT)
START = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(START)
VALIDATOR_SPEC = importlib.util.spec_from_file_location("validate_workflow_contract_for_case_start", VALIDATOR_PATH)
VALIDATOR = importlib.util.module_from_spec(VALIDATOR_SPEC)
assert VALIDATOR_SPEC and VALIDATOR_SPEC.loader
VALIDATOR_SPEC.loader.exec_module(VALIDATOR)
BUILDER_SPEC = importlib.util.spec_from_file_location("build_task_info_for_case_start", BUILDER_PATH)
BUILDER = importlib.util.module_from_spec(BUILDER_SPEC)
assert BUILDER_SPEC and BUILDER_SPEC.loader
BUILDER_SPEC.loader.exec_module(BUILDER)


class WorkflowCaseStartTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.checkout = Path(self.tempdir.name) / "checkout"
        self.workspace = self.checkout / "workspace"
        self.workspace.mkdir(parents=True)
        # The helper must treat the case's checkout as a repository boundary,
        # while still allowing a case below its workspace directory.
        (self.checkout / ".git").write_text("gitdir: /tmp/fake-worktree\n", encoding="utf-8")

    def tearDown(self):
        self.tempdir.cleanup()

    def case(self, publication="CN123456A") -> Path:
        root = self.workspace / publication
        root.mkdir()
        return root

    def run_cli(self, root: Path, publication: str, *extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["python3", str(SCRIPT), "--workspace-root", str(root), "--publication-number", publication, *extra],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_fresh_state_is_contract6_and_real_validator_accepts_it(self):
        root = self.case()
        completed = self.run_cli(root, root.name)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        state_path = root / "workflow_state.json"
        self.assertEqual(state_path.stat().st_mode & 0o777, 0o600)
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["schema_version"], 3)
        self.assertEqual(state["contract_version"], 6)
        self.assertEqual(
            state["validation_contract"],
            {
                "schema_revision": VALIDATOR.validation_receipt(root)["schema_revision"],
                "build": hashlib.sha256(VALIDATOR_PATH.read_bytes()).hexdigest(),
            },
        )
        self.assertEqual(state["revision"], 0)
        self.assertEqual(state["task_id"], root.name)
        self.assertEqual(state["target_patent"]["publication_number"], root.name)
        self.assertNotIn("prior_art_cutoff_date", state)
        self.assertNotIn("search_gap_exists", state)
        self.assertEqual(state["provider_calls_used"], 0)
        self.assertEqual(state["attempts_used"], 0)
        self.assertEqual(state["completed_substantive_rounds"], 0)
        self.assertEqual(state["tasks"], {})
        self.assertEqual(state["running_tasks"], [])
        self.assertEqual(state["web_search_rounds"], {})
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_arbitrary_case_basename_keeps_publication_identity(self):
        publication = "CN123456A"
        root = self.workspace / "full_replay_20260921_CN123456A"
        completed = self.run_cli(root, publication)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        state = json.loads((root / "workflow_state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["task_id"], publication)
        self.assertEqual(state["target_patent"]["publication_number"], publication)
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_dry_run_and_repeated_invocation_do_not_change_state(self):
        root = self.case()
        dry = self.run_cli(root, root.name, "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        self.assertFalse((root / "workflow_state.json").exists())
        first = self.run_cli(root, root.name)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        state_path = root / "workflow_state.json"
        before = state_path.read_bytes()
        before_stat = state_path.stat()
        repeated = self.run_cli(root, root.name)
        self.assertEqual(repeated.returncode, START.RECOVERY_EXIT, repeated.stdout + repeated.stderr)
        self.assertIn("WORKFLOW_CASE_RECOVERY_REQUIRED", repeated.stdout)
        self.assertEqual(state_path.read_bytes(), before)
        after_stat = state_path.stat()
        self.assertEqual(after_stat.st_ino, before_stat.st_ino)
        self.assertEqual(after_stat.st_mtime_ns, before_stat.st_mtime_ns)

    def test_missing_case_directory_is_created_only_for_a_real_run(self):
        root = self.workspace / "CN123456A"
        dry = self.run_cli(root, root.name, "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        self.assertFalse(root.exists())
        real = self.run_cli(root, root.name)
        self.assertEqual(real.returncode, 0, real.stdout + real.stderr)
        self.assertEqual(json.loads((root / "workflow_state.json").read_text(encoding="utf-8"))["task_id"], root.name)

    def test_empty_case_with_archived_run_requires_recovery(self):
        root = self.case()
        archive = self.workspace / ".history" / root.name / "run_001"
        archive.mkdir(parents=True)
        marker = archive / "workflow_state.json"
        marker.write_text("historical", encoding="utf-8")
        completed = self.run_cli(root, root.name)
        self.assertEqual(completed.returncode, START.RECOVERY_EXIT, completed.stdout + completed.stderr)
        self.assertIn("RECOVERY_REQUIRED", completed.stdout)
        self.assertFalse((root / "workflow_state.json").exists())

    def test_injection_and_repository_roots_are_rejected_without_writes(self):
        root = self.case()
        bad_publication = "CN123456A;touch /tmp/should-not-exist"
        completed = self.run_cli(root, bad_publication)
        self.assertEqual(completed.returncode, 1)
        self.assertFalse((root / "workflow_state.json").exists())

        repo_root = self.run_cli(self.checkout, "CN123456A")
        self.assertEqual(repo_root.returncode, 1)
        self.assertIn("INIT_FAILED", repo_root.stdout)

        escaped = self.workspace / "CN123456A" / ".." / "CN123456A"
        escaped_result = self.run_cli(escaped, "CN123456A")
        self.assertEqual(escaped_result.returncode, 1)
        self.assertFalse((self.workspace / "CN123456A" / "workflow_state.json").exists())

    def test_concurrent_initializers_leave_one_complete_state(self):
        root = self.case()
        commands = [
            ["python3", str(SCRIPT), "--workspace-root", str(root), "--publication-number", root.name],
            ["python3", str(SCRIPT), "--workspace-root", str(root), "--publication-number", root.name],
        ]
        first = subprocess.Popen(commands[0], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        second = subprocess.Popen(commands[1], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        first_out, first_err = first.communicate(timeout=10)
        second_out, second_err = second.communicate(timeout=10)
        self.assertCountEqual([first.returncode, second.returncode], [0, START.RECOVERY_EXIT], (first_out, first_err, second_out, second_err))
        state = json.loads((root / "workflow_state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["task_id"], root.name)
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_target_fetch_can_derive_cutoff_after_initialization(self):
        publication = "CN123456A"
        root = self.workspace / "full_replay_20260921_CN123456A"
        completed = self.run_cli(root, publication)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)

        attempt_dir = root / "attempts" / "target_patent" / "attempt_001"
        attempt_dir.mkdir(parents=True)
        fulltext = "## Claims\n1. 一种装置，包括模块。\n\n## Description\n公开文本。\n"
        fulltext_path = attempt_dir / "fulltext.md"
        fulltext_path.write_text(fulltext, encoding="utf-8")
        result = {
            "task_key": "target_patent",
            "attempt_id": "attempt_001",
            "task_id": publication,
            "mode": "target_patent",
            "status": "success",
            "method": "public_pdf",
            "file_path": "attempts/target_patent/attempt_001/fulltext.md",
            "char_count": len(fulltext),
            "doc_id": publication,
            "patent_title": "Synthetic target",
            "publication_date": "20210101",
            "filing_date": "20200102",
            "priority_dates": ["20190101"],
            "claims_count": 1,
            "claims_section": {
                "status": "complete",
                "source": "selected_fulltext",
                "claim_count": 1,
                "claim_numbers": [1],
                "section_boundary": "heading",
            },
        }
        (attempt_dir / "result.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["target_patent"].update(
            {
                "status": "success",
                "selected_f_attempt": "attempt_001",
                "selected_result_file": "attempts/target_patent/attempt_001/result.json",
                "selected_fulltext_file": "attempts/target_patent/attempt_001/fulltext.md",
            }
        )
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        task_info = BUILDER.build_task_info(root)
        self.assertEqual(task_info["prior_art_cutoff_date"], "20190101")
        updated = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(updated["prior_art_cutoff_date"], "20190101")
        self.assertEqual(updated["revision"], 1)
        self.assertEqual(updated["target_patent"]["publication_number"], publication)


if __name__ == "__main__":
    unittest.main()
