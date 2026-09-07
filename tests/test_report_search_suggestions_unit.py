from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "report_search_suggestions.py"
SPEC = importlib.util.spec_from_file_location("report_search_suggestions_unit", SCRIPT)
SUGGESTIONS = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(SUGGESTIONS)

VALIDATOR_SCRIPT = ROOT / "scripts" / "validate_workflow_contract.py"
VALIDATOR_SPEC = importlib.util.spec_from_file_location("report_search_validator_unit", VALIDATOR_SCRIPT)
VALIDATOR = importlib.util.module_from_spec(VALIDATOR_SPEC)
assert VALIDATOR_SPEC.loader is not None
VALIDATOR_SPEC.loader.exec_module(VALIDATOR)


class FollowUpGateUnitTest(unittest.TestCase):
    def test_final_case_rejection_has_priority_over_no_usable_compare(self) -> None:
        judge = {
            "legal_conclusion_ready": True,
            "conclusion_status": "complete",
            "claims_allowable": False,
            "rejection_type": "novelty",
            "missing_features": ["F1"],
            "claim_results": [{"compare_doc_ids": [], "missing_features": ["F1"]}],
        }
        self.assertEqual(
            SUGGESTIONS.derive_follow_up_search_gate(judge, []),
            {"required": False, "reason": "case_level_final_rejection"},
        )

    def test_common_knowledge_request_features_are_removed_from_ordinary_gap(self) -> None:
        judge = {
            "claims_allowable": True,
            "rejection_type": "none",
            "evidence_search_request": {
                "needed": True,
                "features": [{"feature_id": "F1", "search_focus": "textbook"}],
            },
            "common_knowledge_evidence": [],
            "missing_features": ["F1"],
            "claim_results": [{"compare_doc_ids": [], "missing_features": ["F1"]}],
        }
        self.assertEqual(SUGGESTIONS.common_knowledge_feature_ids(judge), {"F1"})
        self.assertEqual(SUGGESTIONS.ordinary_missing_feature_ids(judge), [])
        self.assertEqual(
            SUGGESTIONS.derive_follow_up_search_gate(judge, []),
            {"required": False, "reason": "common_knowledge_only"},
        )

    def test_unresolved_route_uses_ordinary_scope_and_excludes_carrier(self) -> None:
        judge = {
            "claims_allowable": True,
            "rejection_type": "none",
            "missing_features": ["F1", "F2"],
            "claim_results": [{"compare_doc_ids": ["D1"], "missing_features": ["F1", "F2"]}],
        }
        state = {
            "gap_source_routes": {
                "gap1": {
                    "status": "completed",
                    "completion_reason": "both_sources_terminated",
                    "target_feature_ids": ["F1", "F2"],
                }
            }
        }
        compares = [{"doc_id": "D1", "confidence": 0.95}]
        feature_records = [
            {"id": "F1", "retrieval_role_hint": "carrier_candidate"},
            {"id": "F2", "retrieval_role_hint": "semantic"},
        ]
        self.assertEqual(
            SUGGESTIONS.derive_follow_up_search_gate(
                judge, compares, state, feature_records=feature_records
            ),
            {"required": True, "reason": "unresolved_retrieval_gap"},
        )
        self.assertEqual(
            SUGGESTIONS.derive_follow_up_target_features(
                judge,
                ["F1", "F2"],
                state,
                compares,
                feature_records=feature_records,
            ),
            ["F2"],
        )

    def test_completed_route_with_no_remaining_missing_features_is_not_a_gap(self) -> None:
        judge = {
            "claims_allowable": True,
            "rejection_type": "none",
            "missing_features": [],
            "claim_results": [{"compare_doc_ids": ["D1"], "missing_features": []}],
        }
        state = {
            "gap_source_routes": {
                "gap1": {
                    "status": "completed",
                    "completion_reason": "both_sources_terminated",
                    "target_feature_ids": ["F1"],
                }
            }
        }
        self.assertEqual(
            SUGGESTIONS.derive_follow_up_search_gate(
                judge,
                [{"doc_id": "D1", "confidence": 0.9}],
                state,
                feature_records=[{"id": "F1", "retrieval_role_hint": "semantic"}],
            ),
            {"required": False, "reason": "no_follow_up_needed"},
        )


class SearchExpressionUnitTest(unittest.TestCase):
    def test_proximity_and_wildcard_rules_are_consistent(self) -> None:
        valid = [
            ("TACD:((激光 S (传感器 OR 模块)))", "zh"),
            ("TACD:(激光 AND DNA+)", "zh"),
            ("TACD:((sensor S (electrode OR collector)))", "en"),
            ("TACD:((sensor 2W (control# OR module+)))", "en"),
        ]
        for expression, language in valid:
            with self.subTest(expression=expression):
                self.assertTrue(SUGGESTIONS.expression_is_valid(expression, language))

        invalid = [
            ("TACD:(激光 S (传感器 AND 模块))", "zh"),
            ("TACD:(sensor 2W (control AND module))", "en"),
            ("TACD:(激光+)", "zh"),
            ("TACD:(sensor * controller)", "en"),
        ]
        for expression, language in invalid:
            with self.subTest(expression=expression):
                self.assertFalse(SUGGESTIONS.expression_is_valid(expression, language))

    def test_required_payload_cannot_bypass_empty_authoritative_target_set(self) -> None:
        payload = {
            "required": True,
            "reason": "no_usable_comparison",
            "suggestions": [{
                "target_features": ["F999"],
                "search_purpose": "purpose",
                "query_zh": "TACD:(激光)",
                "query_en": "TACD:(laser)",
            }],
        }
        with self.assertRaises(SUGGESTIONS.SearchExpressionError):
            SUGGESTIONS.normalize_and_validate_follow_up_search(payload)

    def test_hyphenated_wildcards_stay_bound_to_their_operand(self) -> None:
        cases = [
            ("TACD:(lithium-ion?)", "TACD:((lithium 1W ion?))"),
            ("TACD:(lithium-ion#)", "TACD:((lithium 1W ion#))"),
            ("TACD:(lithium-ion+)", "TACD:((lithium 1W ion+))"),
            ("TACD:(lithium-ion+ized)", "TACD:((lithium 1W ion+ized))"),
            ("TACD:(li?thium-ion)", "TACD:((li?thium 1W ion))"),
            ("TACD:(li#thium-ion?ized)", "TACD:((li#thium 1W ion?ized))"),
        ]
        for expression, expected in cases:
            with self.subTest(expression=expression):
                self.assertEqual(SUGGESTIONS.validate_search_expression(expression, "en"), expected)

    def test_english_domain_check_uses_parsed_terms(self) -> None:
        self.assertFalse(SUGGESTIONS.expression_is_valid("TACD:(电池 AND 模块)", "en"))
        for expression, language in [
            ("TACD:(sensor AND 5G)", "en"),
            ("TACD:(sensor AND 100)", "en"),
            ("TACD:(激光 AND DNA+)", "zh"),
        ]:
            with self.subTest(expression=expression, language=language):
                self.assertTrue(SUGGESTIONS.expression_is_valid(expression, language))


class MarkdownProjectionUnitTest(unittest.TestCase):
    def test_heading_scan_ignores_fences_and_accepts_plain_or_numbered_titles(self) -> None:
        text = (
            "# 报告\n\n"
            "```text\n"
            "### 后续检索建议\n"
            "```\n\n"
            "### 后续检索建议\n\n"
            "正文\n\n"
            "#### 检索目的\n\n"
            "## 最终结论\n"
        )
        matching = VALIDATOR._markdown_atx_headings(text)
        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0][2], 3)
        self.assertEqual(matching[0][3], "后续检索建议")
        all_headings = VALIDATOR._markdown_all_atx_headings(text)
        self.assertEqual([item[3] for item in all_headings], ["报告", "后续检索建议", "检索目的", "最终结论"])

    def test_fenced_content_requires_complete_expression_body(self) -> None:
        contents = VALIDATOR._fenced_block_contents(
            "中文检索式：\n\n```text\nTACD:(电池)\n```\n\n"
            "英文检索式：\n\n```text\nTACD:(battery) OR extra\n```\n"
        )
        self.assertEqual(contents, ["TACD:(电池)", "TACD:(battery) OR extra"])
        self.assertNotIn("TACD:(battery)", contents)


if __name__ == "__main__":
    unittest.main()
