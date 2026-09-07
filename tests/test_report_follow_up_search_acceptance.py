"""Independent acceptance tests for report follow-up search suggestions.

These fixtures model the selected Feature/Compare/Judge pointers used by the
report manifest gate.  They deliberately exercise the coordinator's facts at
the integration boundary instead of asserting private implementation details.
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping


ROOT = Path(__file__).resolve().parents[1]


def load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PREPARER = load_module("acceptance_prepare_report_manifest", ROOT / "scripts/prepare_report_manifest.py")
SUGGESTIONS = PREPARER.SUGGESTIONS
VALIDATOR = load_module("acceptance_validate_workflow_contract", ROOT / "scripts/validate_workflow_contract.py")
CONVERTER = load_module("acceptance_report_json_to_md", ROOT / "scripts/report_json_to_md.py")


def write_json(path: Path, value: object) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def deep_merge(base: dict[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(base.get(key), dict):
            deep_merge(base[key], value)
        else:
            base[key] = copy.deepcopy(value)
    return base


def query_payload(
    target_features: list[str],
    *,
    reason: str,
    purpose: str = "ordinary-gap",
    query_zh: str = "TACD:((电池 OR 蓄电池) S 模块)",
    query_en: str = "TACD:((adapt? OR adjust+) 2W (control# OR module+))",
) -> dict[str, Any]:
    return {
        "required": True,
        "reason": reason,
        "suggestions": [{
            "target_features": target_features,
            "search_purpose": purpose,
            "query_zh": query_zh,
            "query_en": query_en,
        }],
    }


def route(
    target_features: list[str],
    *,
    status: str = "completed",
    completion_reason: str | None = "both_sources_terminated",
    source_files: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "status": status,
        "target_feature_ids": target_features,
        "source_files": source_files or ["attempts/compare_D1/attempt_001/result.json"],
        "preferred": "paper",
        "fallback": "patent",
        "confidence": "high",
        "reason_codes": ["algorithm_or_mathematical_mechanism"],
        "source_progress": {"paper": "completed", "patent": "completed"},
        "completion_reason": completion_reason,
    }


def make_workspace(
    root: Path,
    *,
    feature_specs: list[Mapping[str, Any]] | None = None,
    compare_specs: list[tuple[str, float]] | None = None,
    judge_overrides: Mapping[str, Any] | None = None,
    state_overrides: Mapping[str, Any] | None = None,
) -> SimpleNamespace:
    """Create a selected-pointer workspace sufficient for report preparation."""

    if feature_specs is None:
        feature_specs = [{"id": "F1", "retrieval_role_hint": "semantic", "is_essential": True}]
    if compare_specs is None:
        compare_specs = [("D1", 0.9)]

    task_info = {
        "task_id": "CN123A",
        "publication_number": "CN123A",
        "claims": [{"claim_number": 1, "text": "一种包括传感器和控制模块的方法。"}],
    }
    task_info_hash = write_json(root / "task_info.json", task_info)

    atomic_features = []
    for spec in feature_specs:
        feature = {"id": spec["id"], "retrieval_role_hint": spec.get("retrieval_role_hint", "semantic")}
        if "is_essential" in spec:
            feature["is_essential"] = spec["is_essential"]
        atomic_features.append(feature)
    feature = {
        "task_key": "feature",
        "attempt_id": "attempt_001",
        "retrieval_contract_version": 3,
        "feature_scope": "claim_only",
        "atomic_features": atomic_features,
    }
    feature_path = root / "attempts/feature/attempt_001/result.json"
    feature_hash = write_json(feature_path, feature)

    compare_records: list[dict[str, Any]] = []
    compare_hashes: list[str] = []
    compare_files: list[str] = []
    compare_tasks: dict[str, Any] = {}
    for doc_id, confidence in compare_specs:
        task_key = f"compare_{doc_id}"
        compare = {
            "task_key": task_key,
            "attempt_id": "attempt_001",
            "doc_id": doc_id,
            "confidence": confidence,
        }
        compare_path = root / f"attempts/{task_key}/attempt_001/result.json"
        compare_hash = write_json(compare_path, compare)
        relative = str(compare_path.relative_to(root))
        compare_records.append(compare)
        compare_hashes.append(compare_hash)
        compare_files.append(relative)
        compare_tasks[task_key] = {
            "agent": "compare",
            "status": "completed",
            "selected_attempt": "attempt_001",
            "attempts": [{
                "attempt_id": "attempt_001",
                "status": "completed",
                "attempt_dir": f"attempts/{task_key}/attempt_001",
                "output_file": relative,
                "result_sha256": compare_hash,
            }],
        }

    judge = {
        "task_id": "CN123A",
        "publication_number": "CN123A",
        "task_key": "judge",
        "attempt_id": "attempt_001",
        "prior_art_cutoff_date": "20240101",
        "task_info_file": "task_info.json",
        "task_info_sha256": task_info_hash,
        "claims_sha256": PREPARER.sha256_json(task_info["claims"]),
        "feature_result_file": "attempts/feature/attempt_001/result.json",
        "feature_result_sha256": feature_hash,
        "compare_result_files": compare_files,
        "compare_result_sha256s": compare_hashes,
        "legal_conclusion_ready": True,
        "conclusion_status": "complete",
        "claims_allowable": True,
        "rejection_type": "none",
        "novelty_conclusion": "not_destroyed",
        "inventive_step_conclusion": "not_destroyed",
        "missing_features": [],
        "claim_results": [{"claim_number": 1, "compare_doc_ids": [], "missing_features": []}],
        "common_knowledge_evidence": [],
    }
    if judge_overrides:
        deep_merge(judge, judge_overrides)
    judge_path = root / "attempts/judge/attempt_001/result.json"
    judge_hash = write_json(judge_path, judge)

    tasks: dict[str, Any] = {
        "feature": {
            "agent": "feature",
            "status": "completed",
            "selected_attempt": "attempt_001",
            "attempts": [{
                "attempt_id": "attempt_001",
                "status": "completed",
                "attempt_dir": "attempts/feature/attempt_001",
                "output_file": "attempts/feature/attempt_001/result.json",
                "result_sha256": feature_hash,
            }],
        },
        **compare_tasks,
        "judge": {
            "agent": "judge",
            "status": "completed",
            "selected_attempt": "attempt_001",
            "attempts": [{
                "attempt_id": "attempt_001",
                "status": "completed",
                "attempt_dir": "attempts/judge/attempt_001",
                "output_file": "attempts/judge/attempt_001/result.json",
                "result_sha256": judge_hash,
            }],
        },
        "report": {
            "agent": "report",
            "status": "running",
            "selected_attempt": None,
            "attempts": [{
                "attempt_id": "attempt_001",
                "status": "running",
                "attempt_dir": "attempts/report/attempt_001",
                "output_file": "attempts/report/attempt_001/report.md",
                "input_files": ["task_info.json"],
                "artifact_files": [],
            }],
        },
    }
    state: dict[str, Any] = {
        "task_id": "CN123A",
        "contract_version": 5,
        "prior_art_cutoff_date": "20240101",
        "coverage_gap_exists": False,
        "search_work_pending": False,
        "gap_source_routes": {},
        "rounds": {},
        "paper_rounds": {},
        "search_loops": {},
        "paper_search_loops": {},
        "tasks": tasks,
        "running_tasks": [],
    }
    if state_overrides:
        deep_merge(state, state_overrides)
    root.mkdir(parents=True, exist_ok=True)
    (root / "attempts/report/attempt_001").mkdir(parents=True, exist_ok=True)
    write_json(root / "workflow_state.json", state)
    return SimpleNamespace(
        root=root,
        state=state,
        judge=judge,
        compares=compare_records,
        feature_ids=[str(spec["id"]) for spec in feature_specs],
        feature_records=atomic_features,
        task_info_hash=task_info_hash,
        judge_hash=judge_hash,
    )


def base_manifest(fixture: SimpleNamespace, *, schema_version: int = 2) -> dict[str, Any]:
    return {
        "schema_version": schema_version,
        "contract_version": 5,
        "task_id": "CN123A",
        "publication_number": "CN123A",
        "selected_evidence_manifest": [{
            "path": "task_info.json",
            "sha256": fixture.task_info_hash,
        }],
        "failed_paper_fulltexts": [],
    }


def prepare(
    fixture: SimpleNamespace,
    *,
    follow_up: Mapping[str, Any] | None = None,
    schema_version: int = 2,
) -> dict[str, Any]:
    manifest = base_manifest(fixture, schema_version=schema_version)
    if follow_up is not None:
        manifest["follow_up_search"] = copy.deepcopy(dict(follow_up))
    result = PREPARER.prepare_report_manifest(
        fixture.root,
        "attempt_001",
        base_manifest=manifest,
        dry_run=True,
    )
    assert isinstance(result.get("manifest"), dict)
    return result["manifest"]


def render_follow_up_markdown(suggestions: list[Mapping[str, Any]]) -> str:
    """Render the narrow Markdown projection used by strict validation tests."""

    lines = [
        "# 报告",
        "",
        "## 新颖性",
        "",
        "## 创造性",
        "",
        "## 检索",
        "",
        "## 后续检索建议",
        "",
    ]
    for suggestion in suggestions:
        lines.extend([
            f"#### {suggestion['search_purpose']}",
            "",
            f"目标特征：{'、'.join(suggestion['target_features'])}",
            "",
            "中文检索式：",
            "",
            "```text",
            str(suggestion["query_zh"]),
            "```",
            "",
            "英文检索式：",
            "",
            "```text",
            str(suggestion["query_en"]),
            "```",
            "",
        ])
    lines.extend(["## 最终结论", "", "<!-- REPORT_END -->", ""])
    return "\n".join(lines)


class ReportFollowUpSearchAcceptanceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def test_low_confidence_compare_is_not_usable_and_requires_suggestions(self) -> None:
        fixture = make_workspace(
            self.root,
            compare_specs=[("D1", 0.69)],
            judge_overrides={
                "rejection_type": "no_prior_art",
                "missing_features": ["F1"],
                "claim_results": [{"claim_number": 1, "compare_doc_ids": [], "missing_features": ["F1"]}],
            },
        )
        gate = SUGGESTIONS.derive_follow_up_search_gate(fixture.judge, fixture.compares, fixture.state)
        self.assertEqual(gate, {"required": True, "reason": "no_usable_comparison"})
        manifest = prepare(
            fixture,
            follow_up=query_payload(["F1"], reason="no_usable_comparison"),
        )
        self.assertTrue(manifest["follow_up_search"]["required"])
        self.assertEqual(manifest["follow_up_search"]["reason"], "no_usable_comparison")

    def test_no_document_default_targets_use_semantic_features_and_exclude_carrier(self) -> None:
        fixture = make_workspace(
            self.root,
            feature_specs=[
                {"id": "F1", "retrieval_role_hint": "semantic", "is_essential": True},
                {"id": "F2", "retrieval_role_hint": "carrier_candidate", "is_essential": True},
            ],
            compare_specs=[("D1", 0.4)],
            judge_overrides={
                "rejection_type": "no_prior_art",
                "claim_results": [{"claim_number": 1, "compare_doc_ids": [], "missing_features": []}],
            },
            state_overrides={
                "gap_source_routes": {"gap1": route(["F1", "F2"])},
            },
        )
        gate = SUGGESTIONS.derive_follow_up_search_gate(fixture.judge, fixture.compares, fixture.state)
        targets = SUGGESTIONS.derive_follow_up_target_features(
            fixture.judge,
            fixture.feature_ids,
            fixture.state,
            fixture.compares,
            feature_records=fixture.feature_records,
        )
        self.assertEqual(gate, {"required": True, "reason": "no_usable_comparison"})
        self.assertEqual(targets, ["F1"])
        manifest = prepare(
            fixture,
            follow_up=query_payload(["F1"], reason="no_usable_comparison"),
        )
        self.assertEqual(manifest["follow_up_search"]["suggestions"][0]["target_features"], ["F1"])

    def test_provisional_null_summary_is_supported_and_requires_suggestions(self) -> None:
        fixture = make_workspace(
            self.root,
            compare_specs=[],
            judge_overrides={
                "legal_conclusion_ready": False,
                "conclusion_status": "insufficient_coverage",
                "claims_allowable": None,
                "rejection_type": None,
                "novelty_conclusion": "insufficient_coverage",
                "inventive_step_conclusion": "insufficient_coverage",
                "missing_features": ["F1"],
                "claim_results": [{"claim_number": 1, "compare_doc_ids": [], "missing_features": ["F1"]}],
            },
        )
        manifest = prepare(
            fixture,
            follow_up=query_payload(["F1"], reason="no_usable_comparison"),
        )
        self.assertIsNone(manifest["judge_summary"]["claims_allowable"])
        self.assertIsNone(manifest["judge_summary"]["rejection_type"])
        self.assertEqual(manifest["follow_up_search"]["reason"], "no_usable_comparison")

    def test_stale_completed_route_with_no_judge_missing_suppresses_suggestion(self) -> None:
        fixture = make_workspace(
            self.root,
            judge_overrides={
                "claim_results": [{"claim_number": 1, "compare_doc_ids": ["D1"], "missing_features": []}],
                "missing_features": [],
            },
            state_overrides={
                "gap_source_routes": {"gap1": route(["F1"])},
                "rounds": {"round1": {
                    "search_goal": "gap_search",
                    "gap_route_id": "gap1",
                    "status": "completed",
                    "new_candidate_doc_ids": ["D2"],
                }},
            },
        )
        gate = SUGGESTIONS.derive_follow_up_search_gate(
            fixture.judge,
            fixture.compares,
            fixture.state,
            feature_records=fixture.feature_records,
        )
        self.assertEqual(gate, {"required": False, "reason": "no_follow_up_needed"})
        manifest = prepare(fixture)
        self.assertEqual(manifest["follow_up_search"], {
            "required": False,
            "reason": "no_follow_up_needed",
            "suggestions": [],
        })

    def test_common_knowledge_request_without_evidence_entries_is_suppressed(self) -> None:
        fixture = make_workspace(
            self.root,
            compare_specs=[],
            judge_overrides={
                "evidence_search_request": {"needed": True, "features": ["F1"]},
                "common_knowledge_evidence": [],
                "missing_features": [],
                "claim_results": [{"claim_number": 1, "compare_doc_ids": [], "missing_features": []}],
            },
        )
        gate = SUGGESTIONS.derive_follow_up_search_gate(fixture.judge, fixture.compares, fixture.state)
        self.assertEqual(gate, {"required": False, "reason": "common_knowledge_only"})
        manifest = prepare(fixture)
        self.assertFalse(manifest["follow_up_search"]["required"])

    def test_mixed_common_knowledge_and_ordinary_gap_targets_only_ordinary_feature(self) -> None:
        fixture = make_workspace(
            self.root,
            feature_specs=[
                {"id": "F1", "retrieval_role_hint": "semantic", "is_essential": True},
                {"id": "F2", "retrieval_role_hint": "semantic", "is_essential": True},
            ],
            judge_overrides={
                "evidence_search_request": {"needed": True, "features": ["F1"]},
                "common_knowledge_evidence": [{"feature_id": "F1", "basis": "textbook"}],
                "missing_features": ["F1", "F2"],
                "claim_results": [{"claim_number": 1, "compare_doc_ids": ["D1"], "missing_features": ["F1", "F2"]}],
            },
            state_overrides={"gap_source_routes": {"gap1": route(["F2"])}},
        )
        gate = SUGGESTIONS.derive_follow_up_search_gate(fixture.judge, fixture.compares, fixture.state)
        targets = SUGGESTIONS.derive_follow_up_target_features(
            fixture.judge,
            fixture.feature_ids,
            fixture.state,
            fixture.compares,
            feature_records=fixture.feature_records,
        )
        self.assertEqual(gate, {"required": True, "reason": "unresolved_retrieval_gap"})
        self.assertEqual(targets, ["F2"])
        manifest = prepare(
            fixture,
            follow_up=query_payload(["F2"], reason="unresolved_retrieval_gap"),
        )
        self.assertEqual(manifest["follow_up_search"]["suggestions"][0]["target_features"], ["F2"])

    def test_completed_supplemental_retrieval_with_new_documents_keeps_gap_required(self) -> None:
        fixture = make_workspace(
            self.root,
            compare_specs=[("D1", 0.95), ("D2", 0.88)],
            judge_overrides={
                "missing_features": ["F1"],
                "claim_results": [{"claim_number": 1, "compare_doc_ids": ["D1"], "missing_features": ["F1"]}],
            },
            state_overrides={
                "gap_source_routes": {"gap1": route(["F1"])},
                "rounds": {"round1": {
                    "search_goal": "gap_search",
                    "gap_route_id": "gap1",
                    "status": "completed",
                    "new_candidate_doc_ids": ["D2"],
                    "provider_calls_used": 1,
                }},
            },
        )
        gate = SUGGESTIONS.derive_follow_up_search_gate(fixture.judge, fixture.compares, fixture.state)
        self.assertEqual(gate, {"required": True, "reason": "unresolved_retrieval_gap"})
        manifest = prepare(
            fixture,
            follow_up=query_payload(["F1"], reason="unresolved_retrieval_gap"),
        )
        self.assertTrue(manifest["follow_up_search"]["required"])

    def test_carrier_only_gap_overlapping_completed_route_is_suppressed(self) -> None:
        fixture = make_workspace(
            self.root,
            feature_specs=[{"id": "F1", "retrieval_role_hint": "carrier_candidate", "is_essential": True}],
            judge_overrides={
                "missing_features": ["F1"],
                "claim_results": [{"claim_number": 1, "compare_doc_ids": ["D1"], "missing_features": ["F1"]}],
            },
            state_overrides={"gap_source_routes": {"gap1": route(["F1"])}},
        )
        gate = SUGGESTIONS.derive_follow_up_search_gate(
            fixture.judge,
            fixture.compares,
            fixture.state,
            feature_records=fixture.feature_records,
        )
        self.assertEqual(gate, {"required": False, "reason": "no_follow_up_needed"})
        manifest = prepare(fixture)
        self.assertEqual(manifest["follow_up_search"]["required"], False)

    def test_legacy_terminal_gap_loop_provides_ordinary_target_without_route_record(self) -> None:
        fixture = make_workspace(
            self.root,
            judge_overrides={
                "missing_features": ["F1"],
                "claim_results": [{"claim_number": 1, "compare_doc_ids": ["D1"], "missing_features": ["F1"]}],
            },
            state_overrides={
                "search_loops": {"gap_search": {
                    "status": "completed",
                    "termination_reason": "max_rounds",
                }},
            },
        )
        gate = SUGGESTIONS.derive_follow_up_search_gate(
            fixture.judge,
            fixture.compares,
            fixture.state,
            feature_records=fixture.feature_records,
        )
        targets = SUGGESTIONS.derive_follow_up_target_features(
            fixture.judge,
            fixture.feature_ids,
            fixture.state,
            fixture.compares,
            feature_records=fixture.feature_records,
        )
        self.assertEqual(gate, {"required": True, "reason": "unresolved_retrieval_gap"})
        self.assertEqual(targets, ["F1"])

    def test_single_compare_mismatch_without_retrieval_gap_does_not_trigger_follow_up(self) -> None:
        fixture = make_workspace(
            self.root,
            judge_overrides={
                "missing_features": ["F1"],
                "claim_results": [{"claim_number": 1, "compare_doc_ids": ["D1"], "missing_features": ["F1"]}],
            },
        )
        gate = SUGGESTIONS.derive_follow_up_search_gate(fixture.judge, fixture.compares, fixture.state)
        self.assertEqual(gate, {"required": False, "reason": "no_follow_up_needed"})
        self.assertEqual(prepare(fixture)["follow_up_search"]["suggestions"], [])

    def test_final_rejection_omits_suggestion_heading_and_leaves_history_untouched(self) -> None:
        fixture = make_workspace(
            self.root,
            judge_overrides={
                "claims_allowable": False,
                "rejection_type": "novelty",
                "novelty_conclusion": "not_novel",
                "missing_features": ["F1"],
                "claim_results": [{"claim_number": 1, "compare_doc_ids": ["D1"], "missing_features": ["F1"]}],
            },
        )
        history = fixture.root / "search_history.json"
        history.write_text('{"queries":["历史查询"]}\n', encoding="utf-8")
        before = history.read_bytes()
        manifest = prepare(fixture)
        self.assertEqual(manifest["follow_up_search"], {
            "required": False,
            "reason": "case_level_final_rejection",
            "suggestions": [],
        })
        self.assertEqual(history.read_bytes(), before)

        report_json = fixture.root / "attempts/report/attempt_001/report.json"
        write_json(report_json, manifest)
        report_md = report_json.with_suffix(".md")
        report_md.write_text(
            "# 报告\n\n## 新颖性\n\n## 创造性\n\n## 检索\n\n字段说明：后续检索建议字段未启用。\n\n## 最终结论\n\n<!-- REPORT_END -->\n",
            encoding="utf-8",
        )
        errors: list[str] = []
        VALIDATOR.validate_report_markdown(report_md, errors, state=fixture.state, task_dir=fixture.root, strict=True)
        self.assertEqual(errors, [])

    def test_converter_renders_required_suggestions_and_validator_checks_exact_queries(self) -> None:
        fixture = make_workspace(
            self.root,
            compare_specs=[],
            judge_overrides={
                "rejection_type": "no_prior_art",
                "missing_features": ["F1"],
                "claim_results": [{"claim_number": 1, "compare_doc_ids": [], "missing_features": ["F1"]}],
            },
        )
        follow_up = query_payload(
            ["F1"],
            reason="no_usable_comparison",
            purpose="缺失的传感器关系",
            query_zh="TACD:((电池 OR 蓄电池) S 模块)",
            query_en="TACD:((adapt? OR adjust+) 2W (control# OR module+))",
        )
        manifest = prepare(fixture, follow_up=follow_up)
        report_json = fixture.root / "attempts/report/attempt_001/report.json"
        report_manifest = dict(manifest)
        report_manifest.update({
            "patent_title": "传感器控制方法",
            "final_recommendation": "需要进一步核实",
            "novelty_conclusion": "未确认",
            "inventive_step_conclusion": "未确认",
        })
        write_json(report_json, report_manifest)
        report_md = CONVERTER.convert_file(report_json)
        report_md.write_text(report_md.read_text(encoding="utf-8").rstrip() + "\n\n<!-- REPORT_END -->\n", encoding="utf-8")
        rendered = report_md.read_text(encoding="utf-8")
        self.assertIn("后续检索建议", rendered)
        self.assertIn(follow_up["suggestions"][0]["query_zh"], rendered)
        self.assertIn(follow_up["suggestions"][0]["query_en"], rendered)
        errors: list[str] = []
        VALIDATOR.validate_report_markdown(report_md, errors, state=fixture.state, task_dir=fixture.root, strict=True)
        self.assertEqual(errors, [])

    def test_prepare_converter_and_validator_preserve_hyphenated_wildcard_binding(self) -> None:
        cases = [
            ("TACD:(lithium-ion?)", "TACD:((lithium 1W ion?))"),
            ("TACD:(lithium-ion#)", "TACD:((lithium 1W ion#))"),
            ("TACD:(lithium-ion+)", "TACD:((lithium 1W ion+))"),
            ("TACD:(lithium-ion+ized)", "TACD:((lithium 1W ion+ized))"),
            ("TACD:(li?thium-ion)", "TACD:((li?thium 1W ion))"),
        ]
        for index, (expression, expected) in enumerate(cases):
            with self.subTest(expression=expression):
                # prepare_report_manifest treats an explicit base manifest as
                # a new immutable destination.  Give each canonicalization
                # case its own attempt directory while keeping the fixture
                # fully selected-pointer backed.
                fixture = make_workspace(
                    self.root / f"hyphen_case_{index}",
                    compare_specs=[],
                    judge_overrides={
                        "rejection_type": "no_prior_art",
                        "missing_features": ["F1"],
                        "claim_results": [{"claim_number": 1, "compare_doc_ids": [], "missing_features": ["F1"]}],
                    },
                )
                manifest = prepare(
                    fixture,
                    follow_up=query_payload(
                        ["F1"],
                        reason="no_usable_comparison",
                        query_zh="TACD:(电池)",
                        query_en=expression,
                    ),
                )
                suggestion = manifest["follow_up_search"]["suggestions"][0]
                self.assertEqual(suggestion["query_en"], expected)

                report_json = fixture.root / "attempts/report/attempt_001/report.json"
                report_manifest = dict(manifest)
                report_manifest.update({
                    "patent_title": "传感器控制方法",
                    "final_recommendation": "需要进一步核实",
                    "novelty_conclusion": "未确认",
                    "inventive_step_conclusion": "未确认",
                })
                write_json(report_json, report_manifest)
                report_md = CONVERTER.convert_file(report_json)
                report_md.write_text(
                    report_md.read_text(encoding="utf-8").rstrip() + "\n\n<!-- REPORT_END -->\n",
                    encoding="utf-8",
                )
                rendered = report_md.read_text(encoding="utf-8")
                self.assertIn(expected, rendered)
                errors: list[str] = []
                VALIDATOR.validate_report_markdown(
                    report_md,
                    errors,
                    state=fixture.state,
                    task_dir=fixture.root,
                    strict=True,
                )
                self.assertEqual(errors, [])

    def test_strict_validator_binds_each_bilingual_group_and_exact_group_count(self) -> None:
        fixture = make_workspace(
            self.root,
            feature_specs=[
                {"id": "F1", "retrieval_role_hint": "semantic", "is_essential": True},
                {"id": "F2", "retrieval_role_hint": "semantic", "is_essential": True},
            ],
            compare_specs=[],
            judge_overrides={
                "rejection_type": "no_prior_art",
                "missing_features": ["F1", "F2"],
                "claim_results": [{"claim_number": 1, "compare_doc_ids": [], "missing_features": ["F1", "F2"]}],
            },
        )
        follow_up = {
            "required": True,
            "reason": "no_usable_comparison",
            "suggestions": [
                {
                    "target_features": ["F1"],
                    "search_purpose": "purpose-1",
                    "query_zh": "TACD:(激光)",
                    "query_en": "TACD:(laser)",
                },
                {
                    "target_features": ["F2"],
                    "search_purpose": "purpose-2",
                    "query_zh": "TACD:(电池)",
                    "query_en": "TACD:(battery)",
                },
            ],
        }
        manifest = prepare(fixture, follow_up=follow_up)
        suggestions = manifest["follow_up_search"]["suggestions"]
        self.assertEqual(len(suggestions), 2)
        report_json = fixture.root / "attempts/report/attempt_001/report.json"
        write_json(report_json, manifest)
        report_md = report_json.with_suffix(".md")

        valid_text = render_follow_up_markdown(suggestions)
        report_md.write_text(valid_text, encoding="utf-8")
        errors: list[str] = []
        VALIDATOR.validate_report_markdown(
            report_md,
            errors,
            state=fixture.state,
            task_dir=fixture.root,
            strict=True,
        )
        self.assertEqual(errors, [])

        first, second = suggestions
        swapped_pairs = [copy.deepcopy(second), copy.deepcopy(first)]
        swapped_targets = [
            {**copy.deepcopy(first), "target_features": copy.deepcopy(second["target_features"])},
            {**copy.deepcopy(second), "target_features": copy.deepcopy(first["target_features"])},
        ]
        swapped_bilingual_pairs = [
            {
                **copy.deepcopy(first),
                "query_zh": second["query_zh"],
                "query_en": second["query_en"],
            },
            {
                **copy.deepcopy(second),
                "query_zh": first["query_zh"],
                "query_en": first["query_en"],
            },
        ]
        swapped_language_positions = [
            {
                **copy.deepcopy(first),
                "query_zh": second["query_zh"],
            },
            {
                **copy.deepcopy(second),
                "query_zh": first["query_zh"],
            },
        ]
        extra_group = [
            *copy.deepcopy(suggestions),
            {
                "target_features": ["F1"],
                "search_purpose": "purpose-extra",
                "query_zh": "TACD:(模块)",
                "query_en": "TACD:(module)",
            },
        ]
        malformed = {
            "swapped complete groups": render_follow_up_markdown(swapped_pairs),
            "swapped target groups": render_follow_up_markdown(swapped_targets),
            "swapped bilingual pairs": render_follow_up_markdown(swapped_bilingual_pairs),
            "swapped language positions": render_follow_up_markdown(swapped_language_positions),
            "extra group": render_follow_up_markdown(extra_group),
            "missing group": render_follow_up_markdown(suggestions[:1]),
            "extra unassigned preamble fence": valid_text.replace(
                "## 后续检索建议\n\n",
                "## 后续检索建议\n\n中文检索式：\n\n```text\nTACD:(孤立)\n```\n\n",
                1,
            ),
            "missing second English fence": valid_text.replace(
                f"```text\n{second['query_en']}\n```",
                f"```text\n{second['query_en']}\n",
                1,
            ),
        }
        for name, malformed_text in malformed.items():
            with self.subTest(malformed=name):
                report_md.write_text(malformed_text, encoding="utf-8")
                errors = []
                VALIDATOR.validate_report_markdown(
                    report_md,
                    errors,
                    state=fixture.state,
                    task_dir=fixture.root,
                    strict=True,
                )
                self.assertTrue(errors, f"strict validator accepted malformed case: {name}")

    def test_prepare_and_strict_validator_reject_all_chinese_english_query(self) -> None:
        fixture = make_workspace(
            self.root,
            compare_specs=[],
            judge_overrides={
                "rejection_type": "no_prior_art",
                "missing_features": ["F1"],
                "claim_results": [{"claim_number": 1, "compare_doc_ids": [], "missing_features": ["F1"]}],
            },
        )
        follow_up = query_payload(
            ["F1"],
            reason="no_usable_comparison",
            query_zh="TACD:(激光 AND DNA+)",
            query_en="TACD:(sensor AND 5G)",
        )
        manifest = prepare(fixture, follow_up=follow_up)
        self.assertEqual(
            manifest["follow_up_search"]["suggestions"][0]["query_en"],
            "TACD:(sensor AND 5G)",
        )
        for expression, language in [
            ("TACD:(sensor AND 100)", "en"),
            ("TACD:(激光 AND DNA+)", "zh"),
        ]:
            with self.subTest(valid_expression=expression):
                self.assertTrue(SUGGESTIONS.expression_is_valid(expression, language))

        invalid_follow_up = copy.deepcopy(follow_up)
        invalid_follow_up["suggestions"][0]["query_en"] = "TACD:(电池 AND 模块)"
        with self.assertRaisesRegex(PREPARER.ManifestError, "English expression"):
            prepare(fixture, follow_up=invalid_follow_up)

        report_json = fixture.root / "attempts/report/attempt_001/report.json"
        write_json(report_json, manifest)
        report_md = CONVERTER.convert_file(report_json)
        report_md.write_text(
            report_md.read_text(encoding="utf-8").rstrip() + "\n\n<!-- REPORT_END -->\n",
            encoding="utf-8",
        )
        errors: list[str] = []
        VALIDATOR.validate_report_markdown(
            report_md,
            errors,
            state=fixture.state,
            task_dir=fixture.root,
            strict=True,
        )
        self.assertEqual(errors, [])

        invalid_manifest = copy.deepcopy(manifest)
        invalid_manifest["follow_up_search"]["suggestions"][0]["query_en"] = "TACD:(电池 AND 模块)"
        write_json(report_json, invalid_manifest)
        report_md.write_text(
            render_follow_up_markdown(invalid_manifest["follow_up_search"]["suggestions"]),
            encoding="utf-8",
        )
        errors = []
        VALIDATOR.validate_report_markdown(
            report_md,
            errors,
            state=fixture.state,
            task_dir=fixture.root,
            strict=True,
        )
        self.assertTrue(any("English expression" in error for error in errors), errors)

    def test_legacy_manifest_without_follow_up_field_remains_readable(self) -> None:
        fixture = make_workspace(
            self.root,
            judge_overrides={
                "claims_allowable": False,
                "rejection_type": "novelty",
                "novelty_conclusion": "not_novel",
            },
        )
        manifest = prepare(fixture)
        manifest.pop("follow_up_search")
        manifest["schema_version"] = 1
        report_json = fixture.root / "attempts/report/attempt_001/report.json"
        write_json(report_json, manifest)
        report_md = report_json.with_suffix(".md")
        report_md.write_text(
            "# 历史报告\n\n## 新颖性\n\n## 创造性\n\n## 检索\n\n## 最终结论\n\n<!-- REPORT_END -->\n",
            encoding="utf-8",
        )
        errors: list[str] = []
        VALIDATOR.validate_report_markdown(report_md, errors, state=fixture.state, task_dir=fixture.root, strict=True)
        self.assertEqual(errors, [])

    def test_schema_v2_manifest_without_follow_up_is_rejected(self) -> None:
        fixture = make_workspace(
            self.root,
            compare_specs=[],
            judge_overrides={
                "rejection_type": "no_prior_art",
                "missing_features": ["F1"],
                "claim_results": [{"claim_number": 1, "compare_doc_ids": [], "missing_features": ["F1"]}],
            },
        )
        with self.assertRaisesRegex(PREPARER.ManifestError, "follow_up_search is required"):
            PREPARER.prepare_report_manifest(
                fixture.root,
                "attempt_001",
                base_manifest=base_manifest(fixture),
                dry_run=True,
            )

        follow_up = query_payload(["F1"], reason="no_usable_comparison")
        manifest = prepare(fixture, follow_up=follow_up)
        manifest.pop("follow_up_search")
        report_json = fixture.root / "attempts/report/attempt_001/report.json"
        write_json(report_json, manifest)
        report_md = report_json.with_suffix(".md")
        report_md.write_text(
            "# 报告\n\n## 新颖性\n\n## 创造性\n\n## 检索\n\n## 最终结论\n\n<!-- REPORT_END -->\n",
            encoding="utf-8",
        )
        errors: list[str] = []
        VALIDATOR.validate_report_markdown(report_md, errors, state=fixture.state, task_dir=fixture.root, strict=True)
        self.assertTrue(any("schema_version >= 2 requires follow_up_search" in error for error in errors))

    def test_required_false_rejects_same_title_at_non_level_two_heading(self) -> None:
        fixture = make_workspace(
            self.root,
            judge_overrides={
                "claims_allowable": False,
                "rejection_type": "novelty",
                "novelty_conclusion": "not_novel",
            },
        )
        manifest = prepare(fixture)
        self.assertFalse(manifest["follow_up_search"]["required"])
        report_json = fixture.root / "attempts/report/attempt_001/report.json"
        write_json(report_json, manifest)
        report_md = report_json.with_suffix(".md")
        report_md.write_text(
            "# 报告\n\n## 新颖性\n\n## 创造性\n\n## 检索\n\n### 后续检索建议\n\n历史章节内容。\n\n## 最终结论\n\n<!-- REPORT_END -->\n",
            encoding="utf-8",
        )
        errors: list[str] = []
        VALIDATOR.validate_report_markdown(report_md, errors, state=fixture.state, task_dir=fixture.root, strict=True)
        self.assertTrue(any("follow-up section must be omitted" in error for error in errors), errors)

    def test_query_with_appended_or_term_in_fence_is_rejected_as_non_exact(self) -> None:
        fixture = make_workspace(
            self.root,
            compare_specs=[],
            judge_overrides={
                "rejection_type": "no_prior_art",
                "missing_features": ["F1"],
                "claim_results": [{"claim_number": 1, "compare_doc_ids": [], "missing_features": ["F1"]}],
            },
        )
        follow_up = query_payload(["F1"], reason="no_usable_comparison")
        manifest = prepare(fixture, follow_up=follow_up)
        report_json = fixture.root / "attempts/report/attempt_001/report.json"
        write_json(report_json, manifest)
        suggestion = follow_up["suggestions"][0]
        report_md = report_json.with_suffix(".md")
        report_md.write_text(
            "\n".join([
                "# 报告",
                "",
                "## 新颖性",
                "",
                "## 创造性",
                "",
                "## 检索",
                "",
                "### 4.4 后续检索建议",
                "",
                "#### ordinary-gap",
                "",
                "目标特征：F1",
                "",
                "中文检索式：",
                "",
                "```text",
                suggestion["query_zh"] + " OR 传感器",
                "```",
                "",
                "英文检索式：",
                "",
                "```text",
                suggestion["query_en"],
                "```",
                "",
                "## 最终结论",
                "",
                "<!-- REPORT_END -->",
                "",
            ]),
            encoding="utf-8",
        )
        errors: list[str] = []
        VALIDATOR.validate_report_markdown(report_md, errors, state=fixture.state, task_dir=fixture.root, strict=True)
        self.assertTrue(any("query_zh" in error for error in errors), errors)

    def test_queries_only_in_search_history_do_not_satisfy_required_section(self) -> None:
        fixture = make_workspace(
            self.root,
            compare_specs=[],
            judge_overrides={
                "rejection_type": "no_prior_art",
                "missing_features": ["F1"],
                "claim_results": [{"claim_number": 1, "compare_doc_ids": [], "missing_features": ["F1"]}],
            },
        )
        follow_up = query_payload(["F1"], reason="no_usable_comparison")
        manifest = prepare(fixture, follow_up=follow_up)
        report_json = fixture.root / "attempts/report/attempt_001/report.json"
        write_json(report_json, manifest)
        suggestion = follow_up["suggestions"][0]
        report_md = report_json.with_suffix(".md")
        report_md.write_text(
            "\n".join([
                "# 报告",
                "",
                "## 新颖性",
                "",
                "## 创造性",
                "",
                "## 检索",
                "",
                "历史查询式：",
                suggestion["query_zh"],
                suggestion["query_en"],
                "",
                "## 最终结论",
                "",
                "<!-- REPORT_END -->",
                "",
            ]),
            encoding="utf-8",
        )
        errors: list[str] = []
        VALIDATOR.validate_report_markdown(report_md, errors, state=fixture.state, task_dir=fixture.root, strict=True)
        self.assertTrue(any("required follow-up section is missing" in error for error in errors), errors)

    def test_complete_fences_under_proper_follow_up_section_pass(self) -> None:
        fixture = make_workspace(
            self.root,
            compare_specs=[],
            judge_overrides={
                "rejection_type": "no_prior_art",
                "missing_features": ["F1"],
                "claim_results": [{"claim_number": 1, "compare_doc_ids": [], "missing_features": ["F1"]}],
            },
        )
        follow_up = query_payload(["F1"], reason="no_usable_comparison")
        manifest = prepare(fixture, follow_up=follow_up)
        report_json = fixture.root / "attempts/report/attempt_001/report.json"
        write_json(report_json, manifest)
        suggestion = follow_up["suggestions"][0]
        report_md = report_json.with_suffix(".md")
        report_md.write_text(
            "\n".join([
                "# 报告",
                "",
                "## 新颖性",
                "",
                "## 创造性",
                "",
                "## 检索",
                "",
                "### 4.4 后续检索建议",
                "",
                "#### ordinary-gap",
                "",
                "目标特征：F1",
                "",
                "中文检索式：",
                "",
                "```text",
                suggestion["query_zh"],
                "```",
                "",
                "英文检索式：",
                "",
                "```text",
                suggestion["query_en"],
                "```",
                "",
                "## 最终结论",
                "",
                "<!-- REPORT_END -->",
                "",
            ]),
            encoding="utf-8",
        )
        errors: list[str] = []
        VALIDATOR.validate_report_markdown(report_md, errors, state=fixture.state, task_dir=fixture.root, strict=True)
        self.assertEqual(errors, [])

    def test_discover_context_is_read_only_then_prepare_render_and_validate_published_report(self) -> None:
        fixture = make_workspace(
            self.root,
            compare_specs=[],
            judge_overrides={
                "rejection_type": "no_prior_art",
                "missing_features": ["F1"],
                "claim_results": [{"claim_number": 1, "compare_doc_ids": [], "missing_features": ["F1"]}],
            },
            state_overrides={
                "running_tasks": [{
                    "task_key": "report",
                    "agent": "report",
                    "attempt_id": "attempt_001",
                    "attempt_dir": "attempts/report/attempt_001",
                    "output_file": "attempts/report/attempt_001/report.md",
                    "input_files": ["task_info.json"],
                    "status": "running",
                }],
            },
        )
        state_before = (fixture.root / "workflow_state.json").read_bytes()
        selected_before = {
            path: path.read_bytes()
            for path in fixture.root.glob("attempts/*/attempt_001/result.json")
        }
        context = PREPARER.discover_follow_up_context(
            fixture.root,
            "attempt_001",
            attempt_dir="attempts/report/attempt_001",
        )
        self.assertEqual(context["follow_up_search"], {
            "required": True,
            "reason": "no_usable_comparison",
            "suggestions": [],
        })
        self.assertEqual(context["target_features"], ["F1"])
        self.assertFalse((fixture.root / "attempts/report/attempt_001/report.json").exists())
        self.assertEqual((fixture.root / "workflow_state.json").read_bytes(), state_before)
        self.assertEqual(
            selected_before,
            {path: path.read_bytes() for path in fixture.root.glob("attempts/*/attempt_001/result.json")},
        )

        cli = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts/prepare_report_manifest.py"),
                "--workspace-root",
                str(fixture.root),
                "--attempt-id",
                "attempt_001",
                "--attempt-dir",
                "attempts/report/attempt_001",
                "--follow-up-context",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(cli.returncode, 0, cli.stderr)
        self.assertEqual(json.loads(cli.stdout), context)
        self.assertFalse((fixture.root / "attempts/report/attempt_001/report.json").exists())

        follow_up = query_payload(
            context["target_features"],
            reason=context["follow_up_search"]["reason"],
            purpose="缺失的传感器关系",
        )
        report_base = base_manifest(fixture)
        report_base.update({
            "patent_title": "传感器控制方法",
            "final_recommendation": "需要进一步核实",
            "novelty_conclusion": "未确认",
            "inventive_step_conclusion": "未确认",
            "follow_up_search": follow_up,
        })
        prepared = PREPARER.prepare_report_manifest(
            fixture.root,
            "attempt_001",
            base_manifest=report_base,
            dry_run=False,
        )
        self.assertEqual(prepared["status"], "prepared")
        report_json = fixture.root / prepared["output_file"]
        self.assertTrue(report_json.is_file())
        report_md = CONVERTER.convert_file(report_json)
        report_md.write_text(
            report_md.read_text(encoding="utf-8").rstrip() + "\n\n<!-- REPORT_END -->\n",
            encoding="utf-8",
        )
        errors: list[str] = []
        VALIDATOR.validate_report_markdown(
            report_md,
            errors,
            state=fixture.state,
            task_dir=fixture.root,
            strict=True,
        )
        self.assertEqual(errors, [])

    def test_query_syntax_rules_and_canonical_round_trip(self) -> None:
        valid = [
            ("TACD:((电池 OR 蓄电池) S 模块)", "zh"),
            ("TACD:(传感器 P 控制器)", "zh"),
            ("TACD:(数据 3D 信号)", "zh"),
            ("TACD:((adapt? OR adjust+) 2W (control# OR module+))", "en"),
            ("TACD:(sensor P controller)", "en"),
            ("TACD:((energy 1W storage))", "en"),
        ]
        for expression, language in valid:
            with self.subTest(expression=expression):
                self.assertEqual(SUGGESTIONS.validate_search_expression(expression, language), expression)

        self.assertEqual(
            SUGGESTIONS.validate_search_expression("TACD:(energy-storage)", "en"),
            "TACD:((energy 1W storage))",
        )
        self.assertTrue(SUGGESTIONS.expression_is_valid("TACD:((电池 S (管理 OR 模块)))", "zh"))
        self.assertTrue(SUGGESTIONS.expression_is_valid("TACD:(sensor 2W 5G)", "en"))

        invalid = [
            ("TACD:(电池 S (管理 AND 模块))", "zh"),
            ("TACD:(battery 2W (control AND module))", "en"),
            ("TACD:(sensor * controller)", "en"),
            ("TACD:(battery)", "zh"),
        ]
        for expression, language in invalid:
            with self.subTest(expression=expression):
                self.assertFalse(SUGGESTIONS.expression_is_valid(expression, language))


if __name__ == "__main__":
    unittest.main()
