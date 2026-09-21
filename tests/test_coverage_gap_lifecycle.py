"""Integration coverage for the lifecycle of an EPO availability gap.

The fixture deliberately uses the real Search assembler, registered Screen
attempts, exact Fetch/Compare inputs, and the Judge preflight/publish helper.
It is synthetic and local: no provider is contacted and no production case is
opened.  The important distinction is that the selected Search/Screen facts
are immutable inputs to the downstream lifecycle; a later route transition
must carry the evidence that closes the gap before Judge may conclude.
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


EPO = _load("coverage_gap_lifecycle_epo", ROOT / "tests/test_epo_v4_repair_acceptance.py")
VALIDATOR = EPO.VALIDATOR
BATCH = _load("coverage_gap_lifecycle_batch", ROOT / "scripts/prepare_screen_batch.py")
BATCH_FIXTURES = _load(
    "coverage_gap_lifecycle_batch_fixtures",
    ROOT / "tests/test_screen_batches_integration.py",
)


POLICY = VALIDATOR.EPO_CANDIDATE_POLICY_SCREEN_BATCHES


def _read(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise AssertionError(f"expected an object: {path}")
    return value


def _write(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _hard(errors: list[str]) -> list[str]:
    return VALIDATOR._hard_validation_errors(errors)


def _messages(errors: list[str]) -> str:
    return "\n".join(errors)


class GapLifecycleWorkspace(EPO.EPOV4Workspace):
    """A real registered v4 Search/Screen/Fetch/Compare lifecycle."""

    def __init__(self, *, candidate_count: int = 1, unavailable: bool = True):
        ids = ["EP456A1"] + [f"EP{index:04d}A1" for index in range(2, candidate_count + 1)]
        total = candidate_count + 1 if unavailable else candidate_count
        specs = [{
            "purpose": "machine_translation_proximity",
            "term": "data aggregation",
            "source": "F1.translation_variants_en",
            "cql": 'ta="data aggregation"',
            "ids": ids,
            "total": total,
        }, {
            "purpose": "native_expression_proximity",
            "term": "data summarization",
            "source": "F1.synonyms_en",
            "cql": 'ta="data summarization"',
            "ids": [],
            "total": 0,
        }]
        super().__init__(raw_specs=specs)
        self.candidate_count = candidate_count
        self.unavailable = unavailable
        self.policy = POLICY
        state = _read(self.state_path)
        state["rounds"]["round_001"]["epo_candidate_policy"] = POLICY
        state["tasks"][self.search_key]["attempts"][0]["epo_candidate_policy"] = POLICY
        _write(self.state_path, state)

        # EPOV4Workspace writes the ordinary raw shape.  Add the provider
        # position metadata exactly as the Search tool would have persisted it.
        raw_path = self.search_dir / "evidence/epo_q1.json"
        raw = _read(raw_path)
        raw["request"].update({"max_results": 160, "start_position": 1})
        raw["provider_calls_used"] = 1
        raw["retrieved_through"] = total
        if unavailable:
            raw["unavailable_positions"] = [total]
        _write(raw_path, raw)

    def register_gap_screen(self, *, gap: bool = True) -> dict[str, Any]:
        """Register and validate one policy Screen attempt from candidate_input."""
        self.select_search_and_register_screen()
        state = _read(self.state_path)
        round_state = state["rounds"]["round_001"]
        round_state["screen_task_keys"] = [self.screen_key]
        round_state.pop("screen_task_key", None)
        screen_task = state["tasks"][self.screen_key]
        screen_attempt = screen_task["attempts"][0]
        screen_attempt["epo_candidate_policy"] = POLICY
        candidate_rel = str((self.root / screen_attempt["attempt_dir"] / "candidate_input.json").relative_to(self.root))
        screen_attempt["input_files"] = [candidate_rel]
        state["running_tasks"][0]["input_files"] = [candidate_rel]
        _write(self.state_path, state)

        BATCH.prepare(self.root, self.screen_key, self.attempt_id)
        candidate_input = _read(self.root / candidate_rel)
        result = self.build_screen_draft()
        result["candidate_rankings"] = candidate_input["candidate_rankings"]
        result["coverage_gap_exists"] = gap
        result["coverage_complete"] = not gap
        result["summary"] = "Coverage complete for this selected gap round."
        result["epo_candidate_policy"] = POLICY
        # The unavailable provider position is a Search-level fact.  Screen
        # carries the gap flags while keeping the accepted candidate's feature
        # match honest; Compare can later close the target feature with exact
        # full text.
        result["unassessed"] = []
        draft_path = self.screen_dir / "result.preflight.json"
        _write(draft_path, result)
        draft_errors = VALIDATOR.validate_screen_attempt_draft(self.root, draft_path)
        if _hard(draft_errors):
            raise AssertionError("Screen draft failed: " + _messages(draft_errors))
        output_path = self.root / self.screen_rel
        _write(output_path, result)
        state = _read(self.state_path)
        screen_task = state["tasks"][self.screen_key]
        screen_attempt = screen_task["attempts"][0]
        screen_task.update(selected_attempt=self.attempt_id, status="completed")
        screen_attempt.update(status="completed", result_sha256=_sha(output_path))
        state["running_tasks"] = []
        _write(self.state_path, state)
        return result

    def register_gap_screen_batches(self, *, gap: bool = True) -> dict[str, dict[str, Any]]:
        """Register both real Screen batches for a 130-result Search window."""
        if self.candidate_count != 130:
            raise AssertionError("the two-batch helper requires 130 returned candidates")
        self.select_search_and_register_screen()
        old_key = self.screen_key
        state = _read(self.state_path)
        state["tasks"].pop(old_key, None)
        keys = ["screen:round_001:1", "screen:round_001:2"]
        round_state = state["rounds"]["round_001"]
        round_state["screen_task_keys"] = keys
        round_state.pop("screen_task_key", None)
        self.screen_key = keys[0]
        screens: dict[str, dict[str, Any]] = {}
        for index, key in enumerate(keys, start=1):
            attempt_dir_rel = f"attempts/screen_round_001/batch_{index}/attempt_001"
            output_rel = f"{attempt_dir_rel}/result.json"
            candidate_rel = f"{attempt_dir_rel}/candidate_input.json"
            attempt = {
                "attempt_id": self.attempt_id,
                "status": "running",
                "attempt_dir": attempt_dir_rel,
                "output_file": output_rel,
                "input_files": [candidate_rel],
                "artifact_files": [],
                "epo_candidate_policy": POLICY,
                "runtime_task_id": f"runtime-screen-batch-{index}",
                "runtime_generation": 1,
            }
            state["tasks"][key] = {
                "agent": "screen",
                "round_id": "round_001",
                "selected_attempt": None,
                "status": "running",
                "attempts": [attempt],
            }
        _write(self.state_path, state)
        for index, key in enumerate(keys, start=1):
            state = _read(self.state_path)
            attempt = state["tasks"][key]["attempts"][0]
            output_rel = attempt["output_file"]
            state["running_tasks"] = [{
                "task_key": key,
                "agent": "screen",
                "attempt_id": self.attempt_id,
                "attempt_dir": attempt["attempt_dir"],
                "output_file": attempt["output_file"],
                "input_files": list(attempt["input_files"]),
                "runtime_task_id": attempt["runtime_task_id"],
                "runtime_generation": 1,
                "status": "running",
            }]
            _write(self.state_path, state)
            BATCH.prepare(self.root, key, self.attempt_id)
            candidate_input = _read(self.root / attempt["input_files"][0])
            candidate_ids = [item["candidate_key"] for item in candidate_input["candidates"]]
            search_path = self.root / self.search_rel
            result = EPO.FIXTURES.valid_screen_result()
            result.update({
                "retrieval_contract_version": 4,
                "task_id": "CN123A",
                "task_key": key,
                "attempt_id": self.attempt_id,
                "round_id": "round_001",
                "search_goal": "gap_search",
                "target_features": ["F1"],
                "input_search": {
                    "task_key": self.search_key,
                    "attempt_id": self.attempt_id,
                    "result_file": self.search_rel,
                    "sha256": _sha(search_path),
                },
                "candidate_rankings": candidate_input["candidate_rankings"],
                "is_valid_round": True,
                "has_actionable_candidates": True,
                "coverage_complete": not gap,
                "coverage_gap_exists": gap,
                "search_gap_exists": False,
                "re_search_needed": False,
                "novelty_stop_blocker": False,
                "coverage_observations": {
                    "machine_translation_track_attempted": True,
                    "machine_translation_track_accepted": True,
                    "native_expression_track_attempted": True,
                    "native_expression_track_accepted": False,
                    "functional_chain_track_attempted": False,
                    "functional_chain_track_accepted": False,
                    "claim_scope_recall_query_present": False,
                    "narrowing_terms_required_by_all_accepted_queries": [],
                    "covered_feature_ids": ["F1"],
                    "unsearched_essential_feature_ids": [],
                    "gap_features_for_search": [],
                    "ungrounded_covered_feature_ids": [],
                },
                "summary": "Coverage complete for this selected gap round.",
            })
            high = EPO.FIXTURES.screen_business([candidate_ids[0]])
            result.update(high)
            result["not_relevant"] = [{"doc_id": value} for value in candidate_ids[1:]]
            result["new_candidate_doc_ids"] = list(candidate_ids)
            if index == 1:
                result["need_fulltext"] = [{
                    "doc_id": candidate_ids[0],
                    "doc_type": "patent",
                    "source_round_id": "round_001",
                    "search_goal": "gap_search",
                    "d_result_file": output_rel,
                }]
            else:
                result["need_fulltext"] = []
            result["optional_fulltext"] = []
            result["unassessed"] = []
            draft_path = self.root / attempt["attempt_dir"] / "result.preflight.json"
            _write(draft_path, result)
            errors = VALIDATOR.validate_screen_attempt_draft(self.root, draft_path)
            if _hard(errors):
                raise AssertionError("Screen batch draft failed: " + _messages(errors))
            output_path = self.root / output_rel
            _write(output_path, result)
            state = _read(self.state_path)
            task = state["tasks"][key]
            task.update(selected_attempt=self.attempt_id, status="completed")
            task["attempts"][0].update(status="completed", result_sha256=_sha(output_path))
            state["running_tasks"] = []
            _write(self.state_path, state)
            screens[key] = result
        self.screen_rel = "attempts/screen_round_001/batch_1/attempt_001/result.json"
        self.screen_dir = self.root / self.screen_rel.rsplit("/", 1)[0]
        return screens

    def close_route(self, *, resolved: bool, contract6: bool = False) -> None:
        state = _read(self.state_path)
        route = state["gap_source_routes"]["gap_route_001"]
        if contract6:
            state["contract_version"] = 6
            state["web_search_loops"] = {
                "novelty_search": {"status": "not_needed"},
                "gap_search": {"status": "not_needed"},
            }
            state["web_search_rounds"] = {}
            route["source_progress"] = {
                "patent": "completed" if resolved else "running",
                "paper": "not_needed" if resolved else "not_started",
                "web": "not_needed",
            }
            route["remaining_feature_ids"] = [] if resolved else ["F1"]
        else:
            route["source_progress"] = {
                "patent": "completed" if resolved else "running",
                "paper": "not_needed" if resolved else "not_started",
            }
        route["status"] = "completed" if resolved else "running"
        route["completion_reason"] = "covered_by_preferred_source" if resolved else None
        state["coverage_gap_exists"] = not resolved
        state["search_gap_exists"] = not resolved
        state["search_work_pending"] = not resolved
        if resolved:
            state["rounds"]["round_001"].update(
                status="completed",
                business_round_completed=True,
                substantive_round_completed=True,
            )
        _write(self.state_path, state)

    def register_clean_later_round(self, *, continuation_error: str | None = None) -> dict[str, Any]:
        """Run a second same-route v4 Search and one clean Screen batch.

        The first round remains selected and immutable, including its
        unavailable provider position.  This helper creates a fresh,
        state-registered attempt and assembles its own raw EPO files so the
        later round is a genuine clean execution rather than a copied result.
        """
        if self.candidate_count != 1:
            raise AssertionError("the clean later-round helper uses its one-candidate fixture")
        state = _read(self.state_path)
        old_round = copy.deepcopy(state["rounds"]["round_001"])
        old_round.update(
            status="completed",
            business_round_completed=True,
            substantive_round_completed=True,
            search_task_key="search:round_002",
        )
        old_round.pop("screen_task_key", None)
        old_round["screen_task_keys"] = ["screen:round_002:1"]
        state["rounds"]["round_002"] = old_round

        search_key = "search:round_002"
        screen_key = "screen:round_002:1"
        search_dir_rel = "attempts/search_round_002/attempt_001"
        search_dir = self.root / search_dir_rel
        evidence_dir = search_dir / "evidence"
        evidence_dir.mkdir(parents=True, exist_ok=True)
        raw_path = evidence_dir / "epo_q1.json"
        raw = EPO.FIXTURES.write_epo_search_output(
            raw_path,
            ["EP789A1"],
            total_results=1,
            keywords='ta="data aggregation"',
            normalized_query='ta="data aggregation"',
            cutoff="20240201",
            max_results=160,
        )
        raw["request"].update({"max_results": 160, "start_position": 1})
        raw["provider_calls_used"] = 2 if continuation_error else 1
        raw["retrieved_through"] = 1
        if continuation_error:
            raw["total_results"] = 109
            raw["retrieved_through"] = 100
            raw["continuation_error"] = continuation_error
            raw["status"] = "partial"
        _write(raw_path, raw)
        raw_empty_path = evidence_dir / "epo_q2.json"
        EPO.FIXTURES.write_epo_search_output(
            raw_empty_path,
            [],
            total_results=0,
            keywords='ta="data summarization"',
            normalized_query='ta="data summarization"',
            cutoff="20240201",
            max_results=80,
        )
        search_rel = f"{search_dir_rel}/result.json"
        search_attempt = {
            "attempt_id": self.attempt_id,
            "status": "running",
            "attempt_dir": search_dir_rel,
            "output_file": search_rel,
            "input_files": [self.feature_rel],
            "artifact_files": [
                str(raw_path.relative_to(self.root)),
                str(raw_empty_path.relative_to(self.root)),
            ],
            "epo_candidate_policy": POLICY,
            "runtime_task_id": "runtime-search-002",
            "runtime_generation": 1,
        }
        state["tasks"][search_key] = {
            "agent": "search",
            "selected_attempt": None,
            "status": "running",
            "round_id": "round_002",
            "attempts": [search_attempt],
        }
        state["running_tasks"] = [{
            "task_key": search_key,
            "agent": "search",
            "attempt_id": self.attempt_id,
            "attempt_dir": search_dir_rel,
            "output_file": search_rel,
            "input_files": list(search_attempt["input_files"]),
            "runtime_task_id": search_attempt["runtime_task_id"],
            "runtime_generation": 1,
            "status": "running",
        }]
        semantic_path = self.root / "semantic-round-002.json"
        _write(semantic_path, {
            "gap_route_id": "gap_route_001",
            "target_feature_ids": ["F1"],
            "retrieval_target_feature_ids": ["F1"],
            "search_queries": {"epo": [{
                "purpose": "machine_translation_proximity",
                "basis_feature_ids": ["F1"],
                "term_groups": [{"terms": ["data aggregation"], "source": "F1.translation_variants_en"}],
                "mandatory_terms_not_in_feature": [],
                "cql": 'ta="data aggregation"',
            }, {
                "purpose": "native_expression_proximity",
                "basis_feature_ids": ["F1"],
                "term_groups": [{"terms": ["data summarization"], "source": "F1.synonyms_en"}],
                "mandatory_terms_not_in_feature": [],
                "cql": 'ta="data summarization"',
            }]},
        })
        _write(self.state_path, state)

        result = EPO.ASSEMBLER.assemble(
            self.root,
            search_dir,
            self.root / self.feature_rel,
            semantic_path,
            task_key=search_key,
            attempt_id=self.attempt_id,
        )
        preflight = search_dir / "result.preflight.json"
        _write(preflight, result)
        errors = VALIDATOR.validate_search_attempt_draft(self.root, preflight)
        if _hard(errors):
            raise AssertionError("later Search draft failed: " + _messages(errors))
        errors = VALIDATOR.publish_search_attempt_draft(self.root, preflight)
        if _hard(errors):
            raise AssertionError("later Search publish failed: " + _messages(errors))
        search_path = self.root / search_rel
        state = _read(self.state_path)
        search_task = state["tasks"][search_key]
        search_task.update(selected_attempt=self.attempt_id, status="completed")
        search_task["attempts"][0].update(status="completed", result_sha256=_sha(search_path))
        screen_dir_rel = "attempts/screen_round_002/batch_1/attempt_001"
        screen_rel = f"{screen_dir_rel}/result.json"
        screen_attempt = {
            "attempt_id": self.attempt_id,
            "status": "running",
            "attempt_dir": screen_dir_rel,
            "output_file": screen_rel,
            "input_files": [],
            "artifact_files": [],
            "epo_candidate_policy": POLICY,
            "runtime_task_id": "runtime-screen-002",
            "runtime_generation": 1,
        }
        state["tasks"][screen_key] = {
            "agent": "screen",
            "round_id": "round_002",
            "selected_attempt": None,
            "status": "running",
            "attempts": [screen_attempt],
        }
        state["running_tasks"] = [{
            "task_key": screen_key,
            "agent": "screen",
            "attempt_id": self.attempt_id,
            "attempt_dir": screen_dir_rel,
            "output_file": screen_rel,
            "input_files": [],
            "runtime_task_id": screen_attempt["runtime_task_id"],
            "runtime_generation": 1,
            "status": "running",
        }]
        _write(self.state_path, state)
        BATCH.prepare(self.root, screen_key, self.attempt_id)
        state = _read(self.state_path)
        screen_attempt = state["tasks"][screen_key]["attempts"][0]
        candidate_rel = str((self.root / screen_attempt["attempt_dir"] / "candidate_input.json").relative_to(self.root))
        screen_attempt["input_files"] = [candidate_rel]
        state["running_tasks"][0]["input_files"] = [candidate_rel]
        _write(self.state_path, state)
        candidate_input = _read(self.root / candidate_rel)
        clean = EPO.FIXTURES.valid_screen_result()
        clean.update({
            "retrieval_contract_version": 4,
            "task_id": "CN123A",
            "task_key": screen_key,
            "attempt_id": self.attempt_id,
            "round_id": "round_002",
            "search_goal": "gap_search",
            "target_features": ["F1"],
            "input_search": {
                "task_key": search_key,
                "attempt_id": self.attempt_id,
                "result_file": search_rel,
                "sha256": _sha(search_path),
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
                "machine_translation_track_accepted": True,
                "native_expression_track_attempted": True,
                "native_expression_track_accepted": False,
                "functional_chain_track_attempted": False,
                "functional_chain_track_accepted": False,
                "claim_scope_recall_query_present": False,
                "narrowing_terms_required_by_all_accepted_queries": [],
                "covered_feature_ids": ["F1"],
                "unsearched_essential_feature_ids": [],
                "gap_features_for_search": [],
                "ungrounded_covered_feature_ids": [],
            },
            "summary": "Coverage complete for this selected gap round.",
        })
        clean.update(EPO.FIXTURES.screen_business([item["candidate_key"] for item in candidate_input["candidates"]]))
        clean["unassessed"] = []
        clean["need_fulltext"] = []
        clean["optional_fulltext"] = []
        screen_path = self.root / screen_rel
        _write(screen_path.with_name("result.preflight.json"), clean)
        errors = VALIDATOR.validate_screen_attempt_draft(self.root, screen_path.with_name("result.preflight.json"))
        if _hard(errors):
            raise AssertionError("later Screen draft failed: " + _messages(errors))
        _write(screen_path, clean)
        state = _read(self.state_path)
        state["tasks"][screen_key].update(selected_attempt=self.attempt_id, status="completed")
        state["tasks"][screen_key]["attempts"][0].update(status="completed", result_sha256=_sha(screen_path))
        state["running_tasks"] = []
        state["current_patent_gap_round_id"] = "round_002"
        _write(self.state_path, state)
        return clean

    def publish_select_judge(self) -> dict[str, Any]:
        code, receipt = EPO.call_prepare(self.root, "judge", self.attempt_id, "--publish")
        if code != 0 or receipt.get("status") != "published":
            raise AssertionError(receipt)
        state = _read(self.state_path)
        task = state["tasks"]["judge"]
        output = self.root / task["attempts"][0]["output_file"]
        task.update(selected_attempt=self.attempt_id, status="completed")
        task["attempts"][0].update(status="completed", result_sha256=_sha(output))
        state["running_tasks"] = []
        _write(self.state_path, state)
        return _read(output)

    def make_selected_compare_missing(self) -> None:
        """Keep a valid selected Compare chain while removing its feature proof."""
        state = _read(self.state_path)
        compare_tasks = [
            task for task in state["tasks"].values()
            if isinstance(task, dict) and task.get("agent") == "compare" and task.get("selected_attempt")
        ]
        if len(compare_tasks) != 1:
            raise AssertionError("expected exactly one selected Compare")
        task = compare_tasks[0]
        attempt = next(item for item in task["attempts"] if item.get("attempt_id") == task["selected_attempt"])
        path = self.root / attempt["output_file"]
        result = _read(path)
        row = result["feature_matrix"][0]
        row.update(
            match_status="missing",
            disclosure_location="",
            evidence_type="none",
            evidence_quote="",
            reason="No disclosure in selected full text.",
        )
        result.update(
            matched_features=[],
            unmatched_features=["F1"],
            equivalent_features=[],
            partially_matched_features=[],
            novelty_destroyed=False,
        )
        result["claim_results"][0].update(
            matched_feature_ids=[],
            equivalent_feature_ids=[],
            partially_matched_feature_ids=[],
            unmatched_feature_ids=["F1"],
        )
        _write(path, result)
        attempt["result_sha256"] = _sha(path)
        _write(self.state_path, state)

    def register_judge(self, *, provisional: bool = False) -> tuple[dict[str, Any], Path]:
        """Register a Judge runtime and exercise its real init/publish path."""
        state = _read(self.state_path)
        compare_tasks = [
            (key, task)
            for key, task in state["tasks"].items()
            if isinstance(task, dict) and task.get("agent") == "compare" and task.get("selected_attempt")
        ]
        if len(compare_tasks) != 1:
            raise AssertionError(f"expected one selected Compare task, got {compare_tasks}")
        compare_key, compare_task = compare_tasks[0]
        compare_attempt = next(
            item for item in compare_task["attempts"]
            if item.get("attempt_id") == compare_task["selected_attempt"]
        )
        compare_rel = compare_attempt["output_file"]
        attempt_dir = "attempts/judge/attempt_001"
        output_rel = f"{attempt_dir}/result.json"
        input_files = ["task_info.json", self.feature_rel, compare_rel]
        attempt = {
            "attempt_id": self.attempt_id,
            "status": "running",
            "attempt_dir": attempt_dir,
            "output_file": output_rel,
            "input_files": input_files,
            "artifact_files": [],
            "runtime_task_id": "runtime-judge-001",
            "runtime_generation": 1,
        }
        state["tasks"]["judge"] = {
            "agent": "judge",
            "selected_attempt": None,
            "status": "running",
            "attempts": [attempt],
        }
        state["running_tasks"] = [{
            "task_key": "judge",
            "agent": "judge",
            "attempt_id": self.attempt_id,
            "attempt_dir": attempt_dir,
            "output_file": output_rel,
            "input_files": input_files,
            "runtime_task_id": attempt["runtime_task_id"],
            "runtime_generation": 1,
            "status": "running",
        }]
        _write(self.state_path, state)

        code, receipt = EPO.call_prepare(self.root, "judge", self.attempt_id, "--init")
        if code != 0:
            raise AssertionError(f"Judge init failed: {receipt}")
        task_info = _read(self.root / "task_info.json")
        feature_path = self.root / self.feature_rel
        compare_path = self.root / compare_rel
        compare = _read(compare_path)
        cutoff = task_info["prior_art_cutoff_date"]
        common_input = [
            {"path": path, "sha256": _sha(self.root / path)}
            for path in input_files
        ]
        evidence_input = [
            {"path": compare_rel, "sha256": _sha(compare_path)},
            {"path": compare["selected_fulltext_file"], "sha256": _sha(self.root / compare["selected_fulltext_file"])},
        ]
        result = {
            "task_id": task_info["publication_number"],
            "task_key": "judge",
            "attempt_id": self.attempt_id,
            "prior_art_cutoff_date": cutoff,
            "task_info_file": "task_info.json",
            "task_info_sha256": _sha(self.root / "task_info.json"),
            "claims_sha256": VALIDATOR.sha256_json(task_info["claims"]),
            "feature_result_file": self.feature_rel,
            "feature_result_sha256": _sha(feature_path),
            "compare_result_files": [compare_rel],
            "compare_result_sha256s": [_sha(compare_path)],
            "claims_allowable": None if provisional else False,
            "rejection_type": "none" if provisional else "novelty",
            "closest_prior_art_id": None if provisional else compare["doc_id"],
            "secondary_prior_art_ids": [],
            "missing_features": [] if not provisional else ["F1"],
            "novelty_conclusion": "A complete selected Compare record supports the novelty conclusion." if not provisional else "Coverage remains incomplete; no deterministic novelty conclusion is permitted.",
            "inventive_step_conclusion": "No separate inventive-step conclusion is required for this novelty fixture." if not provisional else "Coverage remains incomplete; inventive-step analysis is provisional.",
            "legal_conclusion_ready": not provisional,
            "conclusion_status": None if not provisional else "insufficient_coverage",
            "input_manifest": common_input,
            "evidence_manifest": evidence_input,
            "claim_results": [{
                "claim_number": 1,
                "claims_allowable": None if provisional else False,
                "rejection_type": "none" if provisional else "novelty",
                "missing_features": [] if not provisional else ["F1"],
                "compare_doc_ids": [] if provisional else [compare["doc_id"]],
            }],
            "common_knowledge_evidence": [],
        }
        if not provisional:
            result.pop("conclusion_status", None)
        draft_path = self.root / attempt_dir / "result.preflight.json"
        _write(draft_path, result)
        return result, draft_path


class CoverageGapLifecycleTest(unittest.TestCase):
    def setUp(self) -> None:
        self.workspaces: list[GapLifecycleWorkspace] = []

    def tearDown(self) -> None:
        for workspace in self.workspaces:
            workspace.close()

    def workspace(self, **kwargs: Any) -> GapLifecycleWorkspace:
        workspace = GapLifecycleWorkspace(**kwargs)
        self.workspaces.append(workspace)
        return workspace

    def _complete_to_compare(self, workspace: GapLifecycleWorkspace) -> tuple[dict[str, Any], dict[str, Any], Path, Path]:
        search = workspace.assemble_and_publish_search()
        self.assertTrue(search["accepted"], search)
        screen = workspace.register_gap_screen(gap=True)
        self.assertTrue(screen["coverage_gap_exists"])
        return workspace.register_fetch_and_compare()

    def _assert_effective_gap_remains(self, workspace: GapLifecycleWorkspace) -> list[str]:
        state = _read(workspace.state_path)
        errors: list[str] = []
        self.assertTrue(VALIDATOR._derive_effective_coverage_gap(workspace.root, state, errors), errors)
        self.assertTrue(any("contradict" in error for error in errors), errors)
        return errors

    def test_single_batch_gap_is_bound_through_real_search_screen_compare(self) -> None:
        workspace = self.workspace()
        search = workspace.assemble_and_publish_search()
        self.assertTrue(search["accepted"], search)
        self.assertEqual(search["query_diagnostics"]["unavailable_positions"][0]["positions"], [2])
        screen = workspace.register_gap_screen(gap=True)
        self.assertTrue(screen["coverage_gap_exists"])
        errors = VALIDATOR.validate_task_workspace(workspace.root)
        self.assertTrue(any("coverage_gap_exists=false" in error for error in errors), errors)

        fetch, compare_info, fetch_path, fulltext_path = workspace.register_fetch_and_compare()
        compare = workspace.initialize_publish_select_compare(fetch_path, fulltext_path, compare_info)
        self.assertEqual(compare["feature_matrix"][0]["match_status"], "full")

        # The historical selected Screen remains in the state.  A complete
        # selected Compare alone must not silently rewrite it, but it is valid
        # evidence for the later route-resolution transition.
        workspace.close_route(resolved=False)
        errors = VALIDATOR.validate_task_workspace(workspace.root)
        self.assertEqual(_hard(errors), [], errors)

    def test_judge_draft_and_publish_share_the_gap_gate(self) -> None:
        blocked = self.workspace()
        _fetch, compare_info, fetch_path, fulltext_path = self._complete_to_compare(blocked)
        blocked.initialize_publish_select_compare(fetch_path, fulltext_path, compare_info)
        blocked.close_route(resolved=False)
        _result, draft_path = blocked.register_judge(provisional=False)

        draft_errors = VALIDATOR.validate_judge_attempt_draft(blocked.root, draft_path)
        # This is the expected failing baseline until the parent-side gate is
        # unified: Judge must not accept a deterministic draft while the
        # selected Screen availability gap remains unresolved.
        self.assertTrue(
            any("incomplete coverage" in error or "coverage gap" in error for error in draft_errors),
            draft_errors,
        )

        code, receipt = EPO.call_prepare(blocked.root, "judge", blocked.attempt_id, "--publish")
        self.assertNotEqual(code, 0, receipt)
        self.assertEqual(receipt.get("status"), "repair_required", receipt)

        resolved = self.workspace()
        _fetch, compare_info, fetch_path, fulltext_path = self._complete_to_compare(resolved)
        resolved.initialize_publish_select_compare(fetch_path, fulltext_path, compare_info)
        resolved.register_clean_later_round()
        resolved.close_route(resolved=True, contract6=True)
        _result, draft_path = resolved.register_judge(provisional=False)
        resolved_errors = VALIDATOR.validate_judge_attempt_draft(resolved.root, draft_path)
        self.assertEqual(_hard(resolved_errors), [], resolved_errors)
        judge = resolved.publish_select_judge()
        self.assertEqual(judge["task_key"], "judge")
        self.assertEqual(_hard(VALIDATOR.validate_task_workspace(resolved.root)), [], VALIDATOR.validate_task_workspace(resolved.root))

    def test_unresolved_gap_allows_provisional_judge_but_not_deterministic_conclusion(self) -> None:
        workspace = self.workspace()
        _fetch, compare_info, fetch_path, fulltext_path = self._complete_to_compare(workspace)
        workspace.initialize_publish_select_compare(fetch_path, fulltext_path, compare_info)
        workspace.close_route(resolved=False, contract6=True)
        _result, draft_path = workspace.register_judge(provisional=True)
        draft_errors = VALIDATOR.validate_judge_attempt_draft(workspace.root, draft_path)
        self.assertEqual(_hard(draft_errors), [], draft_errors)
        judge = workspace.publish_select_judge()
        self.assertEqual(judge["conclusion_status"], "insufficient_coverage")
        self.assertIsNone(judge["claims_allowable"])
        self.assertFalse(judge["legal_conclusion_ready"])
        selected_errors = VALIDATOR.validate_task_workspace(workspace.root)
        self.assertTrue(
            any("judge started before gap route" in error for error in selected_errors),
            selected_errors,
        )

    def test_same_round_full_compare_can_close_provider_gap_without_later_round(self) -> None:
        workspace = self.workspace()
        _fetch, compare_info, fetch_path, fulltext_path = self._complete_to_compare(workspace)
        workspace.initialize_publish_select_compare(fetch_path, fulltext_path, compare_info)
        workspace.close_route(resolved=True, contract6=True)
        _result, draft_path = workspace.register_judge(provisional=False)
        self.assertEqual(_hard(VALIDATOR.validate_judge_attempt_draft(workspace.root, draft_path)), [], VALIDATOR.validate_judge_attempt_draft(workspace.root, draft_path))
        judge = workspace.publish_select_judge()
        self.assertEqual(judge["task_key"], "judge")
        self.assertEqual(_hard(VALIDATOR.validate_task_workspace(workspace.root)), [], VALIDATOR.validate_task_workspace(workspace.root))

    def test_compare_selection_states_remain_a_barrier(self) -> None:
        for mode in ("unselected", "running", "failed"):
            with self.subTest(mode=mode):
                workspace = self.workspace()
                _fetch, compare_info, fetch_path, fulltext_path = self._complete_to_compare(workspace)
                workspace.initialize_publish_select_compare(fetch_path, fulltext_path, compare_info)
                state = _read(workspace.state_path)
                compare_key = compare_info["task_key"]
                compare_task = state["tasks"][compare_key]
                if mode == "unselected":
                    compare_task["selected_attempt"] = None
                    compare_task["status"] = "running"
                else:
                    compare_task["attempts"][0]["status"] = mode
                    compare_task["status"] = mode
                _write(workspace.state_path, state)
                errors = VALIDATOR.validate_task_workspace(workspace.root)
                self._assert_effective_gap_remains(workspace)
                self.assertTrue(errors, mode)
                self.assertTrue(
                    any("Compare" in error or "compare" in error or "selected" in error for error in errors),
                    errors,
                )

    def test_boolean_only_screen_edit_cannot_hide_search_gap(self) -> None:
        workspace = self.workspace()
        workspace.assemble_and_publish_search()
        screen = workspace.register_gap_screen(gap=True)
        screen["coverage_gap_exists"] = False
        screen["coverage_complete"] = True
        screen_path = workspace.root / workspace.screen_rel
        _write(screen_path, screen)
        errors: list[str] = []
        state = _read(workspace.state_path)
        task = state["tasks"][workspace.screen_key]
        attempt = task["attempts"][0]
        VALIDATOR.validate_screen_v4_attempt(
            workspace.root,
            screen_path.parent,
            screen_path,
            workspace.screen_key,
            workspace.attempt_id,
            task,
            attempt,
            state,
            screen,
            errors,
        )
        self.assertTrue(_hard(errors), errors)
        self.assertTrue(any("coverage_gap_exists" in error or "unavailable" in error for error in errors), errors)
        self._assert_effective_gap_remains(workspace)

    def test_cross_batch_and_later_round_require_authoritative_resolution(self) -> None:
        # First exercise the real two-batch registration/materialization path;
        # this keeps the cross-batch contract in the same lifecycle test file.
        batch = BATCH_FIXTURES.V4BatchWorkspace(130)
        self.addCleanup(shutil.rmtree, batch.root, ignore_errors=True)
        screens = batch.materialize_and_validate_screens()
        batch_state = _read(batch.fixture.state_path)
        batch_state["current_patent_gap_round_id"] = "round_001"
        _write(batch.fixture.state_path, batch_state)
        keys = batch_state["rounds"]["round_001"]["screen_task_keys"]
        self.assertEqual(keys, ["screen:round_001:1", "screen:round_001:2"])
        self.assertEqual([len(screens[key]["candidate_rankings"]) for key in keys], [80, 50])
        self.assertEqual(
            _hard(VALIDATOR.validate_task_workspace(batch.root)),
            [],
            VALIDATOR.validate_task_workspace(batch.root),
        )

        # Then run the complete old-gap -> clean same-route round.  The old
        # unavailable Search/Screen result stays selected and byte-for-byte
        # unchanged; only the new real assembler/batch result can participate
        # in route resolution.
        workspace = self.workspace()
        _fetch, compare_info, fetch_path, fulltext_path = self._complete_to_compare(workspace)
        workspace.initialize_publish_select_compare(fetch_path, fulltext_path, compare_info)
        workspace.make_selected_compare_missing()
        workspace.register_clean_later_round()
        workspace.close_route(resolved=True, contract6=True)
        errors = VALIDATOR.validate_task_workspace(workspace.root)
        self.assertEqual(_hard(errors), [], errors)

    def test_130_candidate_placeholder_gap_closes_only_after_both_batches_and_compare(self) -> None:
        workspace = self.workspace(candidate_count=130)
        search = workspace.assemble_and_publish_search()
        self.assertTrue(search["accepted"], search)
        self.assertEqual(search["query_diagnostics"]["unavailable_positions"][0]["positions"], [131])
        screens = workspace.register_gap_screen_batches(gap=True)
        keys = ["screen:round_001:1", "screen:round_001:2"]
        self.assertEqual([len(screens[key]["candidate_rankings"]) for key in keys], [80, 50])
        self.assertTrue(all(screens[key]["coverage_gap_exists"] for key in keys))

        _fetch, compare_info, fetch_path, fulltext_path = workspace.register_fetch_and_compare()
        workspace.initialize_publish_select_compare(fetch_path, fulltext_path, compare_info)
        workspace.close_route(resolved=True, contract6=True)
        errors: list[str] = []
        state = _read(workspace.state_path)
        self.assertFalse(VALIDATOR._derive_effective_coverage_gap(workspace.root, state, errors), errors)
        self.assertEqual(_hard(VALIDATOR.validate_task_workspace(workspace.root)), [], VALIDATOR.validate_task_workspace(workspace.root))

    def test_uncompleted_later_screen_sibling_cannot_resolve_the_gap(self) -> None:
        workspace = self.workspace()
        _fetch, compare_info, fetch_path, fulltext_path = self._complete_to_compare(workspace)
        workspace.initialize_publish_select_compare(fetch_path, fulltext_path, compare_info)
        workspace.make_selected_compare_missing()
        workspace.register_clean_later_round()
        state = _read(workspace.state_path)
        round_state = state["rounds"]["round_002"]
        round_state["screen_task_keys"].append("screen:round_002:2")
        attempt = {
            "attempt_id": "attempt_001",
            "status": "running",
            "attempt_dir": "attempts/screen_round_002/batch_2/attempt_001",
            "output_file": "attempts/screen_round_002/batch_2/attempt_001/result.json",
            "input_files": [],
            "artifact_files": [],
            "epo_candidate_policy": POLICY,
            "runtime_task_id": "runtime-screen-002b",
            "runtime_generation": 1,
        }
        state["tasks"]["screen:round_002:2"] = {
            "agent": "screen",
            "round_id": "round_002",
            "selected_attempt": None,
            "status": "running",
            "attempts": [attempt],
        }
        (workspace.root / attempt["attempt_dir"]).mkdir(parents=True, exist_ok=True)
        state["running_tasks"] = [{
            "task_key": "screen:round_002:2",
            "agent": "screen",
            "attempt_id": "attempt_001",
            "attempt_dir": attempt["attempt_dir"],
            "output_file": attempt["output_file"],
            "input_files": [],
            "runtime_task_id": attempt["runtime_task_id"],
            "runtime_generation": 1,
            "status": "running",
        }]
        _write(workspace.state_path, state)
        workspace.close_route(resolved=True, contract6=True)
        errors = VALIDATOR.validate_task_workspace(workspace.root)
        self._assert_effective_gap_remains(workspace)
        self.assertTrue(errors, errors)
        self.assertTrue(any("screen" in error.lower() or "sibling" in error.lower() for error in errors), errors)

    def test_required_fetch_or_compare_must_remain_selected_for_resolution(self) -> None:
        for missing in ("fetch", "compare"):
            with self.subTest(missing=missing):
                workspace = self.workspace()
                _fetch, compare_info, fetch_path, fulltext_path = self._complete_to_compare(workspace)
                workspace.initialize_publish_select_compare(fetch_path, fulltext_path, compare_info)
                workspace.register_clean_later_round()
                state = _read(workspace.state_path)
                compare_key = compare_info["task_key"]
                if missing == "compare":
                    state["tasks"][compare_key]["selected_attempt"] = None
                    state["tasks"][compare_key]["status"] = "running"
                else:
                    fetch_key = state["tasks"][compare_key]["source_fetch_task_key"]
                    state["tasks"][fetch_key]["selected_attempt"] = None
                    state["tasks"][fetch_key]["status"] = "running"
                _write(workspace.state_path, state)
                workspace.close_route(resolved=True, contract6=True)
                errors = VALIDATOR.validate_task_workspace(workspace.root)
                self._assert_effective_gap_remains(workspace)
                self.assertTrue(errors, missing)
                self.assertTrue(
                    any(missing in error.lower() or "selected" in error.lower() or "full-text" in error.lower() for error in errors),
                    errors,
                )

    def test_unrelated_clean_query_basis_does_not_resolve_old_provider_gap(self) -> None:
        workspace = self.workspace()
        _fetch, compare_info, fetch_path, fulltext_path = self._complete_to_compare(workspace)
        workspace.initialize_publish_select_compare(fetch_path, fulltext_path, compare_info)
        workspace.make_selected_compare_missing()
        workspace.register_clean_later_round()
        state = _read(workspace.state_path)
        search_task = state["tasks"]["search:round_002"]
        search_path = workspace.root / search_task["attempts"][0]["output_file"]
        search = _read(search_path)
        search["search_queries"]["epo"][0]["basis_feature_ids"] = ["F2"]
        _write(search_path, search)
        search_task["attempts"][0]["result_sha256"] = _sha(search_path)
        screen_task = state["tasks"]["screen:round_002:1"]
        screen_path = workspace.root / screen_task["attempts"][0]["output_file"]
        screen = _read(screen_path)
        screen["input_search"]["sha256"] = _sha(search_path)
        _write(screen_path, screen)
        screen_task["attempts"][0]["result_sha256"] = _sha(screen_path)
        _write(workspace.state_path, state)
        workspace.close_route(resolved=True, contract6=True)
        errors = VALIDATOR.validate_task_workspace(workspace.root)
        self._assert_effective_gap_remains(workspace)
        self.assertTrue(errors, errors)
        self.assertTrue(any("basis" in error.lower() or "feature" in error.lower() or "gap" in error.lower() for error in errors), errors)

    def test_later_partial_continuation_failure_cannot_resolve_provider_gap(self) -> None:
        workspace = self.workspace()
        _fetch, compare_info, fetch_path, fulltext_path = self._complete_to_compare(workspace)
        workspace.initialize_publish_select_compare(fetch_path, fulltext_path, compare_info)
        # Remove the old full-text witness so the result below tests the later
        # Search path rather than independently reusing the first Compare.
        workspace.make_selected_compare_missing()
        later = workspace.register_clean_later_round(continuation_error="second provider range failed")
        self.assertEqual(later["coverage_gap_exists"], False)
        later_search = _read(workspace.root / "attempts/search_round_002/attempt_001/result.json")
        self.assertEqual(later_search["status"], "partial")
        self.assertEqual(later_search["outcome"], "accepted")
        self.assertEqual(later_search["provider_calls_used"], 3)
        self.assertEqual(later_search["search_queries"]["epo"][0]["provider_calls_used"], 2)
        self.assertEqual(
            later_search["search_queries"]["epo"][0]["continuation_error"],
            "second provider range failed",
        )
        workspace.close_route(resolved=True, contract6=True)
        errors = VALIDATOR.validate_task_workspace(workspace.root)
        self._assert_effective_gap_remains(workspace)
        self.assertTrue(errors, errors)
        self.assertTrue(any("continuation" in error.lower() or "gap" in error.lower() for error in errors), errors)


if __name__ == "__main__":
    unittest.main()
