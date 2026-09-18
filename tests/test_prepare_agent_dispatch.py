import importlib.util
import json
import shutil
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "prepare_agent_dispatch.py"
SPEC = importlib.util.spec_from_file_location("prepare_agent_dispatch_test", SCRIPT)
assert SPEC and SPEC.loader
DISPATCH = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DISPATCH)


class PrepareAgentDispatchTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.mkdtemp(prefix="prepare-agent-dispatch-")
        self.root = Path(self.temp) / "case"
        self.root.mkdir()
        self.state_path = self.root / "workflow_state.json"
        self.attempt_dir = self.root / "attempts" / "search" / "attempt_001"
        self.attempt_dir.mkdir(parents=True)
        self.input_path = self.root / "task_info.json"
        self.input_path.write_text("{}\n", encoding="utf-8")
        attempt = {
            "attempt_id": "attempt_001",
            "status": "running",
            "attempt_dir": "attempts/search/attempt_001",
            "output_file": "attempts/search/attempt_001/result.json",
            "input_files": ["task_info.json"],
            "artifact_files": [],
        }
        marker = {
            "task_key": "search",
            "agent": "search",
            "attempt_id": "attempt_001",
            "attempt_dir": attempt["attempt_dir"],
            "output_file": attempt["output_file"],
            "input_files": attempt["input_files"],
            "status": "running",
        }
        self.state = {
            "revision": 1,
            "tasks": {
                "search": {
                    "agent": "search",
                    "status": "running",
                    "selected_attempt": None,
                    "attempts": [attempt],
                }
            },
            "running_tasks": [marker],
        }
        self._write_state()

    def tearDown(self):
        shutil.rmtree(self.temp, ignore_errors=True)

    def _write_state(self):
        self.state_path.write_text(json.dumps(self.state, indent=2) + "\n", encoding="utf-8")

    def test_ready_envelope_is_derived_from_registration(self):
        result = DISPATCH.prepare_dispatch(
            self.state_path,
            workspace_root=self.root,
            task_key="search",
            attempt_id="attempt_001",
            agent="search",
            attempt_dir="attempts/search/attempt_001",
            output_file="attempts/search/attempt_001/result.json",
            input_files=["task_info.json"],
            required_tools=["mcp__epo__search_patents"],
            available_tools=["mcp__epo__search_patents"],
        )
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["workspace_root"], str(self.root.resolve()))
        self.assertEqual(result["attempt_dir_path"], str(self.attempt_dir.resolve()))
        self.assertEqual(result["output_file_path"], str((self.attempt_dir / "result.json").resolve()))
        self.assertEqual(result["input_file_paths"], [str(self.input_path.resolve())])
        self.assertEqual(json.loads(self.state_path.read_text())["revision"], 1)

    def test_rejects_root_mismatch_and_repository_root(self):
        with self.assertRaisesRegex(DISPATCH.DispatchError, "does not match"):
            DISPATCH.prepare_dispatch(
                self.state_path,
                workspace_root=self.root.parent,
                task_key="search",
                attempt_id="attempt_001",
            )

        repo_like = self.root.parent / "checkout"
        (repo_like / ".git").mkdir(parents=True)
        repo_state = repo_like / "workflow_state.json"
        repo_state.write_text("{}\n", encoding="utf-8")
        with self.assertRaisesRegex(DISPATCH.DispatchError, "repository root"):
            DISPATCH.prepare_dispatch(
                repo_state,
                workspace_root=repo_like,
                task_key="search",
                attempt_id="attempt_001",
            )

    def test_rejects_cross_attempt_and_preflight_output_paths(self):
        self.state["tasks"]["search"]["attempts"][0]["output_file"] = "attempts/search/attempt_002/result.json"
        self.state["running_tasks"][0]["output_file"] = "attempts/search/attempt_002/result.json"
        self._write_state()
        with self.assertRaisesRegex(DISPATCH.DispatchError, "different attempt"):
            DISPATCH.prepare_dispatch(
                self.state_path,
                workspace_root=self.root,
                task_key="search",
                attempt_id="attempt_001",
            )

        self.state["tasks"]["search"]["attempts"][0]["output_file"] = "attempts/search/attempt_001/result.preflight.json"
        self.state["running_tasks"][0]["output_file"] = "attempts/search/attempt_001/result.preflight.json"
        self._write_state()
        with self.assertRaisesRegex(DISPATCH.DispatchError, "preflight"):
            DISPATCH.prepare_dispatch(
                self.state_path,
                workspace_root=self.root,
                task_key="search",
                attempt_id="attempt_001",
            )

    def test_missing_capability_records_checkpoint_without_finishing_attempt(self):
        result = DISPATCH.prepare_dispatch(
            self.state_path,
            workspace_root=self.root,
            task_key="search",
            attempt_id="attempt_001",
            required_tools=["mcp__epo__search_patents", "mcp__epo__get_patent_abstracts"],
            available_tools=[],
            branch="gap_search",
        )
        self.assertEqual(result["status"], "capability_unavailable")
        updated = json.loads(self.state_path.read_text())
        self.assertEqual(updated["revision"], 2)
        self.assertEqual(updated["tasks"]["search"]["status"], "running")
        self.assertIsNone(updated["tasks"]["search"]["selected_attempt"])
        self.assertEqual(len(updated["running_tasks"]), 1)
        barrier = updated["barriers"]["capability_unavailable"]["search"]
        self.assertEqual(barrier["missing_tools"], ["mcp__epo__get_patent_abstracts", "mcp__epo__search_patents"])
        self.assertEqual(barrier["branch"], "gap_search")

        repeated = DISPATCH.prepare_dispatch(
            self.state_path,
            workspace_root=self.root,
            task_key="search",
            attempt_id="attempt_001",
            required_tools=["mcp__epo__search_patents", "mcp__epo__get_patent_abstracts"],
            available_tools=[],
            branch="gap_search",
        )
        self.assertEqual(repeated["revision"], 2)
        self.assertEqual(json.loads(self.state_path.read_text())["revision"], 2)

    def test_required_capability_without_availability_is_blocked(self):
        result = DISPATCH.prepare_dispatch(
            self.state_path,
            workspace_root=self.root,
            task_key="search",
            attempt_id="attempt_001",
            required_tools=["mcp__epo__search_patents"],
        )
        self.assertEqual(result["status"], "capability_unavailable")
        self.assertEqual(result["missing_tools"], ["mcp__epo__search_patents"])
        self.assertEqual(json.loads(self.state_path.read_text())["revision"], 2)

    def test_capability_recovery_clears_exact_barrier_and_reuses_attempt(self):
        DISPATCH.prepare_dispatch(
            self.state_path,
            workspace_root=self.root,
            task_key="search",
            attempt_id="attempt_001",
            required_tools=["mcp__epo__search_patents"],
            available_tools=[],
            branch="gap_search",
        )
        result = DISPATCH.prepare_dispatch(
            self.state_path,
            workspace_root=self.root,
            task_key="search",
            attempt_id="attempt_001",
            required_tools=["mcp__epo__search_patents"],
            available_tools=["mcp__epo__search_patents"],
            branch="gap_search",
        )
        self.assertEqual(result["status"], "ready")
        self.assertTrue(result["capability_checkpoint_cleared"])
        updated = json.loads(self.state_path.read_text())
        self.assertEqual(updated["revision"], 3)
        self.assertNotIn("search", updated["barriers"]["capability_unavailable"])
        self.assertEqual(updated["tasks"]["search"]["status"], "running")
        self.assertEqual(len(updated["running_tasks"]), 1)

    def test_known_native_display_names_match_contract_ids_and_remain_auditable(self):
        for required, visible in (
            ("mcp__minimax__web_search", "mcp__minimax.web_search"),
            ("mcp__web_history__check_web_history", "mcp__web_history.check_web_history"),
        ):
            with self.subTest(required=required):
                result = DISPATCH.prepare_dispatch(
                    self.state_path,
                    workspace_root=self.root,
                    task_key="search",
                    attempt_id="attempt_001",
                    required_tools=[required],
                    available_tools=[visible],
                    record_capability=False,
                )
                self.assertEqual(result["status"], "ready")
                self.assertEqual(result["required_tools"], [required])
                self.assertEqual(result["available_tools"], [visible])
                self.assertEqual(result["missing_tools"], [])

    def test_unknown_or_unrelated_dotted_display_name_cannot_satisfy_contract(self):
        for required, visible in (
            ("mcp__minimax__web_search", "mcp__minimax.other_tool"),
            ("mcp__web_history__check_web_history", "mcp__web_history.other_tool"),
            ("mcp__epo__search_patents", "mcp__epo.search_patents"),
        ):
            with self.subTest(required=required):
                result = DISPATCH.prepare_dispatch(
                    self.state_path,
                    workspace_root=self.root,
                    task_key="search",
                    attempt_id="attempt_001",
                    required_tools=[required],
                    available_tools=[visible],
                    record_capability=False,
                )
                self.assertEqual(result["status"], "capability_unavailable")
                self.assertEqual(result["required_tools"], [required])
                self.assertEqual(result["available_tools"], [visible])
                self.assertEqual(result["missing_tools"], [required])


if __name__ == "__main__":
    unittest.main()
