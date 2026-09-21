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

    def _configure_target_fetch(
        self,
        *,
        task_key="target_patent",
        mode="target_patent",
        publication_number="CN123A",
        task_id="CN123A",
        input_files=None,
        candidate_file=None,
        fulltext_output_file=None,
    ):
        namespace = "target_patent" if task_key == "target_patent" else "fetch_target"
        attempt_dir = self.root / "attempts" / namespace / "attempt_001"
        attempt_dir.mkdir(parents=True, exist_ok=True)
        registered_input_files = [] if input_files is None else list(input_files)
        attempt = {
            "attempt_id": "attempt_001",
            "status": "running",
            "attempt_dir": f"attempts/{namespace}/attempt_001",
            "output_file": f"attempts/{namespace}/attempt_001/result.json",
            "input_files": registered_input_files,
            "artifact_files": [],
        }
        if mode is not None:
            attempt["mode"] = mode
        if publication_number is not None:
            attempt["publication_number"] = publication_number
        if candidate_file is not None:
            attempt["candidate_file"] = candidate_file
        if fulltext_output_file is not None:
            attempt["fulltext_output_file"] = fulltext_output_file
        marker = {
            "task_key": task_key,
            "agent": "fetch",
            "attempt_id": "attempt_001",
            "attempt_dir": attempt["attempt_dir"],
            "output_file": attempt["output_file"],
            "input_files": registered_input_files,
            "status": "running",
        }
        task = {
            "agent": "fetch",
            "status": "running",
            "selected_attempt": None,
            "attempts": [attempt],
        }
        if mode is not None:
            task["mode"] = mode
        if publication_number is not None:
            task["publication_number"] = publication_number
        self.state = {
            "revision": 1,
            "task_id": task_id,
            "tasks": {task_key: task},
            "running_tasks": [marker],
        }
        self._write_state()
        return attempt_dir, attempt

    def _configure_comparative_fetch(
        self,
        *,
        doc_id="CN108132916A",
        target_id="CN123A",
        input_origin="screen_selected",
        batch_id="screen:round_001:1",
        d_result_file="attempts/screen_round_001/batch_001/attempt_001/result.json",
        local_pdf_path=None,
        candidate_file=None,
        fulltext_output_file=None,
        task_metadata=True,
    ):
        """Register a current-style comparative patent Fetch marker."""
        task_key = f"fetch_{doc_id}"
        attempt_dir = self.root / "attempts" / task_key / "attempt_001"
        attempt_dir.mkdir(parents=True, exist_ok=True)
        self.input_path.write_text(
            json.dumps({"publication_number": target_id}) + "\n",
            encoding="utf-8",
        )
        input_files = ["task_info.json"]
        if input_origin == "screen_selected":
            input_files.append(d_result_file)
            d_result_path = self.root / d_result_file
            d_result_path.parent.mkdir(parents=True, exist_ok=True)
            d_result_path.write_text("{}\n", encoding="utf-8")
        elif input_origin == "user_local_pdf":
            input_files.append(local_pdf_path or "manual_inputs/patent_pdf/local.pdf")
        metadata = {
            "mode": "comparative_docs",
            "doc_id": doc_id,
            "doc_type": "patent",
            "source_round_id": "round_001",
            "search_goal": "novelty_search",
            "input_origin": input_origin,
            "batch_id": batch_id,
            "d_result_file": d_result_file,
        }
        if input_origin == "user_publication_id":
            metadata["batch_id"] = None
            metadata["d_result_file"] = None
        if input_origin == "user_local_pdf":
            metadata["batch_id"] = None
            metadata["d_result_file"] = None
            metadata["local_pdf_path"] = local_pdf_path or "manual_inputs/patent_pdf/local.pdf"
        attempt = {
            "attempt_id": "attempt_001",
            "status": "running",
            **({key: value for key, value in metadata.items() if task_metadata or key != "mode"}),
            "attempt_dir": f"attempts/{task_key}/attempt_001",
            "output_file": f"attempts/{task_key}/attempt_001/result.json",
            "input_files": input_files,
            "artifact_files": [],
        }
        if candidate_file is not None:
            attempt["candidate_file"] = candidate_file
        if fulltext_output_file is not None:
            attempt["fulltext_output_file"] = fulltext_output_file
        marker = {
            "task_key": task_key,
            "agent": "fetch",
            "attempt_id": "attempt_001",
            "attempt_dir": attempt["attempt_dir"],
            "output_file": attempt["output_file"],
            "input_files": input_files,
            "status": "running",
        }
        task = {
            "agent": "fetch",
            **metadata,
            "status": "running",
            "selected_attempt": None,
            "attempts": [attempt],
        }
        documents = {
            doc_id: {
                key: value
                for key, value in metadata.items()
                if key != "mode"
            }
            | {
                "fetch_task_key": task_key,
                "compare_task_key": f"compare_{doc_id}",
                "f_status": "running",
                "a_status": "not_started",
            }
        }
        self.state = {
            "revision": 1,
            "task_id": target_id,
            "tasks": {task_key: task},
            "documents": documents,
            "running_tasks": [marker],
        }
        self._write_state()
        return attempt_dir, attempt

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

    def test_target_fetch_envelope_is_complete_and_does_not_write_paths(self):
        attempt_dir, _attempt = self._configure_target_fetch()
        before_state = self.state_path.read_bytes()
        before_entries = sorted(path.relative_to(self.root).as_posix() for path in self.root.rglob("*"))

        result = DISPATCH.prepare_dispatch(
            self.state_path,
            workspace_root=self.root,
            task_key="target_patent",
            attempt_id="attempt_001",
            record_capability=False,
        )

        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["task_id"], "CN123A")
        self.assertEqual(result["mode"], "target_patent")
        self.assertEqual(result["publication_number"], "CN123A")
        self.assertEqual(result["doc_id"], "CN123A")
        self.assertEqual(result["candidate_file"], "attempts/target_patent/attempt_001/candidate.md")
        self.assertEqual(result["fulltext_output_file"], "attempts/target_patent/attempt_001/fulltext.md")
        self.assertEqual(
            result["candidate_file_path"],
            str((attempt_dir / "candidate.md").resolve()),
        )
        self.assertEqual(
            result["fulltext_output_file_path"],
            str((attempt_dir / "fulltext.md").resolve()),
        )
        self.assertEqual(result["output_file"], "attempts/target_patent/attempt_001/result.json")
        self.assertEqual(result["input_files"], [])
        self.assertEqual(self.state_path.read_bytes(), before_state)
        self.assertEqual(
            sorted(path.relative_to(self.root).as_posix() for path in self.root.rglob("*")),
            before_entries,
        )

    def test_target_fetch_accepts_non_cn_canonical_publication_identity(self):
        self._configure_target_fetch(
            publication_number="US20220138450A1",
            task_id="US20220138450A1",
        )
        result = DISPATCH.prepare_dispatch(
            self.state_path,
            workspace_root=self.root,
            task_key="target_patent",
            attempt_id="attempt_001",
            record_capability=False,
        )
        self.assertEqual(result["publication_number"], "US20220138450A1")
        self.assertEqual(result["doc_id"], "US20220138450A1")

    def test_legacy_target_registration_without_enrichment_stays_generic(self):
        self._configure_target_fetch(mode=None, publication_number=None)
        result = DISPATCH.prepare_dispatch(
            self.state_path,
            workspace_root=self.root,
            task_key="target_patent",
            attempt_id="attempt_001",
            record_capability=False,
        )
        self.assertEqual(result["status"], "ready")
        for field in (
            "task_id",
            "mode",
            "publication_number",
            "doc_id",
            "candidate_file",
            "fulltext_output_file",
        ):
            self.assertNotIn(field, result)

    def test_legacy_fetch_target_key_stays_generic(self):
        self._configure_target_fetch(task_key="fetch:target")
        result = DISPATCH.prepare_dispatch(
            self.state_path,
            workspace_root=self.root,
            task_key="fetch:target",
            attempt_id="attempt_001",
            record_capability=False,
        )
        self.assertEqual(result["status"], "ready")
        self.assertNotIn("candidate_file", result)
        self.assertNotIn("fulltext_output_file", result)

    def test_target_fetch_requires_explicit_mode_publication_and_state_task_id(self):
        cases = (
            ({"mode": None}, "explicitly registered mode"),
            ({"publication_number": None}, "explicitly registered publication identity"),
            ({"task_id": None}, "state task_id"),
        )
        for overrides, expected_error in cases:
            with self.subTest(overrides=overrides):
                self._configure_target_fetch(**overrides)
                with self.assertRaisesRegex(DISPATCH.DispatchError, expected_error):
                    DISPATCH.prepare_dispatch(
                        self.state_path,
                        workspace_root=self.root,
                        task_key="target_patent",
                        attempt_id="attempt_001",
                        record_capability=False,
                    )

    def test_target_fetch_rejects_result_input_and_escape_conflicts(self):
        output_file = "attempts/target_patent/attempt_001/result.json"
        self._configure_target_fetch(candidate_file=output_file)
        with self.assertRaisesRegex(DISPATCH.DispatchError, "conflict with result or input"):
            DISPATCH.prepare_dispatch(
                self.state_path,
                workspace_root=self.root,
                task_key="target_patent",
                attempt_id="attempt_001",
                record_capability=False,
            )

        self._configure_target_fetch(candidate_file="attempts/target_patent/attempt_001/../candidate.md")
        with self.assertRaisesRegex(DISPATCH.DispatchError, "path traversal"):
            DISPATCH.prepare_dispatch(
                self.state_path,
                workspace_root=self.root,
                task_key="target_patent",
                attempt_id="attempt_001",
                record_capability=False,
            )

        input_file = "attempts/target_patent/attempt_001/input.md"
        self._configure_target_fetch(input_files=[input_file], fulltext_output_file=input_file)
        with self.assertRaisesRegex(DISPATCH.DispatchError, "conflict with result or input"):
            DISPATCH.prepare_dispatch(
                self.state_path,
                workspace_root=self.root,
                task_key="target_patent",
                attempt_id="attempt_001",
                record_capability=False,
            )

    def test_target_fetch_honors_only_safe_attempt_local_explicit_paths(self):
        candidate = "attempts/target_patent/attempt_001/inputs/candidate.md"
        fulltext = "attempts/target_patent/attempt_001/outputs/fulltext.md"
        self._configure_target_fetch(candidate_file=candidate, fulltext_output_file=fulltext)
        result = DISPATCH.prepare_dispatch(
            self.state_path,
            workspace_root=self.root,
            task_key="target_patent",
            attempt_id="attempt_001",
            record_capability=False,
        )
        self.assertEqual(result["candidate_file"], candidate)
        self.assertEqual(result["fulltext_output_file"], fulltext)

    def test_target_fetch_honors_safe_task_level_explicit_paths(self):
        candidate = "attempts/target_patent/attempt_001/task-candidate.md"
        fulltext = "attempts/target_patent/attempt_001/task-fulltext.md"
        self._configure_target_fetch()
        target_task = self.state["tasks"]["target_patent"]
        target_task["candidate_file"] = candidate
        target_task["fulltext_output_file"] = fulltext
        self._write_state()
        result = DISPATCH.prepare_dispatch(
            self.state_path,
            workspace_root=self.root,
            task_key="target_patent",
            attempt_id="attempt_001",
            record_capability=False,
        )
        self.assertEqual(result["candidate_file"], candidate)
        self.assertEqual(result["fulltext_output_file"], fulltext)

    def test_target_fetch_rejects_disagreeing_task_and_attempt_paths(self):
        attempt_candidate = "attempts/target_patent/attempt_001/attempt-candidate.md"
        task_candidate = "attempts/target_patent/attempt_001/task-candidate.md"
        self._configure_target_fetch(candidate_file=attempt_candidate)
        self.state["tasks"]["target_patent"]["candidate_file"] = task_candidate
        self._write_state()
        with self.assertRaisesRegex(DISPATCH.DispatchError, "candidate_file registration is ambiguous"):
            DISPATCH.prepare_dispatch(
                self.state_path,
                workspace_root=self.root,
                task_key="target_patent",
                attempt_id="attempt_001",
                record_capability=False,
            )

    def test_comparative_fetch_envelope_projects_doc_task_and_attempt_artifacts(self):
        attempt_dir, _attempt = self._configure_comparative_fetch()
        before_state = self.state_path.read_bytes()
        before_entries = sorted(path.relative_to(self.root).as_posix() for path in self.root.rglob("*"))

        result = DISPATCH.prepare_dispatch(
            self.state_path,
            workspace_root=self.root,
            task_key="fetch_CN108132916A",
            attempt_id="attempt_001",
            record_capability=False,
        )

        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["task_id"], "CN123A")
        self.assertEqual(result["mode"], "comparative_docs")
        self.assertEqual(result["doc_id"], "CN108132916A")
        self.assertEqual(
            result["doc_task"],
            {
                "doc_id": "CN108132916A",
                "doc_type": "patent",
                "source_round_id": "round_001",
                "search_goal": "novelty_search",
                "input_origin": "screen_selected",
                "batch_id": "screen:round_001:1",
                "d_result_file": "attempts/screen_round_001/batch_001/attempt_001/result.json",
            },
        )
        self.assertEqual(result["candidate_file"], "attempts/fetch_CN108132916A/attempt_001/candidate.md")
        self.assertEqual(result["fulltext_output_file"], "attempts/fetch_CN108132916A/attempt_001/fulltext.md")
        self.assertEqual(result["candidate_file_path"], str((attempt_dir / "candidate.md").resolve()))
        self.assertEqual(result["fulltext_output_file_path"], str((attempt_dir / "fulltext.md").resolve()))
        self.assertEqual(self.state_path.read_bytes(), before_state)
        self.assertEqual(
            sorted(path.relative_to(self.root).as_posix() for path in self.root.rglob("*")),
            before_entries,
        )

    def test_comparative_fetch_user_local_pdf_projects_local_input(self):
        local_pdf = "manual_inputs/patent_pdf/abc.pdf"
        self._configure_comparative_fetch(
            input_origin="user_local_pdf",
            batch_id=None,
            d_result_file=None,
            local_pdf_path=local_pdf,
        )
        result = DISPATCH.prepare_dispatch(
            self.state_path,
            workspace_root=self.root,
            task_key="fetch_CN108132916A",
            attempt_id="attempt_001",
            record_capability=False,
        )
        self.assertEqual(result["doc_task"]["batch_id"], None)
        self.assertEqual(result["doc_task"]["d_result_file"], None)
        self.assertEqual(result["doc_task"]["local_pdf_path"], local_pdf)

    def test_comparative_fetch_uses_current_attempt_source_over_document_history(self):
        local_pdf = "manual_inputs/patent_pdf/abc.pdf"
        self._configure_comparative_fetch(
            input_origin="user_local_pdf",
            batch_id=None,
            d_result_file=None,
            local_pdf_path=local_pdf,
        )
        # documents may retain the prior Screen origin as audit provenance;
        # task/attempt registration is the source for this dispatch.
        self.state["documents"]["CN108132916A"].update(
            {
                "input_origin": "screen_selected",
                "batch_id": "screen:round_001:1",
                "d_result_file": "attempts/screen_round_001/batch_001/attempt_001/result.json",
            }
        )
        self._write_state()
        result = DISPATCH.prepare_dispatch(
            self.state_path,
            workspace_root=self.root,
            task_key="fetch_CN108132916A",
            attempt_id="attempt_001",
            record_capability=False,
        )
        self.assertEqual(result["doc_task"]["input_origin"], "user_local_pdf")
        self.assertIsNone(result["doc_task"]["batch_id"])
        self.assertIsNone(result["doc_task"]["d_result_file"])
        self.assertEqual(result["doc_task"]["local_pdf_path"], local_pdf)

    def test_comparative_fetch_rejects_missing_or_mismatched_source_registration(self):
        self._configure_comparative_fetch(batch_id=None)
        with self.assertRaisesRegex(DISPATCH.DispatchError, "requires batch_id"):
            DISPATCH.prepare_dispatch(
                self.state_path,
                workspace_root=self.root,
                task_key="fetch_CN108132916A",
                attempt_id="attempt_001",
                record_capability=False,
            )

        self._configure_comparative_fetch()
        self.state["tasks"]["fetch_CN108132916A"]["attempts"][0]["input_files"] = ["task_info.json"]
        self.state["running_tasks"][0]["input_files"] = ["task_info.json"]
        self._write_state()
        with self.assertRaisesRegex(DISPATCH.DispatchError, "exactly once in input_files"):
            DISPATCH.prepare_dispatch(
                self.state_path,
                workspace_root=self.root,
                task_key="fetch_CN108132916A",
                attempt_id="attempt_001",
                record_capability=False,
            )

    def test_comparative_fetch_uses_task_info_identity_not_state_label(self):
        self._configure_comparative_fetch()
        self.state["task_id"] = "case-replay"
        self._write_state()
        result = DISPATCH.prepare_dispatch(
            self.state_path,
            workspace_root=self.root,
            task_key="fetch_CN108132916A",
            attempt_id="attempt_001",
            record_capability=False,
        )
        self.assertEqual(result["task_id"], "CN123A")

    def test_comparative_fetch_rejects_invalid_or_missing_task_info(self):
        self._configure_comparative_fetch()
        self.input_path.write_text("[]\n", encoding="utf-8")
        with self.assertRaisesRegex(DISPATCH.DispatchError, "must be a JSON object"):
            DISPATCH.prepare_dispatch(
                self.state_path,
                workspace_root=self.root,
                task_key="fetch_CN108132916A",
                attempt_id="attempt_001",
                record_capability=False,
            )

        self._configure_comparative_fetch()
        self.input_path.unlink()
        with self.assertRaisesRegex(DISPATCH.DispatchError, "task_info.json does not exist"):
            DISPATCH.prepare_dispatch(
                self.state_path,
                workspace_root=self.root,
                task_key="fetch_CN108132916A",
                attempt_id="attempt_001",
                record_capability=False,
            )

    def test_comparative_fetch_requires_task_info_to_be_registered_once(self):
        self._configure_comparative_fetch(input_origin="user_publication_id")
        self.state["tasks"]["fetch_CN108132916A"]["attempts"][0]["input_files"] = []
        self.state["running_tasks"][0]["input_files"] = []
        self._write_state()
        with self.assertRaisesRegex(DISPATCH.DispatchError, "task_info.json must occur exactly once"):
            DISPATCH.prepare_dispatch(
                self.state_path,
                workspace_root=self.root,
                task_key="fetch_CN108132916A",
                attempt_id="attempt_001",
                record_capability=False,
            )

    def test_non_target_envelope_has_no_fetch_projection(self):
        result = DISPATCH.prepare_dispatch(
            self.state_path,
            workspace_root=self.root,
            task_key="search",
            attempt_id="attempt_001",
            record_capability=False,
        )
        for field in (
            "task_id",
            "mode",
            "publication_number",
            "doc_id",
            "candidate_file",
            "fulltext_output_file",
        ):
            self.assertNotIn(field, result)


if __name__ == "__main__":
    unittest.main()
