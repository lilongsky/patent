import unittest

from patent_review import runner


class ClaimOnlyFeatureTest(unittest.TestCase):
    def setUp(self):
        self.task_info = runner._enrich_task_info_claims({
            "schema_version": 1,
            "case_id": "CN123456789A",
            "publication_number": "CN123456789A",
            "application_number": "CN202400000001.1",
            "patent_title": "测试专利",
            "abstract": "摘要不得成为 Feature。",
            "ipc_classifications": [],
            "applicants": ["测试申请人"],
            "applicant_type": "enterprise",
            "claims": [{
                "claim_number": 1,
                "text": "1. 一种对象处理方法，包括：获取对象数据。",
            }],
            "priority_dates": ["20240101"],
            "filing_date": "20240102",
            "publication_date": "20250102",
            "prior_art_cutoff_date": "20240101",
        })
        claim = self.task_info["claims"][0]
        quote = claim["text"]
        self.feature = {
            "id": "F1",
            "source_claim": 1,
            "source_claim_type": "independent",
            "source_claim_category": "method",
            "claim_quote": quote,
            "feature_cn": quote,
            "claim_anchor": {"start": 0, "end": len(quote)},
            "feature_en": "method comprising obtaining object data",
            "feature_native_en": "method comprising obtaining object data",
            "synonyms_cn": ["获取对象数据"],
            "key_terms_cn": ["获取对象数据", "对象数据获取"],
            "synonyms_en": ["obtain object data"],
            "translation_variants_en": ["acquiring object data", "getting object data"],
            "key_terms_en": ["acquir*", "object data"],
            "is_essential": True,
            "retrieval_priority": 1,
            "retrieval_reason": "权利要求核心步骤",
        }

    def result(self):
        return {
            "retrieval_contract_version": 3,
            "feature_scope": "claim_only",
            "task_id": "CN123456789A",
            "task_key": "feature",
            "attempt_id": "attempt_001",
            "publication_number": "CN123456789A",
            "task_info_file": "task_info.json",
            "task_info_sha256": "a" * 64,
            "claims_sha256": runner._claims_sha256(self.task_info["claims"]),
            "atomic_features": [self.feature],
            "claim_feature_sets": [{
                "claim_number": 1,
                "own_feature_ids": ["F1"],
                "inherited_feature_ids": [],
                "necessary_feature_ids": ["F1"],
            }],
        }

    def test_claim_only_feature_is_valid_and_maps_for_downstream(self):
        value = runner._validate_feature_result(
            "CN123456789A", self.result(), self.task_info, "target.md", "a" * 64,
            expected_attempt_id="attempt_001",
        )
        self.assertEqual(value["feature_scope"], "claim_only")
        self.assertEqual(runner._feature_items(value)[0]["feature_text"], self.feature["claim_quote"])

    def test_description_fragment_is_rejected_as_a_legal_feature(self):
        value = self.result()
        value["atomic_features"][0]["claim_quote"] = self.task_info["abstract"]
        value["atomic_features"][0]["feature_cn"] = self.task_info["abstract"]
        with self.assertRaisesRegex(
            runner.M2Error, "claim_anchor does not match claim_quote"
        ):
            runner._validate_feature_result(
                "CN123456789A", value, self.task_info, "target.md", "a" * 64,
                expected_attempt_id="attempt_001",
            )


if __name__ == "__main__":
    unittest.main()
