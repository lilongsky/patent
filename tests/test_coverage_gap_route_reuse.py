"""Focused integration checks for closed-route and cross-round gap reuse."""

from __future__ import annotations

import copy
import importlib.util
import unittest
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PATH = ROOT / "tests" / "test_coverage_gap_lifecycle.py"
SPEC = importlib.util.spec_from_file_location("coverage_gap_route_reuse_fixture", FIXTURE_PATH)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError(f"cannot load {FIXTURE_PATH}")
FIXTURE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(FIXTURE)

EPO = FIXTURE.EPO
POLICY = FIXTURE.POLICY
VALIDATOR = FIXTURE.VALIDATOR
GapLifecycleWorkspace = FIXTURE.GapLifecycleWorkspace


def _read(path: Path) -> dict[str, Any]:
    return FIXTURE._read(path)


def _write(path: Path, value: object) -> None:
    FIXTURE._write(path, value)


def _sha(path: Path) -> str:
    return FIXTURE._sha(path)


def _hard(errors: list[str]) -> list[str]:
    return FIXTURE._hard(errors)


class CoverageGapRouteReuseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.workspaces: list[GapLifecycleWorkspace] = []

    def tearDown(self) -> None:
        for workspace in self.workspaces:
            workspace.close()

    def workspace(self) -> GapLifecycleWorkspace:
        workspace = GapLifecycleWorkspace()
        self.workspaces.append(workspace)
        return workspace

    def _resolved_route_fixture(self) -> GapLifecycleWorkspace:
        workspace = self.workspace()
        workspace.assemble_and_publish_search()
        workspace.register_gap_screen(gap=True)
        _fetch, compare_info, fetch_path, fulltext_path = workspace.register_fetch_and_compare()
        workspace.initialize_publish_select_compare(fetch_path, fulltext_path, compare_info)
        workspace.register_clean_later_round()
        return workspace

    def _move_pointer_to_open_route(self, workspace: GapLifecycleWorkspace) -> None:
        """Add a registered, still-open route without replacing route 1 facts."""
        state = _read(workspace.state_path)
        state["gap_source_routes"]["gap_route_002"] = {
            "status": "running",
            "target_feature_ids": ["F1"],
            "source_files": ["gap-source.json"],
            "preferred": "patent",
            "fallback": "paper",
            "confidence": "high",
            "reason_codes": ["device_structure_or_relationship"],
            "source_progress": {
                "patent": "running",
                "paper": "not_started",
                "web": "not_started",
            },
            "remaining_feature_ids": ["F1"],
            "completion_reason": None,
        }

        round_id = "round_003"
        search_key = "search:round_003"
        round_state = copy.deepcopy(state["rounds"]["round_002"])
        round_state.update({
            "gap_route_id": "gap_route_002",
            "search_task_key": search_key,
            "status": "registered",
            "business_round_completed": False,
            "substantive_round_completed": False,
        })
        round_state.pop("screen_task_key", None)
        round_state.pop("screen_task_keys", None)
        state["rounds"][round_id] = round_state

        old_attempt = copy.deepcopy(state["tasks"]["search:round_002"]["attempts"][0])
        attempt_dir = "attempts/search_round_003/attempt_001"
        output_file = f"{attempt_dir}/result.json"
        old_attempt.update({
            "attempt_id": "attempt_001",
            "status": "running",
            "attempt_dir": attempt_dir,
            "output_file": output_file,
            "input_files": [workspace.feature_rel],
            "artifact_files": [],
            "runtime_task_id": "runtime-search-003",
            "runtime_generation": 1,
        })
        old_attempt.pop("result_sha256", None)
        state["tasks"][search_key] = {
            "agent": "search",
            "selected_attempt": None,
            "status": "running",
            "round_id": round_id,
            "attempts": [old_attempt],
        }
        state["running_tasks"] = [{
            "task_key": search_key,
            "agent": "search",
            "attempt_id": "attempt_001",
            "attempt_dir": attempt_dir,
            "output_file": output_file,
            "input_files": [workspace.feature_rel],
            "runtime_task_id": "runtime-search-003",
            "runtime_generation": 1,
            "status": "running",
        }]
        state["current_patent_gap_round_id"] = round_id
        _write(workspace.state_path, state)

    def _retarget_later_screen_to_existing_document(self, workspace: GapLifecycleWorkspace) -> None:
        """Make round 2 rediscover EP456A1 while retaining round 1's Compare."""
        state = _read(workspace.state_path)
        search_key = "search:round_002"
        screen_key = "screen:round_002:1"
        search_task = state["tasks"][search_key]
        search_attempt = search_task["attempts"][0]
        search_path = workspace.root / search_attempt["output_file"]
        raw_path = workspace.root / "attempts/search_round_002/attempt_001/evidence/epo_q1.json"
        raw = _read(raw_path)
        raw["results"][0].update({
            "id": "EP456A1",
            "title": "Title EP456A1",
            "abstract": "Abstract EP456A1",
        })
        _write(raw_path, raw)

        # Build an alternate synthetic fixture through the real assembler.
        # These setup-only rewrites are not a supported runtime retry: real
        # selected attempts remain immutable and retries use new attempts.
        search_task["selected_attempt"] = None
        search_task["status"] = "running"
        search_attempt["status"] = "running"
        state["running_tasks"] = [{
            "task_key": search_key,
            "agent": "search",
            "attempt_id": search_attempt["attempt_id"],
            "attempt_dir": search_attempt["attempt_dir"],
            "output_file": search_attempt["output_file"],
            "input_files": list(search_attempt["input_files"]),
            "runtime_task_id": search_attempt["runtime_task_id"],
            "runtime_generation": search_attempt["runtime_generation"],
            "status": "running",
        }]
        _write(workspace.state_path, state)
        result = EPO.ASSEMBLER.assemble(
            workspace.root,
            search_path.parent,
            workspace.root / workspace.feature_rel,
            workspace.root / "semantic-round-002.json",
            task_key=search_key,
            attempt_id=search_attempt["attempt_id"],
        )
        _write(search_path, result)
        search_task["selected_attempt"] = search_attempt["attempt_id"]
        search_task["status"] = "completed"
        search_attempt["status"] = "completed"
        search_attempt["result_sha256"] = _sha(search_path)
        state["running_tasks"] = []

        screen_task = state["tasks"][screen_key]
        candidate_path = workspace.root / screen_task["attempts"][0]["input_files"][0]
        candidate_input = _read(candidate_path)
        candidate_input["candidate_rankings"][0]["candidate_key"] = "EP456A1"
        candidate_input["candidates"][0].update({
            "candidate_key": "EP456A1",
            "id": "EP456A1",
            "title": "Title EP456A1",
            "abstract": "Abstract EP456A1",
        })
        _write(candidate_path, candidate_input)

        screen_path = workspace.root / screen_task["attempts"][0]["output_file"]
        screen = _read(screen_path)
        screen["input_search"]["sha256"] = _sha(search_path)
        screen["candidate_rankings"][0]["candidate_key"] = "EP456A1"
        screen["high_relevance"][0]["doc_id"] = "EP456A1"
        screen["high_relevance"][0]["title"] = "Title EP456A1"
        screen["new_candidate_doc_ids"] = ["EP456A1"]
        screen["need_fulltext"] = [{
            "doc_id": "EP456A1",
            "doc_type": "patent",
            "source_round_id": "round_002",
            "search_goal": "gap_search",
            "d_result_file": str(screen_path.relative_to(workspace.root)),
        }]
        screen["optional_fulltext"] = []
        _write(screen_path, screen)
        screen_task["attempts"][0]["result_sha256"] = _sha(screen_path)

        # This failed, unselected historical attempt mentions the later Screen
        # only to prove that old input_files cannot create a new queue item.
        fetch_task = state["tasks"]["fetch_EP456A1"]
        fetch_task["attempts"].append({
            "attempt_id": "attempt_002",
            "status": "failed",
            "attempt_dir": "attempts/fetch_EP456A1/attempt_002",
            "output_file": "attempts/fetch_EP456A1/attempt_002/result.json",
            "input_files": [str(screen_path.relative_to(workspace.root))],
            "artifact_files": [],
            "runtime_task_id": "runtime-fetch-old",
            "runtime_generation": 1,
        })
        _write(workspace.state_path, state)

    def test_closed_route_remains_resolved_after_pointer_moves_to_new_route(self) -> None:
        workspace = self._resolved_route_fixture()
        workspace.close_route(resolved=True, contract6=True)
        self._move_pointer_to_open_route(workspace)

        state = _read(workspace.state_path)
        errors: list[str] = []
        self.assertFalse(VALIDATOR._derive_effective_coverage_gap(workspace.root, state, errors), errors)
        self.assertEqual(_hard(VALIDATOR.validate_task_workspace(workspace.root)), [])

    def test_same_publication_reuses_selected_compare_and_ignores_old_fetch_attempt(self) -> None:
        workspace = self._resolved_route_fixture()
        self._retarget_later_screen_to_existing_document(workspace)
        workspace.close_route(resolved=True, contract6=True)

        state = _read(workspace.state_path)
        errors: list[str] = []
        self.assertFalse(VALIDATOR._derive_effective_coverage_gap(workspace.root, state, errors), errors)
        self.assertEqual(_hard(VALIDATOR.validate_task_workspace(workspace.root)), [])
        self.assertEqual(state["tasks"]["fetch_EP456A1"]["selected_attempt"], "attempt_001")
        self.assertEqual(len(state["tasks"]["fetch_EP456A1"]["attempts"]), 2)
        self.assertEqual(state["tasks"]["compare_EP456A1"]["selected_attempt"], "attempt_001")
        self.assertEqual(
            _read(workspace.root / state["tasks"]["compare_EP456A1"]["attempts"][0]["output_file"])["d_result_file"],
            "attempts/screen_round_001/attempt_001/result.json",
        )


if __name__ == "__main__":
    unittest.main()
