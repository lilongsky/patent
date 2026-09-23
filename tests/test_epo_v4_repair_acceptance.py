"""Acceptance coverage for the EPO Search v4 gap-round contract.

The test workspace uses the real Search v4 assembler, Search draft publisher,
root-agent preflight lifecycle, and downstream validators.  Only the EPO raw
SearchOutput files and the semantic query handoff are synthetic provider
inputs; all result bindings and state transitions are exercised at the
workflow boundary.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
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
    "epo_v4_repair_acceptance_fixtures",
    ROOT / "tests/test_validate_workflow_contract.py",
)
VALIDATOR = load_module(
    "epo_v4_repair_acceptance_validator",
    ROOT / "scripts/validate_workflow_contract.py",
)
ASSEMBLER = load_module(
    "epo_v4_repair_acceptance_assembler",
    ROOT / "scripts/assemble_search_v4_draft.py",
)
PREPARE = load_module(
    "epo_v4_repair_acceptance_prepare",
    ROOT / "scripts/prepare_agent_result.py",
)
FETCH = load_module(
    "epo_v4_repair_acceptance_fetch",
    ROOT / ".agents/skills/fetch-document/scripts/validate_fetch_result.py",
)
BATCH = load_module(
    "epo_v4_repair_acceptance_screen_batch",
    ROOT / "scripts/prepare_screen_batch.py",
)


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_json(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise AssertionError(f"expected JSON object: {path}")
    return value


def run_script(script: Path, *args: str) -> tuple[int, str, str]:
    completed = subprocess.run(
        [sys.executable, str(script), *args],
        cwd=ROOT,
        text=True,
        capture_output=True,
    )
    return completed.returncode, completed.stdout, completed.stderr


def call_prepare(root: Path, task_key: str, attempt_id: str, mode: str) -> tuple[int, dict]:
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = PREPARE.main([
            "--task", str(root), "--task-key", task_key,
            "--attempt-id", attempt_id, mode,
        ])
    return code, json.loads(output.getvalue())


class EPOV4Workspace:
    """Build one registered Search v4 attempt and its downstream stages."""

    def __init__(self, *, raw_specs: list[dict[str, Any]] | None = None):
        self.temp = tempfile.TemporaryDirectory(prefix="epo-v4-acceptance-", dir="/private/tmp")
        self.root = Path(self.temp.name)
        FIXTURES.canonical_v3_fixture(
            self.root,
            zh_total=0,
            en_total=0,
            search_selected=None,
        )
        self.state_path = self.root / "workflow_state.json"
        self.feature_rel = "attempts/feature_round_001/attempt_001/result.json"
        self.search_rel = "attempts/search_round_001/attempt_001/result.json"
        self.search_dir = self.root / "attempts/search_round_001/attempt_001"
        self.screen_rel = "attempts/screen_round_001/attempt_001/result.json"
        self.screen_dir = self.root / "attempts/screen_round_001/attempt_001"
        self.search_key = "search:round_001"
        self.screen_key = "screen:round_001"
        self.attempt_id = "attempt_001"
        self._configure_search_attempt()
        self._write_epo_inputs(raw_specs or self.default_raw_specs())

    @staticmethod
    def default_raw_specs() -> list[dict[str, Any]]:
        return [
            {
                "purpose": "machine_translation_proximity",
                "term": "data aggregation",
                "source": "F1.translation_variants_en",
                "cql": 'ta="data aggregation"',
                "ids": ["EP456A1"],
            },
            {
                "purpose": "native_expression_proximity",
                "term": "data summarization",
                "source": "F1.synonyms_en",
                "cql": 'ta="data summarization"',
                "ids": [],
                "total": 0,
            },
        ]

    def _configure_search_attempt(self) -> None:
        state = read_json(self.state_path)
        round_state = state["rounds"]["round_001"]
        round_state.update({
            "retrieval_contract_version": 4,
            "source": "patent",
            "search_goal": "gap_search",
            "status": "running",
            "business_round_completed": False,
            "substantive_round_completed": False,
        })
        search_task = state["tasks"][self.search_key]
        search_task.update({"selected_attempt": None, "status": "running"})
        search_attempt = search_task["attempts"][0]
        # Search itself is not a catalog-templated root agent, but its exact
        # running marker is still an authoritative assembler precondition.
        search_attempt.update({
            "status": "running",
            "input_files": [self.feature_rel],
            "artifact_files": [],
            "runtime_task_id": "runtime-search-001",
            "runtime_generation": 1,
        })
        state["running_tasks"] = [{
            "task_key": self.search_key,
            "agent": "search",
            "attempt_id": self.attempt_id,
            "attempt_dir": search_attempt["attempt_dir"],
            "output_file": search_attempt["output_file"],
            "input_files": list(search_attempt["input_files"]),
            "runtime_task_id": search_attempt["runtime_task_id"],
            "runtime_generation": search_attempt["runtime_generation"],
            "status": "running",
        }]
        # The old fixture contains a v3 result at this path.  Formal Search
        # publication is required to create the official result for the v4
        # attempt, so remove that legacy output before assembly.
        (self.root / self.search_rel).unlink(missing_ok=True)
        for path in (self.search_dir / "evidence").glob("*.json"):
            path.unlink()
        write_json(self.state_path, state)

    def _write_epo_inputs(self, specs: list[dict[str, Any]]) -> None:
        evidence_dir = self.search_dir / "evidence"
        semantic_queries = []
        evidence_files = []
        for index, spec in enumerate(specs, start=1):
            path = evidence_dir / f"epo_q{index}.json"
            FIXTURES.write_epo_search_output(
                path,
                spec.get("ids", []),
                total_results=spec.get("total", len(spec.get("ids", []))),
                keywords=spec["cql"],
                normalized_query=spec["cql"],
                cutoff="20240201",
                max_results=80,
            )
            if spec.get("failure_class"):
                raw = read_json(path)
                raw.update({
                    "status": "failed",
                    "failure_class": spec["failure_class"],
                    "error": spec.get("error", "EPO provider failure"),
                })
                write_json(path, raw)
            if spec.get("blank_ids"):
                raw = read_json(path)
                for item in raw["results"]:
                    if item["id"] in spec["blank_ids"]:
                        item["abstract"] = ""
                write_json(path, raw)
            evidence_files.append(str(path.relative_to(self.root)))
            semantic_queries.append({
                "purpose": spec["purpose"],
                "basis_feature_ids": ["F1"],
                "term_groups": [{"terms": [spec["term"]], "source": spec["source"]}],
                "mandatory_terms_not_in_feature": [],
                "cql": spec["cql"],
            })
        search_attempt = read_json(self.state_path)["tasks"][self.search_key]["attempts"][0]
        search_attempt["artifact_files"] = evidence_files
        state = read_json(self.state_path)
        state["tasks"][self.search_key]["attempts"][0] = search_attempt
        write_json(self.state_path, state)
        self.semantic_path = self.root / "semantic.json"
        write_json(self.semantic_path, {
            "gap_route_id": "gap_route_001",
            "target_feature_ids": ["F1"],
            "retrieval_target_feature_ids": ["F1"],
            "search_queries": {"epo": semantic_queries},
        })

    def assemble_and_publish_search(self) -> dict:
        preflight = self.search_dir / "result.preflight.json"
        code, stdout, stderr = run_script(
            ROOT / "scripts/assemble_search_v4_draft.py",
            "--task", str(self.root),
            "--attempt-dir", str(self.search_dir),
            "--feature", str(self.root / self.feature_rel),
            "--semantic", str(self.semantic_path),
            "--task-key", self.search_key,
            "--attempt-id", self.attempt_id,
            "--output", str(preflight),
        )
        if code != 0:
            raise AssertionError(f"Search assembly failed:\n{stdout}\n{stderr}")
        code, stdout, stderr = run_script(
            ROOT / "scripts/validate_workflow_contract.py",
            "--task", str(self.root),
            "--search-attempt-draft", str(preflight),
        )
        if code != 0:
            raise AssertionError(f"Search draft validation failed:\n{stdout}\n{stderr}")
        code, stdout, stderr = run_script(
            ROOT / "scripts/validate_workflow_contract.py",
            "--task", str(self.root),
            "--publish-search-attempt-draft", str(preflight),
        )
        if code != 0:
            raise AssertionError(f"Search draft publication failed:\n{stdout}\n{stderr}")
        return read_json(self.search_dir / "result.json")

    def select_search_and_register_screen(self) -> None:
        state = read_json(self.state_path)
        search_task = state["tasks"][self.search_key]
        search_task["selected_attempt"] = self.attempt_id
        search_task["status"] = "completed"
        search_attempt = search_task["attempts"][0]
        search_attempt["status"] = "completed"
        search_attempt["result_sha256"] = sha(self.root / self.search_rel)
        round_state = state["rounds"]["round_001"]
        round_state["screen_task_key"] = self.screen_key
        state["current_patent_gap_round_id"] = "round_001"
        screen_attempt = {
            "attempt_id": self.attempt_id,
            "status": "running",
            "attempt_dir": self.screen_rel.rsplit("/", 1)[0],
            "output_file": self.screen_rel,
            "input_files": ["task_info.json", self.feature_rel, self.search_rel],
            "artifact_files": [],
            "runtime_task_id": "runtime-screen-001",
            "runtime_generation": 1,
        }
        state["tasks"][self.screen_key] = {
            "agent": "screen",
            "selected_attempt": None,
            "status": "running",
            "attempts": [screen_attempt],
        }
        state["running_tasks"] = [{
            "task_key": self.screen_key,
            "agent": "screen",
            "attempt_id": self.attempt_id,
            "attempt_dir": screen_attempt["attempt_dir"],
            "output_file": screen_attempt["output_file"],
            "input_files": list(screen_attempt["input_files"]),
            "runtime_task_id": screen_attempt["runtime_task_id"],
            "runtime_generation": screen_attempt["runtime_generation"],
            "status": "running",
        }]
        write_json(self.state_path, state)

    def build_screen_draft(self, *, missing_abstract: bool = False, target_feature_signal: str | None = None) -> dict:
        search = read_json(self.root / self.search_rel)
        query = search["search_queries"]["epo"][0]
        accepted_purposes = {
            item["purpose"]
            for item in search["search_queries"]["epo"]
            if item.get("accepted") is True
        }
        ids = [item["id"] for item in read_json(self.root / query["evidence_file"])["results"]]
        rankings = [{
            "provider": "epo",
            "query_id": query["query_id"],
            "candidate_key": candidate_id,
            "rank": index,
            "evidence_file": query["evidence_file"],
        } for index, candidate_id in enumerate(ids, start=1)]
        complete_ids = [candidate_id for candidate_id in ids if candidate_id != "EP123A1"]
        screen = FIXTURES.valid_screen_result()
        screen.update({
            "retrieval_contract_version": 4,
            "task_id": "CN123A",
            "task_key": self.screen_key,
            "attempt_id": self.attempt_id,
            "round_id": "round_001",
            "search_goal": "gap_search",
            "target_features": ["F1"],
            "input_search": {
                "task_key": self.search_key,
                "attempt_id": self.attempt_id,
                "result_file": self.search_rel,
                "sha256": sha(self.root / self.search_rel),
            },
            "candidate_rankings": rankings,
            "is_valid_round": bool(complete_ids),
            "has_actionable_candidates": bool(complete_ids),
            "coverage_complete": not missing_abstract,
            "coverage_gap_exists": False,
            "search_gap_exists": False,
            "re_search_needed": False,
            "novelty_stop_blocker": False,
            "coverage_observations": {
                "machine_translation_track_attempted": True,
                "machine_translation_track_accepted": True,
                "native_expression_track_attempted": True,
                "native_expression_track_accepted": "native_expression_proximity" in accepted_purposes,
                "functional_chain_track_attempted": False,
                "functional_chain_track_accepted": False,
                "claim_scope_recall_query_present": False,
                "narrowing_terms_required_by_all_accepted_queries": [],
                "covered_feature_ids": ["F1"] if complete_ids else [],
                "unsearched_essential_feature_ids": [],
                "gap_features_for_search": [],
                "ungrounded_covered_feature_ids": [],
            },
        })
        screen.update(FIXTURES.screen_business(complete_ids))
        screen["unassessed"] = []
        screen["need_fulltext"] = [{
            "doc_id": candidate_id,
            "doc_type": "patent",
            "source_round_id": "round_001",
            "search_goal": "gap_search",
            "d_result_file": self.screen_rel,
        } for candidate_id in complete_ids]
        screen["optional_fulltext"] = []
        if missing_abstract:
            screen["unassessed"] = [{"doc_id": "EP123A1", "reason": "abstract_unavailable"}]
        if target_feature_signal is not None:
            if len(screen["high_relevance"]) < 2:
                raise AssertionError("textual target_feature_signal regression needs a retained high candidate")
            low = screen["high_relevance"].pop()
            low["relevance_score"] = 0.6
            low["target_feature_signal"] = target_feature_signal
            low["reason"] = "Proxy signal warrants full-text review."
            screen["low_relevance"].append(low)
        screen["summary"] = "No further search direction is required for this selected gap round."
        return screen

    def initialize_publish_select_screen(self, *, missing_abstract: bool = False, target_feature_signal: str | None = None) -> dict:
        code, receipt = call_prepare(self.root, self.screen_key, self.attempt_id, "--init")
        if code != 0 or receipt.get("status") != "initialized":
            raise AssertionError(receipt)
        draft_path = self.screen_dir / "result.preflight.json"
        write_json(draft_path, self.build_screen_draft(
            missing_abstract=missing_abstract,
            target_feature_signal=target_feature_signal,
        ))
        code, receipt = call_prepare(self.root, self.screen_key, self.attempt_id, "--publish")
        if code != 0 or receipt.get("status") != "published":
            raise AssertionError(receipt)
        state = read_json(self.state_path)
        screen_task = state["tasks"][self.screen_key]
        screen_task["selected_attempt"] = self.attempt_id
        screen_task["status"] = "completed"
        screen_task["attempts"][0]["status"] = "completed"
        screen_task["attempts"][0]["result_sha256"] = sha(self.root / self.screen_rel)
        state["running_tasks"] = []
        write_json(self.state_path, state)
        return read_json(self.root / self.screen_rel)

    def register_fetch_and_compare(self) -> tuple[dict, dict, Path, Path]:
        state = read_json(self.state_path)
        screen = read_json(self.root / self.screen_rel)
        doc_id = screen["high_relevance"][0]["doc_id"]
        fetch_key = f"fetch_{doc_id}"
        fetch_rel = f"attempts/{fetch_key}/attempt_001/result.json"
        fetch_dir = self.root / fetch_rel.rsplit("/", 1)[0]
        fulltext_rel = f"{fetch_rel.rsplit('/', 1)[0]}/fulltext.md"
        fulltext_path = self.root / fulltext_rel
        fulltext_path.parent.mkdir(parents=True, exist_ok=True)
        fulltext_path.write_text("The document discloses 数据聚合 in its abstract.\n", encoding="utf-8")
        fetch_result = FETCH.template_for_mode(
            "comparative_docs", FETCH.load_contract(),
            input_origin="screen_selected", task_id="CN123A",
        )
        fetch_result.update({
            "task_key": fetch_key,
            "attempt_id": self.attempt_id,
            "status": "success",
            "method": "google_patents_html",
            "file_path": fulltext_rel,
            "char_count": len(fulltext_path.read_text(encoding="utf-8")),
            "error_code": None,
            "error": None,
            "input_origin": "screen_selected",
            "batch_id": "batch_001",
            "doc_id": doc_id,
            "source_round_id": "round_001",
            "search_goal": "gap_search",
            "d_result_file": self.screen_rel,
            "publication_date": "20200101",
            "filing_date": "20190101",
            "priority_dates": ["20190101"],
            "has_formula": False,
            "formula_count": 0,
            "attempts": [{
                "source": "google_patents",
                "status": "success",
                "identity_match": True,
                "complete": True,
                "source_url": f"https://patents.google.com/patent/{doc_id}/en",
            }],
        })
        fetch_path = self.root / fetch_rel
        write_json(fetch_path, fetch_result)
        fetch_attempt = {
            "attempt_id": self.attempt_id,
            "status": "completed",
            "input_origin": "screen_selected",
            "attempt_dir": str(fetch_dir.relative_to(self.root)),
            "output_file": fetch_rel,
            "input_files": [self.screen_rel],
            "artifact_files": [fulltext_rel],
        }
        state["tasks"][fetch_key] = {
            "agent": "fetch",
            "selected_attempt": self.attempt_id,
            "status": "completed",
            "attempts": [fetch_attempt],
        }
        fetch_errors: list[str] = []
        VALIDATOR.validate_fetch_attempt(
            self.root, fetch_dir, fetch_path, fetch_key, self.attempt_id,
            fetch_attempt, fetch_result, fetch_errors,
        )
        if fetch_errors:
            raise AssertionError("Fetch validation failed: " + "; ".join(fetch_errors))

        compare_key = f"compare_{doc_id}"
        compare_rel = f"attempts/{compare_key}/attempt_001/result.json"
        compare_dir = self.root / compare_rel.rsplit("/", 1)[0]
        compare_attempt = {
            "attempt_id": self.attempt_id,
            "status": "running",
            "attempt_dir": str(compare_dir.relative_to(self.root)),
            "output_file": compare_rel,
            "input_files": [
                "task_info.json", self.feature_rel, self.screen_rel,
                fetch_rel, fulltext_rel,
            ],
            "artifact_files": [],
            "runtime_task_id": "runtime-compare-001",
            "runtime_generation": 1,
            "source_fetch_task_key": fetch_key,
        }
        state["tasks"][compare_key] = {
            "agent": "compare",
            "selected_attempt": None,
            "status": "running",
            "source_fetch_task_key": fetch_key,
            "attempts": [compare_attempt],
        }
        state["running_tasks"] = [{
            "task_key": compare_key,
            "agent": "compare",
            "attempt_id": self.attempt_id,
            "attempt_dir": compare_attempt["attempt_dir"],
            "output_file": compare_rel,
            "input_files": list(compare_attempt["input_files"]),
            "runtime_task_id": compare_attempt["runtime_task_id"],
            "runtime_generation": compare_attempt["runtime_generation"],
            "status": "running",
        }]
        write_json(self.state_path, state)
        return fetch_result, {"task_key": compare_key, "attempt": compare_attempt}, fetch_path, fulltext_path

    def build_compare_draft(self, compare_key: str, compare_attempt: dict, fetch_path: Path, fulltext_path: Path) -> dict:
        task_info = read_json(self.root / "task_info.json")
        feature_path = self.root / self.feature_rel
        fulltext_rel = str(fulltext_path.relative_to(self.root))
        compare_rel = compare_attempt["output_file"]
        row = {
            "feature_id": "F1",
            "feature_text": "数据聚合",
            "match_status": "full",
            "disclosure_location": "abstract",
            "evidence_type": "direct_quote",
            "evidence_quote": "数据聚合",
            "reason": "The selected document expressly discloses the feature.",
        }
        return {
            "task_id": task_info["publication_number"],
            "task_key": compare_key,
            "attempt_id": self.attempt_id,
            "task_info_file": "task_info.json",
            "task_info_sha256": sha(self.root / "task_info.json"),
            "claims_sha256": VALIDATOR.sha256_json(task_info["claims"]),
            "feature_result_file": self.feature_rel,
            "feature_result_sha256": sha(feature_path),
            "doc_id": "EP456A1",
            "a_result_file": compare_rel,
            "source_round_id": "round_001",
            "search_goal": "gap_search",
            "d_result_file": self.screen_rel,
            "h_result_file": None,
            "doc_type": "patent",
            "external_doc_id": None,
            "selected_fulltext_file": fulltext_rel,
            "selected_fulltext_sha256": sha(fulltext_path),
            "feature_found": True,
            "confidence": 0.95,
            "quote_from_text": "数据聚合",
            "reasoning": "The selected full text contains an exact feature quote.",
            "matched_features": ["F1"],
            "unmatched_features": [],
            "equivalent_features": [],
            "partially_matched_features": [],
            "feature_matrix": [row],
            "claim_results": [{
                "claim_number": 1,
                "necessary_feature_ids": ["F1"],
                "matched_feature_ids": ["F1"],
                "equivalent_feature_ids": [],
                "partially_matched_feature_ids": [],
                "unmatched_feature_ids": [],
            }],
            "d1_candidate_strength": "high",
            "distinguishing_features_if_d1": [],
            "novelty_destroyed": True,
            "inventive_step_concern": False,
            "inventive_step_reason": "No separate inventive-step combination is needed for this fixture.",
        }

    def initialize_publish_select_compare(self, fetch_path: Path, fulltext_path: Path, compare_info: dict) -> dict:
        compare_key = compare_info["task_key"]
        compare_attempt = compare_info["attempt"]
        code, receipt = call_prepare(self.root, compare_key, self.attempt_id, "--init")
        if code != 0 or receipt.get("status") != "initialized":
            raise AssertionError(receipt)
        compare_dir = self.root / compare_attempt["attempt_dir"]
        write_json(
            compare_dir / "result.preflight.json",
            self.build_compare_draft(compare_key, compare_attempt, fetch_path, fulltext_path),
        )
        code, receipt = call_prepare(self.root, compare_key, self.attempt_id, "--publish")
        if code != 0 or receipt.get("status") != "published":
            raise AssertionError(receipt)
        state = read_json(self.state_path)
        task = state["tasks"][compare_key]
        task["selected_attempt"] = self.attempt_id
        task["status"] = "completed"
        task["attempts"][0]["status"] = "completed"
        task["attempts"][0]["result_sha256"] = sha(self.root / compare_attempt["output_file"])
        state["running_tasks"] = []
        write_json(self.state_path, state)
        errors: list[str] = []
        chain = VALIDATOR.validate_selected_compare_chain(
            self.root, state, read_json(self.root / "task_info.json"), errors,
        )
        if errors or chain is None:
            raise AssertionError("selected Compare chain failed: " + "; ".join(errors))
        return read_json(self.root / compare_attempt["output_file"])

    def close(self) -> None:
        self.temp.cleanup()


class EPOV4RepairAcceptanceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.workspaces: list[EPOV4Workspace] = []

    def tearDown(self) -> None:
        for workspace in self.workspaces:
            workspace.close()

    def workspace(self, **kwargs: Any) -> EPOV4Workspace:
        workspace = EPOV4Workspace(**kwargs)
        self.workspaces.append(workspace)
        return workspace

    def test_search_screen_fetch_compare_selected_chain_uses_real_lifecycle(self):
        workspace = self.workspace()
        search = workspace.assemble_and_publish_search()
        self.assertTrue(search["accepted"])
        self.assertEqual(search["provider_calls_used"], 2)
        workspace.select_search_and_register_screen()
        screen = workspace.initialize_publish_select_screen()
        self.assertEqual(screen["retrieval_contract_version"], 4)
        self.assertEqual(screen["candidate_rankings"][0]["provider"], "epo")
        fetch_result, compare_info, fetch_path, fulltext_path = workspace.register_fetch_and_compare()
        self.assertEqual(fetch_result["method"], "google_patents_html")
        compare = workspace.initialize_publish_select_compare(fetch_path, fulltext_path, compare_info)
        self.assertEqual(compare["feature_matrix"][0]["match_status"], "full")
        self.assertEqual(VALIDATOR.validate_task_workspace(workspace.root), [])

    def test_modern_overlapping_expression_tracks_pass_assembler_publish_and_screen(self):
        workspace = self.workspace(raw_specs=[
            {
                "purpose": "machine_translation_proximity",
                "term": "data aggregation",
                "source": "F1.translation_variants_en",
                "cql": 'ta="data aggregation"',
                "ids": ["EP456A1"],
            },
            {
                "purpose": "native_expression_proximity",
                "term": "data aggregation",
                "source": "F1.synonyms_en",
                "cql": "ta=data AND ta=aggregation",
                "ids": ["EP456A1"],
            },
        ])
        state = read_json(workspace.state_path)
        state["rounds"]["round_001"]["epo_candidate_policy"] = "bounded_window_v1"
        state["tasks"][workspace.search_key]["attempts"][0]["epo_candidate_policy"] = "bounded_window_v1"
        write_json(workspace.state_path, state)

        search = workspace.assemble_and_publish_search()
        self.assertEqual(search["epo_candidate_policy"], "bounded_window_v1")
        state = read_json(workspace.state_path)
        search_task = state["tasks"][workspace.search_key]
        search_attempt = search_task["attempts"][0]
        errors = []
        VALIDATOR.validate_search_v4_attempt(
            workspace.root,
            workspace.search_dir,
            workspace.search_dir / "result.json",
            workspace.search_key,
            workspace.attempt_id,
            search_task,
            search_attempt,
            state,
            search,
            errors,
        )
        self.assertTrue(any("identical core terms" in error for error in errors), errors)
        self.assertEqual(VALIDATOR._hard_validation_errors(errors), [], errors)

        workspace.select_search_and_register_screen()
        screen = workspace.initialize_publish_select_screen()
        self.assertEqual(screen["retrieval_contract_version"], 4)
        self.assertEqual(VALIDATOR.validate_task_workspace(workspace.root), [])

    def test_screen_cache_accepts_screen_batch_search_advisories(self):
        workspace = self.workspace(raw_specs=[{
            "purpose": "machine_translation_proximity",
            "term": "data aggregation",
            "source": "F1.translation_variants_en",
            "cql": 'ta="data aggregation"',
            "ids": ["EP456A1"],
        }])
        state = read_json(workspace.state_path)
        state["rounds"]["round_001"].update({
            "epo_candidate_policy": VALIDATOR.EPO_CANDIDATE_POLICY_SCREEN_BATCHES,
            "screen_task_keys": [workspace.screen_key],
        })
        state["tasks"][workspace.search_key]["attempts"][0]["epo_candidate_policy"] = VALIDATOR.EPO_CANDIDATE_POLICY_SCREEN_BATCHES
        write_json(workspace.state_path, state)

        workspace.assemble_and_publish_search()
        workspace.select_search_and_register_screen()
        state = read_json(workspace.state_path)
        screen_attempt = state["tasks"][workspace.screen_key]["attempts"][0]
        candidate_relative = str((workspace.screen_dir / "candidate_input.json").relative_to(workspace.root))
        screen_attempt["input_files"].append(candidate_relative)
        state["rounds"]["round_001"]["screen_task_keys"] = [workspace.screen_key]
        state["running_tasks"][0]["input_files"] = list(screen_attempt["input_files"])
        write_json(workspace.state_path, state)
        BATCH.prepare(workspace.root, workspace.screen_key, workspace.attempt_id)

        screen = workspace.build_screen_draft()
        screen["coverage_observations"]["native_expression_track_attempted"] = False
        screen["need_fulltext"] = []
        screen["optional_fulltext"] = []
        draft_path = workspace.screen_dir / "result.preflight.json"
        write_json(draft_path, screen)

        errors: list[str] = []
        cache: dict[tuple[str, str, bool], object] = {}
        state = read_json(workspace.state_path)
        screen_task = state["tasks"][workspace.screen_key]
        VALIDATOR.validate_screen_v4_attempt(
            workspace.root,
            workspace.screen_dir,
            draft_path,
            workspace.screen_key,
            workspace.attempt_id,
            screen_task,
            screen_task["attempts"][0],
            state,
            screen,
            errors,
            cache,
        )
        self.assertEqual(VALIDATOR._hard_validation_errors(errors), [], errors)
        self.assertTrue(any("producer label advisory:" in error for error in errors), errors)
        self.assertIsNotNone(cache.get((workspace.search_key, workspace.attempt_id, True)))

    def test_v4_invalid_purpose_reports_observed_and_allowed_values(self):
        workspace = self.workspace()
        search = workspace.assemble_and_publish_search()
        search["search_queries"]["epo"][0]["purpose"] = "target_feature_proximity"
        state = read_json(workspace.state_path)
        search_task = state["tasks"][workspace.search_key]
        errors: list[str] = []
        VALIDATOR.validate_search_v4_attempt(
            workspace.root,
            workspace.search_dir,
            workspace.search_dir / "result.json",
            workspace.search_key,
            workspace.attempt_id,
            search_task,
            search_task["attempts"][0],
            state,
            search,
            errors,
        )
        invalid = next(error for error in errors if "query purpose is invalid" in error)
        self.assertIn("observed='target_feature_proximity'", invalid)
        self.assertIn("allowed=", invalid)
        for purpose in VALIDATOR.V4_QUERY_PURPOSES:
            self.assertIn(purpose, invalid)

    def test_v4_screen_publishes_textual_target_feature_signal(self):
        workspace = self.workspace(raw_specs=[{
            "purpose": "machine_translation_proximity",
            "term": "data aggregation",
            "source": "F1.translation_variants_en",
            "cql": 'ta="data aggregation"',
            "ids": ["EP456A1", "EP789A1"],
        }, {
            "purpose": "native_expression_proximity",
            "term": "data summarization",
            "source": "F1.synonyms_en",
            "cql": 'ta="data summarization"',
            "ids": [],
            "total": 0,
        }])
        workspace.assemble_and_publish_search()
        workspace.select_search_and_register_screen()
        screen = workspace.initialize_publish_select_screen(
            target_feature_signal="proxy signal may imply target feature; full text needed",
        )
        self.assertEqual(screen["retrieval_contract_version"], 4)
        self.assertEqual(screen["low_relevance"][0]["target_feature_signal"], "proxy signal may imply target feature; full text needed")
        self.assertEqual(VALIDATOR.validate_task_workspace(workspace.root), [])

    def test_search_outcome_flags_and_counters_are_derived_from_raw_evidence(self):
        cases = (
            ([{
                "purpose": "machine_translation_proximity", "term": "data aggregation",
                "source": "F1.translation_variants_en", "cql": 'ta="data aggregation"',
                "ids": [], "total": 0,
            }, {
                "purpose": "native_expression_proximity", "term": "data summarization",
                "source": "F1.synonyms_en", "cql": 'ta="data summarization"',
                "ids": [], "total": 0,
            }], "zero_results"),
            ([{
                "purpose": "machine_translation_proximity", "term": "data aggregation",
                "source": "F1.translation_variants_en", "cql": 'ta="data aggregation"',
                "ids": ["EP456A1"], "total": 81,
            }, {
                "purpose": "native_expression_proximity", "term": "data summarization",
                "source": "F1.synonyms_en", "cql": 'ta="data summarization"',
                "ids": [], "total": 0,
            }], "over_limit"),
            ([{
                "purpose": "machine_translation_proximity", "term": "data aggregation",
                "source": "F1.translation_variants_en", "cql": 'ta="data aggregation"',
                "ids": [], "total": 0, "failure_class": "service_failure",
            }, {
                "purpose": "native_expression_proximity", "term": "data summarization",
                "source": "F1.synonyms_en", "cql": 'ta="data summarization"',
                "ids": [], "total": 0,
            }], "service_failure"),
        )
        for specs, outcome in cases:
            with self.subTest(outcome=outcome):
                workspace = self.workspace(raw_specs=specs)
                result = workspace.assemble_and_publish_search()
                self.assertFalse(result["accepted"])
                self.assertEqual(result["outcome"], outcome)
                self.assertFalse(result["business_round_completed"])
                self.assertFalse(result["substantive_round_completed"])
                self.assertEqual(result["provider_calls_used"], len(specs))

        workspace = self.workspace()
        result = workspace.assemble_and_publish_search()
        preflight = workspace.search_dir / "result.preflight.json"
        forged = read_json(workspace.search_dir / "result.json")
        forged["provider_calls_used"] = 99
        write_json(preflight, forged)
        errors = VALIDATOR.validate_search_attempt_draft(workspace.root, preflight)
        self.assertTrue(any("provider_calls_used" in error for error in errors), errors)
        self.assertEqual(result["provider_calls_used"], 2)

    def test_bounded_window_accepts_large_total_and_records_truncation(self):
        workspace = self.workspace(raw_specs=[{
            "purpose": "machine_translation_proximity",
            "term": "data aggregation",
            "source": "F1.translation_variants_en",
            "cql": 'ta="data aggregation"',
            "ids": ["EP456A1"],
            "total": 109,
        }, {
            "purpose": "native_expression_proximity",
            "term": "data summarization",
            "source": "F1.synonyms_en",
            "cql": 'ta="data summarization"',
            "ids": [],
            "total": 0,
        }])
        state = read_json(workspace.state_path)
        state["rounds"]["round_001"]["epo_candidate_policy"] = "bounded_window_v1"
        state["tasks"][workspace.search_key]["attempts"][0]["epo_candidate_policy"] = "bounded_window_v1"
        write_json(workspace.state_path, state)
        result = workspace.assemble_and_publish_search()
        query = result["search_queries"]["epo"][0]
        self.assertEqual(result["epo_candidate_policy"], "bounded_window_v1")
        self.assertTrue(query["accepted"])
        self.assertEqual(query["returned_results"], 1)
        self.assertTrue(query["truncated"])
        self.assertEqual(result["query_diagnostics"]["truncated_query_ids"], [query["query_id"]])
        self.assertTrue(result["query_diagnostics"]["truncated"])

    def test_bounded_window_rejects_tampered_returned_results_or_truncated(self):
        for field in ("returned_results", "truncated"):
            with self.subTest(field=field):
                workspace = self.workspace(raw_specs=[{
                    "purpose": "machine_translation_proximity",
                    "term": "data aggregation",
                    "source": "F1.translation_variants_en",
                    "cql": 'ta="data aggregation"',
                    "ids": ["EP456A1"],
                    "total": 109,
                }, {
                    "purpose": "native_expression_proximity",
                    "term": "data summarization",
                    "source": "F1.synonyms_en",
                    "cql": 'ta="data summarization"',
                    "ids": [],
                    "total": 0,
                }])
                state = read_json(workspace.state_path)
                state["rounds"]["round_001"]["epo_candidate_policy"] = "bounded_window_v1"
                state["tasks"][workspace.search_key]["attempts"][0]["epo_candidate_policy"] = "bounded_window_v1"
                write_json(workspace.state_path, state)
                workspace.assemble_and_publish_search()

                preflight = workspace.search_dir / "result.preflight.json"
                forged = read_json(preflight)
                query = forged["search_queries"]["epo"][0]
                query[field] = query[field] + 1 if field == "returned_results" else not query[field]
                write_json(preflight, forged)
                errors = VALIDATOR.validate_search_attempt_draft(workspace.root, preflight)
                self.assertTrue(any(field in error for error in errors), errors)

    def test_bounded_window_requires_consistent_policy_markers(self):
        for owner in ("attempt", "round", "result"):
            with self.subTest(owner=owner):
                workspace = self.workspace(raw_specs=[{
                    "purpose": "machine_translation_proximity",
                    "term": "data aggregation",
                    "source": "F1.translation_variants_en",
                    "cql": 'ta="data aggregation"',
                    "ids": ["EP456A1"],
                    "total": 109,
                }, {
                    "purpose": "native_expression_proximity",
                    "term": "data summarization",
                    "source": "F1.synonyms_en",
                    "cql": 'ta="data summarization"',
                    "ids": [],
                    "total": 0,
                }])
                state = read_json(workspace.state_path)
                state["rounds"]["round_001"]["epo_candidate_policy"] = "bounded_window_v1"
                state["tasks"][workspace.search_key]["attempts"][0]["epo_candidate_policy"] = "bounded_window_v1"
                write_json(workspace.state_path, state)
                workspace.assemble_and_publish_search()

                preflight = workspace.search_dir / "result.preflight.json"
                forged = read_json(preflight)
                if owner == "result":
                    forged["epo_candidate_policy"] = "other_policy"
                else:
                    state = read_json(workspace.state_path)
                    marker_owner = (
                        state["tasks"][workspace.search_key]["attempts"][0]
                        if owner == "attempt" else state["rounds"]["round_001"]
                    )
                    marker_owner["epo_candidate_policy"] = "other_policy"
                    write_json(workspace.state_path, state)
                write_json(preflight, forged)
                errors = VALIDATOR.validate_search_attempt_draft(workspace.root, preflight)
                self.assertTrue(any("epo_candidate_policy" in error for error in errors), errors)

    def test_bounded_window_deduplicates_cross_query_candidates_and_rejects_distinct_over_budget(self):
        shared = [f"EP{index:03d}A1" for index in range(45)]
        shared_workspace = self.workspace(raw_specs=[{
            "purpose": "machine_translation_proximity",
            "term": "data aggregation",
            "source": "F1.translation_variants_en",
            "cql": 'ta="data aggregation"',
            "ids": shared,
            "total": len(shared),
        }, {
            "purpose": "native_expression_proximity",
            "term": "data summarization",
            "source": "F1.synonyms_en",
            "cql": 'ta="data summarization"',
            "ids": shared,
            "total": len(shared),
        }])
        state = read_json(shared_workspace.state_path)
        state["rounds"]["round_001"]["epo_candidate_policy"] = "bounded_window_v1"
        state["tasks"][shared_workspace.search_key]["attempts"][0]["epo_candidate_policy"] = "bounded_window_v1"
        write_json(shared_workspace.state_path, state)
        self.assertTrue(shared_workspace.assemble_and_publish_search()["accepted"])

        over_budget = [f"EP{index:03d}A1" for index in range(41)]
        over_budget += [f"EP{index:03d}A1" for index in range(41, 82)]
        over_workspace = self.workspace(raw_specs=[{
            "purpose": "machine_translation_proximity",
            "term": "data aggregation",
            "source": "F1.translation_variants_en",
            "cql": 'ta="data aggregation"',
            "ids": over_budget[:41],
            "total": 41,
        }, {
            "purpose": "native_expression_proximity",
            "term": "data summarization",
            "source": "F1.synonyms_en",
            "cql": 'ta="data summarization"',
            "ids": over_budget[41:],
            "total": 41,
        }])
        state = read_json(over_workspace.state_path)
        state["rounds"]["round_001"]["epo_candidate_policy"] = "bounded_window_v1"
        state["tasks"][over_workspace.search_key]["attempts"][0]["epo_candidate_policy"] = "bounded_window_v1"
        write_json(over_workspace.state_path, state)
        with self.assertRaises(AssertionError):
            over_workspace.assemble_and_publish_search()

    def test_state_round_and_attempt_counters_bind_to_validated_v4_search(self):
        workspace = self.workspace()
        workspace.assemble_and_publish_search()
        workspace.select_search_and_register_screen()
        workspace.initialize_publish_select_screen()
        _fetch_result, compare_info, fetch_path, fulltext_path = workspace.register_fetch_and_compare()
        workspace.initialize_publish_select_compare(fetch_path, fulltext_path, compare_info)

        state = read_json(workspace.state_path)
        round_state = state["rounds"]["round_001"]
        search_attempt = state["tasks"][workspace.search_key]["attempts"][0]
        for owner in (round_state, search_attempt):
            owner["provider_calls_used"] = 2
            owner["completed_substantive_rounds"] = 1
        write_json(workspace.state_path, state)
        self.assertEqual(VALIDATOR.validate_task_workspace(workspace.root), [])

        state = read_json(workspace.state_path)
        state["rounds"]["round_001"]["provider_calls_used"] = 0
        state["rounds"]["round_001"]["completed_substantive_rounds"] = 99
        state["tasks"][workspace.search_key]["attempts"][0]["provider_calls_used"] = 0
        state["tasks"][workspace.search_key]["attempts"][0]["completed_substantive_rounds"] = 99
        write_json(workspace.state_path, state)
        errors = VALIDATOR.validate_task_workspace(workspace.root)
        self.assertTrue(any("provider_calls_used" in error for error in errors), errors)
        self.assertTrue(any("completed_substantive_rounds" in error for error in errors), errors)

    def test_failed_or_zero_v4_search_cannot_claim_completed_round(self):
        workspace = self.workspace(raw_specs=[{
            "purpose": "machine_translation_proximity",
            "term": "data aggregation",
            "source": "F1.translation_variants_en",
            "cql": 'ta="data aggregation"',
            "ids": [],
            "total": 0,
        }, {
            "purpose": "native_expression_proximity",
            "term": "data summarization",
            "source": "F1.synonyms_en",
            "cql": 'ta="data summarization"',
            "ids": [],
            "total": 0,
        }])
        workspace.assemble_and_publish_search()
        workspace.select_search_and_register_screen()
        state = read_json(workspace.state_path)
        state["rounds"]["round_001"].update(
            provider_calls_used=2,
            completed_substantive_rounds=0,
            business_round_completed=True,
            substantive_round_completed=True,
        )
        state["tasks"][workspace.search_key]["attempts"][0].update(
            provider_calls_used=2,
            completed_substantive_rounds=0,
        )
        write_json(workspace.state_path, state)
        errors = VALIDATOR.validate_task_workspace(workspace.root)
        self.assertTrue(any("business_round_completed" in error for error in errors), errors)
        self.assertTrue(any("substantive_round_completed" in error for error in errors), errors)

    def test_assembler_rejects_more_than_six_epo_queries(self):
        specs = []
        for index in range(7):
            specs.append({
                "purpose": "gap_feature_proximity",
                "term": f"aggregation {index}",
                "source": "F1.synonyms_en",
                "cql": f'ta="aggregation {index}"',
                "ids": [],
                "total": 0,
            })
        workspace = self.workspace(raw_specs=specs)
        code, _stdout, stderr = run_script(
            ROOT / "scripts/assemble_search_v4_draft.py",
            "--task", str(workspace.root),
            "--attempt-dir", str(workspace.search_dir),
            "--feature", str(workspace.root / workspace.feature_rel),
            "--semantic", str(workspace.semantic_path),
            "--task-key", workspace.search_key,
            "--attempt-id", workspace.attempt_id,
            "--output", str(workspace.search_dir / "result.preflight.json"),
        )
        self.assertNotEqual(code, 0)
        self.assertIn("six calls", stderr)

    def test_missing_abstract_must_be_unassessed_and_version_mismatch_blocks_init(self):
        workspace = self.workspace(raw_specs=[{
            "purpose": "machine_translation_proximity",
            "term": "data aggregation",
            "source": "F1.translation_variants_en",
            "cql": 'ta="data aggregation"',
            "ids": ["EP456A1", "EP123A1"],
            "blank_ids": ["EP123A1"],
        }, {
            "purpose": "native_expression_proximity",
            "term": "data summarization",
            "source": "F1.synonyms_en",
            "cql": 'ta="data summarization"',
            "ids": [],
            "total": 0,
        }])
        workspace.assemble_and_publish_search()
        workspace.select_search_and_register_screen()
        screen = workspace.initialize_publish_select_screen(missing_abstract=True)
        self.assertEqual(screen["unassessed"], [{"doc_id": "EP123A1", "reason": "abstract_unavailable"}])

        mismatch = self.workspace()
        mismatch.assemble_and_publish_search()
        mismatch.select_search_and_register_screen()
        official = read_json(mismatch.root / mismatch.search_rel)
        official["retrieval_contract_version"] = 3
        write_json(mismatch.root / mismatch.search_rel, official)
        code, receipt = call_prepare(mismatch.root, mismatch.screen_key, mismatch.attempt_id, "--init")
        self.assertNotEqual(code, 0)
        self.assertEqual(receipt["status"], "fatal")
        self.assertEqual(receipt["issues"][0]["code"], "selector_no_match")

    def test_existing_selected_v3_round_remains_valid_during_v4_migration(self):
        with tempfile.TemporaryDirectory(prefix="epo-v3-history-", dir="/private/tmp") as directory:
            root, _search, _screen = FIXTURES.m4_fixture(Path(directory), count=3)
            self.assertEqual(VALIDATOR.validate_task_workspace(root), [])
            shared_contract = ROOT / ".agents" / "skills" / "patent-workflow" / "references" / "agent-contract-v7.md"
            text = shared_contract.read_text(encoding="utf-8")
            self.assertIn("Existing attempts retain their recorded version", text)
            self.assertIn("remain readable through their version-specific compatibility path", text)


if __name__ == "__main__":
    unittest.main()
