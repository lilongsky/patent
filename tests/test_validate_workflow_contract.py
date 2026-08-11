import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "validate_workflow_contract.py"
SPEC = importlib.util.spec_from_file_location("validate_workflow_contract", SCRIPT)
VALIDATOR = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(VALIDATOR)


def search_query(purpose, source, terms, term_source):
    return {
        "purpose": purpose,
        "expression_source": source,
        "basis_feature_ids": ["F1", "F2"],
        "term_groups": [{"terms": terms, "source": term_source}],
        "mandatory_terms_not_in_feature": [],
        "cql": " AND ".join(f'ta="{term}"' for term in terms),
        "total_results": 10,
        "accepted": True,
    }


def valid_search_result():
    return {
        "search_goal": "novelty_search",
        "search_queries": {"epo": [
            search_query("machine_translation_proximity", "translation_variants_en", ["blood relationship", "grammar"], "F1.translation_variants_en"),
            search_query("native_expression_proximity", "feature_native_en+synonyms_en", ["data lineage", "syntax analysis"], "F1.synonyms_en"),
            search_query("functional_chain", "atomic_features+technical_problem", ["keyword type", "table relationship"], "F1.feature_native_en"),
        ]},
        "query_diversity": {
            "machine_translation_track_attempted": True,
            "native_expression_track_attempted": True,
            "functional_chain_track_attempted": True,
            "claim_scope_recall_query_present": True,
            "narrowing_terms_required_by_all_accepted_queries": [],
        },
    }


def valid_screen_result():
    return {
        "search_goal": "novelty_search",
        "novelty_stop_blocker": False,
        "coverage_observations": {
            "machine_translation_track_attempted": True,
            "machine_translation_track_accepted": True,
            "native_expression_track_attempted": True,
            "native_expression_track_accepted": True,
            "functional_chain_track_attempted": True,
            "functional_chain_track_accepted": True,
            "claim_scope_recall_query_present": True,
            "narrowing_terms_required_by_all_accepted_queries": [],
            "ungrounded_covered_feature_ids": [],
        },
    }


class RetrievalContractValidationTest(unittest.TestCase):
    def test_feature_requires_machine_translation_variants(self):
        errors = []
        VALIDATOR.validate_feature_result(Path("feature.json"), {
            "atomic_features": [{"id": "F1", "translation_variants_en": ["one"]}],
        }, errors)
        self.assertTrue(any("requires 2-5 translation_variants_en" in error for error in errors))

    def test_search_accepts_distinct_machine_native_and_functional_tracks(self):
        errors = []
        VALIDATOR.validate_search_result(Path("search.json"), valid_search_result(), errors)
        self.assertEqual(errors, [])

    def test_search_rejects_missing_machine_translation_track(self):
        result = valid_search_result()
        result["search_queries"]["epo"] = [
            query for query in result["search_queries"]["epo"]
            if query["purpose"] != "machine_translation_proximity"
        ]
        result["query_diversity"]["machine_translation_track_attempted"] = False
        errors = []
        VALIDATOR.validate_search_result(Path("search.json"), result, errors)
        self.assertTrue(any("missing machine_translation_proximity" in error for error in errors))

    def test_search_rejects_identical_machine_and_native_terms(self):
        result = valid_search_result()
        result["search_queries"]["epo"][1]["term_groups"][0]["terms"] = ["blood relationship", "grammar"]
        errors = []
        VALIDATOR.validate_search_result(Path("search.json"), result, errors)
        self.assertTrue(any("identical core terms" in error for error in errors))

    def test_search_rejects_machine_track_with_native_source(self):
        result = valid_search_result()
        result["search_queries"]["epo"][0]["term_groups"][0]["source"] = "F1.synonyms_en"
        errors = []
        VALIDATOR.validate_search_result(Path("search.json"), result, errors)
        self.assertTrue(any("machine track term_groups" in error for error in errors))

    def test_search_rejects_declared_term_missing_from_cql(self):
        result = valid_search_result()
        result["search_queries"]["epo"][0]["cql"] = "ta=unrelated"
        errors = []
        VALIDATOR.validate_search_result(Path("search.json"), result, errors)
        self.assertTrue(any("does not use it in cql" in error for error in errors))

    def test_screen_requires_blocker_when_expression_track_not_accepted(self):
        result = valid_screen_result()
        result["coverage_observations"]["machine_translation_track_accepted"] = False
        errors = []
        VALIDATOR.validate_screen_result(Path("screen.json"), result, errors)
        self.assertTrue(any("requires novelty_stop_blocker=true" in error for error in errors))

    def test_screen_allows_incomplete_track_with_explicit_blocker(self):
        result = valid_screen_result()
        result["coverage_observations"]["machine_translation_track_accepted"] = False
        result["novelty_stop_blocker"] = True
        errors = []
        VALIDATOR.validate_screen_result(Path("screen.json"), result, errors)
        self.assertEqual(errors, [])

    def test_screen_requires_blocker_when_narrowing_term_monopolizes_queries(self):
        result = valid_screen_result()
        result["coverage_observations"]["claim_scope_recall_query_present"] = False
        result["coverage_observations"]["narrowing_terms_required_by_all_accepted_queries"] = ["implementation proxy"]
        errors = []
        VALIDATOR.validate_screen_result(Path("screen.json"), result, errors)
        self.assertTrue(any("requires novelty_stop_blocker=true" in error for error in errors))


class TaskWorkspaceValidationTest(unittest.TestCase):
    def make_task(self, attempt_status="completed", selected="attempt_001"):
        root = Path(self.tempdir.name)
        attempt_dir = root / "attempts" / "fetch_paper_001" / "attempt_001"
        artifact = attempt_dir / "artifacts" / "fulltext.md"
        artifact.parent.mkdir(parents=True)
        artifact.write_text("verified paper text", encoding="utf-8")

        output = attempt_dir / "result.json"
        paper_text = "verified paper text"
        output.write_text(json.dumps({
            "task_key": "fetch:paper_001",
            "attempt_id": "attempt_001",
            "task_id": "test-task",
            "mode": "paper_doi",
            "doc_id": "NPL:paper_001",
            "external_doc_id": "paper_001",
            "source_type": "scholar_paper",
            "doi": "{doi}",
            "title": "Test Paper",
            "status": "success",
            "method": "annas_article_download_ocr",
            "downloaded_file": "downloads/paper.pdf",
            "char_count": len(paper_text),
            "identity_check": {
                "status": "passed",
                "expected_title": "Test Paper",
                "observed_title": "Test Paper",
                "observed_doi": "{doi}",
                "evidence": "header",
            },
            "attempts": [{"source": "annas_article_download", "status": "success"}],
            "error_code": None,
            "error": None,
            "file_path": str(artifact.relative_to(root)),
        }), encoding="utf-8")

        state = {
            "contract_version": 5,
            "search_source_priority": {
                "status": "resolved",
                "preferred": "patent",
                "fallback": "paper",
                "basis": "feature_recommendation",
            },
            "search_gap_exists": False,
            "search_gap_source_files": [],
            "gap_source_routes": {},
            "search_loops": {"gap_search": {"status": "not_started"}},
            "paper_search_loops": {"gap_search": {"status": "not_started"}},
            "tasks": {
                "fetch:paper_001": {
                    "agent": "fetch",
                    "selected_attempt": selected,
                    "attempts": [{
                        "attempt_id": "attempt_001",
                        "attempt_dir": str(attempt_dir.relative_to(root)),
                        "output_file": str(output.relative_to(root)),
                        "artifact_files": [str(artifact.relative_to(root))],
                        "status": attempt_status,
                    }],
                }
            },
            "running_tasks": [],
        }
        (root / "workflow_state.json").write_text(json.dumps(state), encoding="utf-8")
        return root

    def add_judge(self, root):
        output = root / "attempts" / "judge" / "attempt_001" / "result.json"
        output.parent.mkdir(parents=True)
        output.write_text(json.dumps({
            "task_key": "judge",
            "attempt_id": "attempt_001",
        }), encoding="utf-8")
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["judge"] = {
            "agent": "judge",
            "selected_attempt": "attempt_001",
            "attempts": [{
                "attempt_id": "attempt_001",
                "attempt_dir": "attempts/judge/attempt_001",
                "output_file": "attempts/judge/attempt_001/result.json",
                "artifact_files": [],
                "status": "completed",
            }],
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")

    def add_retrieval_task(self, root, attempt_id="attempt_001", result=None):
        task_key = "search:round_001"
        output = root / "attempts" / "search_round_001" / attempt_id / "result.json"
        output.parent.mkdir(parents=True)
        payload = {"task_key": task_key, "attempt_id": attempt_id}
        payload.update(result or {})
        output.write_text(json.dumps(payload), encoding="utf-8")
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"][task_key] = {
            "agent": "search",
            "selected_attempt": attempt_id,
            "attempts": [{
                "attempt_id": attempt_id,
                "attempt_dir": str(output.parent.relative_to(root)),
                "output_file": str(output.relative_to(root)),
                "artifact_files": [],
                "status": "completed",
            }],
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tempdir.cleanup()

    def test_completed_selected_paper_attempt_passes(self):
        self.assertEqual(VALIDATOR.validate_task_workspace(self.make_task()), [])

    def test_state_require_ocr_rejects_pypdf_override_after_dual_failure(self):
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["fetch:paper_001"]["attempts"][0]["require_ocr"] = True
        result_path = root / "attempts/fetch_paper_001/attempt_001/result.json"
        result = json.loads(result_path.read_text(encoding="utf-8"))
        result["require_ocr"] = True
        result["attempts"] = [
            {"source": "annas_article_download", "status": "success"},
            {"source": "paddleocr_vl", "status": "failed"},
            {"source": "deepseek_ocr_2", "status": "failed", "error": "permission_denied"},
            {"source": "pypdf", "status": "success"},
        ]
        result_path.write_text(json.dumps(result), encoding="utf-8")
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("successful OCR source" in error for error in errors))

    def test_report_markdown_requires_real_line_breaks(self):
        root = self.make_task()
        (root / "attempts" / "report" / "attempt_001").mkdir(parents=True)
        report = root / "report.md"
        report.write_text("# Report\n\nBody", encoding="utf-8")
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["report"] = {
            "agent": "report",
            "selected_attempt": "attempt_001",
            "attempts": [{
                "attempt_id": "attempt_001",
                "attempt_dir": "attempts/report/attempt_001",
                "output_file": "report.md",
                "artifact_files": [],
                "status": "completed",
            }],
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

        report.write_text(r"# Report\n\nBody", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("real line breaks" in error for error in errors))

        wrappers = [
            json.dumps({"result": "# Report\n\nBody"}, indent=2),
            "\n".join(json.dumps({"result": "# Report\n\nBody"}) for _ in range(3)),
        ]
        for wrapper in wrappers:
            with self.subTest(wrapper=wrapper):
                report.write_text(wrapper, encoding="utf-8")
                errors = VALIDATOR.validate_task_workspace(root)
                self.assertTrue(any("not JSON/JSONL" in error for error in errors))

    def test_pending_priority_passes_before_search_starts(self):
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["search_source_priority"] = {
            "status": "pending", "preferred": None, "fallback": None, "basis": None,
        }
        state["tasks"] = {}
        state_path.write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_contract_four_keeps_legacy_gap_routing(self):
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["contract_version"] = 4
        state.pop("gap_source_routes")
        state["search_gap_exists"] = True
        state["search_loops"]["gap_search"] = {"status": "running"}
        state_path.write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_selected_running_attempt_fails(self):
        errors = VALIDATOR.validate_task_workspace(
            self.make_task(attempt_status="running")
        )
        self.assertTrue(any("selects non-completed attempt" in error for error in errors))

    def test_unregistered_running_attempt_fails(self):
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["running_tasks"] = [{
            "task_key": "fetch:paper_002",
            "agent": "fetch",
            "attempt_id": "attempt_001",
            "attempt_dir": "attempts/fetch_paper_002/attempt_001",
            "output_file": "attempts/fetch_paper_002/attempt_001/result.json",
            "input_files": [],
            "status": "running",
        }]
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("is not registered in tasks" in error for error in errors))

    def test_selected_gap_signal_requires_search_gap_exists(self):
        root = self.make_task()
        self.add_judge(root)
        compare = root / "attempts" / "compare_D1" / "attempt_001" / "result.json"
        compare.parent.mkdir(parents=True)
        compare.write_text(json.dumps({
            "confirmed_partial": False,
            "gap_features_for_search": ["F4"],
        }), encoding="utf-8")
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["rounds"] = {
            "R1": {"selected_a_result_file": "attempts/compare_D1/attempt_001/result.json"}
        }
        state["search_loops"]["novelty_search"] = {
            "status": "completed",
            "termination_reason": "stagnation_with_incomplete_coverage",
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("selected results expose a search gap" in error for error in errors))

    def test_judge_requires_fallback_after_preferred_gap_stagnates(self):
        root = self.make_task()
        self.add_judge(root)
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["search_gap_exists"] = True
        state["search_gap_source_files"] = ["attempts/compare_D1/attempt_001/result.json"]
        state["gap_source_routes"] = {
            "gap_route_001": {
                "status": "running",
                "target_feature_ids": ["F4"],
                "source_files": ["attempts/compare_D1/attempt_001/result.json"],
                "preferred": "patent",
                "fallback": "paper",
                "confidence": "high",
                "reason_codes": ["device_structure_or_relationship"],
                "source_progress": {"patent": "completed", "paper": "not_started"},
                "completion_reason": None,
            }
        }
        state["search_loops"]["gap_search"] = {
            "status": "completed",
            "termination_reason": "stagnation_with_incomplete_coverage",
        }
        state["paper_search_loops"]["gap_search"] = {"status": "not_needed"}
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("judge started before gap route" in error for error in errors))

    def test_gap_route_overrides_global_priority(self):
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["search_gap_exists"] = True
        state["search_gap_source_files"] = ["attempts/compare_D1/attempt_001/result.json"]
        state["gap_source_routes"] = {
            "gap_route_001": {
                "status": "running",
                "target_feature_ids": ["F7"],
                "source_files": ["attempts/compare_D1/attempt_001/result.json"],
                "preferred": "paper",
                "fallback": "patent",
                "confidence": "high",
                "reason_codes": ["algorithm_or_mathematical_mechanism"],
                "source_progress": {"paper": "not_started", "patent": "running"},
                "completion_reason": None,
            }
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("fallback patent started before preferred paper" in error for error in errors))

    def test_patent_gap_route_can_override_global_paper_priority(self):
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["search_source_priority"].update({"preferred": "paper", "fallback": "patent"})
        state["search_gap_exists"] = True
        state["search_gap_source_files"] = ["attempts/compare_D1/attempt_001/result.json"]
        state["gap_source_routes"] = {
            "gap_route_001": {
                "status": "running",
                "target_feature_ids": ["F9"],
                "source_files": ["attempts/compare_D1/attempt_001/result.json"],
                "preferred": "patent",
                "fallback": "paper",
                "confidence": "high",
                "reason_codes": ["engineering_control_or_integration"],
                "source_progress": {"patent": "running", "paper": "not_started"},
                "completion_reason": None,
            }
        }
        state["search_loops"]["gap_search"] = {"status": "running"}
        state_path.write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_paper_priority_applies_to_novelty_search(self):
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["search_source_priority"].update({"preferred": "paper", "fallback": "patent"})
        state["paper_search_loops"]["novelty_search"] = {"status": "not_started"}
        state["search_loops"]["novelty_search"] = {"status": "running"}
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("fallback patent novelty_search started" in error for error in errors))

    def test_fallback_not_needed_requires_coverage_reason(self):
        root = self.make_task()
        self.add_judge(root)
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["search_gap_exists"] = True
        state["search_gap_source_files"] = ["attempts/compare_D1/attempt_001/result.json"]
        state["gap_source_routes"] = {
            "gap_route_001": {
                "status": "completed",
                "target_feature_ids": ["F4"],
                "source_files": ["attempts/compare_D1/attempt_001/result.json"],
                "preferred": "patent",
                "fallback": "paper",
                "confidence": "high",
                "reason_codes": ["device_structure_or_relationship"],
                "source_progress": {"patent": "completed", "paper": "not_needed"},
                "completion_reason": None,
            }
        }
        state["search_loops"]["gap_search"] = {
            "status": "completed",
            "coverage_complete": True,
        }
        state["paper_search_loops"]["gap_search"] = {"status": "not_needed"}
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("completion_reason" in error for error in errors))

    def test_gap_search_cannot_start_without_route(self):
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["search_gap_exists"] = True
        state["search_loops"]["gap_search"] = {"status": "running"}
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("before gap_source_routes resolved" in error for error in errors))

    def test_low_confidence_gap_route_uses_global_default(self):
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["search_gap_exists"] = True
        state["search_gap_source_files"] = ["attempts/compare_D1/attempt_001/result.json"]
        state["gap_source_routes"] = {
            "gap_route_001": {
                "status": "resolved",
                "target_feature_ids": ["F4", "F7"],
                "source_files": ["attempts/compare_D1/attempt_001/result.json"],
                "preferred": "paper",
                "fallback": "patent",
                "confidence": "low",
                "reason_codes": ["mixed_or_uncertain_default"],
                "source_progress": {"paper": "not_started", "patent": "not_started"},
                "completion_reason": None,
            }
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("low confidence must use search_source_priority" in error for error in errors))

    def test_new_retrieval_attempt_requires_contract_version(self):
        root = self.make_task()
        self.add_retrieval_task(root)
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("retrieval_contract_version 2 required" in error for error in errors))

    def test_legacy_retrieval_attempt_remains_immutable_and_valid(self):
        root = self.make_task()
        self.add_retrieval_task(root, attempt_id="attempt_legacy_001")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_attempt_output_cannot_escape_workspace(self):
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["fetch:paper_001"]["attempts"][0]["output_file"] = "../outside.json"
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("path escapes workspace" in error for error in errors))

    def test_fetch_success_artifact_must_stay_in_attempt_dir(self):
        root = self.make_task()
        outside = root / "outside.md"
        outside.write_text("verified paper text", encoding="utf-8")
        result_path = root / "attempts" / "fetch_paper_001" / "attempt_001" / "result.json"
        result = json.loads(result_path.read_text(encoding="utf-8"))
        result["file_path"] = "outside.md"
        result_path.write_text(json.dumps(result), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("success artifact must stay inside attempt_dir" in error for error in errors))


    def test_reply_v1_coordinator_cleanup_exclusivity_marker(self):
        """Verify the coordinator Reply V1 boundary explicitly forbids coordinator-side unlink of old deliveries."""
        ref_text = (VALIDATOR.ROOT / ".claude/skills/patent-workflow/references/reply-office-action.md").read_text(encoding="utf-8")
        self.assertIn("协调者交付边界", ref_text)
        self.assertIn("协调者绝对不得直接 unlink、删除、清理或覆盖任何旧 attempt-local 输出", ref_text)
        self.assertIn("删除/清理**仅**由", ref_text)
        self.assertIn("验证当前 reply candidate 的轮次、outcome、路径和哈希后执行", ref_text)
        coordinator_text = (VALIDATOR.ROOT / ".claude/agents/coordinator.md").read_text(encoding="utf-8")
        self.assertIn("协调者交付边界", coordinator_text)
        self.assertIn("协调者绝对不得直接 unlink", coordinator_text)

    def test_reply_v1_claim_anchor_coordinator_contract(self):
        """The helper lifecycle is state-bound before an amendment agent may run."""
        text = (VALIDATOR.ROOT / ".claude/agents/coordinator.md").read_text(encoding="utf-8")
        for marker in (
            "scripts/claim_anchor.py",
            "--task-key",
            "--attempt-id",
            "input_files",
            "artifact_files",
            "claim_anchor_file",
            "claim_anchor_sha256",
            "不得启动 agent 或选择结果",
        ):
            self.assertIn(marker, text)


    def test_reply_v1_task_completed_requires_selected_attempt(self):
        """Reply V1 task status=completed without selected_attempt must fail validation."""
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["amendment-review:oa_03"] = {
            "agent": "amendment-review",
            "reply_round_id": "oa_03_reply",
            "attempts": [{
                "attempt_id": "attempt_001", "status": "completed",
                "attempt_dir": "attempts/amendment_review_oa_03/attempt_001",
                "output_file": "attempts/amendment_review_oa_03/attempt_001/result.json",
            }],
            "status": "completed",
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("status=completed must have selected_attempt" in error for error in errors),
                        "completed reply V1 task without selected_attempt must fail")

    def test_reply_v1_task_failed_without_selection_is_valid(self):
        """Reply V1 task status=failed without selected_attempt is valid (failed no-selection)."""
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["reply-review:oa_03"] = {
            "agent": "reply-review",
            "reply_round_id": "oa_03_reply",
            "attempts": [{
                "attempt_id": "attempt_001", "status": "failed",
                "attempt_dir": "attempts/reply_review_oa_03/attempt_001",
                "output_file": "attempts/reply_review_oa_03/attempt_001/result.json",
            }],
            "status": "failed",
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertFalse(any("status=completed must have selected_attempt" in error for error in errors),
                         "failed reply V1 task without selected_attempt must pass")

    def test_reply_v1_task_without_status_is_legacy_valid(self):
        """Reply V1 task without explicit status must not be rejected."""
        root = self.make_task()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["reply:oa_03"] = {
            "agent": "reply",
            "reply_round_id": "oa_03_reply",
            "attempts": [{
                "attempt_id": "attempt_001", "status": "completed",
                "attempt_dir": "attempts/reply_oa_03/attempt_001",
                "output_file": "attempts/reply_oa_03/attempt_001/result.md",
                "delivery_file": "reply_rounds/oa_03_reply/oa_03_office_action_response.md",
            }],
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertFalse(any("status=completed must have selected_attempt" in error for error in errors),
                         "legacy task without status must not be rejected")

    def test_amendment_review_paired_enum_rules(self):
        """Verify the amendment-review agent prompt states all allowed claims_basis/hypothesis pairs."""
        text = (VALIDATOR.ROOT / ".claude/agents/amendment-review.md").read_text(encoding="utf-8")
        self.assertIn("`claims_basis.kind` 与 `hypothesis.status` 的允许配对", text)
        self.assertIn("`claims_basis.kind = authoritative` 仅可与 `hypothesis.status`", text)
        self.assertIn("`claims_basis.kind = hypothetical` 仅可与 `hypothesis.status = unique` 配对", text)
        self.assertIn("`hypothesis.status = unique` 仅在 agent 实际采纳", text)
        self.assertIn("{claim_number, full_text}", text)


if __name__ == "__main__":
    unittest.main()
