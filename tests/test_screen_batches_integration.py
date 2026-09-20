"""Production-entry coverage for parallel Screen candidate batches."""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]


def load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


FIXTURES = load_module(
    "screen_batches_integration_fixtures",
    ROOT / "tests/test_validate_workflow_contract.py",
)
VALIDATOR = load_module(
    "screen_batches_integration_validator",
    ROOT / "scripts/validate_workflow_contract.py",
)
BATCH = load_module(
    "screen_batches_integration_batch_helper",
    ROOT / "scripts/prepare_screen_batch.py",
)
SEARCH_FIXTURES = load_module(
    "screen_batches_integration_search_fixtures",
    ROOT / "tests/test_assemble_search_v4_draft.py",
)
EPO_ACCEPTANCE = load_module(
    "screen_batches_integration_epo_acceptance",
    ROOT / "tests/test_epo_v4_repair_acceptance.py",
)


POLICY = VALIDATOR.EPO_CANDIDATE_POLICY_SCREEN_BATCHES


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def hard_errors(errors: list[str]) -> list[str]:
    return VALIDATOR._hard_validation_errors(errors)


class V4BatchWorkspace:
    """Adapt the existing Search v4 assembler fixture to two Screen tasks."""

    def __init__(self, count: int):
        self.fixture = SEARCH_FIXTURES.SearchV4Fixture([
            {
                "purpose": "machine_translation_proximity",
                "term": "data aggregation",
                "source": "F1.translation_variants_en",
                "cql": 'ta="data aggregation"',
                "ids": [f"EP{index:04d}A1" for index in range(count)],
                "total": count,
            },
            {
                "purpose": "native_expression_proximity",
                "term": "data summarization",
                "source": "F1.synonyms_en",
                "cql": 'ta="data summarization"',
                "ids": [],
                "total": 0,
            },
        ])
        self.root = self.fixture.root
        self.search_key = "search:round_001"
        self.search_attempt_id = "attempt_001"
        self.search_rel = "attempts/search_round_001/attempt_001/result.json"
        self.count = count
        self._enable_policy()
        self.search = self._assemble_search()
        self._register_search_and_screens()

    def _enable_policy(self) -> None:
        state = self.fixture.state
        state["rounds"]["round_001"]["epo_candidate_policy"] = POLICY
        self.fixture.attempt["epo_candidate_policy"] = POLICY
        for raw_path in self.fixture.raw_paths:
            raw = json.loads(raw_path.read_text(encoding="utf-8"))
            raw["request"]["max_results"] = 160
            raw["request"]["start_position"] = 1
            raw["provider_calls_used"] = 2 if len(raw.get("results", [])) > 100 else 1
            raw["retrieved_through"] = len(raw.get("results", []))
            write_json(raw_path, raw)
        write_json(self.fixture.state_path, state)

    def _assemble_search(self) -> dict:
        result = self.fixture.assemble()
        errors = VALIDATOR.validate_search_attempt_draft(self.root, self.fixture.preflight_path)
        self.assert_no_hard(errors)
        search_path = self.root / self.search_rel
        write_json(search_path, result)
        state = json.loads(self.fixture.state_path.read_text(encoding="utf-8"))
        search_task = state["tasks"][self.search_key]
        search_task["selected_attempt"] = self.search_attempt_id
        search_task["status"] = "completed"
        search_attempt = search_task["attempts"][0]
        search_attempt["status"] = "completed"
        search_attempt["result_sha256"] = sha(search_path)
        self.fixture.state = state
        return result

    def _register_search_and_screens(self) -> None:
        state = self.fixture.state
        batch_count = (self.count + 79) // 80
        keys = [f"screen:round_001:{index + 1}" for index in range(batch_count)]
        round_state = state["rounds"]["round_001"]
        round_state["screen_task_keys"] = keys
        round_state.pop("screen_task_key", None)
        for index, key in enumerate(keys):
            attempt_dir = self.root / f"attempts/screen_round_001/batch_{index + 1}/attempt_001"
            output_file = str((attempt_dir / "result.json").relative_to(self.root))
            state["tasks"][key] = {
                "agent": "screen",
                "selected_attempt": None,
                "status": "running",
                "attempts": [{
                    "attempt_id": "attempt_001",
                    "status": "running",
                    "attempt_dir": str(attempt_dir.relative_to(self.root)),
                    "output_file": output_file,
                    "input_files": [],
                    "artifact_files": [],
                }],
            }
        write_json(self.fixture.state_path, state)

    @staticmethod
    def assert_no_hard(errors: list[str]) -> None:
        if hard_errors(errors):
            raise AssertionError("; ".join(errors))

    def _screen_result(self, key: str, candidate_input: dict) -> dict:
        search_path = self.root / self.search_rel
        candidate_ids = [item["candidate_key"] for item in candidate_input["candidates"]]
        search = self.search
        accepted_purposes = {
            item["purpose"]
            for item in search["search_queries"]["epo"]
            if item.get("accepted") is True
        }
        result = FIXTURES.valid_screen_result()
        result.update({
            "retrieval_contract_version": 4,
            "task_id": "CN123A",
            "task_key": key,
            "attempt_id": "attempt_001",
            "round_id": "round_001",
            "search_goal": "gap_search",
            "target_features": ["F1"],
            "input_search": {
                "task_key": self.search_key,
                "attempt_id": self.search_attempt_id,
                "result_file": self.search_rel,
                "sha256": sha(search_path),
            },
            "candidate_rankings": candidate_input["candidate_rankings"],
            "is_valid_round": True,
            "has_actionable_candidates": True,
            "coverage_complete": True,
            "coverage_gap_exists": False,
            "search_gap_exists": False,
            "re_search_needed": False,
            "novelty_stop_blocker": False,
            "coverage_observations": {
                "machine_translation_track_attempted": True,
                "machine_translation_track_accepted": "machine_translation_proximity" in accepted_purposes,
                "native_expression_track_attempted": True,
                "native_expression_track_accepted": "native_expression_proximity" in accepted_purposes,
                "functional_chain_track_attempted": False,
                "functional_chain_track_accepted": False,
                "claim_scope_recall_query_present": False,
                "narrowing_terms_required_by_all_accepted_queries": [],
                "covered_feature_ids": ["F1"],
                "unsearched_essential_feature_ids": [],
                "gap_features_for_search": [],
                "ungrounded_covered_feature_ids": [],
            },
        })
        result.update(FIXTURES.screen_business(candidate_ids))
        result["unassessed"] = []
        result["need_fulltext"] = []
        result["optional_fulltext"] = []
        # This is the legacy profile's canonical completion statement.  The
        # new validation profile treats the same field as advisory only.
        result["summary"] = "Coverage complete for this selected gap round."
        return result

    def materialize_and_validate_screens(self) -> dict[str, dict]:
        screens: dict[str, dict] = {}
        state = self.fixture.state
        keys = state["rounds"]["round_001"]["screen_task_keys"]
        for key in keys:
            task = state["tasks"][key]
            attempt = task["attempts"][0]
            candidate_rel = str((self.root / attempt["attempt_dir"] / "candidate_input.json").relative_to(self.root))
            attempt["input_files"] = [candidate_rel]
            write_json(self.fixture.state_path, state)
            BATCH.prepare(self.root, key, "attempt_001")
            candidate_input = json.loads((self.root / candidate_rel).read_text(encoding="utf-8"))
            result = self._screen_result(key, candidate_input)
            attempt_dir = self.root / attempt["attempt_dir"]
            draft_path = attempt_dir / "result.preflight.json"
            write_json(draft_path, result)
            state["running_tasks"] = [{
                "task_key": key,
                "agent": "screen",
                "attempt_id": "attempt_001",
                "attempt_dir": attempt["attempt_dir"],
                "output_file": attempt["output_file"],
                "input_files": list(attempt["input_files"]),
                "status": "running",
            }]
            write_json(self.fixture.state_path, state)

            draft_errors = VALIDATOR.validate_screen_attempt_draft(self.root, draft_path)
            self.assert_no_hard(draft_errors)

            output_path = self.root / attempt["output_file"]
            write_json(output_path, result)
            task["selected_attempt"] = "attempt_001"
            task["status"] = "completed"
            attempt["status"] = "completed"
            attempt["result_sha256"] = sha(output_path)
            state["running_tasks"] = []
            write_json(self.fixture.state_path, state)
            selected_errors: list[str] = []
            VALIDATOR.validate_screen_v4_attempt(
                self.root,
                attempt_dir,
                output_path,
                key,
                "attempt_001",
                task,
                attempt,
                state,
                result,
                selected_errors,
            )
            self.assert_no_hard(selected_errors)
            screens[key] = result
        return screens


class ScreenBatchIntegrationTest(unittest.TestCase):
    def test_v4_draft_and_selected_validators_accept_130_and_160_two_batch_rounds(self):
        for count in (130, 160):
            with self.subTest(candidate_count=count):
                workspace = V4BatchWorkspace(count)
                try:
                    screens = workspace.materialize_and_validate_screens()
                    self.assertEqual(
                        [
                            len(item["candidate_rankings"])
                            for item in screens.values()
                        ],
                        [80, count - 80],
                    )
                finally:
                    shutil.rmtree(workspace.root)

    def test_v4_batch_length_errors_are_reported_by_selected_draft_and_cli_paths(self):
        workspace = V4BatchWorkspace(130)
        try:
            screens = workspace.materialize_and_validate_screens()
            state = workspace.fixture.state
            key = state["rounds"]["round_001"]["screen_task_keys"][0]
            task = state["tasks"][key]
            attempt = task["attempts"][0]
            result_path = workspace.root / attempt["output_file"]
            candidate_path = workspace.root / attempt["input_files"][0]
            original_candidate_input = json.loads(candidate_path.read_text(encoding="utf-8"))

            # The selected-result path must report an overlong ranking list as
            # ordinary contract errors rather than indexing past the slice.
            overlong = copy.deepcopy(original_candidate_input)
            overlong["candidate_rankings"].append(copy.deepcopy(overlong["candidate_rankings"][0]))
            write_json(candidate_path, overlong)
            selected_errors: list[str] = []
            VALIDATOR.validate_screen_v4_attempt(
                workspace.root,
                result_path.parent,
                result_path,
                key,
                attempt["attempt_id"],
                task,
                attempt,
                state,
                screens[key],
                selected_errors,
            )
            self.assertTrue(hard_errors(selected_errors), selected_errors)
            self.assertTrue(any("complete assigned candidate slice" in error for error in selected_errors), selected_errors)
            self.assertTrue(any("outside the assigned Search candidate slice" in error for error in selected_errors), selected_errors)

            # Re-enter the same fixture through the running draft contract.
            # The preflight file is retained, while result.json is absent as
            # required by the draft entry point.
            result_path.unlink()
            state = json.loads(workspace.fixture.state_path.read_text(encoding="utf-8"))
            task = state["tasks"][key]
            attempt = task["attempts"][0]
            task["selected_attempt"] = None
            task["status"] = "running"
            attempt["status"] = "running"
            state["running_tasks"] = [{
                "task_key": key,
                "agent": "screen",
                "attempt_id": attempt["attempt_id"],
                "attempt_dir": attempt["attempt_dir"],
                "output_file": attempt["output_file"],
                "input_files": list(attempt["input_files"]),
                "status": "running",
            }]
            write_json(workspace.fixture.state_path, state)
            draft_path = workspace.root / attempt["attempt_dir"] / "result.preflight.json"

            def run_cli() -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [
                        sys.executable,
                        str(ROOT / "scripts/validate_workflow_contract.py"),
                        "--task",
                        str(workspace.root),
                        "--screen-attempt-draft",
                        str(draft_path),
                        "--json",
                    ],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    check=False,
                )

            draft_errors = VALIDATOR.validate_screen_attempt_draft(workspace.root, draft_path)
            self.assertTrue(hard_errors(draft_errors), draft_errors)
            self.assertTrue(any("complete assigned candidate slice" in error for error in draft_errors), draft_errors)

            cli = run_cli()
            self.assertEqual(cli.returncode, 1, cli.stdout + cli.stderr)
            receipt = json.loads(cli.stdout)
            self.assertTrue(receipt.get("hard"), receipt)
            hard_messages = "\n".join(item.get("message", "") for item in receipt["hard"])
            self.assertIn("complete assigned candidate slice", hard_messages)
            self.assertIn("outside the assigned Search candidate slice", hard_messages)
            self.assertNotIn("IndexError", cli.stdout + cli.stderr)

            # A short ranking list follows the same safe failure path.
            missing = copy.deepcopy(original_candidate_input)
            missing["candidate_rankings"] = missing["candidate_rankings"][:-1]
            write_json(candidate_path, missing)
            missing_errors = VALIDATOR.validate_screen_attempt_draft(workspace.root, draft_path)
            self.assertTrue(hard_errors(missing_errors), missing_errors)
            self.assertTrue(any("complete assigned candidate slice" in error for error in missing_errors), missing_errors)
            missing_cli = run_cli()
            self.assertEqual(missing_cli.returncode, 1, missing_cli.stdout + missing_cli.stderr)
            missing_receipt = json.loads(missing_cli.stdout)
            missing_messages = "\n".join(item.get("message", "") for item in missing_receipt["hard"])
            self.assertIn("complete assigned candidate slice", missing_messages)
            self.assertNotIn("IndexError", missing_cli.stdout + missing_cli.stderr)

            # Restoring the legal 80-document batch enters the successful
            # draft/CLI path, proving the fix does not turn every batch into a
            # permanent failure.
            write_json(candidate_path, original_candidate_input)
            valid_errors = VALIDATOR.validate_screen_attempt_draft(workspace.root, draft_path)
            self.assertEqual(hard_errors(valid_errors), [], valid_errors)
            valid_cli = run_cli()
            self.assertEqual(valid_cli.returncode, 0, valid_cli.stdout + valid_cli.stderr)
            valid_receipt = json.loads(valid_cli.stdout)
            self.assertTrue(valid_receipt.get("valid"), valid_receipt)
            self.assertEqual(valid_receipt.get("hard"), [], valid_receipt)
        finally:
            shutil.rmtree(workspace.root)

    def test_v4_gap_round_can_register_search_before_screen_plan(self):
        """A fresh gap Search may run before its selected result determines batches."""
        workspace = V4BatchWorkspace(160)
        root = workspace.root
        self.addCleanup(shutil.rmtree, root)
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))

        # Reuse the valid assembler fixture, but make its only round the fresh
        # round under test.  The Search result remains a real v4 EPO fixture;
        # only its state identity is advanced to round_002.
        round_state = state["rounds"].pop("round_001")
        round_state.update(
            status="running",
            business_round_completed=False,
            substantive_round_completed=False,
            search_goal="gap_search",
            retrieval_contract_version=4,
            search_task_key="search:round_002",
        )
        round_state.pop("screen_task_keys", None)
        round_state.pop("screen_task_key", None)
        state["rounds"]["round_002"] = round_state
        search_task = state["tasks"].pop("search:round_001")
        search_task.update(
            status="running",
            selected_attempt=None,
            round_id="round_002",
            search_goal="gap_search",
        )
        search_task["attempts"][0].update(
            status="running",
            round_id="round_002",
            search_goal="gap_search",
        )
        state["tasks"]["search:round_002"] = search_task
        for task_key in list(state["tasks"]):
            if task_key.startswith("screen:"):
                state["tasks"].pop(task_key)

        route = state["gap_source_routes"]["gap_route_001"]
        route.update(status="running", completion_reason=None)
        route["source_progress"].update(patent="running", paper="not_started")
        state["search_loops"]["gap_search"] = {
            "status": "running",
            "round_id": "round_002",
            "source": "patent",
            "termination_reason": None,
        }
        state.update(
            current_patent_gap_round_id="round_002",
            coverage_gap_exists=True,
            search_gap_exists=True,
            search_work_pending=True,
            search_gap_source_files=["gap-source.json"],
        )
        search_attempt = search_task["attempts"][0]
        state["running_tasks"] = [{
            "task_key": "search:round_002",
            "agent": "search",
            "attempt_id": "attempt_001",
            "attempt_dir": search_attempt["attempt_dir"],
            "output_file": search_attempt["output_file"],
            "input_files": search_attempt["input_files"],
            "status": "running",
        }]
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

        # Explicit empty keys are still invalid, even in this open checkpoint.
        state["rounds"]["round_002"]["screen_task_keys"] = []
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("current round requires one to four" in error for error in errors), errors)
        state["rounds"]["round_002"].pop("screen_task_keys")

        # Select the valid Search result and validate the still-open state
        # before any Screen keys are registered.
        result_path = root / search_attempt["output_file"]
        result = json.loads(result_path.read_text(encoding="utf-8"))
        result.update(task_key="search:round_002", round_id="round_002")
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        state["tasks"]["search:round_002"]["selected_attempt"] = "attempt_001"
        state["tasks"]["search:round_002"]["status"] = "completed"
        search_attempt.update(status="completed", result_sha256=sha(result_path))
        state["running_tasks"] = []
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

        plan = BATCH.prepare(root, "", "", plan=True)
        self.assertEqual(plan["round_id"], "round_002")
        self.assertEqual(plan["batch_count"], 2)
        self.assertEqual(plan["batch_sizes"], [80, 80])

        # Register the planned Screen attempts, then materialize each real
        # candidate_input and validate the state after both transitions.
        keys = ["screen:round_002:1", "screen:round_002:2"]
        state["rounds"]["round_002"]["screen_task_keys"] = keys
        state["running_tasks"] = []
        for index, task_key in enumerate(keys, start=1):
            attempt_dir = f"attempts/screen_round_002/batch_{index}/attempt_001"
            output_file = f"{attempt_dir}/result.json"
            attempt = {
                "attempt_id": "attempt_001",
                "status": "running",
                "attempt_dir": attempt_dir,
                "output_file": output_file,
                "input_files": [],
                "artifact_files": [],
                "runtime_task_id": f"runtime-screen-{index}",
                "runtime_generation": 1,
            }
            state["tasks"][task_key] = {
                "agent": "screen",
                "status": "running",
                "round_id": "round_002",
                "search_goal": "gap_search",
                "selected_attempt": None,
                "attempts": [attempt],
            }
            state["running_tasks"].append({
                "task_key": task_key,
                "agent": "screen",
                "attempt_id": "attempt_001",
                "attempt_dir": attempt_dir,
                "output_file": output_file,
                "input_files": [],
                "runtime_task_id": f"runtime-screen-{index}",
                "runtime_generation": 1,
                "status": "running",
            })
            (root / attempt_dir).mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

        state = json.loads(state_path.read_text(encoding="utf-8"))
        for task_key in keys:
            prepared = BATCH.prepare(root, task_key, "attempt_001")
            attempt = state["tasks"][task_key]["attempts"][0]
            attempt["input_files"] = prepared["input_files"]
            marker = next(item for item in state["running_tasks"] if item["task_key"] == task_key)
            marker["input_files"] = prepared["input_files"]
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_v4_screen_rejects_candidate_from_the_other_batch(self):
        workspace = V4BatchWorkspace(130)
        try:
            screens = workspace.materialize_and_validate_screens()
            state = workspace.fixture.state
            second_key = state["rounds"]["round_001"]["screen_task_keys"][1]
            second_task = state["tasks"][second_key]
            second_attempt = second_task["attempts"][0]
            second_path = workspace.root / second_attempt["output_file"]
            forged = copy.deepcopy(screens[second_key])
            forged["high_relevance"][0]["doc_id"] = screens[
                state["rounds"]["round_001"]["screen_task_keys"][0]
            ]["high_relevance"][0]["doc_id"]
            errors: list[str] = []
            VALIDATOR.validate_screen_v4_attempt(
                workspace.root,
                second_path.parent,
                second_path,
                second_key,
                "attempt_001",
                second_task,
                second_attempt,
                state,
                forged,
                errors,
            )
            self.assertTrue(hard_errors(errors))
            self.assertTrue(
                any(
                    "assigned Search candidate slice" in error
                    or "not bound to a ranked candidate identity" in error
                    for error in errors
                ),
                errors,
            )
        finally:
            shutil.rmtree(workspace.root)

    def test_v4_screen_rejects_mutated_candidate_content_and_attempt_binding(self):
        workspace = V4BatchWorkspace(130)
        try:
            screens = workspace.materialize_and_validate_screens()
            state = workspace.fixture.state
            first_key = state["rounds"]["round_001"]["screen_task_keys"][0]
            task = state["tasks"][first_key]
            attempt = task["attempts"][0]
            result_path = workspace.root / attempt["output_file"]
            candidate_path = workspace.root / attempt["input_files"][0]
            original = json.loads(candidate_path.read_text(encoding="utf-8"))

            mutations = {
                "abstract": lambda payload: payload["candidates"][0].update(abstract="unrelated"),
                "title": lambda payload: payload["candidates"][0].update(title="wrong title"),
                "query_id": lambda payload: payload["candidates"][0].update(query_id="wrong-query"),
                "evidence_file": lambda payload: payload["candidates"][0].update(evidence_file="wrong-evidence.json"),
                "search_attempt_id": lambda payload: payload.update(search_attempt_id="wrong-search"),
                "screen_attempt_id": lambda payload: payload.update(screen_attempt_id="wrong-screen"),
            }
            for field, mutate in mutations.items():
                with self.subTest(field=field):
                    payload = copy.deepcopy(original)
                    mutate(payload)
                    write_json(candidate_path, payload)
                    errors: list[str] = []
                    VALIDATOR.validate_screen_v4_attempt(
                        workspace.root,
                        result_path.parent,
                        result_path,
                        first_key,
                        "attempt_001",
                        task,
                        attempt,
                        state,
                        screens[first_key],
                        errors,
                    )
                    self.assertTrue(hard_errors(errors), errors)
                    self.assertTrue(
                        any(field in error or "authoritative Search/Screen attempt" in error for error in errors),
                        errors,
                    )
        finally:
            shutil.rmtree(workspace.root)

    def test_v2_draft_and_selected_batch_validators_accept_two_batches(self):
        root = Path(tempfile.mkdtemp(prefix="screen-v2-batches-", dir="/private/tmp"))
        self.addCleanup(shutil.rmtree, root)
        root, search_path = FIXTURES.canonical_v3_fixture(root, search_selected="attempt_001")
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        cutoff = state["prior_art_cutoff_date"]
        # One provider slot is explicitly unavailable.  The Search result
        # still exposes 99 usable candidates, but Screen must carry the
        # resulting coverage gap through both registered batches.
        ids = [f"EP{index:04d}A1" for index in range(99)]
        screen_keys = ["screen:round_001:1", "screen:round_001:2"]
        round_state = state["rounds"]["round_001"]
        round_state.update(
            retrieval_contract_version=2,
            search_goal="novelty_search",
            epo_candidate_policy=POLICY,
            screen_task_keys=screen_keys,
        )
        round_state.pop("screen_task_key", None)

        search = FIXTURES.valid_search_result()
        search.update(
            retrieval_contract_version=2,
            task_key="search:round_001",
            attempt_id="attempt_001",
            round_id="round_001",
            search_goal="novelty_search",
            prior_art_cutoff_date=cutoff,
            api_calls={"epo_search": 3},
            epo_candidate_policy=POLICY,
            orderedPN=ids,
            query_diagnostics={"truncated_query_ids": [], "truncated": False},
        )
        evidence_dir = root / "attempts/search_round_001/attempt_001/evidence"
        candidate_sets = (ids, [], [])
        evidence_files: list[str] = []
        for index, (query, candidate_ids) in enumerate(
            zip(search["search_queries"]["epo"], candidate_sets),
            start=1,
        ):
            evidence_path = evidence_dir / f"screen-batches-{index}.json"
            first_query_unavailable = [42] if index == 1 else None
            raw_total = 100 if index == 1 else len(candidate_ids)
            raw_max_results = 160 if index == 1 else 80
            raw = FIXTURES.write_epo_search_output(
                evidence_path,
                candidate_ids,
                total_results=raw_total,
                keywords=query["cql"],
                normalized_query=query["cql"],
                cutoff=cutoff,
                max_results=raw_max_results,
                unavailable_positions=first_query_unavailable,
            )
            if first_query_unavailable:
                raw.update(provider_calls_used=1, retrieved_through=100)
                write_json(evidence_path, raw)
            relative = str(evidence_path.relative_to(root))
            evidence_files.append(relative)
            query.update(
                query_id=raw["query_id"],
                original_keywords=query["cql"],
                cutoff=cutoff,
                max_results=raw_max_results,
                total_results=raw_total,
                evidence_file=relative,
                returned_results=len(candidate_ids),
                truncated=False,
                accepted=bool(candidate_ids),
                outcome="accepted" if candidate_ids else "zero_results",
                status="partial" if first_query_unavailable else "completed",
                provider_calls_used=1,
                retrieved_through=100 if first_query_unavailable else len(candidate_ids),
                start_position=1,
            )
            if first_query_unavailable:
                query["unavailable_positions"] = first_query_unavailable
        search["query_diagnostics"] = {
            "truncated_query_ids": [],
            "truncated": False,
            "unavailable_positions": [{
                "query_id": search["search_queries"]["epo"][0]["query_id"],
                "positions": [42],
            }],
        }
        write_json(search_path, search)
        search_task = state["tasks"]["search:round_001"]
        search_task["selected_attempt"] = "attempt_001"
        search_task["attempts"][0].update(
            status="completed",
            artifact_files=evidence_files,
            epo_candidate_policy=POLICY,
        )
        for index, key in enumerate(screen_keys):
            attempt_dir = root / f"attempts/screen_round_001/batch_{index + 1}/attempt_001"
            output_file = str((attempt_dir / "result.json").relative_to(root))
            state["tasks"][key] = {
                "agent": "screen",
                "selected_attempt": None,
                "status": "running",
                "attempts": [{
                    "attempt_id": "attempt_001",
                    "attempt_dir": str(attempt_dir.relative_to(root)),
                    "output_file": output_file,
                    "input_files": [str((attempt_dir / "candidate_input.json").relative_to(root))],
                    "artifact_files": [],
                    "status": "running",
                }],
            }
        state["tasks"]["search:round_001"]["attempts"][0]["epo_candidate_policy"] = POLICY
        write_json(state_path, state)

        for index, key in enumerate(screen_keys):
            BATCH.prepare(root, key, "attempt_001")
            state = json.loads(state_path.read_text(encoding="utf-8"))
            attempt = state["tasks"][key]["attempts"][0]
            candidate_path = root / attempt["input_files"][0]
            candidate_input = json.loads(candidate_path.read_text(encoding="utf-8"))
            candidate_ids = [item["candidate_key"] for item in candidate_input["candidates"]]
            screen = FIXTURES.valid_screen_result()
            screen.update(
                retrieval_contract_version=2,
                task_key=key,
                attempt_id="attempt_001",
                round_id="round_001",
                search_goal="novelty_search",
                epo_candidate_policy=POLICY,
                high_relevance=[{
                    "doc_id": candidate_id,
                    "doc_type": "patent",
                    "title": f"Title {candidate_id}",
                    "relevance_score": 0.85,
                    "matched_features": ["F1"],
                    "unmatched_features": [],
                    "technical_field_match": True,
                    "reason": "direct relation",
                } for candidate_id in candidate_ids],
                low_relevance=[],
                not_relevant=[],
                duplicate_doc_ids=[],
                unassessed=[],
                excluded_results=[],
                new_candidate_doc_ids=candidate_ids,
                need_fulltext=[],
                optional_fulltext=[],
                coverage_gap_exists=False,
                coverage_complete=True,
            )
            draft_path = root / attempt["attempt_dir"] / "result.preflight.json"
            write_json(draft_path, screen)
            state["running_tasks"] = [{
                "task_key": key,
                "agent": "screen",
                "attempt_id": "attempt_001",
                "attempt_dir": attempt["attempt_dir"],
                "output_file": attempt["output_file"],
                "input_files": list(attempt["input_files"]),
                "status": "running",
            }]
            write_json(state_path, state)
            draft_errors = VALIDATOR.validate_screen_attempt_draft(root, draft_path)
            self.assertTrue(hard_errors(draft_errors), draft_errors)
            self.assertTrue(any("coverage_gap_exists" in error for error in draft_errors), draft_errors)

            # Once Screen records the provider-position gap, the same draft
            # must pass.  This exercises the native v2 draft path rather than
            # only the lower-level Search validator.
            screen["coverage_gap_exists"] = True
            screen["coverage_complete"] = False
            write_json(draft_path, screen)
            draft_errors = VALIDATOR.validate_screen_attempt_draft(root, draft_path)
            self.assertEqual(hard_errors(draft_errors), [], draft_errors)

            output_path = root / attempt["output_file"]
            write_json(output_path, screen)
            task = state["tasks"][key]
            task["selected_attempt"] = "attempt_001"
            task["status"] = "completed"
            attempt["status"] = "completed"
            attempt["result_sha256"] = sha(output_path)
            state["running_tasks"] = []
            write_json(state_path, state)
            selected_errors: list[str] = []
            VALIDATOR._m4_validate_v2_screen_candidates(
                root,
                output_path,
                state,
                attempt,
                screen,
                selected_errors,
            )
            self.assertEqual(hard_errors(selected_errors), [], selected_errors)

        # The availability gap is part of the immutable Search diagnostics;
        # neither a summary-only replacement nor a stale candidate-input copy
        # may hide it from the v2 Screen contract.
        state = json.loads(state_path.read_text(encoding="utf-8"))
        first_key = screen_keys[0]
        first_attempt = state["tasks"][first_key]["attempts"][0]
        first_path = root / first_attempt["output_file"]
        first_candidate_path = root / first_attempt["input_files"][0]
        original_candidate_input = first_candidate_path.read_bytes()
        candidate_input = json.loads(original_candidate_input)
        candidate_input["search_diagnostics"] = {"truncated_query_ids": [], "truncated": False}
        write_json(first_candidate_path, candidate_input)
        stale_input_errors: list[str] = []
        VALIDATOR._m4_validate_v2_screen_candidates(
            root,
            first_path,
            state,
            first_attempt,
            json.loads(first_path.read_text(encoding="utf-8")),
            stale_input_errors,
        )
        self.assertTrue(hard_errors(stale_input_errors), stale_input_errors)
        self.assertTrue(any("search_diagnostics" in error for error in stale_input_errors), stale_input_errors)
        first_candidate_path.write_bytes(original_candidate_input)

        search = json.loads(search_path.read_text(encoding="utf-8"))
        original_diagnostics = search["query_diagnostics"]
        search["query_diagnostics"] = {"truncated_query_ids": [], "truncated": False}
        search["summary"] = {"truncated": False}
        write_json(search_path, search)
        summary_only_errors: list[str] = []
        VALIDATOR._m4_validate_v2_screen_candidates(
            root,
            first_path,
            state,
            first_attempt,
            json.loads(first_path.read_text(encoding="utf-8")),
            summary_only_errors,
        )
        self.assertTrue(hard_errors(summary_only_errors), summary_only_errors)
        self.assertTrue(any("unavailable" in error or "diagnostics" in error for error in summary_only_errors), summary_only_errors)
        search["query_diagnostics"] = original_diagnostics
        search.pop("summary", None)
        write_json(search_path, search)

        # The authoritative accepted raw union is 99 documents.  A shorter
        # orderedPN declaration must fail closed instead of silently reducing
        # the second Screen slice to one document.
        state = json.loads(state_path.read_text(encoding="utf-8"))
        second_key = screen_keys[1]
        second_task = state["tasks"][second_key]
        second_attempt = second_task["attempts"][0]
        second_path = root / second_attempt["output_file"]

        # v2 candidate content and attempt identity are bound to the same
        # frozen Search/raw slice as the v4 path.
        candidate_path = root / second_attempt["input_files"][0]
        original_candidate_input = candidate_path.read_bytes()
        for field, value in (
            ("abstract", "unrelated"),
            ("search_attempt_id", "wrong-search"),
            ("screen_attempt_id", "wrong-screen"),
        ):
            with self.subTest(v2_field=field):
                candidate_input = json.loads(original_candidate_input)
                if field in {"abstract"}:
                    candidate_input["candidates"][0][field] = value
                else:
                    candidate_input[field] = value
                write_json(candidate_path, candidate_input)
                binding_errors: list[str] = []
                VALIDATOR._m4_validate_v2_screen_candidates(
                    root,
                    second_path,
                    state,
                    second_attempt,
                    json.loads(second_path.read_text(encoding="utf-8")),
                    binding_errors,
                )
                self.assertTrue(hard_errors(binding_errors), binding_errors)
                self.assertTrue(
                    any(field in error or "authoritative Search/Screen attempt" in error for error in binding_errors),
                    binding_errors,
                )
        candidate_path.write_bytes(original_candidate_input)

        search = json.loads(search_path.read_text(encoding="utf-8"))
        original_ordered_pn = search["orderedPN"]
        search["orderedPN"] = ids[:-1]
        write_json(search_path, search)
        ordered_errors: list[str] = []
        VALIDATOR._m4_validate_v2_screen_candidates(
            root,
            second_path,
            state,
            second_attempt,
            json.loads(second_path.read_text(encoding="utf-8")),
            ordered_errors,
        )
        self.assertTrue(hard_errors(ordered_errors), ordered_errors)
        self.assertTrue(any("orderedPN must exactly match" in error for error in ordered_errors), ordered_errors)
        search["orderedPN"] = original_ordered_pn
        write_json(search_path, search)

        # Keep the fixture's selected state available for the cross-batch
        # assertion while also proving both selected Screen inputs passed.
        forged = json.loads(second_path.read_text(encoding="utf-8"))
        forged["high_relevance"][0]["doc_id"] = ids[0]
        forged["new_candidate_doc_ids"] = [ids[0]]
        errors: list[str] = []
        VALIDATOR._m4_validate_v2_screen_candidates(
            root,
            second_path,
            state,
            second_attempt,
            forged,
            errors,
        )
        self.assertTrue(hard_errors(errors))
        self.assertTrue(any("fixed Search slice" in error or "exactly cover" in error for error in errors), errors)

    def test_two_selected_screen_sources_bind_independent_fetch_and_compare_results(self):
        self._check_two_screen_fulltext_sources("need_fulltext")

    def test_optional_candidate_keeps_original_screen_through_fetch_and_compare(self):
        self._check_two_screen_fulltext_sources("optional_fulltext")

    def _check_two_screen_fulltext_sources(self, source_queue):
        workspace = EPO_ACCEPTANCE.EPOV4Workspace()
        try:
            workspace.assemble_and_publish_search()
            workspace.select_search_and_register_screen()
            workspace.initialize_publish_select_screen()
            fetch_result, compare_info, fetch_path, fulltext_path = workspace.register_fetch_and_compare()
            workspace.initialize_publish_select_compare(fetch_path, fulltext_path, compare_info)

            state = EPO_ACCEPTANCE.read_json(workspace.state_path)
            second_screen_rel = "attempts/screen_round_001/batch_002/attempt_001/result.json"
            second_screen_path = workspace.root / second_screen_rel
            second_screen = EPO_ACCEPTANCE.read_json(workspace.root / workspace.screen_rel)
            second_screen["task_key"] = "screen:round_001:2"
            second_screen["candidate_rankings"][0]["candidate_key"] = "EP789A1"
            for field in ("high_relevance", "low_relevance", "not_relevant"):
                for item in second_screen[field]:
                    item["doc_id"] = "EP789A1"
            second_screen["new_candidate_doc_ids"] = ["EP789A1"]
            second_screen["need_fulltext"] = []
            second_screen["optional_fulltext"] = []
            second_screen[source_queue] = [{
                "doc_id": "EP789A1",
                "doc_type": "patent",
                "source_round_id": "round_001",
                "search_goal": "gap_search",
                "d_result_file": second_screen_rel,
            }]
            write_json(second_screen_path, second_screen)
            original_screen_bytes = second_screen_path.read_bytes()
            state["tasks"]["screen:round_001:2"] = {
                "agent": "screen",
                "status": "completed",
                "selected_attempt": "attempt_001",
                "attempts": [{
                    "attempt_id": "attempt_001",
                    "status": "completed",
                    "attempt_dir": str(second_screen_path.parent.relative_to(workspace.root)),
                    "output_file": second_screen_rel,
                    "result_sha256": sha(second_screen_path),
                }],
            }

            fetch_key = "fetch_EP789A1"
            fetch_rel = f"attempts/{fetch_key}/attempt_001/result.json"
            fetch_dir = workspace.root / f"attempts/{fetch_key}/attempt_001"
            fulltext_rel = f"attempts/{fetch_key}/attempt_001/fulltext.md"
            fulltext = workspace.root / fulltext_rel
            fulltext.parent.mkdir(parents=True, exist_ok=True)
            fulltext.write_text("The document discloses 数据聚合 in its abstract.\n", encoding="utf-8")
            second_fetch = copy.deepcopy(fetch_result)
            second_fetch.update({
                "task_key": fetch_key,
                "doc_id": "EP789A1",
                "file_path": fulltext_rel,
                "d_result_file": second_screen_rel,
                "attempt_id": "attempt_001",
                "source_round_id": "round_001",
                "char_count": len(fulltext.read_text(encoding="utf-8")),
            })
            second_fetch["attempts"][0]["source_url"] = "https://patents.google.com/patent/EP789A1/en"
            second_fetch_path = workspace.root / fetch_rel
            write_json(second_fetch_path, second_fetch)
            fetch_attempt = {
                "attempt_id": "attempt_001",
                "status": "completed",
                "input_origin": "screen_selected",
                "attempt_dir": str(fetch_dir.relative_to(workspace.root)),
                "output_file": fetch_rel,
                "input_files": [second_screen_rel],
                "artifact_files": [fulltext_rel],
            }
            state["tasks"][fetch_key] = {
                "agent": "fetch",
                "selected_attempt": "attempt_001",
                "status": "completed",
                "attempts": [fetch_attempt],
            }
            fetch_errors: list[str] = []
            VALIDATOR.validate_fetch_attempt(
                workspace.root,
                fetch_dir,
                second_fetch_path,
                fetch_key,
                "attempt_001",
                fetch_attempt,
                second_fetch,
                fetch_errors,
                state,
            )
            self.assertEqual(fetch_errors, [])

            compare_key = "compare_EP789A1"
            compare_rel = f"attempts/{compare_key}/attempt_001/result.json"
            compare_dir = workspace.root / f"attempts/{compare_key}/attempt_001"
            compare_attempt = {
                "attempt_id": "attempt_001",
                "status": "completed",
                "attempt_dir": str(compare_dir.relative_to(workspace.root)),
                "output_file": compare_rel,
                "input_files": [
                    "task_info.json",
                    workspace.feature_rel,
                    second_screen_rel,
                    fetch_rel,
                    fulltext_rel,
                ],
                "artifact_files": [],
                "source_fetch_task_key": fetch_key,
            }
            state["tasks"][compare_key] = {
                "agent": "compare",
                "selected_attempt": "attempt_001",
                "status": "completed",
                "source_fetch_task_key": fetch_key,
                "attempts": [compare_attempt],
            }
            second_compare = workspace.build_compare_draft(
                compare_key,
                compare_attempt,
                second_fetch_path,
                fulltext,
            )
            second_compare.update({
                "task_key": compare_key,
                "doc_id": "EP789A1",
                "a_result_file": compare_rel,
                "d_result_file": second_screen_rel,
                "selected_fulltext_file": fulltext_rel,
                "selected_fulltext_sha256": sha(fulltext),
            })
            second_compare_path = workspace.root / compare_rel
            write_json(second_compare_path, second_compare)
            compare_attempt["result_sha256"] = sha(second_compare_path)
            write_json(workspace.state_path, state)

            errors: list[str] = []
            chain = VALIDATOR.validate_selected_compare_chain(
                workspace.root,
                state,
                EPO_ACCEPTANCE.read_json(workspace.root / "task_info.json"),
                errors,
            )
            self.assertIsNotNone(chain)
            self.assertEqual(errors, [])
            first_compare = EPO_ACCEPTANCE.read_json(
                workspace.root / compare_info["attempt"]["output_file"]
            )
            self.assertEqual(first_compare["d_result_file"], workspace.screen_rel)
            self.assertEqual(second_fetch["d_result_file"], second_screen_rel)
            self.assertEqual(second_compare["d_result_file"], second_screen_rel)
            self.assertEqual(second_screen_path.read_bytes(), original_screen_bytes)
        finally:
            workspace.close()


if __name__ == "__main__":
    unittest.main()
