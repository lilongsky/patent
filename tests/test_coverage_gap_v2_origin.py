"""Lifecycle tests for a modern v2 Search availability gap used as route origin.

The origin Search/Screen pair is a selected novelty v2 artifact without a
``gap_route_id``.  A later v4 gap route names that selected Screen explicitly
through ``source_files``; the route's current v4 evidence and selected
Fetch/Compare chain must then close the affected query basis before Judge can
publish a deterministic conclusion.
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import unittest
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    if spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    spec.loader.exec_module(module)
    return module


LIFECYCLE = _load(
    "coverage_gap_v2_origin_lifecycle",
    ROOT / "tests/test_coverage_gap_lifecycle.py",
)
FIXTURES = _load(
    "coverage_gap_v2_origin_fixtures",
    ROOT / "tests/test_validate_workflow_contract.py",
)
VALIDATOR = LIFECYCLE.VALIDATOR
BATCH = LIFECYCLE.BATCH
POLICY = VALIDATOR.EPO_CANDIDATE_POLICY_SCREEN_BATCHES


def _read(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise AssertionError(f"expected object: {path}")
    return value


def _write(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _hard(errors: list[str]) -> list[str]:
    return VALIDATOR._hard_validation_errors(errors)


class V2OriginWorkspace(LIFECYCLE.GapLifecycleWorkspace):
    """Base v4 workspace extended with a selected modern v2 origin round."""

    v2_search_key = "search:round_002"
    v2_screen_key = "screen:round_002:1"
    v2_search_rel = "attempts/search_round_002/attempt_001/result.json"
    v2_screen_rel = "attempts/screen_round_002/batch_1/attempt_001/result.json"
    v2_search_dir_rel = "attempts/search_round_002/attempt_001"
    v2_screen_dir_rel = "attempts/screen_round_002/batch_1/attempt_001"
    v2_candidate_rel = v2_screen_dir_rel + "/candidate_input.json"
    # Reuse the same publication in the later v4 Fetch/Compare chain.  This
    # exercises the real publication-ID reuse path rather than relying on a
    # shared feature ID to connect the two rounds.
    v2_doc_id = "EP456A1"

    def __init__(self) -> None:
        # The v4 round is the clean closing witness; only the selected v2
        # origin carries the unavailable provider position.
        super().__init__(unavailable=False)
        self._register_v2_origin()

    def _register_v2_origin(self) -> None:
        state = _read(self.state_path)
        base_running_tasks = copy.deepcopy(state.get("running_tasks", []))
        cutoff = state["prior_art_cutoff_date"]
        # The v2 origin is a novelty round and deliberately carries no
        # gap_route_id.  The route below is introduced only as a later
        # source-backed transition.
        state["rounds"]["round_002"] = {
            "retrieval_contract_version": 2,
            "search_goal": "novelty_search",
            "source": "patent",
            "status": "completed",
            "search_task_key": self.v2_search_key,
            "screen_task_keys": [self.v2_screen_key],
            "epo_candidate_policy": POLICY,
        }
        state["search_gap_source_files"] = [self.v2_screen_rel]
        route = state["gap_source_routes"]["gap_route_001"]
        route["source_files"] = [self.v2_screen_rel]
        route["source_progress"] = {"patent": "running", "paper": "not_started"}
        route["status"] = "running"
        route["completion_reason"] = None
        state["coverage_gap_exists"] = True
        state["search_gap_exists"] = True
        state["search_work_pending"] = True

        evidence_dir = self.root / self.v2_search_dir_rel / "evidence"
        query_specs = [
            ("machine_translation_proximity", "data aggregation", "F1.translation_variants_en", 'ta="data aggregation"', [self.v2_doc_id], 2, 160, [2]),
            # The three modern tracks all returned the same accepted
            # publication.  The first track still has one unavailable
            # provider slot; the other two are complete and use distinct CQL
            # fields so their query identities remain independent.
            ("native_expression_proximity", "data aggregation", "F1.synonyms_en", 'ti="data aggregation"', [self.v2_doc_id], 1, 80, None),
            ("functional_chain", "data aggregation", "F1.feature_native_en", 'ab="data aggregation"', [self.v2_doc_id], 1, 80, None),
        ]
        queries: list[dict[str, Any]] = []
        evidence_files: list[str] = []
        for index, (purpose, term, source, cql, ids, total, max_results, unavailable) in enumerate(query_specs, start=1):
            evidence_path = evidence_dir / f"epo_q{index}.json"
            raw = FIXTURES.write_epo_search_output(
                evidence_path,
                ids,
                total_results=total,
                keywords=cql,
                normalized_query=cql,
                cutoff=cutoff,
                max_results=max_results,
                unavailable_positions=unavailable,
            )
            if unavailable:
                raw["provider_calls_used"] = 1
                raw["retrieved_through"] = 2
                _write(evidence_path, raw)
            relative = str(evidence_path.relative_to(self.root))
            evidence_files.append(relative)
            query = {
                "purpose": purpose,
                "expression_source": {
                    "machine_translation_proximity": "translation_variants_en",
                    "native_expression_proximity": "feature_native_en+synonyms_en",
                    "functional_chain": "atomic_features",
                }[purpose],
                "basis_feature_ids": ["F1"],
                "term_groups": [{"terms": [term], "source": source}],
                "mandatory_terms_not_in_feature": [],
                "cql": cql,
                "query_id": raw["query_id"],
                "original_keywords": cql,
                "cutoff": cutoff,
                "max_results": max_results,
                "total_results": total,
                "evidence_file": relative,
                "returned_results": len(ids),
                "truncated": False,
                "accepted": bool(ids),
                "outcome": "accepted" if ids else "zero_results",
                "status": "partial" if unavailable else "completed",
                "provider_calls_used": 1,
                "retrieved_through": 2 if unavailable else len(ids),
                "start_position": 1,
            }
            if unavailable:
                query["unavailable_positions"] = unavailable
            queries.append(query)

        search = FIXTURES.valid_search_result()
        search.update({
            "retrieval_contract_version": 2,
            "task_key": self.v2_search_key,
            "attempt_id": self.attempt_id,
            "round_id": "round_002",
            "search_goal": "novelty_search",
            "prior_art_cutoff_date": cutoff,
            "api_calls": {"epo_search": 3},
            "epo_candidate_policy": POLICY,
            "orderedPN": [self.v2_doc_id],
            "search_queries": {"epo": queries},
            "query_diagnostics": {
                "truncated_query_ids": [],
                "truncated": False,
                "unavailable_positions": [{"query_id": queries[0]["query_id"], "positions": [2]}],
            },
        })
        search["input_feature"] = {
            "task_key": "feature:round_001",
            "attempt_id": self.attempt_id,
            "result_file": self.feature_rel,
            "sha256": _sha(self.root / self.feature_rel),
        }
        search_path = self.root / self.v2_search_rel
        _write(search_path, search)

        search_attempt = {
            "attempt_id": self.attempt_id,
            "status": "completed",
            "attempt_dir": self.v2_search_dir_rel,
            "output_file": self.v2_search_rel,
            "input_files": [self.feature_rel],
            "artifact_files": evidence_files,
            "epo_candidate_policy": POLICY,
        }
        state["tasks"][self.v2_search_key] = {
            "agent": "search",
            "round_id": "round_002",
            "selected_attempt": self.attempt_id,
            "status": "completed",
            "attempts": [search_attempt],
        }

        screen_attempt = {
            "attempt_id": self.attempt_id,
            "status": "running",
            "attempt_dir": self.v2_screen_dir_rel,
            "output_file": self.v2_screen_rel,
            "input_files": [self.v2_search_rel],
            "artifact_files": [],
            "epo_candidate_policy": POLICY,
        }
        state["tasks"][self.v2_screen_key] = {
            "agent": "screen",
            "round_id": "round_002",
            "selected_attempt": None,
            "status": "running",
            "attempts": [screen_attempt],
        }
        state["running_tasks"] = base_running_tasks
        _write(self.state_path, state)

        BATCH.prepare(self.root, self.v2_screen_key, self.attempt_id)
        candidate_input = _read(self.root / self.v2_candidate_rel)
        screen_attempt["input_files"] = [self.v2_candidate_rel]
        state = _read(self.state_path)
        state["tasks"][self.v2_screen_key]["attempts"][0]["input_files"] = list(screen_attempt["input_files"])
        state["running_tasks"] = [{
            "task_key": self.v2_screen_key,
            "agent": "screen",
            "attempt_id": self.attempt_id,
            "attempt_dir": self.v2_screen_dir_rel,
            "output_file": self.v2_screen_rel,
            "input_files": list(screen_attempt["input_files"]),
            "status": "running",
        }]
        _write(self.state_path, state)
        result = FIXTURES.valid_screen_result()
        result.update({
            "retrieval_contract_version": 2,
            "task_id": "CN123A",
            "task_key": self.v2_screen_key,
            "attempt_id": self.attempt_id,
            "round_id": "round_002",
            "search_goal": "novelty_search",
            "epo_candidate_policy": POLICY,
            "input_search": {
                "task_key": self.v2_search_key,
                "attempt_id": self.attempt_id,
                "result_file": self.v2_search_rel,
                "sha256": _sha(search_path),
            },
            "candidate_rankings": candidate_input["candidate_rankings"],
            "high_relevance": [{
                "doc_id": self.v2_doc_id,
                "doc_type": "patent",
                "title": f"Title {self.v2_doc_id}",
                "relevance_score": 0.85,
                "matched_features": ["F1"],
                "unmatched_features": [],
                "technical_field_match": True,
                "reason": "The candidate is retained for the selected novelty round.",
            }],
            "low_relevance": [],
            "not_relevant": [],
            "duplicate_doc_ids": [],
            "unassessed": [],
            "excluded_results": [],
            "new_candidate_doc_ids": [self.v2_doc_id],
            "need_fulltext": [{
                "doc_id": self.v2_doc_id,
                "doc_type": "patent",
                "source_round_id": "round_002",
                "search_goal": "novelty_search",
                "d_result_file": self.v2_screen_rel,
            }],
            "optional_fulltext": [],
            "coverage_gap_exists": True,
            "coverage_complete": False,
            "search_gap_exists": False,
            "re_search_needed": False,
            "novelty_stop_blocker": False,
            "summary": "One provider position was unavailable and remains a coverage gap.",
        })
        draft_path = self.root / self.v2_screen_dir_rel / "result.preflight.json"
        _write(draft_path, result)
        errors = VALIDATOR.validate_screen_attempt_draft(self.root, draft_path)
        if _hard(errors):
            raise AssertionError("v2 origin Screen draft failed: " + "\n".join(errors))
        output_path = self.root / self.v2_screen_rel
        _write(output_path, result)
        state["tasks"][self.v2_screen_key].update(selected_attempt=self.attempt_id, status="completed")
        state["tasks"][self.v2_screen_key]["attempts"][0].update(status="completed", result_sha256=_sha(output_path))
        state["running_tasks"] = base_running_tasks
        _write(self.state_path, state)

    def close(self) -> None:
        super().close()


class CoverageGapV2OriginTest(unittest.TestCase):
    def setUp(self) -> None:
        self.workspaces: list[V2OriginWorkspace] = []

    def tearDown(self) -> None:
        for workspace in self.workspaces:
            workspace.close()

    def workspace(self) -> V2OriginWorkspace:
        workspace = V2OriginWorkspace()
        self.workspaces.append(workspace)
        return workspace

    def _build_v4_closing_chain(self, workspace: V2OriginWorkspace) -> None:
        search = workspace.assemble_and_publish_search()
        self.assertTrue(search["accepted"], search)
        workspace.register_gap_screen(gap=False)
        fetch, compare_info, fetch_path, fulltext_path = workspace.register_fetch_and_compare()
        workspace.initialize_publish_select_compare(fetch_path, fulltext_path, compare_info)

    def _bind_selected_fetch_compare_to_v2_origin(self, workspace: V2OriginWorkspace) -> str:
        """Rebind the selected full-text chain to the selected v2 Screen.

        The coordinator commonly routes through a selected Compare result.  A
        Compare result must retain its original Screen pointer, while the
        selected Fetch attempt and its registered input must carry the same
        pointer.  This helper edits only the freshly-created local fixture and
        refreshes the attempt hashes before the route transition is tested.
        """
        state = _read(workspace.state_path)
        compare_items = [
            (key, task)
            for key, task in state["tasks"].items()
            if isinstance(task, dict)
            and task.get("agent") == "compare"
            and isinstance(task.get("selected_attempt"), str)
        ]
        self.assertEqual(len(compare_items), 1, compare_items)
        compare_key, compare_task = compare_items[0]
        compare_attempt = next(
            item
            for item in compare_task["attempts"]
            if item.get("attempt_id") == compare_task["selected_attempt"]
        )
        compare_rel = compare_attempt["output_file"]
        fetch_key = compare_task["source_fetch_task_key"]
        fetch_task = state["tasks"][fetch_key]
        fetch_attempt = next(
            item
            for item in fetch_task["attempts"]
            if item.get("attempt_id") == fetch_task["selected_attempt"]
        )
        fetch_rel = fetch_attempt["output_file"]
        fetch_path = workspace.root / fetch_rel
        fetch = _read(fetch_path)
        fetch.update({
            "source_round_id": "round_002",
            "search_goal": "novelty_search",
            "d_result_file": workspace.v2_screen_rel,
        })
        _write(fetch_path, fetch)
        fetch_attempt["input_files"] = [workspace.v2_screen_rel]

        compare_path = workspace.root / compare_rel
        compare = _read(compare_path)
        compare.update({
            "source_round_id": "round_002",
            "search_goal": "novelty_search",
            "d_result_file": workspace.v2_screen_rel,
        })
        _write(compare_path, compare)
        fulltext_rel = fetch["file_path"]
        compare_attempt["input_files"] = [
            "task_info.json",
            workspace.feature_rel,
            workspace.v2_screen_rel,
            fetch_rel,
            fulltext_rel,
        ]
        compare_attempt["result_sha256"] = _sha(compare_path)
        state["tasks"][compare_key]["attempts"] = [compare_attempt]
        state["tasks"][fetch_key]["attempts"] = [fetch_attempt]
        _write(workspace.state_path, state)

        # Check the exact selected Fetch/Compare provenance before using it as
        # route evidence.  This prevents the test from passing on an invalid
        # hand-edited chain.
        chain_errors: list[str] = []
        chain = VALIDATOR.validate_selected_compare_chain(
            workspace.root,
            state,
            _read(workspace.root / "task_info.json"),
            chain_errors,
        )
        self.assertIsNotNone(chain, chain_errors)
        self.assertEqual(_hard(chain_errors), [], chain_errors)
        return compare_rel

    def _assert_origin_gap_remains(self, workspace: V2OriginWorkspace) -> list[str]:
        state = _read(workspace.state_path)
        errors: list[str] = []
        self.assertTrue(
            VALIDATOR._derive_effective_coverage_gap(workspace.root, state, errors),
            errors,
        )
        self.assertTrue(any("contradict" in error for error in errors), errors)
        return errors

    def test_compare_source_pointer_can_close_v2_origin_and_publish_judge(self) -> None:
        workspace = self.workspace()
        origin_bytes = {
            relative: (workspace.root / relative).read_bytes()
            for relative in (workspace.v2_search_rel, workspace.v2_screen_rel)
        }
        self._build_v4_closing_chain(workspace)
        compare_rel = self._bind_selected_fetch_compare_to_v2_origin(workspace)
        state = _read(workspace.state_path)
        route = state["gap_source_routes"]["gap_route_001"]
        route["source_files"] = [compare_rel]
        state["search_gap_source_files"] = [compare_rel]
        _write(workspace.state_path, state)

        workspace.close_route(resolved=True, contract6=True)
        errors: list[str] = []
        state = _read(workspace.state_path)
        self.assertFalse(VALIDATOR._derive_effective_coverage_gap(workspace.root, state, errors), errors)
        self.assertEqual(_hard(VALIDATOR.validate_task_workspace(workspace.root)), [], VALIDATOR.validate_task_workspace(workspace.root))
        _result, draft_path = workspace.register_judge(provisional=False)
        draft_errors = VALIDATOR.validate_judge_attempt_draft(workspace.root, draft_path)
        self.assertEqual(_hard(draft_errors), [], draft_errors)
        workspace.publish_select_judge()
        self.assertEqual(_hard(VALIDATOR.validate_task_workspace(workspace.root)), [], VALIDATOR.validate_task_workspace(workspace.root))
        for relative, expected in origin_bytes.items():
            self.assertEqual((workspace.root / relative).read_bytes(), expected, relative)

    def test_clean_search_can_close_v2_origin_when_compare_is_missing(self) -> None:
        workspace = self.workspace()
        self._build_v4_closing_chain(workspace)
        # The selected v4 Compare remains a valid, selected record but carries
        # no full/equivalent proof.  Only the clean current Search basis may
        # close the affected v2 query in this fixture.
        workspace.make_selected_compare_missing()
        workspace.close_route(resolved=True, contract6=True)
        errors: list[str] = []
        state = _read(workspace.state_path)
        self.assertFalse(VALIDATOR._derive_effective_coverage_gap(workspace.root, state, errors), errors)
        self.assertEqual(_hard(VALIDATOR.validate_task_workspace(workspace.root)), [], VALIDATOR.validate_task_workspace(workspace.root))

    def test_v2_origin_without_feature_input_binding_cannot_close(self) -> None:
        workspace = self.workspace()
        self._build_v4_closing_chain(workspace)
        state = _read(workspace.state_path)
        v2_attempt = state["tasks"][workspace.v2_search_key]["attempts"][0]
        v2_attempt["input_files"] = []
        _write(workspace.state_path, state)
        workspace.close_route(resolved=True, contract6=True)
        self._assert_origin_gap_remains(workspace)

    def test_v2_origin_baseline_is_registered_and_selected(self) -> None:
        workspace = self.workspace()
        state = _read(workspace.state_path)
        self.assertNotIn("gap_route_id", state["rounds"]["round_002"])
        self.assertEqual(state["tasks"][workspace.v2_search_key]["selected_attempt"], workspace.attempt_id)
        self.assertEqual(state["tasks"][workspace.v2_screen_key]["selected_attempt"], workspace.attempt_id)
        search = _read(workspace.root / workspace.v2_search_rel)
        screen = _read(workspace.root / workspace.v2_screen_rel)
        self.assertEqual(search["retrieval_contract_version"], 2)
        self.assertEqual(screen["retrieval_contract_version"], 2)
        self.assertEqual(search["query_diagnostics"]["unavailable_positions"][0]["positions"], [2])
        self.assertEqual(state["gap_source_routes"]["gap_route_001"]["source_files"], [workspace.v2_screen_rel])
        self.assertEqual(
            _hard(VALIDATOR.validate_task_workspace(workspace.root)),
            [],
            VALIDATOR.validate_task_workspace(workspace.root),
        )

    def test_v2_origin_can_be_closed_by_source_bound_v4_chain_and_judge(self) -> None:
        workspace = self.workspace()
        origin_bytes = {
            relative: (workspace.root / relative).read_bytes()
            for relative in (workspace.v2_search_rel, workspace.v2_screen_rel)
        }
        self._build_v4_closing_chain(workspace)
        workspace.close_route(resolved=True, contract6=True)
        _result, draft_path = workspace.register_judge(provisional=False)
        draft_errors = VALIDATOR.validate_judge_attempt_draft(workspace.root, draft_path)
        self.assertEqual(_hard(draft_errors), [], draft_errors)
        judge = workspace.publish_select_judge()
        self.assertEqual(judge["task_key"], "judge")
        self.assertEqual(
            _hard(VALIDATOR.validate_task_workspace(workspace.root)),
            [],
            VALIDATOR.validate_task_workspace(workspace.root),
        )
        for relative, expected in origin_bytes.items():
            self.assertEqual((workspace.root / relative).read_bytes(), expected, relative)

    def test_unresolved_route_keeps_v2_origin_gap_sticky(self) -> None:
        workspace = self.workspace()
        self._build_v4_closing_chain(workspace)
        workspace.close_route(resolved=False, contract6=True)
        state = _read(workspace.state_path)
        errors: list[str] = []
        self.assertTrue(VALIDATOR._derive_effective_coverage_gap(workspace.root, state, errors), errors)
        self.assertEqual(errors, [])

    def test_unrelated_route_source_pointer_cannot_close_v2_origin(self) -> None:
        workspace = self.workspace()
        self._build_v4_closing_chain(workspace)
        state = _read(workspace.state_path)
        route = state["gap_source_routes"]["gap_route_001"]
        route["source_files"] = [workspace.screen_rel]
        state["search_gap_source_files"] = [workspace.screen_rel]
        _write(workspace.state_path, state)
        workspace.close_route(resolved=True, contract6=True)
        self._assert_origin_gap_remains(workspace)

    def test_route_target_must_cover_v2_unavailable_query_basis(self) -> None:
        workspace = self.workspace()
        self._build_v4_closing_chain(workspace)
        state = _read(workspace.state_path)
        state["gap_source_routes"]["gap_route_001"]["target_feature_ids"] = ["F2"]
        _write(workspace.state_path, state)
        workspace.close_route(resolved=True, contract6=True)
        self._assert_origin_gap_remains(workspace)

    def test_unselected_v2_screen_sibling_blocks_origin_resolution(self) -> None:
        workspace = self.workspace()
        self._build_v4_closing_chain(workspace)
        workspace.close_route(resolved=True, contract6=True)
        state = _read(workspace.state_path)
        sibling_key = "screen:round_002:2"
        sibling_dir_rel = "attempts/screen_round_002/batch_2/attempt_001"
        sibling_rel = sibling_dir_rel + "/result.json"
        state["rounds"]["round_002"]["screen_task_keys"].append(sibling_key)
        state["tasks"][sibling_key] = {
            "agent": "screen",
            "round_id": "round_002",
            "selected_attempt": None,
            "status": "running",
            "attempts": [{
                "attempt_id": workspace.attempt_id,
                "status": "running",
                "attempt_dir": sibling_dir_rel,
                "output_file": sibling_rel,
                "input_files": [],
                "artifact_files": [],
                "epo_candidate_policy": POLICY,
            }],
        }
        state["running_tasks"] = [{
            "task_key": sibling_key,
            "agent": "screen",
            "attempt_id": workspace.attempt_id,
            "attempt_dir": sibling_dir_rel,
            "output_file": sibling_rel,
            "input_files": [],
            "status": "running",
        }]
        _write(workspace.state_path, state)
        self._assert_origin_gap_remains(workspace)

    def test_required_v2_fulltext_queue_blocks_origin_resolution(self) -> None:
        workspace = self.workspace()
        self._build_v4_closing_chain(workspace)
        screen_path = workspace.root / workspace.v2_screen_rel
        screen = _read(screen_path)
        # The same-publication Compare in the closing chain is intentionally
        # allowed to satisfy the EP456A1 queue.  Use a second provider
        # publication here to isolate the required-queue gate itself; it is a
        # pending queue entry, so no selected Screen candidate is claimed for
        # it in this negative resolver test.
        screen["need_fulltext"] = [{
            "doc_id": "EP999A1",
            "doc_type": "patent",
            "source_round_id": "round_002",
            "search_goal": "novelty_search",
            "d_result_file": workspace.v2_screen_rel,
        }]
        _write(screen_path, screen)
        state = _read(workspace.state_path)
        state["tasks"][workspace.v2_screen_key]["attempts"][0]["result_sha256"] = _sha(screen_path)
        _write(workspace.state_path, state)
        workspace.close_route(resolved=True, contract6=True)
        self._assert_origin_gap_remains(workspace)

if __name__ == "__main__":
    unittest.main()
