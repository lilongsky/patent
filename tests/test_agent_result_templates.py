import copy
import json
import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_DIR = ROOT / ".codex" / "result-templates"
CATALOG_PATH = TEMPLATE_DIR / "catalog.json"
PLACEHOLDER = "__REQUIRED__"
MISSING = object()


def _merge_schema(base, overlay):
    """Merge the small JSON-schema dialect used by the catalog."""
    merged = copy.deepcopy(base) if isinstance(base, dict) else {}
    for key, value in overlay.items():
        if key == "$ref":
            continue
        if key in {"required", "optional"}:
            existing = merged.setdefault(key, [])
            for item in value:
                if item not in existing:
                    existing.append(item)
        elif key == "properties":
            merged.setdefault(key, {}).update(copy.deepcopy(value))
        else:
            merged[key] = copy.deepcopy(value)
    return merged


class ResultTemplateCatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
        cls.entries = cls.catalog["templates"]
        cls.by_id = {entry["id"]: entry for entry in cls.entries}

    def _resolve(self, schema):
        if "$ref" in schema:
            ref = schema["$ref"]
            self.assertTrue(ref.startswith("#/$defs/"), ref)
            target = self.catalog["$defs"].get(ref.removeprefix("#/$defs/"))
            self.assertIsNotNone(target, ref)
            return _merge_schema(self._resolve(target), {k: v for k, v in schema.items() if k != "$ref"})
        if "allOf" in schema:
            merged = {}
            for part in schema["allOf"]:
                merged = _merge_schema(merged, self._resolve(part))
            return _merge_schema(merged, {k: v for k, v in schema.items() if k != "allOf"})
        return schema

    def _validate_value(self, value, schema, path):
        schema = self._resolve(schema)
        expected = schema.get("type")
        expected_types = expected if isinstance(expected, list) else [expected]

        if value == PLACEHOLDER:
            self.assertIn("placeholder", schema, f"{path}: placeholder is not declared")
            return

        if "fixed" in schema:
            self.assertEqual(value, schema["fixed"], f"{path}: fixed value changed")
        if "allowed" in schema:
            self.assertIn(value, schema["allowed"], f"{path}: value is outside allowed set")

        if expected == "any":
            return
        if expected == "object":
            self.assertIsInstance(value, dict, f"{path}: expected object")
            properties = schema.get("properties", {})
            for key in schema.get("required", []):
                self.assertIn(key, value, f"{path}: missing required key {key}")
            if schema.get("additionalProperties") is False:
                self.assertEqual(set(value), set(properties) & set(value), f"{path}: unknown object key")
            for key, item in value.items():
                self._validate_value(item, properties[key], f"{path}.{key}")
            return
        if expected == "array":
            self.assertIsInstance(value, list, f"{path}: expected array")
            self.assertGreaterEqual(len(value), schema.get("minItems", 0), f"{path}: too few items")
            if "maxItems" in schema:
                self.assertLessEqual(len(value), schema["maxItems"], f"{path}: too many items")
            self.assertIn("items", schema, f"{path}: array has no item schema")
            for index, item in enumerate(value):
                self._validate_value(item, schema["items"], f"{path}[{index}]")
            return

        actual_type = (
            "null" if value is None else
            "boolean" if isinstance(value, bool) else
            "integer" if isinstance(value, int) else
            "number" if isinstance(value, (int, float)) else
            "string" if isinstance(value, str) else
            "object" if isinstance(value, dict) else
            "array" if isinstance(value, list) else "unknown"
        )
        self.assertIn(actual_type, expected_types, f"{path}: expected {expected_types}, got {actual_type}")

    def _lookup(self, context, path):
        value = context
        for part in path.split("."):
            if not isinstance(value, dict) or part not in value:
                return MISSING
            value = value[part]
        return value

    def _selected(self, entry, context):
        selector = entry["selector"]
        if selector["task_agent"] != context["task"]["agent"]:
            return False
        if re.fullmatch(selector["task_key_regex"], context["task"]["task_key"]) is None:
            return False
        for condition in selector["authoritative"]:
            value = self._lookup(context, condition["path"])
            operator = condition["condition"]
            if operator == "present" and (value is MISSING or value is None):
                return False
            if operator == "absent_or_null" and value is not MISSING and value is not None:
                return False
            if operator == "equals" and (value is MISSING or value != condition["value"]):
                return False
        return True

    def _context(self, agent, task_key, state=None, input_data=None):
        return {"task": {"agent": agent, "task_key": task_key}, "state": state or {}, "input": input_data or {}}

    def test_catalog_metadata_and_file_coverage(self):
        self.assertEqual(self.catalog["schema"], "codex-agent-result-template-catalog")
        self.assertEqual(self.catalog["catalog_version"], 1)
        self.assertEqual(self.catalog["placeholder"], PLACEHOLDER)
        self.assertEqual(self.catalog["selection_policy"]["match"], "all")
        self.assertEqual(self.catalog["selection_policy"]["no_match"], "fatal")
        self.assertEqual(self.catalog["selection_policy"]["ambiguous_match"], "fatal")
        self.assertEqual(self.catalog["excluded_agents"], ["fetch", "search"])
        self.assertEqual(len(self.entries), 11)
        self.assertEqual(len(self.by_id), len(self.entries))

        referenced = {entry["path"] for entry in self.entries}
        files = {path.name for path in TEMPLATE_DIR.glob("*.json") if path.name != "catalog.json"}
        self.assertEqual(files, referenced)
        for entry in self.entries:
            self.assertEqual(entry["path"], entry.get("file", entry["path"]))
            self.assertTrue(entry["required"])
            self.assertIsInstance(entry["optional"], list)
            self.assertIsInstance(entry["fixed"], dict)
            self.assertIsInstance(entry["allowed"], dict)
            self.assertIsInstance(entry["selector"]["authoritative"], list)

    def test_templates_are_json_and_match_recursive_catalog_schema(self):
        for entry in self.entries:
            path = TEMPLATE_DIR / entry["path"]
            payload = json.loads(path.read_text(encoding="utf-8"))
            schema = self._resolve(entry["schema"])
            self.assertEqual(set(payload), set(entry["required"]) | set(entry["optional"]), entry["id"])
            self.assertEqual(set(schema["required"]), set(entry["required"]), entry["id"])
            self.assertEqual(set(schema.get("optional", [])), set(entry["optional"]), entry["id"])
            self._validate_value(payload, schema, entry["id"])

    def test_placeholder_policy_has_no_sample_identity_path_sha_or_judgment_values(self):
        forbidden = (
            re.compile(r"^\{[^}]+\}$"),
            re.compile(r"^<[^>]+>$"),
            re.compile(r"YYYY|actual_|sha256_of|round_00[0-9]|attempt_00[0-9]"),
        )

        def visit(value, path):
            if isinstance(value, dict):
                for key, child in value.items():
                    visit(child, f"{path}.{key}")
            elif isinstance(value, list):
                for index, child in enumerate(value):
                    visit(child, f"{path}[{index}]")
            elif isinstance(value, str):
                if value == PLACEHOLDER:
                    return
                self.assertNotEqual(value, "", path)
                for pattern in forbidden:
                    self.assertIsNone(pattern.search(value), f"{path}: sample placeholder {value!r}")

        for entry in self.entries:
            visit(json.loads((TEMPLATE_DIR / entry["path"]).read_text(encoding="utf-8")), entry["id"])

    def test_structural_contracts_cover_top_level_and_key_nested_objects(self):
        feature = json.loads((TEMPLATE_DIR / "feature-root-v3.json").read_text(encoding="utf-8"))
        self.assertEqual(feature["retrieval_contract_version"], 3)
        self.assertEqual(feature["feature_scope"], "claim_only")
        self.assertEqual(
            set(feature["atomic_features"][0]),
            {"id", "source_claim", "source_claim_type", "source_claim_category", "claim_quote", "claim_anchor", "feature_cn", "feature_en", "feature_native_en", "synonyms_cn", "key_terms_cn", "synonyms_en", "translation_variants_en", "key_terms_en", "is_essential", "retrieval_priority", "retrieval_reason", "retrieval_role_hint"},
        )
        self.assertEqual(set(feature["atomic_features"][0]["claim_anchor"]), {"start", "end"})
        self.assertEqual(set(feature["claim_feature_sets"][0]), {"claim_number", "own_feature_ids", "inherited_feature_ids", "necessary_feature_ids"})

        screen_v2 = json.loads((TEMPLATE_DIR / "screen-root-v2.json").read_text(encoding="utf-8"))
        screen_v3 = json.loads((TEMPLATE_DIR / "screen-v3-patsnap.json").read_text(encoding="utf-8"))
        epo = json.loads((TEMPLATE_DIR / "screen-v3-epo-fallback.json").read_text(encoding="utf-8"))
        screen_v4 = json.loads((TEMPLATE_DIR / "screen-v4-epo.json").read_text(encoding="utf-8"))
        coverage_keys = {"covered_feature_ids", "unsearched_essential_feature_ids", "gap_features_for_search", "machine_translation_track_attempted", "machine_translation_track_accepted", "native_expression_track_attempted", "native_expression_track_accepted", "functional_chain_track_attempted", "functional_chain_track_accepted", "claim_scope_recall_query_present", "narrowing_terms_required_by_all_accepted_queries", "ungrounded_covered_feature_ids"}
        self.assertEqual(set(screen_v2["coverage_observations"]), coverage_keys)
        self.assertEqual(set(screen_v2["unassessed"][0]), {"doc_id", "reason"})
        self.assertEqual(set(screen_v4["unassessed"][0]), {"doc_id", "reason"})
        self.assertEqual(
            self.catalog["$defs"]["screen_root_v2"]["properties"]["excluded_results"]["items"]["properties"]["reason"],
            {"$ref": "#/$defs/req_string"},
        )
        self.assertEqual(
            self.catalog["$defs"]["screen_root_v2"]["properties"]["unassessed"]["items"]["properties"]["reason"]["allowed"],
            ["evidence_unavailable", "abstract_unavailable", "publication_date_unavailable", "provider_no_record", "unassessed"],
        )
        self.assertEqual(set(screen_v3["candidate_rankings"][0]), {"provider", "query_id", "candidate_key", "rank", "evidence_file"})
        self.assertEqual(screen_v3["candidate_rankings"][0]["provider"], "patsnap")
        self.assertIn("enriched_candidate_log", screen_v3)
        self.assertEqual(epo["candidate_rankings"][0]["provider"], "epo")
        self.assertNotIn("enriched_candidate_log", epo)
        self.assertEqual(screen_v4["retrieval_contract_version"], 4)
        self.assertEqual(screen_v4["search_goal"], "gap_search")
        self.assertEqual(screen_v4["candidate_rankings"][0]["provider"], "epo")
        self.assertNotIn("enriched_candidate_log", screen_v4)
        self.assertEqual(set(screen_v3["high_relevance"][0]), {"doc_id", "doc_type", "title", "relevance_score", "matched_features", "unmatched_features", "technical_field_match", "target_feature_signal", "reason"})
        self.assertEqual(set(screen_v3["need_fulltext"][0]), {"doc_id", "doc_type", "source_round_id", "search_goal", "d_result_file"})

        compare = json.loads((TEMPLATE_DIR / "compare-root.json").read_text(encoding="utf-8"))
        self.assertEqual(set(compare["feature_matrix"][0]), {"feature_id", "feature_text", "match_status", "disclosure_location", "evidence_type", "evidence_quote", "evidence_ref_feature_id", "category_gap", "reason"})
        self.assertEqual(set(compare["claim_results"][0]), {"claim_number", "necessary_feature_ids", "matched_feature_ids", "equivalent_feature_ids", "partially_matched_feature_ids", "unmatched_feature_ids"})

        judge = json.loads((TEMPLATE_DIR / "judge-root.json").read_text(encoding="utf-8"))
        self.assertEqual(set(judge["input_manifest"][0]), {"path", "sha256"})
        self.assertEqual(set(judge["evidence_manifest"][0]), {"path", "sha256"})
        self.assertEqual(set(judge["claim_results"][0]["combination_analysis"]), {"d1_doc_id", "secondary_doc_ids", "d1_missing_features", "secondary_feature_coverage", "motivation_hint"})
        self.assertEqual(set(judge["common_knowledge_evidence"][0]), {"feature_id", "ck_type", "evidence", "reasoning"})

        reply_feature = json.loads((TEMPLATE_DIR / "reply-feature-v2.json").read_text(encoding="utf-8"))
        reply_compare = json.loads((TEMPLATE_DIR / "reply-compare.json").read_text(encoding="utf-8"))
        reply_full = json.loads((TEMPLATE_DIR / "reply-judge-rerun-feature-compare-judge.json").read_text(encoding="utf-8"))
        reply_only = json.loads((TEMPLATE_DIR / "reply-judge-judge-only.json").read_text(encoding="utf-8"))
        self.assertEqual(reply_feature["retrieval_contract_version"], 2)
        self.assertIn("claim_quote", reply_feature["atomic_features"][0])
        self.assertEqual(set(reply_compare["feature_matrix"][0]), {"feature_id", "feature_text", "match_status", "evidence_type", "evidence_quote", "disclosure_location", "reason", "evidence_ref_feature_id"})
        self.assertNotIn("claim_projection", reply_full)
        self.assertEqual(set(reply_only["claim_projection"][0]), {"new_claim_number", "source_claim_numbers", "reused_feature_ids", "new_or_changed_feature_exists", "relationship_changed"})
        for payload in (reply_full, reply_only):
            self.assertEqual(set(payload["common_knowledge_basis_results"][0]), {"basis_id", "used_in_prior_office_action", "challenge_status", "evidence_status", "evidence_files"})

    def test_authoritative_selection_is_unique_and_route_ambiguity_is_fatal(self):
        contexts = [
            ("feature.root.v3", self._context("feature", "feature", {"reply_round_id": None}, {"retrieval_contract_version": 3, "feature_scope": "claim_only"})),
            ("screen.root.v2", self._context("screen", "screen:round_001", {"round_entry": {"retrieval_contract_version": 2}}, {"search_result": {"retrieval_contract_version": 2}})),
            ("screen.v3.patsnap", self._context("screen", "screen:round_001", {"current_patent_gap_round_id": "round_001", "round_entry": {"source": "patent", "retrieval_contract_version": 3, "search_goal": "gap_search"}}, {"search_result": {"retrieval_contract_version": 3, "search_goal": "gap_search", "enrichment_manifest": {}}})),
            ("screen.v3.epo-fallback", self._context("screen", "screen:round_001", {"current_patent_gap_round_id": "round_001", "round_entry": {"source": "patent", "retrieval_contract_version": 3, "search_goal": "gap_search"}}, {"search_result": {"retrieval_contract_version": 3, "search_goal": "gap_search", "fallback_reason": "provider_unavailable"}})),
            ("screen.v4.epo", self._context("screen", "screen:round_001", {"current_patent_gap_round_id": "round_001", "round_entry": {"source": "patent", "retrieval_contract_version": 4, "search_goal": "gap_search"}}, {"search_result": {"retrieval_contract_version": 4, "search_goal": "gap_search"}})),
            ("compare.root", self._context("compare", "compare_D1", {"reply_round_id": None}, {"feature_result": {"retrieval_contract_version": 3, "feature_scope": "claim_only"}})),
            ("judge.root", self._context("judge", "judge", {"reply_round_id": None}, {"feature_result": {"retrieval_contract_version": 3, "feature_scope": "claim_only"}})),
            ("reply.feature.v2", self._context("feature", "reply-feature:oa_03", {"reply_round_id": "oa_03_reply"}, {"reply_precheck": {"route": "rerun_feature_compare_judge"}, "recheck_mode": "full"})),
            ("reply.compare", self._context("compare", "reply-compare:oa_03:D1", {"reply_round_id": "oa_03_reply"}, {"reply_precheck": {"route": "rerun_feature_compare_judge"}, "recheck_mode": "full"})),
            ("reply.judge.rerun_feature_compare_judge", self._context("judge", "reply-judge:oa_03", {"reply_round_id": "oa_03_reply"}, {"reply_precheck": {"route": "rerun_feature_compare_judge"}, "recheck_mode": "full"})),
            ("reply.judge.judge_only", self._context("judge", "reply-judge:oa_03", {"reply_round_id": "oa_03_reply"}, {"reply_precheck": {"route": "reuse_feature_compare_rerun_judge"}, "recheck_mode": "judge_only"})),
        ]
        for expected, context in contexts:
            matches = [entry["id"] for entry in self.entries if self._selected(entry, context)]
            self.assertEqual(matches, [expected], context)

        no_enrichment = self._context("screen", "screen:round_001", {"current_patent_gap_round_id": "round_001", "round_entry": {"source": "patent", "retrieval_contract_version": 3, "search_goal": "gap_search"}}, {"search_result": {"retrieval_contract_version": 3, "search_goal": "gap_search"}})
        v4_with_fallback = self._context("screen", "screen:round_001", {"current_patent_gap_round_id": "round_001", "round_entry": {"source": "patent", "retrieval_contract_version": 4, "search_goal": "gap_search"}}, {"search_result": {"retrieval_contract_version": 4, "search_goal": "gap_search", "fallback_reason": "provider_unavailable"}})
        bad_reply_route = self._context("judge", "reply-judge:oa_03", {"reply_round_id": "oa_03_reply"}, {"reply_precheck": {"route": "full_review_required"}, "recheck_mode": "full"})
        self.assertEqual([entry["id"] for entry in self.entries if self._selected(entry, no_enrichment)], [])
        self.assertEqual([entry["id"] for entry in self.entries if self._selected(entry, v4_with_fallback)], [])
        self.assertEqual([entry["id"] for entry in self.entries if self._selected(entry, bad_reply_route)], [])
        self.assertEqual(self.catalog["selection_policy"]["no_match"], "fatal")
        self.assertEqual(self.catalog["selection_policy"]["ambiguous_match"], "fatal")


if __name__ == "__main__":
    unittest.main()
