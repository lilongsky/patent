import importlib.util
import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from tests.test_validate_workflow_contract import m4_fixture


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("workflow_validation_v2", ROOT / "scripts/validate_workflow_contract.py")
VALIDATOR = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(VALIDATOR)
ASSEMBLER_SPEC = importlib.util.spec_from_file_location("assemble_search_v3_draft", ROOT / "scripts" / "assemble_search_v3_draft.py")
ASSEMBLER = importlib.util.module_from_spec(ASSEMBLER_SPEC)
assert ASSEMBLER_SPEC.loader is not None
ASSEMBLER_SPEC.loader.exec_module(ASSEMBLER)


class WorkflowValidationV2Test(unittest.TestCase):
    def test_receipt_has_stable_rule_ids_and_json_mode_is_machine_only(self):
        issue = VALIDATOR._validation_issue("warning", "query expression_source mismatch")
        self.assertEqual(issue["rule_id"], "VC-EXPRESSION-SOURCE")
        self.assertEqual(VALIDATOR._receipt_rule_id("EPO abstract pointer is not exact"), "VC-EPO-ABSTRACT-POINTER")
        self.assertEqual(VALIDATOR._receipt_severity("unknown fields x_extra"), "note")
        self.assertEqual(VALIDATOR._receipt_severity("unknown fields x_status_note, x_hash_hint"), "note")
        self.assertEqual(VALIDATOR._receipt_severity("status unknown fields"), "warning")
        self.assertEqual(VALIDATOR._receipt_severity("term_groups/expression_source mismatch"), "warning")
        self.assertEqual(VALIDATOR._receipt_severity("unaccepted probe has no materialize"), "warning")
        self.assertEqual(VALIDATOR._receipt_severity("same ID set but ordering differs"), "warning")
        self.assertEqual(VALIDATOR._receipt_severity("PatSnap ranking ordering differs but the ranking identity set is unchanged"), "warning")
        self.assertEqual(VALIDATOR._receipt_severity("P002 calls ordering differs from zh, machine, native within a phase"), "warning")

    def test_cli_json_stdout_is_one_receipt_and_includes_revision(self):
        completed = subprocess.run(
            ["python3", str(ROOT / "scripts" / "validate_workflow_contract.py"), "--json"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
        receipt = json.loads(completed.stdout)
        self.assertEqual(completed.stdout.count("\n"), 1)
        self.assertEqual(receipt["schema_revision"], "1")
        self.assertIn("build", receipt["validator"])
        self.assertTrue(all("rule_id" in issue for issue in receipt["diagnostics"]))

    def test_cli_task_json_stdout_is_one_receipt(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "workflow_state.json").write_text(json.dumps({"contract_version": 4, "tasks": {}, "running_tasks": []}), encoding="utf-8")
            completed = subprocess.run(
                ["python3", str(ROOT / "scripts" / "validate_workflow_contract.py"), "--task", str(root), "--json"],
                cwd=ROOT,
                check=False,
                capture_output=True,
                text=True,
            )
            receipt = json.loads(completed.stdout)
            self.assertEqual(completed.stdout.count("\n"), 1)
            self.assertIn("hard", receipt)

    def test_cli_json_missing_action_parameter_is_one_hard_receipt(self):
        completed = subprocess.run(
            ["python3", str(ROOT / "scripts" / "validate_workflow_contract.py"), "--json", "--patsnap-query", "missing.json"],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        receipt = json.loads(completed.stdout)
        self.assertEqual(completed.stdout.count("\n"), 1)
        self.assertEqual(completed.returncode, 1)
        self.assertTrue(any("CLI precondition" in item["message"] for item in receipt["hard"]))

    def test_cli_json_action_only_receipt_is_written(self):
        with tempfile.TemporaryDirectory() as raw:
            receipt_path = Path(raw) / "receipt.json"
            completed = subprocess.run(
                ["python3", str(ROOT / "scripts" / "validate_workflow_contract.py"), "--json", "--patsnap-query", "missing.json", "--receipt", str(receipt_path)],
                cwd=ROOT,
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(completed.returncode, 1)
            self.assertTrue(receipt_path.is_file())
            self.assertEqual(json.loads(completed.stdout), json.loads(receipt_path.read_text(encoding="utf-8")))

    def test_unknown_business_extension_warns_and_known_validation_continues(self):
        query = {
            "query_id": "q1", "status": "producer-note", "x_extra": "forward-compatible",
            "scope": {"gap_route_id": "r1", "language": "zh", "purpose": "gap_feature_proximity", "target_feature_ids": ["F1"]},
            "query_text": "TACD:(特征一)", "expression_source": "feature_cn", "term_groups": [],
        }
        errors = []
        parsed = VALIDATOR._v3_validate_query(Path("query.json"), query, {"F1": {"feature_cn": "特征一"}}, "r1", {"F1"}, errors)
        self.assertIsNone(parsed)
        self.assertTrue(any("unknown fields status" in error and VALIDATOR._receipt_severity(error) == "warning" for error in errors))
        self.assertTrue(any("query fields are invalid" in error and VALIDATOR._receipt_severity(error) == "hard" for error in errors))

    def test_real_search_result_expression_label_warning_but_missing_term_hard(self):
        def query(purpose, source, term, cql):
            return {
                "purpose": purpose,
                "expression_source": source,
                "basis_feature_ids": ["F1"],
                "term_groups": [{"source": "F1.translation_variants_en", "terms": [term]}],
                "mandatory_terms_not_in_feature": [],
                "accepted": False,
                "cql": cql,
            }

        result = {
            "search_goal": "novelty_search",
            "search_queries": {"epo": [
                query("machine_translation_proximity", "feature_native_en", "translated", "TA=translated"),
                query("native_expression_proximity", "feature_native_en+synonyms_en", "native", "TA=native"),
                query("functional_chain", "feature_native_en+synonyms_en", "chain", "TA=chain"),
            ]},
            "query_diversity": {
                "machine_translation_track_attempted": True,
                "native_expression_track_attempted": True,
                "functional_chain_track_attempted": True,
                "claim_scope_recall_query_present": False,
                "narrowing_terms_required_by_all_accepted_queries": [],
            },
        }
        errors = []
        VALIDATOR.validate_search_result(Path("search.json"), result, errors)
        expression_errors = [error for error in errors if "machine_translation_proximity expression_source" in error]
        self.assertTrue(expression_errors)
        self.assertTrue(all(VALIDATOR._receipt_severity(error) == "warning" for error in expression_errors))
        result["search_queries"]["epo"][0]["cql"] = "TA=other"
        errors = []
        VALIDATOR.validate_search_result(Path("search.json"), result, errors)
        self.assertTrue(any("does not use it in cql" in error and VALIDATOR._receipt_severity(error) == "hard" for error in errors))
        result["search_queries"]["epo"][0]["cql"] = "TA=translated"
        result["search_queries"]["epo"][0]["basis_feature_ids"] = ["F1", "F2", "F3", "F4"]
        errors = []
        VALIDATOR.validate_search_result(Path("search.json"), result, errors)
        self.assertTrue(any("more than three semantic basis features" in error and VALIDATOR._receipt_severity(error) == "warning" for error in errors))

    def test_real_v3_target_order_is_advisory_when_set_is_same(self):
        feature_map = {
            "F1": {"id": "F1", "feature_cn": "特征一"},
            "F2": {"id": "F2", "feature_cn": "特征二"},
        }
        query = {
            "query_id": "q1",
            "scope": {"gap_route_id": "r1", "language": "zh", "purpose": "gap_technical_relation", "target_feature_ids": ["F2", "F1"]},
            "query_text": "TACD:(特征二 $SEN 特征一)",
            "expression_source": "feature_cn",
            "term_groups": [
                {"target_feature_id": "F2", "terms": ["特征二"], "source": "F2.feature_cn"},
                {"target_feature_id": "F1", "terms": ["特征一"], "source": "F1.feature_cn"},
            ],
        }
        errors = []
        VALIDATOR._v3_validate_query(Path("query.json"), query, feature_map, "r1", {"F1", "F2"}, errors)
        self.assertTrue(any("ordering differs" in error for error in errors))
        self.assertTrue(all(VALIDATOR._receipt_severity(error) == "warning" for error in errors if "ordering differs" in error))

    def test_v3_preflight_four_semantic_targets_is_advisory(self):
        feature_map = {f"F{i}": {"id": f"F{i}", "feature_cn": f"特征{i}"} for i in range(1, 5)}
        query = {
            "query_id": "q1",
            "scope": {"gap_route_id": "r1", "language": "zh", "purpose": "gap_technical_relation", "target_feature_ids": ["F1", "F2", "F3", "F4"]},
            "query_text": "TACD:(特征1 $SEN 特征2 $SEN 特征3 $SEN 特征4)", "expression_source": "feature_cn",
            "term_groups": [{"target_feature_id": f"F{i}", "terms": [f"特征{i}"], "source": f"F{i}.feature_cn"} for i in range(1, 5)],
        }
        errors = []
        VALIDATOR._v3_validate_query(Path("query.json"), query, feature_map, "r1", set(feature_map), errors)
        advisory = [error for error in errors if "more than three semantic targets" in error]
        self.assertEqual(len(advisory), 1)
        self.assertEqual(VALIDATOR._receipt_severity(advisory[0]), "warning")

    def test_extension_unknown_does_not_skip_substantive_query_validation(self):
        query = {
            "query_id": "q1", "x_extra": "forward-compatible",
            "scope": {"gap_route_id": "r1", "language": "zh", "purpose": "gap_feature_proximity", "target_feature_ids": ["F1"]},
            "query_text": "TACD:(特征一)", "expression_source": "feature_cn", "term_groups": [],
        }
        errors = []
        VALIDATOR._v3_validate_query(Path("query.json"), query, {"F1": {"feature_cn": "特征一"}}, "r1", {"F1"}, errors)
        self.assertTrue(any("unknown fields x_extra" in error for error in errors))
        self.assertTrue(any("query fields are invalid" in error for error in errors))
        self.assertEqual(VALIDATOR._receipt_severity(next(error for error in errors if "unknown fields x_extra" in error)), "note")
        self.assertEqual(VALIDATOR._receipt_severity(next(error for error in errors if "query fields are invalid" in error)), "hard")

    def test_missing_target_term_group_remains_hard_when_expression_label_is_advisory(self):
        query = {
            "query_id": "q1",
            "scope": {"gap_route_id": "r1", "language": "zh", "purpose": "gap_technical_relation", "target_feature_ids": ["F1", "F2"]},
            "query_text": "TACD:(特征一)", "expression_source": "wrong_label",
            "term_groups": [{"target_feature_id": "F1", "terms": ["特征一"], "source": "F1.feature_cn"}],
        }
        errors = []
        VALIDATOR._v3_validate_query(Path("query.json"), query, {"F1": {"feature_cn": "特征一"}, "F2": {"feature_cn": "特征二"}}, "r1", {"F1", "F2"}, errors)
        self.assertTrue(any("cover every target_feature_id" in error for error in errors))
        self.assertEqual(VALIDATOR._receipt_severity(next(error for error in errors if "cover every target_feature_id" in error)), "hard")

    def test_selected_compare_gap_is_effective_before_judge(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            output = root / "attempts/compare/attempt_001/result.json"
            output.parent.mkdir(parents=True)
            output.write_text(json.dumps({"task_key": "compare:D1", "attempt_id": "attempt_001", "feature_matrix": [{"feature_id": "F1", "match_status": "partial"}], "gap_features_for_search": ["F1"]}), encoding="utf-8")
            state = {"tasks": {"compare:D1": {"agent": "compare", "selected_attempt": "attempt_001", "attempts": [{"attempt_id": "attempt_001", "output_file": "attempts/compare/attempt_001/result.json"}]}}, "coverage_gap_exists": False}
            errors = []
            effective = VALIDATOR._derive_effective_coverage_gap(root, state, errors)
            self.assertTrue(effective)
            self.assertTrue(any("contradicts" in error for error in errors))
            VALIDATOR._validate_stage_result("judge", "judge", {"claims_allowable": False, "rejection_type": "novelty"}, Path("judge.json"), errors, coverage_gap=effective)
            self.assertTrue(any("deterministic conclusion" in error for error in errors))

    def test_new_profile_compare_search_direction_does_not_become_coverage_gap(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            output = root / "attempts/compare/attempt_001/result.json"
            output.parent.mkdir(parents=True)
            output.write_text(json.dumps({"task_key": "compare:D1", "attempt_id": "attempt_001", "gap_features_for_search": ["F1"], "re_search_needed": True}), encoding="utf-8")
            state = {
                "validation_contract": {"schema_revision": "r1", "build": "b1"},
                "tasks": {"compare:D1": {"agent": "compare", "selected_attempt": "attempt_001", "attempts": [{"attempt_id": "attempt_001", "output_file": "attempts/compare/attempt_001/result.json"}]}},
                "coverage_gap_exists": False,
                "search_work_pending": True,
            }
            errors = []
            self.assertFalse(VALIDATOR._derive_effective_coverage_gap(root, state, errors))
            self.assertEqual(errors, [])

    def test_compare_partial_disclosure_alone_does_not_create_retrieval_gap(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            output = root / "attempts/compare/attempt_001/result.json"
            output.parent.mkdir(parents=True)
            output.write_text(json.dumps({"task_key": "compare:D1", "attempt_id": "attempt_001", "feature_matrix": [{"feature_id": "F1", "match_status": "partial"}]}), encoding="utf-8")
            state = {"tasks": {"compare:D1": {"agent": "compare", "selected_attempt": "attempt_001", "attempts": [{"attempt_id": "attempt_001", "output_file": "attempts/compare/attempt_001/result.json"}]}}, "coverage_gap_exists": False}
            errors = []
            self.assertFalse(VALIDATOR._derive_effective_coverage_gap(root, state, errors))
            self.assertEqual(errors, [])

    def test_search_work_pending_is_not_coverage_gap_without_quality_obstacle(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            output = root / "attempts/screen/attempt_001/result.json"
            output.parent.mkdir(parents=True)
            result = {
                "task_key": "screen:r1", "attempt_id": "attempt_001", "re_search_needed": True,
                "coverage_observations": {
                    "gap_features_for_search": ["F1"], "unsearched_essential_feature_ids": [],
                    "ungrounded_covered_feature_ids": [], "narrowing_terms_required_by_all_accepted_queries": [],
                },
            }
            output.write_text(json.dumps(result), encoding="utf-8")
            state = {"tasks": {"screen:r1": {"agent": "screen", "selected_attempt": "attempt_001", "attempts": [{"attempt_id": "attempt_001", "output_file": "attempts/screen/attempt_001/result.json"}]}}, "coverage_gap_exists": False, "search_work_pending": True}
            errors = []
            self.assertFalse(VALIDATOR._derive_effective_coverage_gap(root, state, errors))
            self.assertEqual(errors, [])
            result["coverage_observations"]["unsearched_essential_feature_ids"] = ["F1"]
            output.write_text(json.dumps(result), encoding="utf-8")
            errors = []
            self.assertTrue(VALIDATOR._derive_effective_coverage_gap(root, state, errors))

    def test_round_validity_actionability_and_coverage_are_independent(self):
        base = {
            "paper_search_goal": "gap_search", "round_id": "paper_round_001",
            "high_relevance": [], "low_relevance": [], "not_relevant": [],
            "need_fulltext": [], "optional_fulltext": [],
            "is_valid_round": True, "re_search_needed": True,
        }
        errors = []
        VALIDATOR._validate_stage_result("pscreen", "pscreen:round_001", base, Path("pscreen.json"), errors)
        self.assertEqual(VALIDATOR._hard_validation_errors(errors), [])
        base["has_actionable_candidates"] = False
        base["coverage_complete"] = False
        self.assertFalse(base["has_actionable_candidates"])
        self.assertFalse(base["coverage_complete"])
        self.assertTrue(base["is_valid_round"])

    def test_feature_material_recommendations_are_advisory_but_empty_tracks_are_hard(self):
        feature = {
            "retrieval_contract_version": 3,
            "atomic_features": [{
                "id": "F1", "feature_cn": "数据聚合", "synonyms_cn": ["数据聚合"],
                "key_terms_cn": ["数据统计", "日志聚合"],
                "feature_native_en": "data aggregation", "synonyms_en": ["data aggregation"],
                "translation_variants_en": ["data aggregation"],
            }],
        }
        errors = []
        VALIDATOR.validate_feature_result(Path("feature.json"), feature, errors)
        self.assertEqual(VALIDATOR._hard_validation_errors(errors), [])
        self.assertTrue(any("recommends 2-5" in error for error in errors))
        feature["atomic_features"][0]["translation_variants_en"] = []
        feature["atomic_features"][0]["synonyms_en"] = []
        feature["atomic_features"][0]["feature_native_en"] = ""
        errors = []
        VALIDATOR.validate_feature_result(Path("feature.json"), feature, errors)
        self.assertTrue(any("at least one usable translation_variants_en" in error for error in errors))
        self.assertTrue(any("native track" in error for error in errors))
        self.assertTrue(VALIDATOR._hard_validation_errors(errors))

    def test_screen_v3_profile_uses_state_provenance_without_duplicate_manifests(self):
        errors = []
        VALIDATOR._validate_stage_result(
            "screen", "screen", {"retrieval_contract_version": 3,
             "is_valid_round": True, "has_actionable_candidates": True,
             "coverage_complete": False, "summary": "Screened selected search"},
            Path("screen.json"), errors, new_profile=True, task_dir=Path("."))
        self.assertEqual(errors, [])

    def test_new_profile_requires_independent_screen_pscreen_round_fields(self):
        screen_errors = []
        VALIDATOR._validate_stage_result("screen", "screen", {"is_valid_round": True}, Path("screen.json"), screen_errors, new_profile=True)
        self.assertTrue(any("screen has_actionable_candidates" in error for error in screen_errors))
        self.assertTrue(all(VALIDATOR._receipt_severity(error) == "warning" for error in screen_errors))
        pscreen = {
            "paper_search_goal": "gap_search", "round_id": "r1",
            "high_relevance": [], "low_relevance": [], "not_relevant": [],
            "need_fulltext": [], "optional_fulltext": [], "is_valid_round": True,
            "re_search_needed": False, "coverage_observations": {},
            "prior_art_cutoff_date": "20240101",
            "input_manifest": [{"path": "input.json", "sha256": "0" * 64}],
            "evidence_manifest": [{"path": "evidence.json", "sha256": "0" * 64}],
        }
        pscreen_errors = []
        VALIDATOR._validate_stage_result("pscreen", "pscreen", pscreen, Path("pscreen.json"), pscreen_errors, new_profile=True)
        self.assertTrue(any("has_actionable_candidates" in error for error in pscreen_errors))
        self.assertTrue(any("coverage_complete" in error for error in pscreen_errors))
        self.assertEqual(VALIDATOR._receipt_severity(next(error for error in pscreen_errors if "has_actionable_candidates" in error)), "warning")

    def test_new_profile_counters_are_required_but_failed_zero_round_is_allowed(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            state = {
                "contract_version": 4,
                "validation_contract": {"schema_revision": "r1", "build": "b1"},
                "tasks": {"search": {"agent": "search", "attempts": [{
                    "attempt_id": "a1", "status": "failed", "attempt_dir": "attempts/search/a1",
                    "output_file": "attempts/search/a1/result.json", "provider_calls_used": 0,
                    "attempts_used": 1, "completed_substantive_rounds": 0,
                }]}},
                "rounds": {"r1": {}}, "paper_rounds": {}, "running_tasks": [],
            }
            (root / "workflow_state.json").write_text(json.dumps(state), encoding="utf-8")
            errors = VALIDATOR._validate_task_workspace_hard(root)
            self.assertTrue(any("rounds/r1 provider_calls_used is required" in error for error in errors))
            self.assertTrue(any("new profile requires boolean coverage_gap_exists" in error for error in errors))
            self.assertTrue(any("new profile requires boolean search_work_pending" in error for error in errors))
            self.assertFalse(any("cannot count a substantive round" in error for error in errors))
            del state["tasks"]["search"]["attempts"][0]["completed_substantive_rounds"]
            (root / "workflow_state.json").write_text(json.dumps(state), encoding="utf-8")
            errors = VALIDATOR._validate_task_workspace_hard(root)
            self.assertTrue(any("completed_substantive_rounds is required" in error for error in errors))
            self.assertFalse(any("cannot count a substantive round" in error for error in errors))

    def test_coverage_gap_and_search_work_pending_are_independent(self):
        for coverage_gap, work_pending in ((True, False), (False, True), (True, True), (False, False)):
            errors = []
            state = {"coverage_gap_exists": coverage_gap, "search_work_pending": work_pending, "search_gap_exists": not coverage_gap}
            self.assertEqual(VALIDATOR._coverage_gap_exists(state, "state", errors), coverage_gap)
            self.assertEqual(VALIDATOR._search_work_pending(state, "state", errors), work_pending)
            if coverage_gap != state["search_gap_exists"]:
                self.assertEqual(len(errors), 1)
                self.assertEqual(VALIDATOR._receipt_severity(errors[0]), "warning")
            else:
                self.assertEqual(errors, [])

    def test_work_pending_requires_an_actionable_gap_route_in_new_profile(self):
        errors = []
        VALIDATOR.validate_gap_source_routes(
            Path("workflow_state.json"),
            {"search_work_pending": True, "coverage_gap_exists": False, "gap_source_routes": {}, "rounds": {}, "paper_rounds": {}},
            [],
            False,
            errors,
        )
        self.assertTrue(any("search_work_pending=true requires at least one gap_source_route" in error for error in errors))

    def test_reply_namespaces_are_exempt_from_new_profile_retrieval_gates(self):
        reply_keys = (
            "amendment-review:oa_01", "case-document:oa_01:claims",
            "reply:oa_01", "reply-feature:oa_01", "reply-judge:oa_01",
            "reply-compare:oa_01:D1",
        )
        for task_key in reply_keys:
            self.assertTrue(VALIDATOR._is_reply_task_key(task_key), task_key)
            errors = []
            VALIDATOR._validate_stage_result("search", task_key, {}, Path("reply.json"), errors, new_profile=True)
            self.assertEqual(errors, [], task_key)
        self.assertFalse(VALIDATOR._is_reply_task_key("search:r1"))

    def test_optional_fulltext_does_not_clear_unassessed_evidence(self):
        result = {"unassessed": [{"doc_id": "D1"}], "need_fulltext": [], "optional_fulltext": [{"doc_id": "D1"}]}
        self.assertTrue(VALIDATOR.result_has_unavailable_evidence(result))
        result["need_fulltext"] = [{"doc_id": "D1"}]
        self.assertFalse(VALIDATOR.result_has_unavailable_evidence(result))

    def test_legacy_api_returns_only_hard_messages(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            state = root / "workflow_state.json"
            state.write_text(json.dumps({"contract_version": 4, "tasks": {}, "validation_diagnostics": ["x_future is advisory"]}), encoding="utf-8")
            hard = VALIDATOR.validate_task_workspace(root)
            receipt = VALIDATOR.validate_task_workspace_diagnostics(root)
            self.assertNotIn("x_future is advisory", hard)
            self.assertTrue(any(item["message"] == "x_future is advisory" for item in receipt["warnings"] + receipt["notes"]))

    def test_compiler_explicit_anchor_gap_carrier_bundles(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            feature = root / "feature.json"
            output = root / "queries"
            atomic = []
            for index in range(1, 6):
                atomic.append({
                    "id": f"F{index}",
                    "feature_cn": f"技术特征{index}",
                    "key_terms_cn": [f"技术特征{index}"],
                    "translation_variants_en": [f"technical feature {index}"],
                    "synonyms_en": [f"native feature {index}"],
                })
            feature.write_text(json.dumps({"atomic_features": atomic}, ensure_ascii=False), encoding="utf-8")
            errors = VALIDATOR.compile_patsnap_query_suite(
                feature, output, "route_1", ["F1", "F2", "F3", "F4", "F5"],
                anchor_targets=["F1"], gap_targets=["F2", "F3", "F4"], carrier_targets=["F5"],
            )
            self.assertEqual(errors, [])
            queries = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(output.glob("*.json"))]
            self.assertTrue(queries)
            for query in queries:
                targets = query["scope"]["target_feature_ids"]
                self.assertNotIn("F5", targets)
                self.assertLessEqual(len(targets), 3)
                self.assertIn("F1", targets)

    def test_compiler_parts_are_consumable_by_assembler_query_loader(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            feature = root / "feature.json"
            output = root / "queries"
            atomic = [{
                "id": f"F{index}", "feature_cn": f"特征{index}",
                "key_terms_cn": [f"特征{index}"], "translation_variants_en": [f"technical feature {index}"],
                "synonyms_en": [f"native feature {index}"],
            } for index in range(1, 6)]
            feature.write_text(json.dumps({"atomic_features": atomic}, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(VALIDATOR.compile_patsnap_query_suite(feature, output, "r1", [f"F{index}" for index in range(1, 6)], carrier_targets=["F5"]), [])
            loaded = ASSEMBLER.load_query_suite(output, feature, "r1", ["F1", "F2", "F3", "F4"])
            self.assertGreaterEqual(len(loaded), 6)
            self.assertTrue(any("_part_002" in query_id for query_id in (item.get("query_id") for item in loaded.values())))

    def test_compiler_repeats_multiple_anchors_and_covers_union(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            feature = root / "feature.json"
            output = root / "queries"
            atomic = [{
                "id": f"F{index}", "feature_cn": f"特征{index}",
                "key_terms_cn": [f"特征{index}"], "translation_variants_en": [f"technical feature {index}"],
                "synonyms_en": [f"native feature {index}"],
            } for index in range(1, 7)]
            feature.write_text(json.dumps({"atomic_features": atomic}, ensure_ascii=False), encoding="utf-8")
            errors = VALIDATOR.compile_patsnap_query_suite(
                feature, output, "r1", [f"F{index}" for index in range(1, 7)],
                anchor_targets=["F1", "F2"], gap_targets=["F3", "F4", "F5"], carrier_targets=["F6"],
            )
            self.assertEqual(errors, [])
            queries = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(output.glob("*.json"))]
            self.assertTrue(queries)
            union = set()
            for query in queries:
                targets = set(query["scope"]["target_feature_ids"])
                union |= targets
                self.assertTrue({"F1", "F2"} <= targets)
                self.assertLessEqual(len(targets), 3)
                self.assertNotIn("F6", targets)
            self.assertEqual(union, {"F1", "F2", "F3", "F4", "F5"})

    def test_compiler_variant_offset_rotates_stable_material_without_changing_bundle(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            feature = root / "feature.json"
            feature.write_text(json.dumps({"atomic_features": [{
                "id": "F1", "feature_cn": "默认特征", "key_terms_cn": ["第一术语", "第二术语"],
                "synonyms_cn": ["第一同义词", "第二同义词"],
                "translation_variants_en": ["first translated term", "second translated term"],
                "synonyms_en": ["first native term", "second native term"],
                "feature_native_en": "native fallback",
            }]}, ensure_ascii=False), encoding="utf-8")
            out0, out1 = root / "offset0", root / "offset1"
            self.assertEqual(VALIDATOR.compile_patsnap_query_suite(feature, out0, "r1", ["F1"], variant_offset=0), [])
            self.assertEqual(VALIDATOR.compile_patsnap_query_suite(feature, out1, "r1", ["F1"], variant_offset=1), [])
            queries0 = {path.name: json.loads(path.read_text(encoding="utf-8")) for path in out0.glob("*.json")}
            queries1 = {path.name: json.loads(path.read_text(encoding="utf-8")) for path in out1.glob("*.json")}
            self.assertEqual(set(queries0), set(queries1))
            self.assertEqual(
                {name: payload["scope"]["target_feature_ids"] for name, payload in queries0.items()},
                {name: payload["scope"]["target_feature_ids"] for name, payload in queries1.items()},
            )
            self.assertNotEqual(
                {name: payload["term_groups"][0]["terms"] for name, payload in queries0.items()},
                {name: payload["term_groups"][0]["terms"] for name, payload in queries1.items()},
            )

    def test_compiler_rejects_excess_anchors_and_all_carrier_route(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            feature = root / "feature.json"
            atomic = [{
                "id": f"F{index}", "feature_cn": f"特征{index}",
                "key_terms_cn": [f"特征{index}"], "translation_variants_en": [f"technical feature {index}"],
                "synonyms_en": [f"native feature {index}"],
            } for index in range(1, 5)]
            feature.write_text(json.dumps({"atomic_features": atomic}, ensure_ascii=False), encoding="utf-8")
            too_many = VALIDATOR.compile_patsnap_query_suite(feature, root / "too-many", "r1", ["F1", "F2", "F3", "F4"], anchor_targets=["F1", "F2", "F3"], gap_targets=["F4"])
            self.assertTrue(any("at most two explicit anchor" in error for error in too_many))
            all_carrier = VALIDATOR.compile_patsnap_query_suite(feature, root / "all-carrier", "r1", ["F1", "F2"], carrier_targets=["F1", "F2"])
            self.assertTrue(any("carrier targets cannot be the entire route" in error for error in all_carrier))

    def test_screen_retrieval_subset_does_not_make_carrier_unsearched(self):
        coverage = {
            "machine_translation_track_attempted": False, "machine_translation_track_accepted": False,
            "native_expression_track_attempted": False, "native_expression_track_accepted": False,
            "functional_chain_track_attempted": False, "functional_chain_track_accepted": False,
            "claim_scope_recall_query_present": False, "covered_feature_ids": ["F1"],
            "unsearched_essential_feature_ids": [], "gap_features_for_search": [],
            "narrowing_terms_required_by_all_accepted_queries": [], "ungrounded_covered_feature_ids": [],
        }
        result = {
            "task_key": "screen:r1", "attempt_id": "attempt_001", "round_id": "r1",
            "search_goal": "gap_search", "is_valid_round": True,
            "has_actionable_candidates": True, "coverage_complete": True, "re_search_needed": False,
            "summary": "No further search direction is required for this selected gap round.",
            "coverage_observations": coverage, "candidate_rankings": [{"candidate_key": "D1"}],
            "high_relevance": [{"doc_id": "D1", "doc_type": "patent", "title": "D1", "relevance_score": 0.9,
                "matched_features": ["F1"], "unmatched_features": [], "technical_field_match": True, "reason": "matched"}],
            "low_relevance": [], "not_relevant": [], "duplicate_doc_ids": [], "excluded_results": [],
            "unassessed": [], "new_candidate_doc_ids": ["D1"], "need_fulltext": [], "optional_fulltext": [],
        }
        errors = []
        VALIDATOR._m4_validate_screen_business(
            Path("."), Path("screen.json"), result, errors, selected_feature_ids={"F1", "F17"},
            accepted_feature_ids={"F1"}, retrieval_feature_ids={"F1"}, new_profile=True,
        )
        self.assertEqual(errors, [])

    def test_incomplete_coverage_judge_is_hard_without_explicit_uncertainty(self):
        errors = []
        VALIDATOR._validate_stage_result(
            "judge", "judge", {"rejection_type": "novelty", "claims_allowable": False}, Path("judge.json"), errors, coverage_gap=True,
        )
        self.assertTrue(any("deterministic conclusion" in error for error in errors))

    def test_strict_report_rejects_truncated_fence_and_missing_sentinel(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            report = root / "report.md"
            report.write_text("# 新颖性\n## 创造性\n## 检索\n## 最终结论\n```formula\n", encoding="utf-8")
            (root / "report.json").write_text(json.dumps({"failed_paper_fulltexts": [], "evidence_manifest": {"judge": {"path": "judge.json", "sha256": "0" * 64}}}), encoding="utf-8")
            errors = []
            VALIDATOR.validate_report_markdown(report, errors, strict=True)
            self.assertTrue(any("sentinel" in error for error in errors))
            self.assertTrue(any("fenced" in error for error in errors))

    def test_strict_report_binds_selected_judge_path_hash_and_summary(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            judge = root / "attempts/judge/attempt_001/result.json"
            judge.parent.mkdir(parents=True)
            judge.write_text(json.dumps({
                "task_key": "judge", "attempt_id": "attempt_001", "claims_allowable": None,
                "rejection_type": "none", "novelty_conclusion": "provisional", "inventive_step_conclusion": "provisional",
            }), encoding="utf-8")
            judge_sha = hashlib.sha256(judge.read_bytes()).hexdigest()
            report = root / "report.md"
            report.write_text("# 新颖性\n## 创造性\n## 检索\n## 最终结论\n<!-- REPORT_END -->\n", encoding="utf-8")
            payload = {
                "failed_paper_fulltexts": [],
                "selected_judge": {"path": "attempts/judge/attempt_001/result.json", "sha256": judge_sha},
                "judge_summary": {"claims_allowable": None, "rejection_type": "none", "novelty_conclusion": "provisional", "inventive_step_conclusion": "provisional"},
                "evidence_manifest": [{"path": "attempts/judge/attempt_001/result.json", "sha256": judge_sha}],
            }
            (root / "report.json").write_text(json.dumps(payload), encoding="utf-8")
            state = {"tasks": {"judge": {"selected_attempt": "attempt_001", "attempts": [{"attempt_id": "attempt_001", "output_file": "attempts/judge/attempt_001/result.json"}]}}}
            errors = []
            VALIDATOR.validate_report_markdown(report, errors, state=state, task_dir=root, strict=True)
            self.assertEqual(errors, [])
            payload["judge_summary"]["rejection_type"] = "novelty"
            (root / "report.json").write_text(json.dumps(payload), encoding="utf-8")
            errors = []
            VALIDATOR.validate_report_markdown(report, errors, state=state, task_dir=root, strict=True)
            self.assertTrue(any("judge_summary.rejection_type" in error for error in errors))

    def test_profile_and_report_manifests_reject_fabricated_paths(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            errors = []
            VALIDATOR._validate_profile_manifest(root, {
                "prior_art_cutoff_date": "20240101",
                "input_manifest": [{"path": "missing-input.json", "sha256": "0" * 64}],
                "evidence_manifest": [{"path": "missing-evidence.json", "sha256": "0" * 64}],
            }, "stage.json", errors)
            self.assertTrue(any("does not exist" in error for error in errors))
            report = root / "report.md"
            report.write_text("# 新颖性\n## 创造性\n## 检索\n## 最终结论\n<!-- REPORT_END -->\n", encoding="utf-8")
            (root / "report.json").write_text(json.dumps({
                "failed_paper_fulltexts": [],
                "selected_judge": {"path": "missing-judge.json", "sha256": "0" * 64},
                "judge_summary": {"claims_allowable": None, "rejection_type": "none", "novelty_conclusion": "x", "inventive_step_conclusion": "x"},
                "evidence_manifest": [{"path": "missing-evidence.json", "sha256": "0" * 64}],
            }), encoding="utf-8")
            errors = []
            VALIDATOR.validate_report_markdown(report, errors, task_dir=root, strict=True)
            self.assertTrue(any("path does not exist" in error for error in errors))

    def test_report_keeps_review_support_manifest_outside_evidence(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            judge = root / "judge.json"
            judge.write_text(json.dumps({
                "claims_allowable": None,
                "rejection_type": "none",
                "novelty_conclusion": "provisional",
                "inventive_step_conclusion": "provisional",
            }), encoding="utf-8")
            support = root / "attempts/fetch_support_notes/attempt_001/artifacts/fulltext.md"
            support.parent.mkdir(parents=True)
            support.write_text("# Notes\n\nUser context.", encoding="utf-8")
            judge_sha = hashlib.sha256(judge.read_bytes()).hexdigest()
            support_sha = hashlib.sha256(support.read_bytes()).hexdigest()
            report = root / "report.md"
            report.write_text(
                "# 新颖性\n## 创造性\n## 用户审查辅助材料\n## 检索\n## 最终结论\n<!-- REPORT_END -->\n",
                encoding="utf-8",
            )
            payload = {
                "failed_paper_fulltexts": [],
                "selected_judge": {"path": "judge.json", "sha256": judge_sha},
                "judge_summary": {
                    "claims_allowable": None,
                    "rejection_type": "none",
                    "novelty_conclusion": "provisional",
                    "inventive_step_conclusion": "provisional",
                },
                "evidence_manifest": [{"path": "judge.json", "sha256": judge_sha}],
                "review_support_manifest": [{
                    "support_doc_id": "notes",
                    "title": "Review notes",
                    "path": str(support.relative_to(root)),
                    "sha256": support_sha,
                }],
            }
            manifest = root / "report.json"
            manifest.write_text(json.dumps(payload), encoding="utf-8")
            errors = []
            VALIDATOR.validate_report_markdown(report, errors, task_dir=root, strict=True)
            self.assertEqual(errors, [])

            payload["evidence_manifest"].append(dict(payload["review_support_manifest"][0]))
            manifest.write_text(json.dumps(payload), encoding="utf-8")
            errors = []
            VALIDATOR.validate_report_markdown(report, errors, task_dir=root, strict=True)
            self.assertTrue(any("mixed into selected evidence" in error for error in errors))

    def test_new_profile_manifest_cutoff_matches_authoritative_task_info(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "task_info.json").write_text(json.dumps({"prior_art_cutoff_date": "20240101"}), encoding="utf-8")
            errors = []
            VALIDATOR._validate_profile_manifest(
                root,
                {"prior_art_cutoff_date": "20240102", "input_manifest": [], "evidence_manifest": []},
                "stage.json",
                errors,
                expected_cutoff="20240101",
            )
            self.assertTrue(any("authoritative workflow cutoff" in error for error in errors))

    def test_cli_patsnap_preflight_advisory_only_exits_zero(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            feature = root / "feature.json"
            query = root / "query.json"
            feature.write_text(json.dumps({"atomic_features": [{"id": "F1", "feature_cn": "特征一"}]}), encoding="utf-8")
            query.write_text(json.dumps({
                "query_id": "q1", "scope": {"gap_route_id": "r1", "language": "zh", "purpose": "gap_feature_proximity", "target_feature_ids": ["F1"]},
                "query_text": "TACD:(特征一)", "expression_source": "wrong_label",
                "term_groups": [{"target_feature_id": "F1", "terms": ["特征一"], "source": "F1.feature_cn"}],
            }, ensure_ascii=False), encoding="utf-8")
            completed = subprocess.run([
                "python3", str(ROOT / "scripts" / "validate_workflow_contract.py"), "--patsnap-query", str(query),
                "--feature", str(feature), "--route-id", "r1", "--route-target", "F1",
            ], cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            self.assertIn("WARNING", completed.stdout)

    def test_cli_json_task_and_draft_success_has_one_merged_receipt(self):
        with tempfile.TemporaryDirectory() as raw:
            root, search_path, _screen_path = m4_fixture(raw)
            completed = subprocess.run([
                "python3", str(ROOT / "scripts" / "validate_workflow_contract.py"),
                "--task", str(root), "--search-attempt-draft", str(search_path), "--json",
            ], cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            receipt = json.loads(completed.stdout)
            self.assertEqual(completed.stdout.count("\n"), 1)
            self.assertEqual(receipt["hard"], [])
            self.assertIn("diagnostics", receipt)

    def test_cli_json_patsnap_preflight_has_one_receipt_for_advisory_and_hard(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            feature = root / "feature.json"
            query = root / "query.json"
            feature.write_text(json.dumps({"atomic_features": [{"id": "F1", "feature_cn": "特征一"}]}), encoding="utf-8")
            payload = {
                "query_id": "q1", "scope": {"gap_route_id": "r1", "language": "zh", "purpose": "gap_feature_proximity", "target_feature_ids": ["F1"]},
                "query_text": "TACD:(特征一)", "expression_source": "wrong_label",
                "term_groups": [{"target_feature_id": "F1", "terms": ["特征一"], "source": "F1.feature_cn"}],
            }
            query.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            command = ["python3", str(ROOT / "scripts" / "validate_workflow_contract.py"), "--json", "--patsnap-query", str(query), "--feature", str(feature), "--route-id", "r1", "--route-target", "F1"]
            advisory = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(advisory.returncode, 0, advisory.stderr)
            receipt = json.loads(advisory.stdout)
            self.assertEqual(advisory.stdout.count("\n"), 1)
            self.assertTrue(receipt["warnings"])
            payload["query_text"] = "TACD:(其他)"
            query.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            hard = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(hard.returncode, 1)
            receipt = json.loads(hard.stdout)
            self.assertEqual(hard.stdout.count("\n"), 1)
            self.assertTrue(receipt["hard"])
            self.assertEqual(len(receipt["diagnostics"]), len(receipt["hard"]) + len(receipt["warnings"]) + len(receipt["notes"]))


if __name__ == "__main__":
    unittest.main()
