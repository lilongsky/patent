import copy
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


CONVERTER = load_module("report_json_to_md", ROOT / "scripts" / "report_json_to_md.py")
PIPELINE = load_module("report_pipeline", ROOT / "scripts" / "report_pipeline.py")
CONTEXT = load_module("extract_local_context", ROOT / "scripts" / "extract_local_context.py")

CLAIM_1 = "一种测速方法。"
CLAIM_2 = "一种测速方法，其特征在于，定点测速前，基于电机驱动的系统效率，并利用速度数据构建模型。"


def unit(claim_number, unit_id, sequence, text, start, claim_type, role="technical_relation", parents=None):
    return {
        "claim_number": claim_number,
        "unit_id": unit_id,
        "sequence": sequence,
        "exact_text": text,
        "start_char": start,
        "end_char": start + len(text),
        "source_claim_type": claim_type,
        "unit_role": role,
        "parent_claim_numbers": parents or [],
    }


def strict_context():
    task_info = {
        "task_id": "TEST",
        "publication_number": "TEST",
        "patent_title": "测试专利",
        "claims": [
            {"claim_number": 1, "type": "independent", "category": "method", "text": CLAIM_1},
            {"claim_number": 2, "type": "dependent", "category": "method", "text": CLAIM_2},
        ],
    }
    c2_parts = ["一种测速方法，其特征在于，", "定点测速前，", "基于电机驱动的系统效率", "，并利用速度数据构建模型。"]
    offset = 0
    claim_2_units = []
    for sequence, text in enumerate(c2_parts, 1):
        claim_2_units.append(
            unit(2, f"C2U{sequence}", sequence, text, offset, "dependent", parents=[1])
        )
        offset += len(text)
    feature = {
        "claim_correspondence_contract_version": 1,
        "claim_units": [
            unit(1, "C1U1", 1, CLAIM_1, 0, "independent"),
            *claim_2_units,
        ],
        "claim_families": [],
    }
    fulltexts = {
        "D1": "说明书[0032]记载：一种测速方法，其特征在于，基于电机驱动的系统效率，并利用速度数据构建模型。",
        "D2": "说明书[0040]记载：定点测速前，完成初始化。",
    }
    return task_info, feature, fulltexts


def span(span_id, unit, kind="disclosed", start=None, end=None):
    start = unit["start_char"] if start is None else start
    end = unit["end_char"] if end is None else end
    return {
        "span_id": span_id,
        "start_char": start,
        "end_char": end,
        "exact_text": CLAIM_2[start:end] if unit["claim_number"] == 2 else CLAIM_1[start:end],
    }


def valid_claim_1_analysis():
    task_info, feature, _ = strict_context()
    claim_unit = feature["claim_units"][0]
    disclosed = span("C1U1-D1-DISC-1", claim_unit)
    return {
        "claim_number": 1,
        "claim_text_exact": task_info["claims"][0]["text"],
        "d1_doc_id": "D1",
        "d1_unit_ledger": [{
            "unit_id": "C1U1",
            "status": "fully_disclosed",
            "disclosed_spans": [disclosed],
            "undisclosed_spans": [],
        }],
        "d1_disclosures": [{
            "evidence_id": "D1-P0032-C1",
            "disclosure_location": "说明书[0032]",
            "prior_art_content": "一种测速方法",
            "content_type": "direct_quote",
            "claim_unit_ids": ["C1U1"],
            "claim_span_ids": ["C1U1-D1-DISC-1"],
            "claim_excerpt_parts": [CLAIM_1],
            "coverage_status": "direct",
            "basis_type": "d1_document",
            "excluded_limitations": [],
            "reason": "D1直接公开",
        }],
        "d1_missing_claim_texts": [],
        "d2_doc_id": None,
        "d2_review_of_d1_gaps": [],
        "remaining_distinguishing_claim_texts": [],
        "combination_coverage_status": "all_covered",
        "combination_motivation": {"exists": False, "reason": "无需组合"},
        "common_knowledge_analysis": [],
        "common_knowledge_status": "insufficient_or_not_asserted",
        "evidence_search_request": {"needed": False},
        "compare_recheck_requests": [],
        "novelty_status": "all_directly_disclosed",
        "novelty_conclusion": "不具备新颖性",
        "inventive_step_conclusion": "无需评价",
        "risk": "高",
    }


def valid_claim_2_analysis():
    _, feature, _ = strict_context()
    units = {item["unit_id"]: item for item in feature["claim_units"]}
    ledger = []
    disclosed_ids = []
    for unit_id in ("C2U1", "C2U3", "C2U4"):
        item_span = span(f"{unit_id}-D1-DISC-1", units[unit_id])
        disclosed_ids.append(item_span["span_id"])
        ledger.append({
            "unit_id": unit_id,
            "status": "fully_disclosed",
            "disclosed_spans": [item_span],
            "undisclosed_spans": [],
        })
    missing_span = span("C2U2-D1-MISS-1", units["C2U2"])
    ledger.insert(1, {
        "unit_id": "C2U2",
        "status": "not_disclosed",
        "disclosed_spans": [],
        "undisclosed_spans": [missing_span],
    })
    disclosed_parts = [units[item]["exact_text"] for item in ("C2U1", "C2U3", "C2U4")]
    return {
        "claim_number": 2,
        "claim_text_exact": CLAIM_2,
        "d1_doc_id": "D1",
        "d1_unit_ledger": ledger,
        "d1_disclosures": [{
            "evidence_id": "D1-P0032-E1",
            "disclosure_location": "说明书[0032]",
            "prior_art_content": "一种测速方法，其特征在于，基于电机驱动的系统效率，并利用速度数据构建模型",
            "content_type": "direct_quote",
            "claim_unit_ids": ["C2U1", "C2U3", "C2U4"],
            "claim_span_ids": disclosed_ids,
            "claim_excerpt_parts": disclosed_parts,
            "coverage_status": "partial",
            "basis_type": "d1_document",
            "excluded_limitations": [units["C2U2"]["exact_text"]],
            "reason": "D1未公开定点测速前",
        }],
        "d1_missing_claim_texts": [units["C2U2"]["exact_text"]],
        "d2_doc_id": None,
        "d2_review_of_d1_gaps": [],
        "remaining_distinguishing_claim_texts": [units["C2U2"]["exact_text"]],
        "combination_coverage_status": "remaining",
        "combination_motivation": {"exists": False, "reason": "未采用D2"},
        "common_knowledge_analysis": [{
            "claim_text_exact": units["C2U2"]["exact_text"],
            "status": "not_asserted",
            "evidence_sources": [],
            "reason": "未主张",
        }],
        "common_knowledge_status": "insufficient_or_not_asserted",
        "evidence_search_request": {"needed": False},
        "compare_recheck_requests": [],
        "novelty_status": "not_all_directly_disclosed",
        "novelty_conclusion": "具备新颖性",
        "inventive_step_conclusion": "尚不足以否定创造性",
        "risk": "中",
    }


def valid_judge():
    return {
        "claim_correspondence_contract_version": 1,
        "judge_packet_file": "attempts/judge/attempt_001/judge_packet.json",
        "judge_packet_sha256": "fixture-packet-sha256",
        "selected_feature_result_file": "attempts/feature/attempt_001/result.json",
        "selected_compare_result_files": ["attempts/compare_D1/attempt_001/result.json"],
        "selected_fulltext_files": {"D1": "attempts/fetch_D1/attempt_001/artifacts/D1.txt"},
        "claim_correspondence_analysis": [valid_claim_1_analysis(), valid_claim_2_analysis()],
        "confirmed_family_reuse": [],
        "targeted_context_provenance": [],
    }


def valid_compare():
    analyses = [valid_claim_1_analysis(), valid_claim_2_analysis()]
    correspondence = []
    for analysis in analyses:
        disclosures = copy.deepcopy(analysis["d1_disclosures"])
        for disclosure in disclosures:
            disclosure["basis_type"] = "single_document"
        correspondence.append({
            "claim_number": analysis["claim_number"],
            "claim_text_exact": analysis["claim_text_exact"],
            "unit_coverage": copy.deepcopy(analysis["d1_unit_ledger"]),
            "disclosures": disclosures,
            "missing_claim_parts": analysis["d1_missing_claim_texts"],
        })
    return {
        "claim_correspondence_contract_version": 1,
        "doc_id": "D1",
        "selected_fulltext_file": "attempts/fetch_D1/attempt_001/artifacts/D1.txt",
        "claim_correspondence": correspondence,
        "family_reuse_assessments": [],
    }


def valid_family_feature():
    _, feature, _ = strict_context()
    feature["claim_families"] = [{
        "family_id": "FAMILY-1",
        "primary_claim_number": 1,
        "member_claim_number": 2,
        "relationship_type": "dependent",
        "unit_mappings": [{
            "mapping_id": "FAMILY-1-M1",
            "primary_unit_id": "C1U1",
            "member_unit_id": "C2U1",
            "relationship": "same_substantive_limitation",
        }],
        "member_extra_unit_ids": ["C2U2", "C2U3", "C2U4"],
        "needs_independent_comparison": True,
    }]
    return feature


class StrictCorrespondenceValidationTest(unittest.TestCase):
    def validate(self, analysis, feature=None):
        task_info, default_feature, fulltexts = strict_context()
        return CONVERTER.validate_claim_analysis(
            analysis, task_info, fulltexts, feature or default_feature, "test"
        )

    def test_sparse_claim_units_are_rejected(self):
        task_info, feature, _ = strict_context()
        feature["claim_units"] = [
            unit(1, "C1U1", 1, "一种", 0, "independent"),
            unit(2, "C2U1", 1, "一种", 0, "dependent", parents=[1]),
        ]
        errors = CONVERTER.validate_claim_units(feature, task_info)
        self.assertTrue(any("complete claim text" in error for error in errors))

    def test_gap_between_claim_units_is_rejected(self):
        task_info, feature, _ = strict_context()
        feature["claim_units"][2]["start_char"] += 1
        errors = CONVERTER.validate_claim_units(feature, task_info)
        self.assertTrue(any("without gaps or overlaps" in error for error in errors))

    def test_partial_ledger_must_restore_entire_unit(self):
        analysis = valid_claim_2_analysis()
        entry = analysis["d1_unit_ledger"][1]
        entry["status"] = "partially_disclosed"
        entry["disclosed_spans"] = [{
            "span_id": "bad",
            "start_char": entry["undisclosed_spans"][0]["start_char"],
            "end_char": entry["undisclosed_spans"][0]["start_char"] + 1,
            "exact_text": "定",
        }]
        entry["undisclosed_spans"][0]["start_char"] += 2
        entry["undisclosed_spans"][0]["exact_text"] = "测速前，"
        self.assertTrue(any("partition" in error or "restore" in error for error in self.validate(analysis)))

    def test_empty_disclosure_cannot_claim_all_direct(self):
        analysis = valid_claim_1_analysis()
        analysis["d1_disclosures"] = []
        self.assertTrue(any("every disclosed D1 ledger span" in error or "cannot be summarized" in error for error in self.validate(analysis)))

    def test_synonym_replacement_is_rejected(self):
        analysis = valid_claim_2_analysis()
        analysis["d1_disclosures"][0]["claim_excerpt_parts"][1] = "依据电机驱动系统的效能"
        self.assertTrue(any("not verbatim" in error or "exactly copy" in error for error in self.validate(analysis)))

    def test_technical_effect_label_is_not_a_disclosure_veto(self):
        _, feature, _ = strict_context()
        feature["claim_units"][3]["unit_role"] = "technical_effect"
        self.assertEqual(self.validate(valid_claim_2_analysis(), feature), [])

    def test_d2_uses_standard_equivalent_format(self):
        analysis = valid_claim_2_analysis()
        gap = analysis["d1_missing_claim_texts"][0]
        analysis["d2_doc_id"] = "D2"
        analysis["d2_review_of_d1_gaps"] = [{
            "evidence_id": "D2-P0040-E1",
            "claim_span_id": "C2U2-D1-MISS-1",
            "claim_text_exact": gap,
            "claim_excerpt_parts": [gap],
            "disclosure_location": "说明书[0040]",
            "prior_art_content": "定点测速前，完成初始化",
            "content_type": "direct_quote",
            "claim_unit_ids": ["C2U2"],
            "coverage_status": "direct",
            "basis_type": "d2_document",
            "excluded_limitations": [],
            "reason": "D2直接公开",
        }]
        analysis["remaining_distinguishing_claim_texts"] = []
        analysis["combination_coverage_status"] = "all_covered"
        analysis["common_knowledge_analysis"] = []
        self.assertEqual(self.validate(analysis), [])
        markdown = "\n".join(CONVERTER.render_strict_claim_sections({
            "claim_correspondence_analysis": [analysis]
        }))
        self.assertIn("对比文件2内容[说明书[0040]]", markdown)
        self.assertIn(f"（相当于本申请权利要求2中的：“{gap}”）。", markdown)

    def test_d2_partial_keeps_only_residual_original_fragment(self):
        analysis = valid_claim_2_analysis()
        gap = analysis["d1_missing_claim_texts"][0]
        analysis["d2_doc_id"] = "D2"
        analysis["d2_review_of_d1_gaps"] = [{
            "evidence_id": "D2-P0040-E1",
            "claim_span_id": "C2U2-D1-MISS-1",
            "claim_text_exact": gap,
            "claim_excerpt_parts": ["定点测速"],
            "disclosure_location": "说明书[0040]",
            "prior_art_content": "定点测速",
            "content_type": "direct_quote",
            "claim_unit_ids": ["C2U2"],
            "coverage_status": "partial",
            "basis_type": "d2_document",
            "excluded_limitations": ["前，"],
            "reason": "D2未公开时序限定",
        }]
        analysis["remaining_distinguishing_claim_texts"] = ["前，"]
        analysis["common_knowledge_analysis"] = [{
            "claim_text_exact": "前，",
            "status": "not_asserted",
            "evidence_sources": [],
            "reason": "未主张",
        }]
        self.assertEqual(self.validate(analysis), [])

        analysis["remaining_distinguishing_claim_texts"] = [gap]
        self.assertTrue(any("inconsistent" in error for error in self.validate(analysis)))

    def test_d2_partial_requires_exact_gap_partition(self):
        analysis = valid_claim_2_analysis()
        gap = analysis["d1_missing_claim_texts"][0]
        analysis["d2_doc_id"] = "D2"
        analysis["d2_review_of_d1_gaps"] = [{
            "evidence_id": "D2-P0040-E1",
            "claim_span_id": "C2U2-D1-MISS-1",
            "claim_text_exact": gap,
            "claim_excerpt_parts": ["定点测速"],
            "disclosure_location": "说明书[0040]",
            "prior_art_content": "定点测速",
            "content_type": "direct_quote",
            "claim_unit_ids": ["C2U2"],
            "coverage_status": "partial",
            "basis_type": "d2_document",
            "excluded_limitations": ["，前"],
            "reason": "错误倒序",
        }]
        analysis["remaining_distinguishing_claim_texts"] = ["，前"]
        self.assertTrue(any("restore" in error or "verbatim" in error for error in self.validate(analysis)))

    def test_claim_family_member_units_are_complete_disjoint_and_unique(self):
        task_info, _, _ = strict_context()
        feature = valid_family_feature()
        self.assertEqual(CONVERTER.validate_claim_families(feature, task_info), [])

        bad = copy.deepcopy(feature)
        bad["claim_families"][0]["member_extra_unit_ids"].remove("C2U4")
        self.assertTrue(any("every member unit" in error for error in CONVERTER.validate_claim_families(bad, task_info)))

        bad = copy.deepcopy(feature)
        bad["claim_families"][0]["member_extra_unit_ids"].append("C2U1")
        self.assertTrue(any("disjoint" in error for error in CONVERTER.validate_claim_families(bad, task_info)))

        bad = copy.deepcopy(feature)
        duplicate = copy.deepcopy(bad["claim_families"][0]["unit_mappings"][0])
        bad["claim_families"][0]["unit_mappings"].append(duplicate)
        self.assertTrue(any("mapping_id" in error or "mapped only once" in error for error in CONVERTER.validate_claim_families(bad, task_info)))

    def test_judge_requires_exactly_one_family_decision(self):
        task_info, _, fulltexts = strict_context()
        feature = valid_family_feature()
        judge = valid_judge()
        errors = CONVERTER.validate_judge_result(judge, task_info, fulltexts, feature)
        self.assertTrue(any("every claim family" in error for error in errors))

    def test_judge_must_cover_every_claim(self):
        task_info, feature, fulltexts = strict_context()
        judge = valid_judge()
        judge["claim_correspondence_analysis"] = [valid_claim_2_analysis()]
        errors = CONVERTER.validate_judge_result(judge, task_info, fulltexts, feature)
        self.assertTrue(any("every claim exactly once" in error for error in errors))

    def test_compare_requires_each_claim_exactly_once(self):
        task_info, feature, fulltexts = strict_context()
        compare = valid_compare()
        self.assertEqual(
            CONVERTER.validate_compare_result(compare, task_info, fulltexts["D1"], feature),
            [],
        )

        duplicate = copy.deepcopy(compare)
        duplicate["claim_correspondence"].insert(
            1, copy.deepcopy(duplicate["claim_correspondence"][0])
        )
        errors = CONVERTER.validate_compare_result(
            duplicate, task_info, fulltexts["D1"], feature
        )
        self.assertTrue(any("duplicate claim_number 1" in error for error in errors))

        conflicting = copy.deepcopy(duplicate)
        conflicting["claim_correspondence"][1]["missing_claim_parts"] = [CLAIM_1]
        errors = CONVERTER.validate_compare_result(
            conflicting, task_info, fulltexts["D1"], feature
        )
        self.assertTrue(any("duplicate claim_number 1" in error for error in errors))

        missing = copy.deepcopy(compare)
        missing["claim_correspondence"].pop()
        errors = CONVERTER.validate_compare_result(
            missing, task_info, fulltexts["D1"], feature
        )
        self.assertTrue(any("cover every claim exactly once" in error for error in errors))

        unknown = copy.deepcopy(compare)
        unknown["claim_correspondence"][0]["claim_number"] = 99
        errors = CONVERTER.validate_compare_result(
            unknown, task_info, fulltexts["D1"], feature
        )
        self.assertTrue(any("unknown claim_number" in error for error in errors))

    def test_accepted_family_reuse_requires_valid_non_empty_mappings(self):
        task_info, _, fulltexts = strict_context()
        feature = valid_family_feature()
        judge = valid_judge()
        decision = {
            "family_id": "FAMILY-1",
            "status": "accepted",
            "primary_claim_number": 1,
            "member_claim_number": 2,
            "confirmed_unit_mapping_ids": ["FAMILY-1-M1"],
            "member_extra_unit_ids": ["C2U2", "C2U3", "C2U4"],
            "compare_confirmation_files": [
                "attempts/compare_D1/attempt_001/result.json"
            ],
        }
        judge["confirmed_family_reuse"] = [decision]
        self.assertEqual(
            CONVERTER.validate_judge_result(judge, task_info, fulltexts, feature), []
        )

        empty = copy.deepcopy(judge)
        empty["confirmed_family_reuse"][0]["confirmed_unit_mapping_ids"] = []
        errors = CONVERTER.validate_judge_result(empty, task_info, fulltexts, feature)
        self.assertTrue(any("non-empty confirmed_unit_mapping_ids" in error for error in errors))

        unknown = copy.deepcopy(judge)
        unknown["confirmed_family_reuse"][0]["confirmed_unit_mapping_ids"] = ["UNKNOWN"]
        errors = CONVERTER.validate_judge_result(unknown, task_info, fulltexts, feature)
        self.assertTrue(any("exceed the feature proposal" in error for error in errors))


class ContextAndSoftLimitTest(unittest.TestCase):
    def test_default_cjk_context_is_bounded_and_records_provenance(self):
        with tempfile.TemporaryDirectory() as tempdir:
            path = Path(tempdir) / "D1.txt"
            path.write_text("前" * 500 + "命中术语" + "后" * 500, encoding="utf-8")
            result = CONTEXT.extract_context(
                path, "命中术语", source_id="D1", reason="核实指代"
            )
        self.assertEqual(result["context_before"], 100)
        self.assertEqual(result["context_after"], 100)
        self.assertFalse(result["expanded"])
        self.assertLess(len(result["text"]), 250)
        self.assertIn("match_offset", result)

    def test_expanded_context_requires_reason_and_stays_local(self):
        with tempfile.TemporaryDirectory() as tempdir:
            path = Path(tempdir) / "D1.txt"
            path.write_text("前" * 1000 + "命中" + "后" * 1000, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "requires a reason"):
                CONTEXT.extract_context(path, "命中", source_id="D1", before=150, reason="")
            result = CONTEXT.extract_context(
                path, "命中", source_id="D1", before=150, after=120, reason="完整技术关系"
            )
        self.assertTrue(result["expanded"])
        self.assertEqual(result["context_before"], 150)
        self.assertLess(len(result["text"]), 300)

    def test_source_neighborhood_controls_mode_and_match_selection(self):
        with tempfile.TemporaryDirectory() as tempdir:
            path = Path(tempdir) / "D1.txt"
            path.write_text(
                "这是中文技术邻域中的SOC控制器。" + "中" * 150
                + "第二个SOC用于校验命中选择。",
                encoding="utf-8",
            )
            result = CONTEXT.extract_context(
                path,
                "SOC",
                source_id="D1",
                reason="核实第二处命中",
                match_index=1,
            )
        self.assertEqual(result["context_unit"], "unicode_char")
        self.assertEqual(result["match_offset"], result["text"].rfind("SOC") + result["context_start_offset"])

    def test_non_cjk_queries_still_use_cjk_source_window(self):
        for query in ("SOC", "η", "123", "X-9"):
            with self.subTest(query=query), tempfile.TemporaryDirectory() as tempdir:
                path = Path(tempdir) / "D1.txt"
                path.write_text("前" * 500 + query + "后" * 500, encoding="utf-8")
                result = CONTEXT.extract_context(
                    path, query, source_id="D1", reason="核实混合术语"
                )
                self.assertEqual(result["context_unit"], "unicode_char")
                self.assertLessEqual(len(result["text"]), 205)

    def test_english_neighborhood_uses_word_window(self):
        with tempfile.TemporaryDirectory() as tempdir:
            path = Path(tempdir) / "D1.txt"
            path.write_text(" ".join(["word"] * 150 + ["SOC"] + ["tail"] * 150), encoding="utf-8")
            result = CONTEXT.extract_context(
                path, "SOC", source_id="D1", reason="verify term"
            )
        self.assertEqual(result["context_unit"], "word")
        self.assertEqual(result["context_before"], 100)
        self.assertEqual(result["context_after"], 100)

    def test_judge_provenance_is_strictly_tied_to_selected_source(self):
        task_info, feature, fulltexts = strict_context()
        with tempfile.TemporaryDirectory() as tempdir:
            path = Path(tempdir) / "D1.txt"
            path.write_text(fulltexts["D1"], encoding="utf-8")
            provenance = CONTEXT.extract_context(
                path, "测速方法", source_id="D1", reason="核实术语"
            )
        provenance["path"] = valid_judge()["selected_fulltext_files"]["D1"]
        judge = valid_judge()
        judge["targeted_context_provenance"] = [provenance]
        self.assertEqual(
            CONVERTER.validate_judge_result(judge, task_info, fulltexts, feature), []
        )

        judge["targeted_context_provenance"][0]["expanded"] = 1
        errors = CONVERTER.validate_judge_result(judge, task_info, fulltexts, feature)
        self.assertTrue(any("expanded must be boolean" in error for error in errors))

        judge["targeted_context_provenance"][0]["expanded"] = False
        judge["targeted_context_provenance"][0]["match_end_offset"] += 1
        errors = CONVERTER.validate_judge_result(judge, task_info, fulltexts, feature)
        self.assertTrue(any("query and offsets" in error for error in errors))

    def test_512k_is_advisory_only(self):
        advisory = PIPELINE.estimate_context_size({"text": "x" * (3 * 1024 * 1024)})
        self.assertTrue(advisory["exceeds_soft_target"])
        self.assertEqual(advisory["policy"], "advisory_only_no_truncation_no_agent_split")


class SelectedPipelineIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.task_info, self.feature, self.fulltexts = strict_context()
        (self.root / "task_info.json").write_text(
            json.dumps(self.task_info, ensure_ascii=False), encoding="utf-8"
        )
        self._attempt("feature", "feature", self.feature)
        fetch_result = {
            "task_key": "fetch:D1",
            "attempt_id": "attempt_001",
            "doc_id": "D1",
            "file_path": "attempts/fetch_D1/attempt_001/artifacts/D1.txt",
        }
        self._attempt("fetch:D1", "fetch", fetch_result, artifact_text=self.fulltexts["D1"])
        compare = self._valid_compare()
        self._attempt("compare:D1", "compare", compare)
        judge = valid_judge()
        judge.update({"task_key": "judge", "attempt_id": "attempt_001"})
        self._attempt("judge", "judge", judge)
        self.state["contract_version"] = 4
        self.state["search_source_priority"] = {
            "status": "resolved", "preferred": "patent", "fallback": "paper", "basis": "test"
        }
        self.state["search_gap_exists"] = False
        self.state["search_gap_source_files"] = []
        self.state["search_loops"] = {"gap_search": {"status": "not_started"}}
        self.state["paper_search_loops"] = {"gap_search": {"status": "not_started"}}
        self.state["running_tasks"] = []
        self._write_state()
        self._attach_current_judge_packet()

    def tearDown(self):
        self.tempdir.cleanup()

    def _write_state(self):
        (self.root / "workflow_state.json").write_text(
            json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def _attempt(self, task_key, agent, result, artifact_text=None):
        if not hasattr(self, "state"):
            self.state = {"tasks": {}}
        safe = task_key.replace(":", "_")
        attempt_dir = self.root / "attempts" / safe / "attempt_001"
        attempt_dir.mkdir(parents=True, exist_ok=True)
        output = attempt_dir / "result.json"
        payload = {"task_key": task_key, "attempt_id": "attempt_001", **result}
        output.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        artifacts = []
        if artifact_text is not None:
            artifact = attempt_dir / "artifacts" / "D1.txt"
            artifact.parent.mkdir(parents=True, exist_ok=True)
            artifact.write_text(artifact_text, encoding="utf-8")
            artifacts.append(str(artifact.relative_to(self.root)))
        self.state["tasks"][task_key] = {
            "agent": agent,
            "selected_attempt": "attempt_001",
            "attempts": [{
                "attempt_id": "attempt_001",
                "attempt_dir": str(attempt_dir.relative_to(self.root)),
                "output_file": str(output.relative_to(self.root)),
                "input_files": [],
                "artifact_files": artifacts,
                "status": "completed",
            }],
        }

    def _valid_compare(self):
        return valid_compare()

    def _attach_current_judge_packet(self):
        packet_path = PIPELINE.build_judge_packet(
            self.root, self.root / "attempts/judge/attempt_001/judge_packet.json"
        )
        packet = json.loads(packet_path.read_text(encoding="utf-8"))
        judge_path = self.root / "attempts/judge/attempt_001/result.json"
        judge = json.loads(judge_path.read_text(encoding="utf-8"))
        judge["judge_packet_file"] = str(packet_path.relative_to(self.root))
        judge["judge_packet_sha256"] = packet["packet_sha256"]
        judge_path.write_text(json.dumps(judge, ensure_ascii=False), encoding="utf-8")
        judge_attempt = self.state["tasks"]["judge"]["attempts"][0]
        judge_attempt["input_files"] = [judge["judge_packet_file"]]
        self._write_state()
        return packet_path

    def _configure_family_reuse(
        self,
        compare_status="confirmed",
        compare_mapping_ids=None,
        judge_mapping_ids=None,
    ):
        feature_path = self.root / "attempts/feature/attempt_001/result.json"
        family_feature = valid_family_feature()
        family_feature["claim_families"][0]["unit_mappings"].append({
            "mapping_id": "FAMILY-1-M2",
            "primary_unit_id": "C1U1",
            "member_unit_id": "C2U3",
            "relationship": "same_substantive_limitation",
        })
        family_feature["claim_families"][0]["member_extra_unit_ids"] = ["C2U2", "C2U4"]
        expected_mapping_ids = ["FAMILY-1-M1", "FAMILY-1-M2"]
        feature = {
            "task_key": "feature",
            "attempt_id": "attempt_001",
            **family_feature,
        }
        feature_path.write_text(json.dumps(feature, ensure_ascii=False), encoding="utf-8")

        compare_path = self.root / "attempts/compare_D1/attempt_001/result.json"
        compare = json.loads(compare_path.read_text(encoding="utf-8"))
        compare["family_reuse_assessments"] = [{
            "family_id": "FAMILY-1",
            "status": compare_status,
            "reusable_mapping_ids": (
                expected_mapping_ids
                if compare_mapping_ids is None
                else compare_mapping_ids
            ),
            "member_extra_unit_ids": ["C2U2", "C2U4"],
        }]
        compare_path.write_text(json.dumps(compare, ensure_ascii=False), encoding="utf-8")

        judge_path = self.root / "attempts/judge/attempt_001/result.json"
        judge = json.loads(judge_path.read_text(encoding="utf-8"))
        judge["confirmed_family_reuse"] = [{
            "family_id": "FAMILY-1",
            "status": "accepted",
            "primary_claim_number": 1,
            "member_claim_number": 2,
            "confirmed_unit_mapping_ids": (
                expected_mapping_ids
                if judge_mapping_ids is None
                else judge_mapping_ids
            ),
            "member_extra_unit_ids": ["C2U2", "C2U4"],
            "compare_confirmation_files": [
                "attempts/compare_D1/attempt_001/result.json"
            ],
        }]
        judge_path.write_text(json.dumps(judge, ensure_ascii=False), encoding="utf-8")
        self._attach_current_judge_packet()

    def _add_report_attempt(self, plan, packet_relative):
        task_key = "report"
        attempt_dir = self.root / "attempts" / "report" / "attempt_001"
        attempt_dir.mkdir(parents=True, exist_ok=True)
        plan_path = attempt_dir / "report_plan.json"
        plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        self.state["tasks"][task_key] = {
            "agent": "report",
            "selected_attempt": "attempt_001",
            "attempts": [{
                "attempt_id": "attempt_001",
                "attempt_dir": str(attempt_dir.relative_to(self.root)),
                "output_file": str(plan_path.relative_to(self.root)),
                "input_files": [packet_relative],
                "artifact_files": [],
                "status": "completed",
            }],
        }
        self._write_state()
        return plan_path

    def _valid_plan(self, packet):
        return {
            "report_plan_contract_version": 1,
            "task_key": "report",
            "attempt_id": "attempt_001",
            "report_packet_sha256": packet["packet_sha256"],
            "claim_order": [1, 2],
            "claim_sections": [
                {"claim_number": 1, "transition_template_id": "standard_five_part"},
                {"claim_number": 2, "transition_template_id": "standard_five_part"},
            ],
        }

    def test_selected_end_to_end_packet_plan_report_and_markdown(self):
        judge_packet = PIPELINE.build_judge_packet(
            self.root, self.root / "attempts/judge/attempt_001/judge_packet.json"
        )
        packet_value = json.loads(judge_packet.read_text(encoding="utf-8"))
        self.assertNotIn("fulltext_content", json.dumps(packet_value, ensure_ascii=False))
        self.assertNotIn(self.fulltexts["D1"], judge_packet.read_text(encoding="utf-8"))

        packet_path = PIPELINE.build_report_packet(
            self.root, self.root / "attempts/report/attempt_001/report_packet.json"
        )
        packet = json.loads(packet_path.read_text(encoding="utf-8"))
        plan = {
            "report_plan_contract_version": 1,
            "task_key": "report",
            "attempt_id": "attempt_001",
            "report_packet_sha256": packet["packet_sha256"],
            "claim_order": [1, 2],
            "claim_sections": [
                {"claim_number": 1, "transition_template_id": "standard_five_part", "family_reuse": None},
                {"claim_number": 2, "transition_template_id": "standard_five_part", "family_reuse": None},
            ],
        }
        plan_path = self._add_report_attempt(
            plan, str(packet_path.relative_to(self.root))
        )
        report_path = PIPELINE.materialize_report(
            self.root, packet_path, plan_path, self.root / "report.json"
        )
        markdown_path = CONVERTER.convert_file(report_path)
        markdown = markdown_path.read_text(encoding="utf-8")
        self.assertIn("### 权利要求1", markdown)
        self.assertIn("### 权利要求2", markdown)
        self.assertIn("（相当于本申请权利要求2中的：", markdown)

    def test_non_selected_judge_or_compare_pointer_is_rejected(self):
        packet_path = PIPELINE.build_report_packet(
            self.root, self.root / "attempts/report/attempt_001/report_packet.json"
        )
        packet = json.loads(packet_path.read_text(encoding="utf-8"))
        packet["selected_pointers"]["selected_judge_result_file"] = "attempts/judge/old/result.json"
        packet["packet_sha256"] = CONVERTER.packet_content_sha256(packet)
        packet_path.write_text(json.dumps(packet, ensure_ascii=False), encoding="utf-8")
        plan = {
            "report_plan_contract_version": 1,
            "task_key": "report",
            "attempt_id": "attempt_001",
            "report_packet_sha256": packet["packet_sha256"],
            "claim_order": [1, 2],
            "claim_sections": [
                {"claim_number": 1, "transition_template_id": "standard_five_part", "family_reuse": None},
                {"claim_number": 2, "transition_template_id": "standard_five_part", "family_reuse": None},
            ],
        }
        plan_path = self._add_report_attempt(plan, str(packet_path.relative_to(self.root)))
        with self.assertRaisesRegex(ValueError, "selected judge"):
            PIPELINE.materialize_report(
                self.root, packet_path, plan_path, self.root / "report.json"
            )

    def test_non_selected_compare_pointer_is_rejected(self):
        packet_path = PIPELINE.build_report_packet(
            self.root, self.root / "attempts/report/attempt_001/report_packet.json"
        )
        packet = json.loads(packet_path.read_text(encoding="utf-8"))
        packet["selected_pointers"]["selected_compare_result_files"] = [
            "attempts/compare_D1/old/result.json"
        ]
        packet["packet_sha256"] = CONVERTER.packet_content_sha256(packet)
        packet_path.write_text(json.dumps(packet, ensure_ascii=False), encoding="utf-8")
        plan = {
            "report_plan_contract_version": 1,
            "task_key": "report",
            "attempt_id": "attempt_001",
            "report_packet_sha256": packet["packet_sha256"],
            "claim_order": [1, 2],
            "claim_sections": [
                {"claim_number": 1, "transition_template_id": "standard_five_part"},
                {"claim_number": 2, "transition_template_id": "standard_five_part"},
            ],
        }
        plan_path = self._add_report_attempt(plan, str(packet_path.relative_to(self.root)))
        with self.assertRaisesRegex(ValueError, "selected compare"):
            PIPELINE.materialize_report(
                self.root, packet_path, plan_path, self.root / "report.json"
            )

    def test_report_plan_cannot_modify_protected_fact(self):
        packet_path = PIPELINE.build_report_packet(
            self.root, self.root / "attempts/report/attempt_001/report_packet.json"
        )
        packet = json.loads(packet_path.read_text(encoding="utf-8"))
        plan = {
            "report_plan_contract_version": 1,
            "task_key": "report",
            "attempt_id": "attempt_001",
            "report_packet_sha256": packet["packet_sha256"],
            "claim_order": [1, 2],
            "claim_sections": [
                {"claim_number": 1, "coverage_status": "fully_disclosed"},
                {"claim_number": 2},
            ],
        }
        errors = CONVERTER.validate_report_plan(plan, packet)
        self.assertTrue(any("protected or unknown" in error for error in errors))

    def test_invalid_reuse_template_cannot_materialize_or_reach_markdown(self):
        packet_path = PIPELINE.build_report_packet(
            self.root, self.root / "attempts/report/attempt_001/report_packet.json"
        )
        packet = json.loads(packet_path.read_text(encoding="utf-8"))
        plan = self._valid_plan(packet)
        plan["claim_sections"][0]["transition_template_id"] = "family_reuse_with_extras"
        plan_path = self._add_report_attempt(plan, str(packet_path.relative_to(self.root)))
        report_path = self.root / "report.json"
        with self.assertRaisesRegex(ValueError, "requires non-empty family_reuse"):
            PIPELINE.materialize_report(
                self.root, packet_path, plan_path, report_path
            )
        self.assertFalse(report_path.exists())
        self.assertFalse((self.root / "report.md").exists())

    def test_unconfirmed_family_reuse_is_rejected(self):
        packet_path = PIPELINE.build_report_packet(
            self.root, self.root / "attempts/report/attempt_001/report_packet.json"
        )
        packet = json.loads(packet_path.read_text(encoding="utf-8"))
        plan = {
            "report_plan_contract_version": 1,
            "task_key": "report",
            "attempt_id": "attempt_001",
            "report_packet_sha256": packet["packet_sha256"],
            "claim_order": [1, 2],
            "claim_sections": [
                {"claim_number": 1, "transition_template_id": "standard_five_part"},
                {
                    "claim_number": 2,
                    "transition_template_id": "family_reuse_with_extras",
                    "family_reuse": {
                        "family_id": "FAMILY-X",
                        "primary_claim_number": 1,
                        "referenced_unit_mapping_ids": [],
                        "member_extra_unit_ids": [],
                    },
                },
            ],
        }
        self.assertTrue(any("not accepted by judge" in error for error in CONVERTER.validate_report_plan(plan, packet)))

    def test_judge_confirmed_family_reuse_keeps_member_extras(self):
        packet_path = PIPELINE.build_report_packet(
            self.root, self.root / "attempts/report/attempt_001/report_packet.json"
        )
        packet = json.loads(packet_path.read_text(encoding="utf-8"))
        packet["confirmed_family_reuse"] = [{
            "family_id": "FAMILY-1",
            "status": "accepted",
            "primary_claim_number": 1,
            "member_claim_number": 2,
            "confirmed_unit_mapping_ids": ["FAMILY-1-M1"],
            "member_extra_unit_ids": ["C2U2"],
            "compare_confirmation_files": ["attempts/compare_D1/attempt_001/result.json"],
        }]
        packet["packet_sha256"] = CONVERTER.packet_content_sha256(packet)
        plan = {
            "report_plan_contract_version": 1,
            "task_key": "report",
            "attempt_id": "attempt_001",
            "report_packet_sha256": packet["packet_sha256"],
            "claim_order": [1, 2],
            "claim_sections": [
                {"claim_number": 1, "transition_template_id": "standard_five_part"},
                {
                    "claim_number": 2,
                    "transition_template_id": "family_reuse_with_extras",
                    "family_reuse": {
                        "family_id": "FAMILY-1",
                        "primary_claim_number": 1,
                        "referenced_unit_mapping_ids": ["FAMILY-1-M1"],
                        "member_extra_unit_ids": ["C2U2"],
                    },
                },
            ],
        }
        self.assertEqual(CONVERTER.validate_report_plan(plan, packet), [])

    def test_legacy_judge_fixture_cannot_build_strict_report_packet(self):
        legacy = self.root / "attempts" / "judge" / "attempt_legacy_001" / "result.json"
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_text(
            json.dumps({
                "task_key": "judge",
                "attempt_id": "attempt_legacy_001",
                "claim_correspondence_analysis": [],
            }),
            encoding="utf-8",
        )
        judge_task = self.state["tasks"]["judge"]
        judge_task["selected_attempt"] = "attempt_legacy_001"
        judge_task["attempts"].append({
            "attempt_id": "attempt_legacy_001",
            "attempt_dir": str(legacy.parent.relative_to(self.root)),
            "output_file": str(legacy.relative_to(self.root)),
            "input_files": [],
            "artifact_files": [],
            "status": "completed",
        })
        self._write_state()
        with self.assertRaisesRegex(ValueError, "selected_feature_result_file"):
            PIPELINE.build_report_packet(
                self.root, self.root / "attempts/report/attempt_001/report_packet.json"
            )

    def test_packets_hash_every_selected_source_and_detect_toctou(self):
        judge_packet_path = PIPELINE.build_judge_packet(
            self.root, self.root / "attempts/judge/attempt_001/judge_packet.json"
        )
        judge_packet = json.loads(judge_packet_path.read_text(encoding="utf-8"))
        self.assertNotIn("workflow_state.json", judge_packet["source_sha256"])
        self.assertIn(
            "attempts/fetch_D1/attempt_001/artifacts/D1.txt",
            judge_packet["source_sha256"],
        )

        packet_path = PIPELINE.build_report_packet(
            self.root, self.root / "attempts/report/attempt_001/report_packet.json"
        )
        packet = json.loads(packet_path.read_text(encoding="utf-8"))
        expected = {
            "task_info.json",
            "attempts/feature/attempt_001/result.json",
            "attempts/compare_D1/attempt_001/result.json",
            "attempts/judge/attempt_001/result.json",
            "attempts/fetch_D1/attempt_001/artifacts/D1.txt",
        }
        self.assertEqual(set(packet["source_sha256"]), expected)
        plan = self._valid_plan(packet)
        plan_path = self._add_report_attempt(plan, str(packet_path.relative_to(self.root)))

        for relative in sorted(expected):
            source = self.root / relative
            original = source.read_bytes()
            source.write_bytes(original + b" ")
            with self.subTest(relative=relative):
                with self.assertRaisesRegex(ValueError, "changed after packet creation"):
                    PIPELINE.materialize_report(
                        self.root, packet_path, plan_path, self.root / "report.json"
                    )
            source.write_bytes(original)

    def test_referenced_judge_packet_is_revalidated(self):
        judge_packet_path = PIPELINE.build_judge_packet(
            self.root, self.root / "attempts/judge/attempt_001/judge_packet.json"
        )
        judge_packet = json.loads(judge_packet_path.read_text(encoding="utf-8"))
        judge_result_path = self.root / "attempts/judge/attempt_001/result.json"
        judge = json.loads(judge_result_path.read_text(encoding="utf-8"))
        judge["judge_packet_file"] = str(judge_packet_path.relative_to(self.root))
        judge["judge_packet_sha256"] = judge_packet["packet_sha256"]
        judge_result_path.write_text(json.dumps(judge, ensure_ascii=False), encoding="utf-8")
        PIPELINE.build_report_packet(
            self.root, self.root / "attempts/report/attempt_001/report_packet.json"
        )

        fulltext = self.root / "attempts/fetch_D1/attempt_001/artifacts/D1.txt"
        fulltext.write_text(self.fulltexts["D1"] + "新增文字", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "judge packet validation failed"):
            PIPELINE.build_report_packet(
                self.root, self.root / "attempts/report/attempt_001/report_packet.json"
            )

    def test_strict_judge_packet_reference_is_mandatory_and_current(self):
        judge_path = self.root / "attempts/judge/attempt_001/result.json"
        original = json.loads(judge_path.read_text(encoding="utf-8"))

        for fields in ((), ("judge_packet_file",), ("judge_packet_sha256",)):
            judge = copy.deepcopy(original)
            judge.pop("judge_packet_file", None)
            judge.pop("judge_packet_sha256", None)
            for field in fields:
                judge[field] = original[field]
            judge_path.write_text(json.dumps(judge, ensure_ascii=False), encoding="utf-8")
            with self.subTest(fields=fields), self.assertRaisesRegex(
                ValueError, "requires non-empty judge_packet_file and judge_packet_sha256"
            ):
                PIPELINE.build_report_packet(
                    self.root, self.root / "attempts/report/attempt_001/report_packet.json"
                )

        wrong_hash = copy.deepcopy(original)
        wrong_hash["judge_packet_sha256"] = "0" * 64
        judge_path.write_text(json.dumps(wrong_hash, ensure_ascii=False), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "hash is invalid"):
            PIPELINE.build_report_packet(
                self.root, self.root / "attempts/report/attempt_001/report_packet.json"
            )

        judge_path.write_text(json.dumps(original, ensure_ascii=False), encoding="utf-8")
        packet_path = self.root / original["judge_packet_file"]
        packet = json.loads(packet_path.read_text(encoding="utf-8"))
        packet["selected_pointers"]["selected_feature_result_file"] = (
            "attempts/feature/old/result.json"
        )
        packet["selected_pointer_sha256"] = CONVERTER.selected_pointer_sha256(
            packet["selected_pointers"]
        )
        packet["source_sha256"] = {
            key: value
            for key, value in packet["source_sha256"].items()
            if key != "attempts/feature/attempt_001/result.json"
        }
        packet["source_sha256"]["attempts/feature/old/result.json"] = "0" * 64
        packet["packet_sha256"] = CONVERTER.packet_content_sha256(packet)
        packet_path.write_text(json.dumps(packet, ensure_ascii=False), encoding="utf-8")
        judge = copy.deepcopy(original)
        judge["judge_packet_sha256"] = packet["packet_sha256"]
        judge_path.write_text(json.dumps(judge, ensure_ascii=False), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "pointers differ"):
            PIPELINE.build_report_packet(
                self.root, self.root / "attempts/report/attempt_001/report_packet.json"
            )

        judge_path.write_text(json.dumps(original, ensure_ascii=False), encoding="utf-8")
        self._attach_current_judge_packet()
        fulltext = self.root / "attempts/fetch_D1/attempt_001/artifacts/D1.txt"
        fulltext.write_text(self.fulltexts["D1"] + "changed", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "selected source changed"):
            PIPELINE.build_report_packet(
                self.root, self.root / "attempts/report/attempt_001/report_packet.json"
            )

    def test_json_pointers_reject_absolute_paths_but_internal_paths_allow_them(self):
        feature_attempt = self.state["tasks"]["feature"]["attempts"][0]
        feature_attempt["output_file"] = str(
            self.root / "attempts/feature/attempt_001/result.json"
        )
        self._write_state()
        with self.assertRaisesRegex(ValueError, "workspace-relative"):
            PIPELINE.build_report_packet(
                self.root, self.root / "attempts/report/attempt_001/report_packet.json"
            )

        feature_attempt["output_file"] = "attempts/feature/attempt_001/result.json"
        compare_path = self.root / "attempts/compare_D1/attempt_001/result.json"
        compare = json.loads(compare_path.read_text(encoding="utf-8"))
        compare["selected_fulltext_file"] = str(
            self.root / "attempts/fetch_D1/attempt_001/artifacts/D1.txt"
        )
        compare_path.write_text(json.dumps(compare, ensure_ascii=False), encoding="utf-8")
        self._write_state()
        with self.assertRaisesRegex(ValueError, "selected_fulltext_file"):
            PIPELINE.build_judge_packet(
                self.root, self.root / "attempts/judge/attempt_001/new_packet.json"
            )

    def test_accepted_reuse_requires_matching_selected_compare_confirmation(self):
        self._configure_family_reuse()
        PIPELINE.build_report_packet(
            self.root, self.root / "attempts/report/attempt_001/report_packet.json"
        )

        self._configure_family_reuse(compare_status="rejected")
        with self.assertRaisesRegex(ValueError, "not confirmed by selected compare evidence"):
            PIPELINE.build_report_packet(
                self.root, self.root / "attempts/report/attempt_001/report_packet.json"
            )

    def test_compare_and_judge_mapping_confirmation_uses_validated_sets(self):
        mapping_ids = ["FAMILY-1-M1", "FAMILY-1-M2"]
        self._configure_family_reuse(
            compare_mapping_ids=list(reversed(mapping_ids)),
            judge_mapping_ids=mapping_ids,
        )
        PIPELINE.build_report_packet(
            self.root, self.root / "attempts/report/attempt_001/report_packet.json"
        )

        self._configure_family_reuse(
            compare_mapping_ids=mapping_ids[:1],
            judge_mapping_ids=mapping_ids,
        )
        with self.assertRaisesRegex(ValueError, "not confirmed by selected compare evidence"):
            PIPELINE.build_report_packet(
                self.root, self.root / "attempts/report/attempt_001/report_packet.json"
            )

        for invalid_ids in (
            [*mapping_ids, "UNKNOWN"],
            [mapping_ids[0], mapping_ids[0]],
        ):
            with self.subTest(invalid_ids=invalid_ids), self.assertRaisesRegex(
                ValueError, "judge packet validation failed"
            ):
                self._configure_family_reuse(compare_mapping_ids=invalid_ids)

    def test_selected_result_and_fetch_artifact_escapes_fail_before_read(self):
        feature_attempt = self.state["tasks"]["feature"]["attempts"][0]
        original_feature = feature_attempt["output_file"]
        feature_attempt["output_file"] = "../outside.json"
        self._write_state()
        with self.assertRaisesRegex(ValueError, "without '\\.\\.'"):
            PIPELINE.build_report_packet(
                self.root, self.root / "attempts/report/attempt_001/report_packet.json"
            )

        feature_attempt["output_file"] = original_feature
        fetch_result_path = self.root / self.state["tasks"]["fetch:D1"]["attempts"][0]["output_file"]
        fetch_result = json.loads(fetch_result_path.read_text(encoding="utf-8"))
        fetch_result["file_path"] = "../outside.txt"
        fetch_result_path.write_text(json.dumps(fetch_result), encoding="utf-8")
        self._write_state()
        with self.assertRaisesRegex(ValueError, "without '\\.\\.'"):
            PIPELINE.build_report_packet(
                self.root, self.root / "attempts/report/attempt_001/report_packet.json"
            )


class FailedPaperRenderingTest(unittest.TestCase):
    def test_failed_paper_is_rendered_in_main_report(self):
        data = {
            "publication_number": "{publication_number}",
            "patent_title": "测试专利",
            "failed_paper_fulltexts": [{
                "external_doc_id": "paper_001",
                "title": "Unavailable Paper",
                "doi": "{doi}",
                "status": "failed",
                "error_code": "anna_identity_mismatch",
                "failure_reason": "返回文件与目标论文不匹配",
                "identity_check_status": "failed",
                "affected_feature_ids": ["F2", "F4"],
                "manual_fulltext_status": "user_declined",
            }],
        }
        markdown = "\n".join(CONVERTER.render_law_report(data))
        self.assertIn("Unavailable Paper", markdown)
        self.assertIn("anna_identity_mismatch: 返回文件与目标论文不匹配", markdown)
        self.assertIn("F2、F4", markdown)

    def test_empty_failed_paper_list_is_explicit(self):
        markdown = "\n".join(CONVERTER.render_law_report({"failed_paper_fulltexts": []}))
        self.assertIn("### 4.3 论文全文获取失败清单\n\n无。", markdown)

    def test_failed_paper_inventory_uses_only_explicit_selected_attempt(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            attempts = []
            for attempt_id, status in (("attempt_old", "failed"), ("attempt_new", "completed")):
                output = root / "attempts" / attempt_id / "result.json"
                output.parent.mkdir(parents=True)
                output.write_text(
                    json.dumps({
                        "doc_id": "NPL:paper_1",
                        "mode": "paper_doi",
                        "status": status,
                        "title": attempt_id,
                    }),
                    encoding="utf-8",
                )
                attempts.append({
                    "attempt_id": attempt_id,
                    "output_file": str(output.relative_to(root)),
                    "status": "completed",
                })
            state = {
                "tasks": {
                    "fetch:paper": {
                        "agent": "fetch",
                        "selected_attempt": "attempt_old",
                        "attempts": list(reversed(attempts)),
                    }
                }
            }
            inventory = PIPELINE.failed_paper_fulltexts(root, state)
            self.assertEqual([item["title"] for item in inventory], ["attempt_old"])
            del state["tasks"]["fetch:paper"]["selected_attempt"]
            self.assertEqual(PIPELINE.failed_paper_fulltexts(root, state), [])


class PathAndPlanBoundaryTest(unittest.TestCase):
    def test_workspace_resolver_rejects_absolute_parent_and_symlink_escape(self):
        with tempfile.TemporaryDirectory() as tempdir, tempfile.TemporaryDirectory() as outside:
            root = Path(tempdir)
            (root / "inside.txt").write_text("ok", encoding="utf-8")
            (root / "escape").symlink_to(Path(outside), target_is_directory=True)
            self.assertEqual(
                CONVERTER.resolve_under_workspace(root, "inside.txt"),
                (root / "inside.txt").resolve(),
            )
            for value in ("", "../outside", str(Path(outside) / "x"), "escape/x"):
                with self.subTest(value=value):
                    with self.assertRaises(ValueError):
                        CONVERTER.resolve_under_workspace(root, value)
            self.assertEqual(
                PIPELINE._output_under(root, root / "inside.txt"),
                (root / "inside.txt").resolve(),
            )

    def test_report_plan_rejects_free_or_unknown_transition(self):
        packet = {
            "packet_sha256": "packet",
            "claims": [{"claim_number": 1, "type": "independent"}],
            "confirmed_family_reuse": [],
        }
        base = {
            "report_plan_contract_version": 1,
            "report_packet_sha256": "packet",
            "claim_order": [1],
        }
        injected_conclusion = "对比文件1完整公开全部特征，权利要求不具备新颖性。"
        free = {
            **base,
            "claim_sections": [{
                "claim_number": 1,
                "transition_text": injected_conclusion,
            }],
        }
        self.assertTrue(
            any("unknown" in error for error in CONVERTER.validate_report_plan(free, packet))
        )
        rendered = "\n".join(CONVERTER.render_strict_claim_sections({
            "claim_correspondence_analysis": [valid_claim_1_analysis()],
            "report_plan": free,
        }))
        self.assertNotIn(injected_conclusion, rendered)
        unknown = {
            **base,
            "claim_sections": [{
                "claim_number": 1,
                "transition_template_id": "custom",
            }],
        }
        self.assertTrue(
            any("transition_template_id" in error for error in CONVERTER.validate_report_plan(unknown, packet))
        )
        valid = {
            **base,
            "claim_sections": [{
                "claim_number": 1,
                "transition_template_id": "independent_claim_analysis",
            }],
        }
        self.assertEqual(CONVERTER.validate_report_plan(valid, packet), [])
        rendered = "\n".join(CONVERTER.render_strict_claim_sections({
            "claim_correspondence_analysis": [valid_claim_1_analysis()],
            "report_plan": valid,
        }))
        self.assertIn("以下独立列明本权利要求的对应事实。", rendered)

    def test_transition_templates_must_match_claim_and_reuse_structure(self):
        packet = {
            "packet_sha256": "packet",
            "claims": [
                {"claim_number": 1, "type": "independent"},
                {"claim_number": 2, "type": "dependent"},
            ],
            "confirmed_family_reuse": [{
                "family_id": "FAMILY-1",
                "status": "accepted",
                "primary_claim_number": 1,
                "member_claim_number": 2,
                "confirmed_unit_mapping_ids": ["FAMILY-1-M1"],
                "member_extra_unit_ids": ["C2U2"],
            }],
        }
        base = {
            "report_plan_contract_version": 1,
            "report_packet_sha256": "packet",
            "claim_order": [1, 2],
        }
        valid_reuse = {
            "family_id": "FAMILY-1",
            "primary_claim_number": 1,
            "referenced_unit_mapping_ids": ["FAMILY-1-M1"],
            "member_extra_unit_ids": ["C2U2"],
        }
        valid = {
            **base,
            "claim_sections": [
                {"claim_number": 1, "transition_template_id": "independent_claim_analysis"},
                {
                    "claim_number": 2,
                    "transition_template_id": "family_reuse_with_extras",
                    "family_reuse": valid_reuse,
                },
            ],
        }
        self.assertEqual(CONVERTER.validate_report_plan(valid, packet), [])

        no_reuse = copy.deepcopy(valid)
        del no_reuse["claim_sections"][1]["family_reuse"]
        self.assertTrue(any(
            "requires non-empty family_reuse" in error
            for error in CONVERTER.validate_report_plan(no_reuse, packet)
        ))

        independent_reuse = copy.deepcopy(valid)
        independent_reuse["claim_sections"][0] = {
            "claim_number": 1,
            "transition_template_id": "family_reuse_with_extras",
        }
        self.assertTrue(any(
            "requires non-empty family_reuse" in error
            for error in CONVERTER.validate_report_plan(independent_reuse, packet)
        ))

        dependent_independent = copy.deepcopy(valid)
        dependent_independent["claim_sections"][1] = {
            "claim_number": 2,
            "transition_template_id": "independent_claim_analysis",
        }
        self.assertTrue(any(
            "requires an independent claim" in error
            for error in CONVERTER.validate_report_plan(dependent_independent, packet)
        ))

        wrong_template = copy.deepcopy(valid)
        wrong_template["claim_sections"][1]["transition_template_id"] = "standard_five_part"
        self.assertTrue(any(
            "family_reuse requires family_reuse_with_extras" in error
            for error in CONVERTER.validate_report_plan(wrong_template, packet)
        ))

        rejected_packet = copy.deepcopy(packet)
        rejected_packet["confirmed_family_reuse"][0]["status"] = "rejected"
        self.assertTrue(any(
            "not accepted by judge" in error
            for error in CONVERTER.validate_report_plan(valid, rejected_packet)
        ))


if __name__ == "__main__":
    unittest.main()
