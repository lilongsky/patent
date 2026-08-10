import importlib.util
import json
import hashlib
import os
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


def valid_feature_result(version=3):
    result = {
        "retrieval_contract_version": version,
        "atomic_features": [{
            "id": "F1",
            "translation_variants_en": ["data gathering", "data summation"],
        }],
    }
    if version == 3:
        result["atomic_features"][0].update({
            "synonyms_cn": ["数据聚合"],
            "key_terms_cn": ["数据统计", "日志聚合"],
        })
    return result


def write_v3_evidence(path, query_text, cutoff, total, *, probe=True, role="probe", body_override=None):
    normalized = f"{query_text} AND PBDT:[* TO {cutoff}]"
    limit = 1 if probe else 20
    request_body = body_override or json.dumps({"query_text": normalized, "limit": limit, "offset": 0}, ensure_ascii=False, separators=(",", ":"))
    response_body = json.dumps({
        "status": True,
        "error_code": 0,
        "data": {"results": [], "result_count": 0, "total_search_result_count": total},
    }, ensure_ascii=False, separators=(",", ":"))
    request = {
        "method": "POST",
        "path": "/search/patent/query-search-patent/v2",
        "body": request_body,
        "output_file": str(path.resolve()),
        "call_role": role,
    }
    if probe:
        request["probe"] = True
    response = {"http_status": 200, "body": response_body}
    evidence = {
        "schema_version": "patsnap-mcp-evidence-v1",
        "evidence_schema_version": 2,
        "provider": "patsnap",
        "tool": "search_patents",
        "recorded_at": "2026-08-10T00:00:00Z",
        "query_sha256": hashlib.sha256(normalized.encode()).hexdigest(),
        "pub_date_before": cutoff,
        "call_role": role,
        "query_validation": {"normalized_query": normalized, "has_tacd": True},
        "request": request,
        "response": response,
    }
    evidence["call_receipt"] = VALIDATOR._v3_receipt(request, response)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


GO_SCANNER_CASES = (
    ("TACD:(battery)", True),
    ("((TACD:(battery)))", True),
    ("  ( ( tacd : (battery) ) ) AND PBDT:[* TO 20240101]", True),
    ("CPC:(H01M*) AND TACD:(battery)", True),
    ("IPC:(H01M*) AND (TACD:(battery))", True),
    ("TACD:(battery) AND PBDT:[* TO 20240101]", True),
    ("TACD:($W2 data acquisition)", True),
    ("TACD:(acquisi*)", True),
    ("TACD:(CPC:(battery))", True),
    ('TTL:("ordinary text says TACD:(battery)")', False),
    ("ABST:(ordinary text TACD: battery)", False),
    ("CPC:(TACD:(battery))", False),
    ("CPC:H01M TACD:(battery)", False),
    ('TTL:"TACD:(battery)"', False),
    ('"TACD:(battery)"', False),
    ('TTL:("ordinary text says \\" TACD:(battery)")', False),
)


def canonical_v3_fixture(root, *, zh_total=10, en_total=10, search_selected="attempt_001", feature_selected="attempt_001"):
    root = Path(root).resolve()
    cutoff = "20240201"
    feature_task_key = "feature:round_001"
    search_task_key = "search:round_001"
    feature_rel = "attempts/feature_round_001/attempt_001/result.json"
    search_rel = "attempts/search_round_001/attempt_001/result.json"
    feature = {
        "task_key": feature_task_key,
        "attempt_id": "attempt_001",
        "retrieval_contract_version": 3,
        "atomic_features": [{
            "id": "F1",
            "feature_cn": "数据聚合",
            "feature_native_en": "data aggregation",
            "synonyms_cn": ["数据汇总"],
            "key_terms_cn": ["数据统计", "日志聚合"],
            "synonyms_en": ["data summarization"],
            "translation_variants_en": ["data aggregation", "data collection"],
        }],
    }
    feature_path = root / feature_rel
    feature_path.parent.mkdir(parents=True, exist_ok=True)
    feature_path.write_text(json.dumps(feature, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    feature_sha = hashlib.sha256(feature_path.read_bytes()).hexdigest()
    evidence_dir = root / "attempts/search_round_001/attempt_001/evidence"
    zh_text, en_text = "TACD:(数据聚合)", "TACD:($W2 data aggregation)"
    evidence_paths = [evidence_dir / "zh_probe.json", evidence_dir / "en_probe.json"]
    write_v3_evidence(evidence_paths[0], zh_text, cutoff, zh_total)
    write_v3_evidence(evidence_paths[1], en_text, cutoff, en_total)
    evidence_rels = [str(path.relative_to(root)) for path in evidence_paths]
    result = {
        "retrieval_contract_version": 3,
        "task_key": search_task_key,
        "attempt_id": "attempt_001",
        "round_id": "round_001",
        "search_goal": "gap_search",
        "input_feature": {"task_key": feature_task_key, "attempt_id": "attempt_001", "result_file": feature_rel, "sha256": feature_sha},
        "gap_route_id": "gap_route_001",
        "prior_art_cutoff_date": cutoff,
        "patsnap_queries": [
            {"query_id": "q_zh", "scope": {"gap_route_id": "gap_route_001", "language": "zh", "purpose": "gap_feature_proximity", "target_feature_ids": ["F1"]}, "query_text": zh_text, "expression_source": "feature_cn", "term_groups": [{"target_feature_id": "F1", "terms": ["数据聚合"], "source": "F1.feature_cn"}]},
            {"query_id": "q_en", "scope": {"gap_route_id": "gap_route_001", "language": "en", "purpose": "gap_feature_proximity", "target_feature_ids": ["F1"]}, "query_text": en_text, "expression_source": "translation_variants_en", "term_groups": [{"target_feature_id": "F1", "terms": ["data aggregation"], "source": "F1.translation_variants_en"}]},
        ],
        "patsnap_calls": [
            {"query_id": "q_zh", "role": "probe", "evidence_file": evidence_rels[0]},
            {"query_id": "q_en", "role": "probe", "evidence_file": evidence_rels[1]},
        ],
    }
    search_path = root / search_rel
    search_path.parent.mkdir(parents=True, exist_ok=True)
    search_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    state = {
        "contract_version": 5,
        "prior_art_cutoff_date": cutoff,
        "search_source_priority": {"status": "resolved", "preferred": "patent", "fallback": "paper", "basis": "feature_recommendation"},
        "search_gap_exists": True,
        "search_gap_source_files": ["gap-source.json"],
        "gap_source_routes": {"gap_route_001": {"status": "running", "target_feature_ids": ["F1"], "source_files": ["gap-source.json"], "preferred": "patent", "fallback": "paper", "confidence": "high", "reason_codes": ["device_structure_or_relationship"], "source_progress": {"patent": "completed", "paper": "not_started"}, "completion_reason": None}},
        "rounds": {"round_001": {"search_goal": "gap_search", "gap_route_id": "gap_route_001", "search_task_key": search_task_key, "source": "patent"}},
        "search_loops": {"novelty_search": {"status": "not_started"}, "gap_search": {"status": "completed"}},
        "paper_search_loops": {"novelty_search": {"status": "not_started"}, "gap_search": {"status": "not_started"}},
        "tasks": {
            feature_task_key: {"agent": "feature", "selected_attempt": feature_selected, "attempts": [{"attempt_id": "attempt_001", "attempt_dir": "attempts/feature_round_001/attempt_001", "output_file": feature_rel, "artifact_files": [], "status": "completed"}]},
            search_task_key: {"agent": "search", "selected_attempt": search_selected, "attempts": [{"attempt_id": "attempt_001", "attempt_dir": "attempts/search_round_001/attempt_001", "output_file": search_rel, "artifact_files": evidence_rels, "status": "completed"}]},
        },
        "running_tasks": [],
    }
    (root / "task_info.json").write_text(json.dumps({"prior_art_cutoff_date": cutoff}, indent=2) + "\n", encoding="utf-8")
    (root / "workflow_state.json").write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return root, search_path


class RetrievalContractValidationTest(unittest.TestCase):
    def test_search_frontmatter_matches_registered_server_and_tools(self):
        text = (SCRIPT.parents[1] / ".claude/agents/search.md").read_text(encoding="utf-8")
        frontmatter = VALIDATOR.parse_frontmatter(text)
        self.assertIsNotNone(frontmatter)
        self.assertEqual(frontmatter["tools"], VALIDATOR.SEARCH_FRONTMATTER_TOOLS)
        self.assertEqual(frontmatter["mcpServers"], VALIDATOR.SEARCH_FRONTMATTER_SERVERS)

    def test_frontmatter_rejects_duplicate_contract_keys(self):
        for key, value in (("name", "search"), ("tools", "[Read]"), ("mcpServers", "[epo]")):
            with self.subTest(key=key):
                source = "\n".join([
                    "---", "name: search", "description: test", "tools: [Read]",
                    "mcpServers: [epo]", "model: fable", f"{key}: {value}", "---", "",
                ])
                self.assertIsNone(VALIDATOR.parse_frontmatter(source))

    def test_frontmatter_rejects_bad_quotes_and_empty_list_items(self):
        base = ["---", "name: search", "description: test", "tools: [Read, Write]", "mcpServers: [epo]", "model: fable", "---", ""]
        for name, replacement in (
            ("unclosed quote", 'name: "search'),
            ("mismatched quote", 'name: "search\''),
            ("double comma", "tools: [Read,, Write]"),
            ("leading comma", "tools: [, Read, Write]"),
            ("trailing comma", "tools: [Read, Write,]"),
            ("flow map", "description: {bad: value}"),
            ("anchor", "description: &x test"),
            ("block scalar", "description: >"),
        ):
            with self.subTest(name=name):
                source = list(base)
                source[1 if name.endswith("quote") else 3] = replacement
                self.assertIsNone(VALIDATOR.parse_frontmatter("\n".join(source)))

    def test_python_tacd_scanner_matches_go_cases(self):
        for query, valid in GO_SCANNER_CASES:
            with self.subTest(query=query):
                self.assertEqual(bool(VALIDATOR._v3_tacd_text(query)), valid)

    def test_feature_requires_machine_translation_variants(self):
        errors = []
        result = valid_feature_result(version=2)
        result["atomic_features"][0]["translation_variants_en"] = ["one"]
        VALIDATOR.validate_feature_result(Path("feature.json"), result, errors)
        self.assertTrue(any("requires 2-5 translation_variants_en" in error for error in errors))

    def test_v3_feature_requires_synonyms_cn(self):
        for synonyms in (None, []):
            with self.subTest(synonyms=synonyms):
                result = valid_feature_result()
                if synonyms is None:
                    result["atomic_features"][0].pop("synonyms_cn")
                else:
                    result["atomic_features"][0]["synonyms_cn"] = synonyms
                errors = []
                VALIDATOR.validate_feature_result(Path("feature.json"), result, errors)
                self.assertTrue(any("synonyms_cn" in error for error in errors))

    def test_v3_feature_requires_two_to_four_chinese_key_terms(self):
        for key_terms in (["数据"], ["数据", "日志", "聚合", "参数", "关系"]):
            with self.subTest(key_terms=key_terms):
                result = valid_feature_result()
                result["atomic_features"][0]["key_terms_cn"] = key_terms
                errors = []
                VALIDATOR.validate_feature_result(Path("feature.json"), result, errors)
                self.assertTrue(any("2-4 non-empty Chinese key_terms_cn" in error for error in errors))

    def test_v3_feature_accepts_valid_chinese_material(self):
        errors = []
        VALIDATOR.validate_feature_result(Path("feature.json"), valid_feature_result(), errors)
        self.assertEqual(errors, [])

    def test_v3_feature_accepts_clean_technical_forms(self):
        result = valid_feature_result()
        result["atomic_features"][0].update({
            "synonyms_cn": ["5G通信"],
            "key_terms_cn": ["温度/压力传感器", "锂离子电池-热管理"],
        })
        errors = []
        VALIDATOR.validate_feature_result(Path("feature.json"), result, errors)
        self.assertEqual(errors, [])

    def test_v2_feature_keeps_old_rules(self):
        errors = []
        VALIDATOR.validate_feature_result(Path("feature.json"), valid_feature_result(version=2), errors)
        self.assertEqual(errors, [])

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


class SearchV3FixtureTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tempdir.cleanup()

    def fixture(self):
        return canonical_v3_fixture(tempfile.mkdtemp(dir=self.tempdir.name))

    def rewrite(self, path, mutate):
        payload = json.loads(path.read_text(encoding="utf-8"))
        mutate(payload)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def update_evidence(self, root, result, index, mutate, *, refresh=True):
        call = result["patsnap_calls"][index]
        path = Path(root) / call["evidence_file"]
        evidence = json.loads(path.read_text(encoding="utf-8"))
        mutate(evidence)
        if refresh:
            evidence["call_receipt"] = VALIDATOR._v3_receipt(evidence["request"], evidence["response"])
        path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def rewrite_query(self, root, result, query_id, query_text):
        query = next(item for item in result["patsnap_queries"] if item["query_id"] == query_id)
        query["query_text"] = query_text
        for call in result["patsnap_calls"]:
            if call["query_id"] != query_id:
                continue
            path = Path(root) / call["evidence_file"]
            evidence = json.loads(path.read_text(encoding="utf-8"))
            normalized = f"{query_text} AND PBDT:[* TO 20240201]"
            body = json.loads(evidence["request"]["body"])
            body["query_text"] = normalized
            evidence["request"]["body"] = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
            evidence["query_validation"]["normalized_query"] = normalized
            evidence["query_sha256"] = hashlib.sha256(normalized.encode()).hexdigest()
            evidence["call_receipt"] = VALIDATOR._v3_receipt(evidence["request"], evidence["response"])
            path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def make_v2_result(self, result, goal):
        old = valid_search_result()
        old.update({"task_key": "search:round_001", "attempt_id": "attempt_001", "retrieval_contract_version": 2, "search_goal": goal})
        result.clear()
        result.update(old)

    def add_probe(self, root, result, query_id, total, name):
        query = next(item for item in result["patsnap_queries"] if item["query_id"] == query_id)
        evidence_path = Path(root) / "attempts/search_round_001/attempt_001/evidence" / f"{name}.json"
        write_v3_evidence(evidence_path, query["query_text"], "20240201", total)
        relative = str(evidence_path.relative_to(root))
        call = {"query_id": query_id, "role": "probe", "evidence_file": relative}
        insert_at = next((index for index, item in enumerate(result["patsnap_calls"]) if item["query_id"] == "q_en"), len(result["patsnap_calls"])) if query_id == "q_zh" else len(result["patsnap_calls"])
        result["patsnap_calls"].insert(insert_at, call)
        state_path = Path(root) / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["search:round_001"]["attempts"][0]["artifact_files"].append(relative)
        state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

    def add_materialize(self, root, result, query_id, total, name, limit=20):
        query = next(item for item in result["patsnap_queries"] if item["query_id"] == query_id)
        evidence_path = Path(root) / "attempts/search_round_001/attempt_001/evidence" / f"{name}.json"
        write_v3_evidence(evidence_path, query["query_text"], "20240201", total, probe=False, role="materialize")
        if limit != 20:
            evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
            body = json.loads(evidence["request"]["body"])
            body["limit"] = limit
            evidence["request"]["body"] = json.dumps(body, separators=(",", ":"))
            evidence["call_receipt"] = VALIDATOR._v3_receipt(evidence["request"], evidence["response"])
            evidence_path.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
        relative = str(evidence_path.relative_to(root))
        index = 1 if query_id == "q_zh" else len(result["patsnap_calls"])
        result["patsnap_calls"].insert(index, {"query_id": query_id, "role": "materialize", "evidence_file": relative})
        state_path = Path(root) / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["search:round_001"]["attempts"][0]["artifact_files"].append(relative)
        state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

    def add_fallback(self, result, reason="patsnap_bilingual_no_accepted"):
        result["fallback_reason"] = reason
        result["fallback_source_files"] = [call["evidence_file"] for call in result["patsnap_calls"]]
        old = valid_search_result()
        result["search_queries"], result["query_diversity"] = old["search_queries"], old["query_diversity"]

    def update_state(self, root, mutate):
        path = Path(root) / "workflow_state.json"
        state = json.loads(path.read_text(encoding="utf-8"))
        mutate(state)
        path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def update_feature(self, root, mutate):
        path = Path(root) / "attempts/feature_round_001/attempt_001/result.json"
        feature = json.loads(path.read_text(encoding="utf-8"))
        mutate(feature)
        path.write_text(json.dumps(feature, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def update_feature_and_hash(self, root, result, mutate):
        self.update_feature(root, mutate)
        path = Path(root) / result["input_feature"]["result_file"]
        result["input_feature"]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()

    def set_machine_query(self, root, result, term, query_text):
        self.update_feature_and_hash(
            root,
            result,
            lambda feature: feature["atomic_features"][0]["translation_variants_en"].append(term),
        )
        query = next(item for item in result["patsnap_queries"] if item["query_id"] == "q_en")
        query["term_groups"][0]["terms"] = [term]
        self.rewrite_query(root, result, "q_en", query_text)

    def test_canonical_fixture_passes(self):
        root, _ = self.fixture()
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_screen_remains_v2(self):
        root, _ = self.fixture()
        state_path = Path(root) / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["search:round_001"]["agent"] = "screen"
        state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(VALIDATOR.validate_task_workspace(root))

    def test_sol_xhigh_canonical_repairs(self):
        def term_missing(root, result, query_id, text):
            self.rewrite_query(root, result, query_id, text)

        def route_union(root, result):
            feature_path = Path(root) / "attempts/feature_round_001/attempt_001/result.json"
            feature = json.loads(feature_path.read_text(encoding="utf-8"))
            feature["atomic_features"].append({
                "id": "F2", "feature_cn": "数据筛选", "feature_native_en": "data filtering",
                "synonyms_cn": ["数据过滤"], "key_terms_cn": ["数据选择", "日志筛选"],
                "synonyms_en": ["data selection"], "translation_variants_en": ["data filtering", "data selection"],
            })
            feature_path.write_text(json.dumps(feature, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            result["input_feature"]["sha256"] = hashlib.sha256(feature_path.read_bytes()).hexdigest()
            self.update_state(root, lambda state: state["gap_source_routes"]["gap_route_001"].update(target_feature_ids=["F1", "F2"]))

        def malformed_provider_fallback(root, result):
            body = {"status": True, "error_code": 0, "data": {"results": {}, "result_count": "0", "total_search_result_count": "0"}}
            for index in (0, 1):
                self.update_evidence(root, result, index, lambda evidence: evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))
            result["fallback_reason"] = "patsnap_provider_error"
            result["fallback_source_files"] = [call["evidence_file"] for call in result["patsnap_calls"]]
            old = valid_search_result()
            result["search_queries"], result["query_diversity"] = old["search_queries"], old["query_diversity"]

        cases = [
            ("Chinese declared term absent from TACD", lambda root, result: term_missing(root, result, "q_zh", "TACD:(其他)"), False),
            ("English declared term absent from TACD", lambda root, result: term_missing(root, result, "q_en", "TACD:(other)"), False),
            ("nested CPC TACD text", lambda root, result: term_missing(root, result, "q_zh", 'CPC:("TACD:(数据聚合)")'), False),
            ("route target union omits F2", route_union, False),
            ("short unsafe wildcard", lambda root, result: term_missing(root, result, "q_en", "TACD:(data aggregation d*)"), False),
            ("materialize limit exceeds cap", lambda root, result: self.add_materialize(root, result, "q_zh", 10, "limit_materialize", limit=150), False),
            ("materialize total differs from accepted probe", lambda root, result: self.add_materialize(root, result, "q_zh", 0, "total_materialize"), False),
            ("selected gap v2", lambda root, result: self.make_v2_result(result, "gap_search"), False),
            ("historic unselected gap v2", lambda root, result: (self.update_state(root, lambda state: state["tasks"]["search:round_001"].update(selected_attempt=None)), self.make_v2_result(result, "gap_search")), True),
            ("int64 overflow", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: (lambda body: body["data"].update(total_search_result_count=2 ** 63) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"]))), False),
            ("recorded_at object", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: evidence.update(recorded_at={})), False),
            ("malformed success envelope derives provider fallback", malformed_provider_fallback, True),
        ]
        for name, mutate, expected_valid in cases:
            with self.subTest(name=name):
                root, result_path = self.fixture()
                result = json.loads(result_path.read_text(encoding="utf-8"))
                mutate(root, result)
                result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                errors = VALIDATOR.validate_task_workspace(root)
                self.assertEqual(errors == [], expected_valid, (name, errors))

    def test_sol_round_two_scanner_and_wildcard_cases(self):
        def nested_chinese(root, result):
            self.rewrite_query(root, result, "q_zh", "TACD:(CPC:(数据聚合))")

        def metadata_boundary(root, result):
            self.set_machine_query(root, result, "data", "TACD:(metadata)")

        def pseudo_tacd_after_cpc(root, result):
            self.set_machine_query(root, result, "battery", "CPC:H01M TACD:(battery)")

        def f2_only_nested(root, result):
            self.update_feature_and_hash(root, result, lambda feature: feature["atomic_features"].append({
                "id": "F2", "feature_cn": "数据筛选", "feature_native_en": "data filtering",
                "synonyms_cn": ["数据过滤"], "key_terms_cn": ["数据选择", "日志筛选"],
                "synonyms_en": ["data selection"], "translation_variants_en": ["data filtering", "data selection"],
            }))
            self.update_state(root, lambda state: state["gap_source_routes"]["gap_route_001"].update(target_feature_ids=["F1", "F2"]))
            query = result["patsnap_queries"][0]
            query["scope"]["target_feature_ids"] = ["F2"]
            query["term_groups"] = [{"target_feature_id": "F2", "terms": ["数据筛选"], "source": "F2.feature_cn"}]
            self.rewrite_query(root, result, "q_zh", "TACD:(CPC:(数据筛选))")

        cases = [
            ("nested CPC term", nested_chinese, False),
            ("metadata does not match data", metadata_boundary, False),
            ("CPC prefix TACD", pseudo_tacd_after_cpc, False),
            ("F2 term only nested CPC", f2_only_nested, False),
            ("safe acquisition wildcard", lambda root, result: self.set_machine_query(root, result, "acquisi*", "TACD:(acquisi*)"), True),
            ("safe W2 phrase", lambda root, result: self.set_machine_query(root, result, "data acquisition", "TACD:($W2 data acquisition)"), True),
        ]
        for name, mutate, expected_valid in cases:
            with self.subTest(name=name):
                root, result_path = self.fixture()
                result = json.loads(result_path.read_text(encoding="utf-8"))
                mutate(root, result)
                result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                self.assertEqual(VALIDATOR.validate_task_workspace(root) == [], expected_valid, name)

    def test_sol_round_two_symlink_provider_and_epo_cases(self):
        def evidence_symlink(root, result):
            path = Path(root) / result["patsnap_calls"][0]["evidence_file"]
            real = path.with_name("zh_real.json")
            path.rename(real)
            os.symlink(real.name, path)

        def feature_symlink(root, result):
            path = Path(root) / result["input_feature"]["result_file"]
            real = path.with_name("feature_real.json")
            path.rename(real)
            os.symlink(real.name, path)

        def negative_count(root, result, field):
            def mutate(evidence):
                body = json.loads(evidence["response"]["body"])
                body["data"][field] = -1
                evidence["response"]["body"] = json.dumps(body, separators=(",", ":"))
            self.update_evidence(root, result, 0, mutate)

        def malformed_epo(root, result, terms):
            for index in (0, 1):
                self.update_evidence(root, result, index, lambda evidence: (lambda body: body["data"].update(total_search_result_count=0) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))
            self.add_fallback(result)
            result["search_queries"]["epo"][0]["term_groups"][0]["terms"] = terms

        cases = [
            ("evidence symlink", evidence_symlink, False),
            ("Feature symlink", feature_symlink, False),
            ("negative result_count", lambda root, result: negative_count(root, result, "result_count"), False),
            ("negative total", lambda root, result: negative_count(root, result, "total_search_result_count"), False),
        ]
        for name, mutate, expected_valid in cases:
            with self.subTest(name=name):
                root, result_path = self.fixture()
                result = json.loads(result_path.read_text(encoding="utf-8"))
                mutate(root, result)
                result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                self.assertEqual(VALIDATOR.validate_task_workspace(root) == [], expected_valid, name)

        for terms in (None, {"term": "bad"}, [["nested"]], ["ok", 1], ["ok", "ok"]):
            with self.subTest(epo_terms=terms):
                root, result_path = self.fixture()
                result = json.loads(result_path.read_text(encoding="utf-8"))
                malformed_epo(root, result, terms)
                result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                try:
                    errors = VALIDATOR.validate_task_workspace(root)
                except Exception as exc:
                    self.fail(f"malformed EPO terms raised: {exc}")
                self.assertTrue(errors)

    def test_v3_rejects_non_patent_search_field(self):
        root, result_path = self.fixture()
        self.rewrite(result_path, lambda result: result.update(non_patent_search={"status": "disabled"}))
        self.assertTrue(VALIDATOR.validate_task_workspace(root))

    def test_v2_novelty_and_common_are_epo_only(self):
        for goal in ("novelty_search", "common_knowledge_evidence"):
            with self.subTest(goal=goal):
                root, result_path = self.fixture()
                result = json.loads(result_path.read_text(encoding="utf-8"))
                self.make_v2_result(result, goal)
                result.update({"provider": "patsnap", "patsnap_artifact_file": "evidence.json", "patsnap_calls": []})
                result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                self.assertTrue(VALIDATOR.validate_task_workspace(root))

    def test_artifact_files_are_unique_string_arrays(self):
        for value in (("attempts/search_round_001/attempt_001/evidence/zh_probe.json",) * 2, [None]):
            with self.subTest(value=value):
                root, _ = self.fixture()
                self.update_state(root, lambda state: state["tasks"]["search:round_001"]["attempts"][0].update(artifact_files=value))
                self.assertTrue(VALIDATOR.validate_task_workspace(root))

    def test_epo_fallback_terms_null_fails_without_traceback(self):
        root, result_path = self.fixture()
        result = json.loads(result_path.read_text(encoding="utf-8"))
        self.update_evidence(root, result, 0, lambda evidence: (lambda body: body["data"].update(total_search_result_count=0) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))
        self.update_evidence(root, result, 1, lambda evidence: (lambda body: body["data"].update(total_search_result_count=0) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))
        self.add_fallback(result)
        result["search_queries"]["epo"][0]["term_groups"][0]["terms"] = None
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            errors = VALIDATOR.validate_task_workspace(root)
        except Exception as exc:  # a malformed artifact must be a normal validation failure
            self.fail(f"validator raised on terms=null: {exc}")
        self.assertTrue(errors)

    def test_top_level_canonical_matrix_batch_one(self):
        mutations = [
            ("status alias", lambda result: result.update(status="completed")),
            ("outcome alias", lambda result: result.update(outcome="accepted")),
            ("accepted alias", lambda result: result.update(accepted=True)),
            ("total alias", lambda result: result.update(total_results=10)),
            ("query hash alias", lambda result: result.update(query_sha256="deadbeef")),
            ("initial cap alias", lambda result: result.update(initial_result_cap=100)),
            ("effective cap alias", lambda result: result.update(effective_result_cap=100)),
            ("top sequence alias", lambda result: result.update(sequence=1)),
            ("top scope alias", lambda result: result.update(scope={})),
            ("unknown input alias", lambda result: result["input_feature"].update(selected_attempt_id="attempt_001")),
            ("query extra", lambda result: result["patsnap_queries"][0].update(accepted=True)),
            ("query scope extra", lambda result: result["patsnap_queries"][0]["scope"].update(status="running")),
            ("query duplicate id", lambda result: result["patsnap_queries"][1].update(query_id="q_zh")),
            ("query bad purpose", lambda result: result["patsnap_queries"][0]["scope"].update(purpose="banana")),
            ("query nested terms", lambda result: result["patsnap_queries"][0]["term_groups"][0].update(terms=[["数据聚合"]])),
            ("call extra", lambda result: result["patsnap_calls"][0].update(sequence=1)),
            ("call index alias", lambda result: result["patsnap_calls"][0].update(call_index=1)),
            ("call bad role", lambda result: result["patsnap_calls"][0].update(role="materialize")),
            ("call unknown query", lambda result: result["patsnap_calls"][0].update(query_id="q_missing")),
            ("call duplicate evidence", lambda result: result["patsnap_calls"][1].update(evidence_file=result["patsnap_calls"][0]["evidence_file"])),
        ]
        for name, mutate in mutations:
            with self.subTest(name=name):
                root, result_path = self.fixture()
                self.rewrite(result_path, mutate)
                self.assertTrue(VALIDATOR.validate_task_workspace(root), name)

    def test_evidence_and_identity_matrix_batch_two(self):
        def unknown_evidence(root, result):
            self.update_evidence(root, result, 0, lambda evidence: evidence.update(extra=True))

        def duplicate_copy(root, result):
            source = Path(root) / result["patsnap_calls"][0]["evidence_file"]
            target = source.with_name("zh_copy.json")
            target.write_bytes(source.read_bytes())
            rel = str(target.relative_to(root))
            result["patsnap_calls"][0]["evidence_file"] = rel
            state_path = Path(root) / "workflow_state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["tasks"]["search:round_001"]["attempts"][0]["artifact_files"].append(rel)
            state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

        def path_alias(root, result, name):
            source = Path(root) / result["patsnap_calls"][0]["evidence_file"]
            target = source.with_name(name)
            target.write_bytes(source.read_bytes())
            rel = str(target.relative_to(root))
            result["patsnap_calls"][0]["evidence_file"] = rel
            state_path = Path(root) / "workflow_state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["tasks"]["search:round_001"]["attempts"][0]["artifact_files"].append(rel)
            state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

        def hardlink_copy(root, result):
            source = Path(root) / result["patsnap_calls"][0]["evidence_file"]
            target = source.with_name("zh_hardlink.json")
            os.link(source, target)
            rel = str(target.relative_to(root))
            result["patsnap_calls"][0]["evidence_file"] = rel
            state_path = Path(root) / "workflow_state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["tasks"]["search:round_001"]["attempts"][0]["artifact_files"].append(rel)
            state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

        def symlink_copy(root, result):
            source = Path(root) / result["patsnap_calls"][0]["evidence_file"]
            target = source.with_name("zh_symlink.json")
            os.symlink(source, target)
            rel = str(target.relative_to(root))
            result["patsnap_calls"][0]["evidence_file"] = rel
            state_path = Path(root) / "workflow_state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["tasks"]["search:round_001"]["attempts"][0]["artifact_files"].append(rel)
            state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

        def outside_copy(root, result):
            source = Path(root) / result["patsnap_calls"][0]["evidence_file"]
            target = Path(root) / "outside.json"
            target.write_bytes(source.read_bytes())
            result["patsnap_calls"][0]["evidence_file"] = str(target.relative_to(root))
            state_path = Path(root) / "workflow_state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["tasks"]["search:round_001"]["attempts"][0]["artifact_files"].append(str(target.relative_to(root)))
            state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

        mutations = [
            ("unknown evidence key", lambda root, result: unknown_evidence(root, result)),
            ("copied evidence bytes", duplicate_copy),
            ("case path alias", lambda root, result: path_alias(root, result, "ZH.json")),
            ("NFC path alias", lambda root, result: path_alias(root, result, "zh_\u00e9.json")),
            ("NFD path alias", lambda root, result: path_alias(root, result, "zh_e\u0301.json")),
            ("schema version", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: evidence.update(schema_version="v2"))),
            ("evidence schema type", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: evidence.update(evidence_schema_version="2"))),
            ("top role mismatch", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: evidence.update(call_role="materialize"))),
            ("request output mismatch", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: evidence["request"].update(output_file="/tmp/other.json"))),
            ("probe false", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: evidence["request"].update(probe=False))),
            ("receipt replay", lambda root, result: self.update_evidence(root, result, 1, lambda evidence: evidence.update(call_receipt=json.loads((Path(root) / result["patsnap_calls"][0]["evidence_file"]).read_text())["call_receipt"]), refresh=False)),
            ("HTTP status string", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: evidence["response"].update(http_status="200"))),
            ("response body type", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: evidence["response"].update(body={"not": "text"}), refresh=False)),
            ("results object", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: (lambda body: body["data"].update(results={}) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))),
            ("result count string", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: (lambda body: body["data"].update(result_count="0") or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))),
            ("total string", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: (lambda body: body["data"].update(total_search_result_count="10") or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))),
            ("invalid provider body on both tracks", lambda root, result: (self.update_evidence(root, result, 0, lambda evidence: evidence["response"].update(body="not-json")), self.update_evidence(root, result, 1, lambda evidence: evidence["response"].update(body="not-json")))),
            ("missing query validation", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: evidence.pop("query_validation"))),
            ("query validation bool", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: evidence["query_validation"].update(has_tacd=1))),
            ("body limit string", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: (lambda body: body.update(limit="1") or evidence["request"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["request"]["body"])))),
            ("body query drift", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: (lambda body: body.update(query_text="TACD:(other)") or evidence["request"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["request"]["body"])))),
            ("unregistered evidence", lambda root, result: result["patsnap_calls"][1].update(evidence_file="attempts/search_round_001/attempt_001/evidence/missing.json")),
            ("hardlink evidence", hardlink_copy),
            ("symlink evidence", symlink_copy),
            ("outside evidence", outside_copy),
        ]
        for name, mutate in mutations:
            with self.subTest(name=name):
                root, result_path = self.fixture()
                result = json.loads(result_path.read_text(encoding="utf-8"))
                mutate(root, result)
                result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                self.assertTrue(VALIDATOR.validate_task_workspace(root), name)

    def test_attempt_artifact_aliases_fail_even_with_synced_call_binding(self):
        def add_aliases(root, result, names):
            source = Path(root) / result["patsnap_calls"][0]["evidence_file"]
            targets = [source.with_name(name) for name in names]
            for target in targets:
                if not target.exists():
                    os.link(source, target)
            chosen = targets[0]
            evidence = json.loads(chosen.read_text(encoding="utf-8"))
            evidence["request"]["output_file"] = str(chosen.resolve())
            evidence["call_receipt"] = VALIDATOR._v3_receipt(evidence["request"], evidence["response"])
            chosen.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            call = result["patsnap_calls"][0]
            call["evidence_file"] = str(chosen.relative_to(root))
            self.update_state(root, lambda state: state["tasks"]["search:round_001"]["attempts"][0]["artifact_files"].extend(
                str(target.relative_to(root)) for target in targets
            ))

        for name, aliases in (
            ("case", ("ZH_PROBE.json",)),
            ("NFC/NFD", ("zh_\u00e9.json", "zh_e\u0301.json")),
        ):
            with self.subTest(name=name):
                root, result_path = self.fixture()
                result = json.loads(result_path.read_text(encoding="utf-8"))
                add_aliases(root, result, aliases)
                result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                errors = VALIDATOR.validate_task_workspace(root)
                self.assertTrue(any("artifact inode" in error or "path alias" in error for error in errors), name)

        root, result_path = self.fixture()
        ordinary = Path(root) / "attempts/search_round_001/attempt_001/notes.txt"
        ordinary.write_text("not JSON", encoding="utf-8")
        self.update_state(root, lambda state: state["tasks"]["search:round_001"]["attempts"][0]["artifact_files"].append(
            str(ordinary.relative_to(root))
        ))
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def _replace_parent_alias(self, root, result, *, kind):
        if kind == "evidence":
            old_prefix = "attempts/search_round_001/attempt_001/evidence"
            new_prefix = "attempts/search_round_001/attempt_001/evidence_parent_alias"
            alias = Path(root) / new_prefix
            os.symlink("evidence", alias)
            for call in result["patsnap_calls"]:
                old_relative = call["evidence_file"]
                new_relative = new_prefix + old_relative[len(old_prefix):]
                evidence_path = Path(root) / old_relative
                evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
                evidence["request"]["output_file"] = str(Path(root) / new_relative)
                evidence["call_receipt"] = VALIDATOR._v3_receipt(evidence["request"], evidence["response"])
                evidence_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                call["evidence_file"] = new_relative
            self.update_state(root, lambda state: state["tasks"]["search:round_001"]["attempts"][0].update(
                artifact_files=[new_prefix + path[len(old_prefix):] for path in state["tasks"]["search:round_001"]["attempts"][0]["artifact_files"]]
            ))
            return

        old_prefix = "attempts/feature_round_001"
        new_prefix = "attempts/feature_parent_alias"
        alias = Path(root) / new_prefix
        os.symlink("feature_round_001", alias)
        result["input_feature"]["result_file"] = new_prefix + result["input_feature"]["result_file"][len(old_prefix):]
        self.update_state(root, lambda state: state["tasks"]["feature:round_001"]["attempts"][0].update(
            attempt_dir=new_prefix + "/attempt_001",
            output_file=result["input_feature"]["result_file"],
        ))

    def test_evidence_parent_alias_fails_top_level(self):
        root, result_path = self.fixture()
        result = json.loads(result_path.read_text(encoding="utf-8"))
        self._replace_parent_alias(root, result, kind="evidence")
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("parent component must not be a symlink" in error for error in errors))

    def test_feature_parent_alias_fails_top_level(self):
        root, result_path = self.fixture()
        result = json.loads(result_path.read_text(encoding="utf-8"))
        self._replace_parent_alias(root, result, kind="feature")
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("parent component must not be a symlink" in error for error in errors))

    def test_state_machine_and_fallback_matrix_batch_three(self):
        def totals(root, result, zh, en):
            self.update_evidence(root, result, 0, lambda evidence: (lambda body: body["data"].update(total_search_result_count=zh) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))
            self.update_evidence(root, result, 1, lambda evidence: (lambda body: body["data"].update(total_search_result_count=en) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))

        def two_over_cap(root, result):
            totals(root, result, 101, 101)
            self.add_probe(root, result, "q_zh", 101, "zh_probe_2")
            self.add_probe(root, result, "q_en", 101, "en_probe_2")

        def over_cap_then_151_140(root, result):
            two_over_cap(root, result)
            self.add_probe(root, result, "q_zh", 151, "zh_probe_3")
            self.add_probe(root, result, "q_zh", 140, "zh_probe_4")
            self.add_probe(root, result, "q_en", 151, "en_probe_3")
            self.add_probe(root, result, "q_en", 140, "en_probe_4")

        def error_does_not_reset(root, result):
            totals(root, result, 101, 10)
            self.add_probe(root, result, "q_zh", 101, "zh_probe_2")
            self.add_probe(root, result, "q_en", 10, "en_probe_2")
            error_path = Path(root) / result["patsnap_calls"][-1]["evidence_file"]
            evidence = json.loads(error_path.read_text(encoding="utf-8"))
            body = {"status": False, "error_code": 50001, "data": None}
            evidence["response"].update(body=json.dumps(body, separators=(",", ":")))
            evidence["call_receipt"] = VALIDATOR._v3_receipt(evidence["request"], evidence["response"])
            error_path.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")

        def zero_resets(root, result):
            totals(root, result, 101, 10)
            self.add_probe(root, result, "q_zh", 0, "zh_probe_2")
            self.add_probe(root, result, "q_zh", 101, "zh_probe_3")
            self.add_fallback(result)

        def zero_fallback(root, result):
            totals(root, result, 0, 0)
            self.add_fallback(result)

        def provider_fallback(root, result):
            totals(root, result, 0, 0)
            self.update_evidence(root, result, 0, lambda evidence: (lambda body: body.update(status=False, error_code=50001) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))
            result["fallback_reason"] = "patsnap_provider_error"
            result["fallback_source_files"] = [result["patsnap_calls"][0]["evidence_file"]]
            old = valid_search_result()
            result["search_queries"], result["query_diversity"] = old["search_queries"], old["query_diversity"]

        def wrong_no_accepted_reason(root, result):
            zero_fallback(root, result)
            result["fallback_reason"] = "selected_screen_compare_no_progress"

        def wrong_fallback_source(root, result):
            zero_fallback(root, result)
            result["fallback_source_files"] = ["other.json"]

        def accepted_with_epo(root, result):
            old = valid_search_result()
            result["search_queries"], result["query_diversity"] = old["search_queries"], old["query_diversity"]

        def materialize_after_accept(root, result):
            self.add_materialize(root, result, "q_zh", 10, "zh_materialize")

        def materialize_before_accept(root, result):
            totals(root, result, 101, 10)
            self.add_materialize(root, result, "q_zh", 10, "zh_materialize")

        def materialize_over_cap(root, result):
            self.add_materialize(root, result, "q_zh", 151, "zh_materialize", limit=151)

        def language_reversed(root, result):
            result["patsnap_calls"] = list(reversed(result["patsnap_calls"]))

        def missing_probe(root, result):
            result["patsnap_calls"].pop(0)

        def mixed_errors(root, result):
            totals(root, result, 0, 0)
            self.update_evidence(root, result, 0, lambda evidence: (lambda body: body.update(status=False, error_code=1) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))
            self.update_evidence(root, result, 1, lambda evidence: evidence["response"].update(http_status=500))
            result["fallback_reason"] = "patsnap_provider_error"
            result["fallback_source_files"] = [result["patsnap_calls"][0]["evidence_file"], result["patsnap_calls"][1]["evidence_file"]]
            old = valid_search_result()
            result["search_queries"], result["query_diversity"] = old["search_queries"], old["query_diversity"]

        cases = [
            ("100 passes", lambda root, result: totals(root, result, 100, 100), True),
            ("zero bilingual fallback", zero_fallback, True),
            ("first over cap fallback", lambda root, result: (totals(root, result, 101, 101), self.add_fallback(result)), True),
            ("two over cap accepts", two_over_cap, True),
            ("cap 150 then 151 and 140", over_cap_then_151_140, True),
            ("error does not reset", error_does_not_reset, True),
            ("zero resets streak", zero_resets, False),
            ("provider error fallback", provider_fallback, True),
            ("selected screen fallback alias", wrong_no_accepted_reason, False),
            ("fallback source drift", wrong_fallback_source, False),
            ("accepted plus EPO", accepted_with_epo, False),
            ("materialize after accepted", materialize_after_accept, True),
            ("materialize before accepted", materialize_before_accept, False),
            ("materialize over cap", materialize_over_cap, False),
            ("Chinese calls after English", language_reversed, False),
            ("missing probe", missing_probe, False),
            ("mixed error categories", mixed_errors, False),
            ("materialize role cannot probe", lambda root, result: self.update_evidence(root, result, 0, lambda evidence: evidence["request"].update(probe=False)), False),
            ("query state is independent", lambda root, result: (totals(root, result, 101, 101), self.add_probe(root, result, "q_en", 101, "en_probe_2"), self.add_materialize(root, result, "q_zh", 10, "zh_materialize")), False),
            ("probe evidence cannot be materialize", lambda root, result: result["patsnap_calls"].insert(1, dict(result["patsnap_calls"][0], role="materialize")), False),
        ]
        for name, mutate, expected_valid in cases:
            with self.subTest(name=name):
                root, result_path = self.fixture()
                result = json.loads(result_path.read_text(encoding="utf-8"))
                mutate(root, result)
                result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                errors = VALIDATOR.validate_task_workspace(root)
                self.assertEqual(errors == [], expected_valid, (name, errors))

    def test_route_pointer_and_query_semantics_matrix_batch_four(self):
        def state_cutoff(root, result):
            self.update_state(root, lambda state: state.update(prior_art_cutoff_date="20240202"))

        def task_info_cutoff(root, result):
            path = Path(root) / "task_info.json"
            path.write_text(json.dumps({"prior_art_cutoff_date": "20240202"}) + "\n", encoding="utf-8")

        def invalid_leap_day(root, result):
            result["prior_art_cutoff_date"] = "20230229"

        def ghost_route(root, result):
            result["gap_route_id"] = "ghost_route"

        def ghost_round(root, result):
            result["round_id"] = "round_ghost"

        def route_mismatch(root, result):
            self.update_state(root, lambda state: state["rounds"]["round_001"].update(gap_route_id="other_route"))

        def paper_round(root, result):
            self.update_state(root, lambda state: state["rounds"]["round_001"].update(source="paper"))

        def feature_hash(root, result):
            result["input_feature"]["sha256"] = "0" * 64

        def feature_bytes(root, result):
            self.update_feature(root, lambda feature: feature["atomic_features"][0].update(feature_cn="不同数据"))

        def feature_pointer(root, result):
            result["input_feature"]["result_file"] = "attempts/feature_round_001/attempt_001/other.json"

        def historic_feature_pointer(root, result):
            self.update_state(root, lambda state: state["tasks"]["search:round_001"].update(selected_attempt=None))

        def english_without_w2(root, result):
            result["patsnap_queries"][1]["query_text"] = "TACD:(data aggregation)"

        def chinese_wildcard(root, result):
            result["patsnap_queries"][0]["query_text"] = "TACD:(数据*)"

        def english_internal_wildcard(root, result):
            result["patsnap_queries"][1]["query_text"] = "TACD:($W2 data*acquisition)"

        def forbidden_ta(root, result):
            result["patsnap_queries"][0]["query_text"] = "TA:(数据聚合)"

        def unsorted_targets(root, result):
            result["patsnap_queries"][0]["scope"]["target_feature_ids"] = ["F1", "F0"]

        def wrong_term_source(root, result):
            result["patsnap_queries"][1]["term_groups"][0]["source"] = "F1.synonyms_en"

        def no_epo_fallback(root, result):
            self.update_evidence(root, result, 0, lambda evidence: (lambda body: body["data"].update(total_search_result_count=0) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))
            self.update_evidence(root, result, 1, lambda evidence: (lambda body: body["data"].update(total_search_result_count=0) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))
            self.add_fallback(result)
            result.pop("search_queries")
            result.pop("query_diversity")

        def unknown_fallback_key(root, result):
            self.update_evidence(root, result, 0, lambda evidence: (lambda body: body["data"].update(total_search_result_count=0) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))
            self.update_evidence(root, result, 1, lambda evidence: (lambda body: body["data"].update(total_search_result_count=0) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))
            self.add_fallback(result)
            result["selected_screen_compare_no_progress"] = True

        cases = [
            ("state cutoff", state_cutoff, False),
            ("task info cutoff", task_info_cutoff, False),
            ("invalid leap day", invalid_leap_day, False),
            ("ghost route", ghost_route, False),
            ("ghost round", ghost_round, False),
            ("round route mismatch", route_mismatch, False),
            ("paper source", paper_round, False),
            ("feature hash", feature_hash, False),
            ("feature bytes", feature_bytes, False),
            ("feature pointer", feature_pointer, False),
            ("historic feature pointer", historic_feature_pointer, True),
            ("English missing W2", english_without_w2, False),
            ("Chinese wildcard", chinese_wildcard, False),
            ("English internal wildcard", english_internal_wildcard, False),
            ("forbidden TA field", forbidden_ta, False),
            ("unsorted targets", unsorted_targets, False),
            ("wrong English term source", wrong_term_source, False),
            ("missing EPO fallback", no_epo_fallback, False),
            ("unknown fallback key", unknown_fallback_key, False),
            ("invalid route target", lambda root, result: self.update_state(root, lambda state: state["gap_source_routes"]["gap_route_001"].update(target_feature_ids=[["F1"]])), False),
        ]
        for name, mutate, expected_valid in cases:
            with self.subTest(name=name):
                root, result_path = self.fixture()
                result = json.loads(result_path.read_text(encoding="utf-8"))
                mutate(root, result)
                result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                errors = VALIDATOR.validate_task_workspace(root)
                self.assertEqual(errors == [], expected_valid, (name, errors))

    def test_malformed_container_matrix_batch_five(self):
        def malformed_epo_fallback(root, result):
            for index in (0, 1):
                self.update_evidence(root, result, index, lambda evidence: (lambda body: body["data"].update(total_search_result_count=0) or evidence["response"].update(body=json.dumps(body, separators=(",", ":"))))(json.loads(evidence["response"]["body"])))
            self.add_fallback(result)
            result["search_queries"] = []

        cases = [
            ("selected attempt list", lambda root, result: self.update_state(root, lambda state: state["tasks"]["search:round_001"].update(selected_attempt=["attempt_001"]))),
            ("tasks list", lambda root, result: self.update_state(root, lambda state: state.update(tasks=[]))),
            ("null patsnap queries", lambda root, result: result.update(patsnap_queries=None)),
            ("null input feature", lambda root, result: result.update(input_feature=None)),
            ("nested input hash", lambda root, result: result["input_feature"].update(sha256=[])),
            ("nested Feature atomic list", lambda root, result: self.update_feature(root, lambda feature: feature.update(atomic_features=[["F1"]]))),
            ("malformed EPO fallback", malformed_epo_fallback),
        ]
        for name, mutate in cases:
            with self.subTest(name=name):
                root, result_path = self.fixture()
                result = json.loads(result_path.read_text(encoding="utf-8"))
                mutate(root, result)
                result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                self.assertTrue(VALIDATOR.validate_task_workspace(root), name)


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

    def add_retrieval_task(self, root, attempt_id="attempt_001", result=None, agent="search"):
        task_key = f"{agent}:round_001"
        output = root / "attempts" / f"{agent}_round_001" / attempt_id / "result.json"
        output.parent.mkdir(parents=True)
        payload = {"task_key": task_key, "attempt_id": attempt_id}
        payload.update(result or {})
        output.write_text(json.dumps(payload), encoding="utf-8")
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"][task_key] = {
            "agent": agent,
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

    def test_feature_v2_dispatch_passes_through_task_workspace(self):
        root = self.make_task()
        self.add_retrieval_task(root, agent="feature", result=valid_feature_result(version=2))
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_feature_v3_dispatch_passes_through_task_workspace(self):
        root = self.make_task()
        result = valid_feature_result()
        result["atomic_features"][0].update({
            "synonyms_cn": ["5G通信"],
            "key_terms_cn": ["温度/压力传感器", "锂离子电池-热管理"],
        })
        self.add_retrieval_task(root, agent="feature", result=result)
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_task_workspace_rejects_punctuation_only_synonyms_cn(self):
        root = self.make_task()
        result = valid_feature_result()
        result["atomic_features"][0]["synonyms_cn"] = ["，。；"]
        self.add_retrieval_task(root, agent="feature", result=result)
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("clean synonyms_cn" in error for error in errors))

    def test_task_workspace_rejects_punctuation_wrapped_key_terms_cn(self):
        root = self.make_task()
        result = valid_feature_result()
        result["atomic_features"][0]["key_terms_cn"] = ["。中。", "；文；"]
        self.add_retrieval_task(root, agent="feature", result=result)
        errors = VALIDATOR.validate_task_workspace(root)
        self.assertTrue(any("clean term syntax" in error for error in errors))

    def test_legacy_retrieval_attempt_remains_immutable_and_valid(self):
        root = self.make_task()
        self.add_retrieval_task(root, attempt_id="attempt_legacy_001")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_legacy_feature_attempt_remains_valid(self):
        root = self.make_task()
        self.add_retrieval_task(
            root,
            attempt_id="attempt_legacy_001",
            agent="feature",
            result={"atomic_features": [{"translation_variants_en": ["one", "two"]}]},
        )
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


if __name__ == "__main__":
    unittest.main()
