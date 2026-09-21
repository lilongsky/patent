"""Regression coverage for advisory Screen completion labels.

The fixture exercises the real v4 Search, Screen, Fetch, Compare, and Judge
state bindings.  Only local synthetic provider artifacts are used.
"""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PATH = ROOT / "tests" / "test_coverage_gap_lifecycle.py"
SPEC = importlib.util.spec_from_file_location("coverage_gap_advisory_fixture", FIXTURE_PATH)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError(f"cannot load {FIXTURE_PATH}")
FIXTURE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(FIXTURE)

EPO = FIXTURE.EPO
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


class CoverageGapAdvisoryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.workspaces: list[GapLifecycleWorkspace] = []

    def tearDown(self) -> None:
        for workspace in self.workspaces:
            workspace.close()

    def workspace(self) -> GapLifecycleWorkspace:
        workspace = GapLifecycleWorkspace()
        self.workspaces.append(workspace)
        return workspace

    def _build_lifecycle(
        self,
        *,
        missing_compare: bool = True,
        continuation_error: str | None = None,
    ) -> GapLifecycleWorkspace:
        workspace = self.workspace()
        workspace.assemble_and_publish_search()
        workspace.register_gap_screen(gap=True)
        _fetch, compare_info, fetch_path, fulltext_path = workspace.register_fetch_and_compare()
        workspace.initialize_publish_select_compare(fetch_path, fulltext_path, compare_info)
        if missing_compare:
            workspace.make_selected_compare_missing()
        workspace.register_clean_later_round(continuation_error=continuation_error)
        workspace.close_route(resolved=True, contract6=True)

        # Exercise the same new-profile ledger gates as a live workspace.  The
        # Search result is authoritative for provider-call and substantive
        # round counts; registered task attempts supply the attempt counts.
        state = _read(workspace.state_path)
        state["validation_contract"] = {
            "schema_revision": "r1",
            "build": "v2.4.0",
        }
        root_provider_calls = 0
        root_substantive_rounds = 0
        for round_id, round_state in state["rounds"].items():
            search_key = round_state.get("search_task_key")
            search_task = state["tasks"].get(search_key) if isinstance(search_key, str) else None
            selected_id = search_task.get("selected_attempt") if isinstance(search_task, dict) else None
            search_attempt = next(
                (item for item in search_task.get("attempts", [])
                 if isinstance(item, dict) and item.get("attempt_id") == selected_id),
                None,
            ) if isinstance(search_task, dict) else None
            if not isinstance(search_attempt, dict):
                raise AssertionError(f"missing selected Search attempt for {round_id}")
            search_result = _read(workspace.root / search_attempt["output_file"])
            provider_calls = search_result["provider_calls_used"]
            substantive_rounds = int(search_result.get("substantive_round_completed") is True)
            screen_keys = round_state.get("screen_task_keys") or ([round_state["screen_task_key"]] if round_state.get("screen_task_key") else [])
            stage_keys = [search_key, *screen_keys]
            round_attempts = 0
            for task_key in stage_keys:
                task = state["tasks"].get(task_key)
                if not isinstance(task, dict):
                    continue
                attempts = task.get("attempts", [])
                round_attempts += len(attempts)
                for attempt in attempts:
                    if not isinstance(attempt, dict):
                        continue
                    is_search = task.get("agent") == "search"
                    attempt.update({
                        "provider_calls_used": provider_calls if is_search else 0,
                        "attempts_used": len(attempts),
                        "completed_substantive_rounds": substantive_rounds if is_search and attempt.get("status") in {"completed", "late_completed"} else 0,
                    })
            round_state.update({
                "provider_calls_used": provider_calls,
                "attempts_used": round_attempts,
                "completed_substantive_rounds": substantive_rounds,
            })
            root_provider_calls += provider_calls
            root_substantive_rounds += substantive_rounds

        state["provider_calls_used"] = root_provider_calls
        state["attempts_used"] = sum(
            len(task.get("attempts", []))
            for task in state["tasks"].values()
            if isinstance(task, dict) and isinstance(task.get("attempts"), list)
        )
        state["completed_substantive_rounds"] = root_substantive_rounds
        _write(workspace.state_path, state)
        return workspace

    def _mutate_clean_screen_label(
        self,
        workspace: GapLifecycleWorkspace,
        label: str,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], Path, dict[str, Any]]:
        state = _read(workspace.state_path)
        task_key = "screen:round_002:1"
        task = state["tasks"][task_key]
        attempt = task["attempts"][0]
        screen_path = workspace.root / attempt["output_file"]
        screen = _read(screen_path)
        if label == "missing":
            screen.pop("coverage_complete", None)
        elif label == "false":
            screen["coverage_complete"] = False
        elif label == "wrongtype":
            screen["coverage_complete"] = "true"
        else:
            raise AssertionError(f"unknown advisory label: {label}")
        _write(screen_path, screen)
        attempt["result_sha256"] = _sha(screen_path)
        _write(workspace.state_path, state)
        return state, task, attempt, screen_path, screen

    def _rewrite_judge_as_no_prior_art(self, draft_path: Path) -> None:
        """Make the legal Judge conclusion consistent with a missing Compare."""
        result = _read(draft_path)
        result.update({
            "claims_allowable": True,
            "rejection_type": "no_prior_art",
            "closest_prior_art_id": None,
            "secondary_prior_art_ids": [],
            "missing_features": ["F1"],
            "novelty_conclusion": "No selected prior art discloses all necessary features.",
            "inventive_step_conclusion": "No inventive-step conclusion is required for this no-prior-art result.",
            "legal_conclusion_ready": True,
        })
        result.pop("conclusion_status", None)
        result["claim_results"] = [{
            "claim_number": 1,
            "claims_allowable": True,
            "rejection_type": "no_prior_art",
            "missing_features": ["F1"],
            "compare_doc_ids": [],
        }]
        _write(draft_path, result)

    def test_advisory_coverage_complete_labels_do_not_reopen_clean_route(self) -> None:
        for label in ("missing", "false", "wrongtype"):
            with self.subTest(label=label):
                workspace = self._build_lifecycle(missing_compare=True)
                baseline_state = _read(workspace.state_path)
                baseline_errors: list[str] = []
                self.assertFalse(
                    VALIDATOR._derive_effective_coverage_gap(workspace.root, baseline_state, baseline_errors),
                    baseline_errors,
                )
                self.assertEqual(_hard(VALIDATOR.validate_task_workspace(workspace.root)), [])

                state, task, attempt, screen_path, screen = self._mutate_clean_screen_label(workspace, label)
                screen_errors: list[str] = []
                VALIDATOR.validate_screen_v4_attempt(
                    workspace.root,
                    screen_path.parent,
                    screen_path,
                    "screen:round_002:1",
                    attempt["attempt_id"],
                    task,
                    attempt,
                    state,
                    screen,
                    screen_errors,
                    new_profile=True,
                )
                self.assertEqual(_hard(screen_errors), [], screen_errors)

                derived_errors: list[str] = []
                self.assertFalse(
                    VALIDATOR._derive_effective_coverage_gap(workspace.root, state, derived_errors),
                    derived_errors,
                )
                self.assertEqual(_hard(VALIDATOR.validate_task_workspace(workspace.root)), [])

    def test_advisory_label_still_allows_real_judge_publish(self) -> None:
        for label in ("missing", "false", "wrongtype"):
            with self.subTest(label=label):
                workspace = self._build_lifecycle(missing_compare=True)
                _state, _task, _attempt, _screen_path, _screen = self._mutate_clean_screen_label(workspace, label)

                _result, draft_path = workspace.register_judge(provisional=False)
                state = _read(workspace.state_path)
                state["attempts_used"] = sum(len(task.get("attempts", [])) for task in state["tasks"].values())
                _write(workspace.state_path, state)
                self._rewrite_judge_as_no_prior_art(draft_path)
                draft_errors = VALIDATOR.validate_judge_attempt_draft(workspace.root, draft_path)
                self.assertEqual(_hard(draft_errors), [], draft_errors)
                judge = workspace.publish_select_judge()
                self.assertEqual(judge["task_key"], "judge")
                self.assertEqual(judge["rejection_type"], "no_prior_art")
                self.assertTrue(judge["claims_allowable"])
                self.assertEqual(_hard(VALIDATOR.validate_task_workspace(workspace.root)), [])

    def test_direction_only_screen_advisories_do_not_create_material_gap(self) -> None:
        workspace = self._build_lifecycle(missing_compare=True)
        state, task, attempt, screen_path, screen = self._mutate_clean_screen_label(workspace, "false")

        candidate = screen["high_relevance"].pop()
        candidate.update({
            "relevance_score": 0.6,
            "matched_features": [],
            "unmatched_features": ["F1"],
            "reason": "Candidate points to a broader search direction for F1.",
        })
        screen["low_relevance"] = [candidate]
        screen["coverage_complete"] = True
        screen["coverage_gap_exists"] = False
        screen["search_gap_exists"] = False
        screen["re_search_needed"] = True
        screen["re_search_suggestion"] = {
            "reason": "The candidate suggests a broader expression for F1.",
            "keyword_adjustment": "Use a broader claim-level expression.",
        }
        screen["summary"] = "Further search is recommended for undisclosed features."
        coverage = screen["coverage_observations"]
        coverage["covered_feature_ids"] = []
        coverage["unsearched_essential_feature_ids"] = []
        coverage["gap_features_for_search"] = ["F1"]
        _write(screen_path, screen)
        attempt["result_sha256"] = _sha(screen_path)
        _write(workspace.state_path, state)

        screen_errors: list[str] = []
        VALIDATOR.validate_screen_v4_attempt(
            workspace.root,
            screen_path.parent,
            screen_path,
            "screen:round_002:1",
            attempt["attempt_id"],
            task,
            attempt,
            state,
            screen,
            screen_errors,
            new_profile=True,
        )
        self.assertEqual(_hard(screen_errors), [], screen_errors)
        derived_errors: list[str] = []
        self.assertFalse(
            VALIDATOR._derive_effective_coverage_gap(workspace.root, state, derived_errors),
            derived_errors,
        )
        self.assertEqual(_hard(VALIDATOR.validate_task_workspace(workspace.root)), [])

    def test_unsearched_or_ungrounded_observations_remain_a_gap(self) -> None:
        for field in ("unsearched_essential_feature_ids", "ungrounded_covered_feature_ids"):
            with self.subTest(field=field):
                workspace = self._build_lifecycle(missing_compare=True)
                state, _task, _attempt, screen_path, screen = self._mutate_clean_screen_label(workspace, "false")
                coverage = screen["coverage_observations"]
                coverage[field] = ["F1"]
                if field == "unsearched_essential_feature_ids":
                    coverage["gap_features_for_search"] = ["F1"]
                    screen["re_search_needed"] = True
                    screen["re_search_suggestion"] = {
                        "reason": "The essential feature remains unsearched.",
                        "keyword_adjustment": "Use a broader claim-level expression.",
                    }
                    screen["summary"] = "Further search is recommended for undisclosed features."
                _write(screen_path, screen)
                state["tasks"]["screen:round_002:1"]["attempts"][0]["result_sha256"] = _sha(screen_path)
                _write(workspace.state_path, state)

                errors: list[str] = []
                self.assertTrue(
                    VALIDATOR._derive_effective_coverage_gap(workspace.root, state, errors),
                    errors,
                )
                workspace_errors = VALIDATOR.validate_task_workspace(workspace.root)
                self.assertTrue(_hard(workspace_errors), workspace_errors)
                self.assertTrue(
                    any("coverage_gap_exists=false" in error or field in error for error in workspace_errors),
                    workspace_errors,
                )

    def test_continuation_provider_obstacle_remains_a_gap(self) -> None:
        workspace = self._build_lifecycle(
            missing_compare=True,
            continuation_error="second provider range failed",
        )
        state = _read(workspace.state_path)
        errors: list[str] = []
        self.assertTrue(VALIDATOR._derive_effective_coverage_gap(workspace.root, state, errors), errors)
        workspace_errors = VALIDATOR.validate_task_workspace(workspace.root)
        self.assertTrue(_hard(workspace_errors), workspace_errors)
        self.assertTrue(
            any("continuation" in error.lower() or "gap" in error.lower() for error in workspace_errors),
            workspace_errors,
        )


if __name__ == "__main__":
    unittest.main()
