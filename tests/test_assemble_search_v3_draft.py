import hashlib
import importlib.util
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
import test_validate_workflow_contract as fixtures  # noqa: E402


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


VALIDATOR = load_module("validate_workflow_contract_for_assembler", ROOT / "scripts/validate_workflow_contract.py")
ASSEMBLER = load_module("assemble_search_v3_draft", ROOT / "scripts/assemble_search_v3_draft.py")


class SearchV3AssemblerBehaviorTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tempdir.cleanup()

    @staticmethod
    def mark_search_running(root: Path, attempt_id: str = "attempt_001") -> None:
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        task = state["tasks"]["search:round_001"]
        attempt = next(item for item in task["attempts"] if item["attempt_id"] == attempt_id)
        attempt.setdefault("input_files", [])
        attempt["status"] = "running"
        task.update(status="running", selected_attempt=None)
        state["running_tasks"] = [{
            "task_key": "search:round_001", "agent": "search",
            "attempt_id": attempt_id, "attempt_dir": attempt["attempt_dir"],
            "output_file": attempt["output_file"], "input_files": attempt["input_files"],
            "status": "running",
        }]
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def fixture(self):
        root, search_path = fixtures.canonical_v3_fixture(Path(self.tempdir.name) / "task")
        root = Path(root)
        feature_path = root / "attempts/feature_round_001/attempt_001/result.json"
        feature = json.loads(feature_path.read_text(encoding="utf-8"))
        feature["atomic_features"][0]["feature_native_en"] = "signal processing"
        feature["atomic_features"][0]["synonyms_en"] = ["signal processing"]
        feature_path.write_text(json.dumps(feature, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        query_dir = root / "canonical-query-suite"
        self.assertEqual(VALIDATOR.compile_patsnap_query_suite(feature_path, query_dir, "gap_route_001", ["F1"]), [])
        queries = {
            path.name: json.loads(path.read_text(encoding="utf-8"))
            for path in query_dir.glob("*.json")
        }
        search = json.loads(search_path.read_text(encoding="utf-8"))
        attempt_dir = root / "attempts/search_round_001/attempt_001"
        for call in search["patsnap_calls"]:
            evidence_path = root / call["evidence_file"]
            evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
            query = queries["patsnap_zh_feature_cn.json"] if call["query_id"] == "q_zh" else queries["patsnap_en_machine.json"]
            if call["query_id"] == "q_en":
                query = queries["patsnap_en_machine.json"]
                if evidence_path.name == "en_probe.json":
                    query = queries["patsnap_en_native.json"]
            normalized = query["query_text"] + f" AND PBDT:[* TO {VALIDATOR._v3_pbdt_upper_bound('20240201')}]"
            body = json.loads(evidence["request"]["body"])
            body["query_text"] = normalized
            evidence["request"]["body"] = json.dumps(body, separators=(",", ":"))
            evidence["query_validation"]["normalized_query"] = normalized
            evidence["query_sha256"] = hashlib.sha256(normalized.encode()).hexdigest()
            response = json.loads(evidence["response"]["body"])
            response["data"] = {}
            evidence["response"]["body"] = json.dumps(response, separators=(",", ":"))
            evidence["call_receipt"] = VALIDATOR._v3_receipt(evidence["request"], evidence["response"])
            evidence_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        for name, purpose, source, term, cql in (
            ("epo_machine.json", "machine_translation_proximity", "F1.translation_variants_en", "green", "ta=green"),
            ("epo_native.json", "native_expression_proximity", "F1.synonyms_en", "energy", "ta=energy"),
        ):
            path = attempt_dir / "evidence" / name
            fixtures.write_epo_search_output(path, ["EP-1"], keywords=cql, normalized_query=cql, cutoff="20240201", max_results=80)

        semantic = {
            "gap_route_id": "gap_route_001",
            "target_feature_ids": ["F1"],
            "retrieval_target_feature_ids": ["F1"],
            "search_queries": {"epo": [
                {
                    "purpose": purpose,
                    "basis_feature_ids": ["F1"],
                    "term_groups": [{"terms": [term], "source": source}],
                    "mandatory_terms_not_in_feature": [],
                    "cql": cql,
                    "accepted": True,
                }
                for purpose, source, term, cql in (
                    ("machine_translation_proximity", "F1.translation_variants_en", "green", "ta=green"),
                    ("native_expression_proximity", "F1.synonyms_en", "energy", "ta=energy"),
                )
            ]},
        }
        semantic_path = root / "semantic.json"
        semantic_path.write_text(json.dumps(semantic, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.mark_search_running(root)
        return root, attempt_dir, feature_path, query_dir, semantic_path

    def expansion_fixture(self, *, missing_relation=False):
        root, attempt_dir, feature_path, query_dir, semantic_path = self.fixture()
        root = Path(root)
        feature = json.loads(feature_path.read_text(encoding="utf-8"))
        feature["atomic_features"][0]["retrieval_priority"] = 1
        feature["atomic_features"][0]["retrieval_reason"] = "claims-internal route-distinguishing action"
        second = json.loads(json.dumps(feature["atomic_features"][0], ensure_ascii=False))
        second["id"] = "F2"
        second["retrieval_priority"] = 2
        second["retrieval_reason"] = "claims-internal lower-priority step with low retrieval distinction"
        feature["atomic_features"].append(second)
        feature_path.write_text(json.dumps(feature, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["gap_source_routes"]["gap_route_001"]["target_feature_ids"] = ["F1", "F2"]
        semantic = json.loads(semantic_path.read_text(encoding="utf-8"))
        semantic["target_feature_ids"] = ["F1", "F2"]
        semantic["retrieval_target_feature_ids"] = ["F1", "F2"]
        semantic_path.write_text(json.dumps(semantic, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(
            VALIDATOR.compile_patsnap_query_suite(
                feature_path,
                query_dir,
                "gap_route_001",
                ["F1", "F2"],
                expansion_target="F1",
            ),
            [],
        )

        evidence_dir = attempt_dir / "evidence"
        for path in evidence_dir.glob("*.json"):
            evidence = json.loads(path.read_text(encoding="utf-8"))
            if evidence.get("provider") == "patsnap" and evidence.get("tool") == "search_patents":
                path.unlink()
        ordered_names = [
            "patsnap_zh_feature_cn.json",
            "patsnap_en_machine.json",
            "patsnap_en_native.json",
            "patsnap_expansion_F1_zh_feature_cn.json",
            "patsnap_expansion_F1_en_machine.json",
            "patsnap_expansion_F1_en_native.json",
        ]
        for index, name in enumerate(ordered_names):
            if missing_relation and name == "patsnap_en_machine.json":
                continue
            query = json.loads((query_dir / name).read_text(encoding="utf-8"))
            fixtures.write_v3_evidence(
                evidence_dir / f"expansion_probe_{index:02d}.json",
                query["query_text"],
                "20240201",
                0,
                recorded_at=f"2026-08-10T00:00:{index + 1:02d}Z",
            )
        state["tasks"]["search:round_001"]["attempts"][0]["artifact_files"] = [
            str(path.relative_to(root)) for path in sorted(evidence_dir.glob("*.json"))
        ]
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return root, attempt_dir, feature_path, query_dir, semantic_path

    def accepted_fixture(self, *, count=3, identity_case=True, split_batches=False):
        root, search_path, screen_path = fixtures.m4_fixture(
            Path(self.tempdir.name) / "accepted-task",
            count=count,
            identity_case=identity_case,
            split_batches=split_batches,
        )
        root = Path(root)
        feature_path = root / "attempts/feature_round_001/attempt_001/result.json"
        feature = json.loads(feature_path.read_text(encoding="utf-8"))
        feature["atomic_features"][0]["feature_native_en"] = "signal processing"
        feature["atomic_features"][0]["synonyms_en"] = ["signal processing"]
        feature_path.write_text(json.dumps(feature, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        query_dir = root / "canonical-query-suite"
        self.assertEqual(VALIDATOR.compile_patsnap_query_suite(feature_path, query_dir, "gap_route_001", ["F1"]), [])
        queries = {
            path.name: json.loads(path.read_text(encoding="utf-8"))
            for path in query_dir.glob("*.json")
        }
        search = json.loads(search_path.read_text(encoding="utf-8"))
        for call in search["patsnap_calls"]:
            evidence_path = root / call["evidence_file"]
            evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
            query = queries["patsnap_zh_feature_cn.json"] if call["query_id"] == "q_zh" else queries["patsnap_en_machine.json"]
            normalized = query["query_text"] + f" AND PBDT:[* TO {VALIDATOR._v3_pbdt_upper_bound('20240201')}]"
            body = json.loads(evidence["request"]["body"])
            body["query_text"] = normalized
            evidence["request"]["body"] = json.dumps(body, separators=(",", ":"))
            evidence["query_validation"]["normalized_query"] = normalized
            evidence["query_sha256"] = hashlib.sha256(normalized.encode()).hexdigest()
            evidence["call_receipt"] = VALIDATOR._v3_receipt(evidence["request"], evidence["response"], evidence["recorded_at"])
            evidence_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        query_ids = {
            "zh": ASSEMBLER._query_id(queries["patsnap_zh_feature_cn.json"]),
            "en": ASSEMBLER._query_id(queries["patsnap_en_machine.json"]),
        }
        handoff_path = root / search["enrichment_manifest"]["publication_number_handoff"]
        handoff = json.loads(handoff_path.read_text(encoding="utf-8"))
        for candidate in handoff["candidates"]:
            candidate["primary_provenance"]["query_id"] = query_ids[candidate["primary_provenance"]["language"]]
            for provenance in candidate["supplemental_provenance"]:
                provenance["query_id"] = query_ids[provenance["language"]]
        handoff_path.write_text(json.dumps(handoff, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        log_path = root / search["enrichment_manifest"]["enriched_candidate_log"]
        log = json.loads(log_path.read_text(encoding="utf-8"))
        for candidate in log["candidates"]:
            candidate["primary_provenance"]["query_id"] = query_ids[candidate["primary_provenance"]["language"]]
            for provenance in candidate["supplemental_provenance"]:
                provenance["query_id"] = query_ids[provenance["language"]]
        log_path.write_text(json.dumps(log, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        semantic_path = root / "semantic.json"
        semantic_path.write_text(json.dumps({"gap_route_id": "gap_route_001", "target_feature_ids": ["F1"], "retrieval_target_feature_ids": ["F1"]}) + "\n", encoding="utf-8")
        attempt_dir = root / "attempts/search_round_001/attempt_001"
        (attempt_dir / "enriched_candidates.json").unlink(missing_ok=True)
        self.mark_search_running(root)
        return root, attempt_dir, feature_path, query_dir, semantic_path, search_path, screen_path

    def assemble(
        self,
        root,
        attempt_dir,
        feature_path,
        query_dir,
        semantic_path,
        output_name="result.assembled.json",
        *,
        attempt_id="attempt_001",
        inherited_evidence_files=None,
    ):
        output = attempt_dir / output_name
        result = ASSEMBLER.assemble(
            root,
            attempt_dir,
            feature_path,
            semantic_path,
            query_dir,
            "search:round_001",
            attempt_id,
            inherited_evidence_files=inherited_evidence_files,
        )
        output.write_bytes((json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode())
        self.assertEqual(VALIDATOR.validate_search_attempt_draft(root, output), [])
        return output

    def inherited_fixture(self):
        root, source_dir, feature_path, query_dir, semantic_path = self.fixture()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        task = state["tasks"]["search:round_001"]
        source = task["attempts"][0]
        inherited_files = list(source["artifact_files"])
        current_dir = root / "attempts/search_round_001/attempt_002"
        current_evidence = current_dir / "evidence"
        current_evidence.mkdir(parents=True)
        current_artifacts = []
        for name, cql in (("epo_machine.json", "ta=green"), ("epo_native.json", "ta=energy")):
            (source_dir / "evidence" / name).unlink()
            target = current_evidence / name
            fixtures.write_epo_search_output(
                target,
                ["EP-1"],
                keywords=cql,
                normalized_query=cql,
                cutoff="20240201",
                max_results=80,
            )
            current_artifacts.append(str(target.relative_to(root)))
        source["status"] = "interrupted"
        task["selected_attempt"] = None
        task["attempts"].append({
            "attempt_id": "attempt_002",
            "attempt_dir": str(current_dir.relative_to(root)),
            "output_file": str((current_dir / "result.json").relative_to(root)),
            "input_files": inherited_files,
            "artifact_files": current_artifacts,
            "status": "running",
        })
        task["status"] = "running"
        state["running_tasks"] = [{
            "task_key": "search:round_001", "agent": "search",
            "attempt_id": "attempt_002", "attempt_dir": str(current_dir.relative_to(root)),
            "output_file": str((current_dir / "result.json").relative_to(root)),
            "input_files": inherited_files, "status": "running",
        }]
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return root, current_dir, feature_path, query_dir, semantic_path, inherited_files

    def test_real_assembler_and_top_level_preflight_are_deterministic(self):
        root, attempt_dir, feature_path, query_dir, semantic_path = self.fixture()
        first = self.assemble(root, attempt_dir, feature_path, query_dir, semantic_path, "result.assembled.1.json")
        second = self.assemble(root, attempt_dir, feature_path, query_dir, semantic_path, "result.assembled.2.json")
        assembled = json.loads(first.read_text(encoding="utf-8"))
        self.assertEqual(assembled["fallback_reason"], "patsnap_bilingual_no_accepted")
        self.assertEqual(first.read_bytes(), second.read_bytes())
        self.assertEqual(hashlib.sha256(first.read_bytes()).hexdigest(), hashlib.sha256(second.read_bytes()).hexdigest())

    def test_registered_probe_evidence_can_be_inherited_without_copying(self):
        root, attempt_dir, feature_path, query_dir, semantic_path, inherited_files = self.inherited_fixture()
        output = self.assemble(
            root,
            attempt_dir,
            feature_path,
            query_dir,
            semantic_path,
            attempt_id="attempt_002",
            inherited_evidence_files=inherited_files,
        )
        result = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(result["inherited_evidence"]["entries"][0]["source_attempt_id"], "attempt_001")
        self.assertEqual([call["evidence_file"] for call in result["patsnap_calls"]], inherited_files)
        self.assertFalse(any((attempt_dir / "evidence" / Path(path).name).exists() for path in inherited_files))

    def test_inherited_manifest_is_order_independent(self):
        root, attempt_dir, feature_path, query_dir, semantic_path, inherited_files = self.inherited_fixture()
        first = ASSEMBLER.assemble(
            root, attempt_dir, feature_path, semantic_path, query_dir,
            "search:round_001", "attempt_002",
            inherited_evidence_files=inherited_files,
        )
        second = ASSEMBLER.assemble(
            root, attempt_dir, feature_path, semantic_path, query_dir,
            "search:round_001", "attempt_002",
            inherited_evidence_files=list(reversed(inherited_files)),
        )
        self.assertEqual(first, second)

    def test_terminal_attempt_cannot_be_assembled(self):
        root, attempt_dir, feature_path, query_dir, semantic_path = self.fixture()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        task = state["tasks"]["search:round_001"]
        task.update(status="completed", selected_attempt="attempt_001")
        task["attempts"][0]["status"] = "completed"
        state["running_tasks"] = []
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        with self.assertRaisesRegex(ASSEMBLER.AssemblyError, "exact running attempt"):
            ASSEMBLER.assemble(
                root, attempt_dir, feature_path, semantic_path, query_dir,
                "search:round_001", "attempt_001",
            )

    def test_inherited_probe_must_match_hash_and_current_input_registration(self):
        for failure in ("hash", "registration"):
            with self.subTest(failure=failure):
                self.tearDown()
                self.setUp()
                root, attempt_dir, feature_path, query_dir, semantic_path, inherited_files = self.inherited_fixture()
                if failure == "hash":
                    output = self.assemble(
                        root,
                        attempt_dir,
                        feature_path,
                        query_dir,
                        semantic_path,
                        attempt_id="attempt_002",
                        inherited_evidence_files=inherited_files,
                    )
                    source = root / inherited_files[0]
                    source.write_bytes(source.read_bytes() + b"\n")
                    self.assertTrue(any(
                        "SHA-256 mismatch" in error
                        for error in VALIDATOR.validate_search_attempt_draft(root, output)
                    ))
                    continue
                else:
                    state_path = root / "workflow_state.json"
                    state = json.loads(state_path.read_text(encoding="utf-8"))
                    state["tasks"]["search:round_001"]["attempts"][1]["input_files"].remove(inherited_files[0])
                    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                with self.assertRaises(ASSEMBLER.AssemblyError):
                    ASSEMBLER.assemble(
                        root,
                        attempt_dir,
                        feature_path,
                        semantic_path,
                        query_dir,
                        "search:round_001",
                        "attempt_002",
                        inherited_evidence_files=inherited_files,
                    )

    def test_compiler_prefers_short_material_and_emits_canonical_proximity(self):
        root, attempt_dir, feature_path, query_dir, semantic_path = self.fixture()
        single_zh = json.loads((query_dir / "patsnap_zh_feature_cn.json").read_text(encoding="utf-8"))
        self.assertTrue(single_zh["query_text"].startswith("TACD:("))
        self.assertFalse(single_zh["query_text"].startswith("TACD:(("))
        self.assertNotIn("$SEN", single_zh["query_text"])
        feature = json.loads(feature_path.read_text(encoding="utf-8"))
        feature["atomic_features"][0].update({
            "feature_cn": "普通自然语言特征描述包含很多无关词",
            "key_terms_cn": ["信号 聚合", "日志 处理"],
            "synonyms_cn": ["信号 组合", "日志 分析"],
            "feature_native_en": "adaptive signal processing module with ordinary context words",
            "synonyms_en": ["signal processing", "adaptive signal processing unit"],
            "translation_variants_en": ["signal processing", "a much longer translation phrase"],
        })
        second = dict(feature["atomic_features"][0])
        second["id"] = "F2"
        feature["atomic_features"].append(second)
        feature_path.write_text(json.dumps(feature, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.compile_patsnap_query_suite(feature_path, query_dir, "gap_route_001", ["F1", "F2"]), [])

        zh = json.loads((query_dir / "patsnap_zh_feature_cn.json").read_text(encoding="utf-8"))
        native = json.loads((query_dir / "patsnap_en_native.json").read_text(encoding="utf-8"))
        machine = json.loads((query_dir / "patsnap_en_machine.json").read_text(encoding="utf-8"))
        for query in (zh, native, machine):
            self.assertIn("$SEN", query["query_text"])
            self.assertIn("$W2", query["query_text"])
            self.assertTrue(query["query_text"].startswith("TACD:(("))
            self.assertIn(") $SEN (", query["query_text"])
            self.assertTrue(query["query_text"].endswith("))"))
        self.assertEqual(zh["term_groups"][0]["source"], "F1.key_terms_cn")
        self.assertEqual(native["term_groups"][0]["source"], "F1.synonyms_en")
        self.assertEqual(machine["term_groups"][0]["terms"], ["signal processing"])
        self.assertNotIn("普通自然语言特征描述包含很多无关词", zh["query_text"])
        self.assertNotIn("ordinary context words", native["query_text"])
        self.assertNotIn("much longer translation phrase", machine["query_text"])

        self.assertEqual(
            VALIDATOR.compile_patsnap_query_suite(
                feature_path,
                query_dir,
                "gap_route_001",
                ["F1", "F2"],
                expansion_target="F1",
            ),
            [],
        )
        expansion = [
            json.loads((query_dir / name).read_text(encoding="utf-8"))
            for name in (
                "patsnap_expansion_F1_zh_feature_cn.json",
                "patsnap_expansion_F1_en_machine.json",
                "patsnap_expansion_F1_en_native.json",
            )
        ]
        self.assertEqual({query["scope"]["purpose"] for query in expansion}, {"gap_feature_proximity"})
        self.assertEqual({tuple(query["scope"]["target_feature_ids"]) for query in expansion}, {("F1",)})
        self.assertEqual(len({query["query_id"] for query in expansion}), 3)

    def test_multi_route_zero_relation_allows_one_target_expansion(self):
        root, attempt_dir, feature_path, query_dir, semantic_path = self.expansion_fixture()
        output = self.assemble(root, attempt_dir, feature_path, query_dir, semantic_path)
        self.assertEqual(VALIDATOR.validate_search_attempt_draft(root, output), [])

    def test_semantic_retrieval_subset_is_not_a_priority_gate(self):
        root, attempt_dir, feature_path, query_dir, semantic_path = self.fixture()
        root = Path(root)
        feature = json.loads(feature_path.read_text(encoding="utf-8"))
        feature["atomic_features"][0]["retrieval_priority"] = 1
        feature["atomic_features"][0]["retrieval_reason"] = "claims-internal route-distinguishing action"
        second = json.loads(json.dumps(feature["atomic_features"][0], ensure_ascii=False))
        second["id"] = "F2"
        second["retrieval_priority"] = 2
        second["retrieval_reason"] = "claims-internal lower-priority step with low retrieval distinction"
        feature["atomic_features"].append(second)
        feature_path.write_text(json.dumps(feature, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["gap_source_routes"]["gap_route_001"]["target_feature_ids"] = ["F1", "F2"]
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        semantic = json.loads(semantic_path.read_text(encoding="utf-8"))
        semantic.update({
            "target_feature_ids": ["F1", "F2"],
            "retrieval_target_feature_ids": ["F1"],
        })
        semantic_path.write_text(json.dumps(semantic, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.compile_patsnap_query_suite(feature_path, query_dir, "gap_route_001", ["F1", "F2"], retrieval_targets=["F1"]), [])
        output = self.assemble(root, attempt_dir, feature_path, query_dir, semantic_path)
        result = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(
            set(result["query_diagnostics"]),
            {"attempted_tracks", "accepted_tracks", "claim_scope_recall_query_present", "narrowing_terms_required_by_all_accepted_queries"},
        )
        self.assertEqual({target for query in result["patsnap_queries"] for target in query["scope"]["target_feature_ids"]}, {"F1"})
        self.assertEqual(result["retrieval_target_feature_ids"], ["F1"])

    def test_semantic_retrieval_subset_is_required_for_current_assembly(self):
        root, attempt_dir, feature_path, query_dir, semantic_path = self.fixture()
        semantic = json.loads(semantic_path.read_text(encoding="utf-8"))
        semantic.pop("retrieval_target_feature_ids")
        semantic_path.write_text(json.dumps(semantic, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        with self.assertRaises(ASSEMBLER.AssemblyError):
            ASSEMBLER.assemble(
                root,
                attempt_dir,
                feature_path,
                semantic_path,
                query_dir,
                "search:round_001",
                "attempt_001",
            )

    def test_retrieval_subset_accepts_priority_or_legacy_features(self):
        root, _, feature_path, query_dir, _ = self.fixture()
        feature = json.loads(feature_path.read_text(encoding="utf-8"))
        second = json.loads(json.dumps(feature["atomic_features"][0], ensure_ascii=False))
        second["id"] = "F2"
        feature["atomic_features"][0].update({
            "retrieval_priority": 1,
            "retrieval_reason": "claims-internal route-distinguishing action",
        })
        second.update({
            "retrieval_priority": 2,
            "retrieval_reason": "claims-internal lower-priority supporting step",
        })
        feature["atomic_features"].append(second)
        feature_path.write_text(json.dumps(feature, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.compile_patsnap_query_suite(feature_path, query_dir, "gap_route_001", ["F1", "F2"], retrieval_targets=["F2"]), [])
        legacy_feature = json.loads(feature_path.read_text(encoding="utf-8"))
        for item in legacy_feature["atomic_features"]:
            item.pop("retrieval_priority", None)
            item.pop("retrieval_reason", None)
        legacy_path = Path(root) / "legacy-feature.json"
        legacy_path.write_text(json.dumps(legacy_feature, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.compile_patsnap_query_suite(legacy_path, query_dir, "gap_route_001", ["F1", "F2"], retrieval_targets=["F2"]), [])

    def test_canonical_relation_partition_is_deterministic_and_non_singleton(self):
        root, _, feature_path, _, _ = self.fixture()
        feature = json.loads(feature_path.read_text(encoding="utf-8"))
        for count, expected_batches in ((4, [["F1", "F2"], ["F3", "F4"]]), (7, [["F1", "F2", "F3"], ["F4", "F5"], ["F6", "F7"]])):
            expanded = []
            for index in range(count):
                item = json.loads(json.dumps(feature["atomic_features"][0], ensure_ascii=False))
                item["id"] = f"F{index + 1}"
                expanded.append(item)
            feature["atomic_features"] = expanded
            feature_path.write_text(json.dumps(feature, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            output_dir = Path(root) / f"queries-{count}"
            route = [item["id"] for item in expanded]
            self.assertEqual(VALIDATOR.compile_patsnap_query_suite(feature_path, output_dir, "gap_route_001", route), [])
            queries = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(output_dir.glob("*.json"))]
            actual_batches = []
            for query in queries:
                batch = query["scope"]["target_feature_ids"]
                if batch not in actual_batches:
                    actual_batches.append(batch)
            self.assertEqual(actual_batches, expected_batches)

    def test_expansion_requires_all_relation_tracks(self):
        root, attempt_dir, feature_path, query_dir, semantic_path = self.expansion_fixture(missing_relation=True)
        with self.assertRaises(ASSEMBLER.AssemblyError):
            self.assemble(root, attempt_dir, feature_path, query_dir, semantic_path)

    def test_accepted_bilingual_dedup_and_chinese_primary(self):
        root, attempt_dir, feature_path, query_dir, semantic_path, _, _ = self.accepted_fixture()
        result_path = self.assemble(root, attempt_dir, feature_path, query_dir, semantic_path)
        result = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertIn("enrichment_manifest", result)
        self.assertNotIn("fallback_reason", result)
        log = json.loads((root / result["enrichment_manifest"]["enriched_candidate_log"]).read_text(encoding="utf-8"))
        self.assertEqual([item["candidate_key"] for item in log["candidates"]], ["pn:cn100000001a1", "pn:cn100000002a1", "pn:cn100000003a1"])
        self.assertEqual(log["candidates"][0]["primary_provenance"]["language"], "zh")
        self.assertEqual(log["candidates"][0]["epo_abstract"]["status"], "found")
        self.assertNotIn("summary-", (root / result["enrichment_manifest"]["enriched_candidate_log"]).read_text(encoding="utf-8"))

    def test_handoff_projection_controls_epo_numbers_and_is_shared_with_validator(self):
        occurrences = [
            {"item": {"patent_id": "b-id", "pn": "CN101605048B"}, "language": "zh", "query_id": "q_zh", "evidence_file": "evidence/b.json", "result_index": 0},
            {"item": {"patent_id": "a-id", "pn": "CN101605048A"}, "language": "en", "query_id": "q_en", "evidence_file": "evidence/a.json", "result_index": 0},
        ]
        assembler_projection = ASSEMBLER.CONVERTER.expected_candidates(occurrences)
        validator_projection = VALIDATOR.CONVERTER.expected_candidates(occurrences)
        self.assertEqual(assembler_projection, validator_projection)
        self.assertEqual([candidate["publication_number"] for candidate in assembler_projection], ["CN101605048A"])
        self.assertEqual([candidate["publication_number"] for candidate in assembler_projection], [candidate["publication_number"] for candidate in validator_projection])

    def test_jpwo_alias_is_consumed_as_canonical_wo_by_assembler_and_validator(self):
        occurrences = [
            {"item": {"patent_id": "jp-id", "pn": "JPWO2021161386A1"}, "language": "en", "query_id": "q_jp", "evidence_file": "evidence/jp.json", "result_index": 0},
            {"item": {"patent_id": "wo-id", "pn": "WO2021161386A1"}, "language": "en", "query_id": "q_wo", "evidence_file": "evidence/wo.json", "result_index": 1},
        ]
        assembler_projection = ASSEMBLER.CONVERTER.expected_candidates(occurrences)
        validator_projection = VALIDATOR.CONVERTER.expected_candidates(occurrences)
        self.assertEqual(VALIDATOR._m4_v2_publication("JPWO2021161386A1"), "WO2021161386A1")
        self.assertEqual(assembler_projection, validator_projection)
        self.assertEqual(assembler_projection[0]["candidate_key"], "pn:wo2021161386a1")
        self.assertEqual(assembler_projection[0]["publication_number"], "WO2021161386A1")
        self.assertEqual(len(assembler_projection[0]["supplemental_provenance"]), 1)

    def test_accepted_bilingual_dedup_prefers_chinese_and_is_deterministic(self):
        root, attempt_dir, feature_path, query_dir, semantic_path, _, _ = self.accepted_fixture()
        first_path = self.assemble(root, attempt_dir, feature_path, query_dir, semantic_path, "result.assembled.1.json")
        log_path = attempt_dir / "enriched_candidates.json"
        first_log = log_path.read_bytes()
        second_root, second_attempt, second_feature, second_queries, second_semantic, _, _ = self.accepted_fixture()
        second_output = second_attempt / "result.preflight.json"
        with patch.object(sys, "argv", [
            "assemble_search_v3_draft.py",
            "--task", str(second_root),
            "--attempt-dir", str(second_attempt),
            "--feature", str(second_feature),
            "--semantic", str(second_semantic),
            "--query-dir", str(second_queries),
            "--task-key", "search:round_001",
            "--attempt-id", "attempt_001",
            "--output", str(second_output),
        ]):
            self.assertEqual(ASSEMBLER.main(), 0)
        second_bytes = second_output.read_bytes()
        self.assertEqual(first_path.read_bytes(), second_bytes)
        self.assertEqual(first_log, (second_attempt / "enriched_candidates.json").read_bytes())
        self.assertEqual(VALIDATOR.validate_search_attempt_draft(second_root, second_output), [])
        log = json.loads(first_log)
        self.assertEqual([item["candidate_key"] for item in log["candidates"]], ["pn:cn100000001a1", "pn:cn100000002a1", "pn:cn100000003a1"])
        self.assertEqual(log["candidates"][0]["primary_provenance"]["language"], "zh")
        self.assertEqual([item["language"] for item in log["candidates"][0]["supplemental_provenance"]], ["en"])

    def test_epo_provider_no_record_is_canonical_and_legacy_alias_is_readable(self):
        for status in ("provider_no_record", "publication_not_found"):
            root, attempt_dir, feature_path, query_dir, semantic_path, _, _ = self.accepted_fixture(identity_case=True)
            epo_path = attempt_dir / "evidence/epo_abstracts.json"
            evidence = json.loads(epo_path.read_text(encoding="utf-8"))
            numbers = evidence["batches"][0]["publication_numbers"]
            abstracts = {item["requested_publication_number"]: item["abstract"] for item in evidence["results"] if item.get("abstract")}
            evidence["batches"][0]["response"]["body"] = fixtures._abstract_xml(numbers[1:], abstracts=abstracts)
            evidence["results"] = [{"requested_publication_number": numbers[0], "status": status}] + [
                item for item in evidence["results"] if item.get("requested_publication_number") != numbers[0]
            ]
            evidence["call_receipt"] = VALIDATOR._m4_v2_receipt(evidence)
            epo_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            result_path = self.assemble(root, attempt_dir, feature_path, query_dir, semantic_path)
            log = json.loads((attempt_dir / "enriched_candidates.json").read_text(encoding="utf-8"))
            first = next(item for item in log["candidates"] if item["publication_number"] == numbers[0])
            self.assertEqual(first["epo_abstract"]["status"], "provider_no_record")
            self.assertTrue(result_path.exists())

            first["epo_abstract"]["status"] = "publication_not_found"
            log_path = attempt_dir / "enriched_candidates.json"
            log_path.write_text(json.dumps(log, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            self.assertEqual(VALIDATOR.validate_search_attempt_draft(root, result_path), [])
            for field, bad_value in (("evidence_file", "wrong.json"), ("response_index", 99), ("status", "found")):
                mutated = json.loads(log_path.read_text(encoding="utf-8"))
                mutated_first = next(item for item in mutated["candidates"] if item["publication_number"] == numbers[0])
                mutated_first["epo_abstract"][field] = bad_value
                log_path.write_text(json.dumps(mutated, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                errors = VALIDATOR.validate_search_attempt_draft(root, result_path)
                self.assertTrue(any("EPO abstract pointer is not exact" in error for error in errors), field)

    def test_epo_date_unavailable_status_preserves_exact_assembler_pointer(self):
        root, attempt_dir, feature_path, query_dir, semantic_path, _, _ = self.accepted_fixture(identity_case=True)
        epo_path = attempt_dir / "evidence/epo_abstracts.json"
        evidence = json.loads(epo_path.read_text(encoding="utf-8"))
        numbers = evidence["batches"][0]["publication_numbers"]
        first = numbers[0]
        evidence["batches"][0]["response"]["body"] = evidence["batches"][0]["response"]["body"].replace(
            "<date>20240101</date>", "<date>not-a-date</date>", 1
        )
        evidence["results"][0] = {
            "requested_publication_number": first,
            "status": "publication_date_unavailable",
            "publication_number": first,
        }
        evidence["call_receipt"] = VALIDATOR._m4_v2_receipt(evidence)
        epo_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        result_path = self.assemble(root, attempt_dir, feature_path, query_dir, semantic_path)
        log = json.loads((attempt_dir / "enriched_candidates.json").read_text(encoding="utf-8"))
        first_log = next(item for item in log["candidates"] if item["publication_number"] == first)
        self.assertEqual(first_log["epo_abstract"], {
            "evidence_file": "attempts/search_round_001/attempt_001/evidence/epo_abstracts.json",
            "response_index": 0,
            "status": "publication_date_unavailable",
        })
        self.assertTrue(result_path.exists())

    def test_raw_epo_xml_shuffle_is_normalized_but_final_results_shuffle_rejected(self):
        root, attempt_dir, feature_path, query_dir, semantic_path, _, _ = self.accepted_fixture(identity_case=True)
        epo_path = attempt_dir / "evidence/epo_abstracts.json"
        evidence = json.loads(epo_path.read_text(encoding="utf-8"))
        numbers = evidence["batches"][0]["publication_numbers"]
        abstracts = {item["requested_publication_number"]: item["abstract"] for item in evidence["results"] if item.get("abstract")}
        evidence["batches"][0]["response"]["body"] = fixtures._abstract_xml(list(reversed(numbers)), abstracts=abstracts)
        evidence["call_receipt"] = VALIDATOR._m4_v2_receipt(evidence)
        epo_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        result_path = self.assemble(root, attempt_dir, feature_path, query_dir, semantic_path)
        self.assertTrue(result_path.exists())

        root, attempt_dir, feature_path, query_dir, semantic_path, _, _ = self.accepted_fixture(identity_case=True)
        epo_path = attempt_dir / "evidence/epo_abstracts.json"
        evidence = json.loads(epo_path.read_text(encoding="utf-8"))
        evidence["results"].reverse()
        evidence["call_receipt"] = VALIDATOR._m4_v2_receipt(evidence)
        epo_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        with self.assertRaises(ASSEMBLER.AssemblyError):
            ASSEMBLER.assemble(root, attempt_dir, feature_path, semantic_path, query_dir, "search:round_001", "attempt_001")
        self.assertFalse((attempt_dir / "enriched_candidates.json").exists())

        root, attempt_dir, feature_path, query_dir, semantic_path, _, _ = self.accepted_fixture(identity_case=True)
        epo_path = attempt_dir / "evidence/epo_abstracts.json"
        evidence = json.loads(epo_path.read_text(encoding="utf-8"))
        evidence["results"][0]["publication_number"] = "CN999999999A1"
        evidence["call_receipt"] = VALIDATOR._m4_v2_receipt(evidence)
        epo_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        with self.assertRaises(ASSEMBLER.AssemblyError):
            ASSEMBLER.assemble(root, attempt_dir, feature_path, semantic_path, query_dir, "search:round_001", "attempt_001")

    def test_raw_epo_xml_nested_whitespace_matches_tool_projection(self):
        root, attempt_dir, feature_path, query_dir, semantic_path, _, _ = self.accepted_fixture(identity_case=True)
        epo_path = attempt_dir / "evidence/epo_abstracts.json"
        evidence = json.loads(epo_path.read_text(encoding="utf-8"))
        numbers = evidence["batches"][0]["publication_numbers"]
        abstracts = {item["requested_publication_number"]: item["abstract"] for item in evidence["results"] if item.get("abstract")}
        first = numbers[0]
        canonical = "alpha beta gamma delta epsilon leftmiddleright"
        abstracts[first] = canonical
        body = fixtures._abstract_xml(numbers, abstracts=abstracts)
        needle = f'<abstract lang="en"><p>{canonical}</p></abstract>'
        replacement = '<abstract lang="en"><p>\n alpha   <b>beta</b>\n gamma </p><p> delta\n epsilon </p><p>left<b>middle</b>right</p></abstract>'
        self.assertIn(needle, body)
        evidence["batches"][0]["response"]["body"] = body.replace(needle, replacement, 1)
        for result in evidence["results"]:
            if result["requested_publication_number"] == first:
                result["abstract"] = canonical
                break
        evidence["call_receipt"] = VALIDATOR._m4_v2_receipt(evidence)
        epo_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertTrue(self.assemble(root, attempt_dir, feature_path, query_dir, semantic_path).exists())

    def test_accepted_epo_batches_and_screen_empty_abstract_boundary(self):
        root, attempt_dir, feature_path, query_dir, semantic_path, search_path, screen_path = self.accepted_fixture()
        result_path = self.assemble(root, attempt_dir, feature_path, query_dir, semantic_path)
        result = json.loads(result_path.read_text(encoding="utf-8"))
        search_path.write_bytes((json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode())
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        task = state["tasks"]["search:round_001"]
        task.update(status="completed", selected_attempt="attempt_001")
        task["attempts"][0]["status"] = "completed"
        state["running_tasks"] = []
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        log_path = root / result["enrichment_manifest"]["enriched_candidate_log"]
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        screen["input_search"]["sha256"] = hashlib.sha256(search_path.read_bytes()).hexdigest()
        screen["enriched_candidate_log"]["result_file"] = result["enrichment_manifest"]["enriched_candidate_log"]
        screen["enriched_candidate_log"]["sha256"] = hashlib.sha256(log_path.read_bytes()).hexdigest()
        log = json.loads(log_path.read_text(encoding="utf-8"))
        screen["candidate_rankings"] = [
            {
                "provider": "patsnap",
                "query_id": reference["query_id"],
                "candidate_key": candidate["candidate_key"],
                "rank": reference["result_index"] + 1,
                "evidence_file": reference["evidence_file"],
            }
            for candidate in log["candidates"]
            for reference in [candidate["primary_provenance"]] + candidate["supplemental_provenance"]
        ]
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

        epo_path = root / result["enrichment_manifest"]["epo_abstract_evidence_file"]
        evidence = json.loads(epo_path.read_text(encoding="utf-8"))
        numbers = evidence["batches"][0]["publication_numbers"]
        number = numbers[0]
        abstracts = {item["requested_publication_number"]: item["abstract"] for item in evidence["results"] if item.get("abstract")}
        evidence["batches"][0]["response"]["body"] = fixtures._abstract_xml(numbers, abstracts=abstracts, empty={number})
        evidence["results"][0]["status"] = "abstract_unavailable"
        evidence["results"][0].pop("abstract", None)
        evidence["call_receipt"] = VALIDATOR._m4_v2_receipt(evidence)
        epo_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        screen = json.loads(screen_path.read_text(encoding="utf-8"))
        missing = "pn:cn100000001a1"
        screen["high_relevance"] = [item for item in screen["high_relevance"] if item["doc_id"] != missing]
        screen["new_candidate_doc_ids"].remove(missing)
        screen["excluded_results"].append({"doc_id": missing, "reason": "abstract_unavailable"})
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        log["candidates"][0]["epo_abstract"]["status"] = "abstract_unavailable"
        log_path.write_text(json.dumps(log, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        screen["enriched_candidate_log"]["sha256"] = hashlib.sha256(log_path.read_bytes()).hexdigest()
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(VALIDATOR.validate_task_workspace(root), [])

    def test_accepted_epo_batches_are_split_at_100(self):
        root, attempt_dir, feature_path, query_dir, semantic_path, _, _ = self.accepted_fixture(count=101, identity_case=False, split_batches=True)
        result_path = self.assemble(root, attempt_dir, feature_path, query_dir, semantic_path)
        result = json.loads(result_path.read_text(encoding="utf-8"))
        evidence = json.loads((root / result["enrichment_manifest"]["epo_abstract_evidence_file"]).read_text(encoding="utf-8"))
        self.assertEqual([len(batch["publication_numbers"]) for batch in evidence["batches"]], [100, 1])

    def test_accepted_materialize_and_epo_artifacts_fail_closed(self):
        for mutation in ("materialize_missing", "materialize_duplicate", "unaccepted_materialize", "epo_missing", "epo_error", "epo_unknown", "epo_cross_attempt"):
            with self.subTest(mutation=mutation):
                root, attempt_dir, feature_path, query_dir, semantic_path, _, _ = self.accepted_fixture()
                if mutation == "materialize_missing":
                    (attempt_dir / "evidence/zh_materialize.json").unlink()
                elif mutation == "materialize_duplicate":
                    source = attempt_dir / "evidence/zh_materialize.json"
                    duplicate = attempt_dir / "evidence/zh_materialize_duplicate.json"
                    evidence = json.loads(source.read_text(encoding="utf-8"))
                    evidence["request"]["output_file"] = str(duplicate.resolve())
                    evidence["call_receipt"] = VALIDATOR._v3_receipt(evidence["request"], evidence["response"], evidence["recorded_at"])
                    duplicate.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                elif mutation == "unaccepted_materialize":
                    path = attempt_dir / "evidence/zh_probe.json"
                    recorded_at = json.loads(path.read_text(encoding="utf-8"))["recorded_at"]
                    fixtures.write_v3_evidence(path, "TACD:(数据聚合)", "20240201", 101, evidence_schema_version=3, recorded_at=recorded_at)
                elif mutation == "epo_missing":
                    (attempt_dir / "evidence/epo_abstracts.json").unlink()
                else:
                    path = attempt_dir / "evidence/epo_abstracts.json"
                    evidence = json.loads(path.read_text(encoding="utf-8"))
                    if mutation == "epo_error":
                        evidence["batches"][0]["response"]["http_status"] = 500
                    elif mutation == "epo_unknown":
                        evidence["unexpected"] = True
                    else:
                        evidence["request"]["output_file"] = str(root / "other-attempt/epo.json")
                    evidence["call_receipt"] = VALIDATOR._m4_v2_receipt(evidence)
                    path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                with self.assertRaises(ASSEMBLER.AssemblyError):
                    ASSEMBLER.assemble(root, attempt_dir, feature_path, semantic_path, query_dir, "search:round_001", "attempt_001")

    def test_current_attempt_p011_evidence_is_rejected(self):
        root, attempt_dir, feature_path, query_dir, semantic_path, _, _ = self.accepted_fixture()
        retired = attempt_dir / "evidence" / "retired_p011.json"
        retired.write_text(json.dumps({
            "provider": "patsnap",
            "tool": "get_simple_bibliography",
            "request": {"path": "/basic-patent-data/simple-bibliography"},
        }) + "\n", encoding="utf-8")
        with self.assertRaises(ASSEMBLER.AssemblyError):
            ASSEMBLER.assemble(root, attempt_dir, feature_path, semantic_path, query_dir, "search:round_001", "attempt_001")

    def test_accepted_epo_over_100_is_rejected_before_log_creation(self):
        root, attempt_dir, feature_path, query_dir, semantic_path, _, _ = self.accepted_fixture(count=101, identity_case=False)
        evidence = json.loads((attempt_dir / "evidence/epo_abstracts.json").read_text(encoding="utf-8"))
        evidence["batches"][0]["publication_numbers"].append(evidence["batches"][0]["publication_numbers"][0])
        evidence["batches"][0]["docdb_numbers"].append(evidence["batches"][0]["docdb_numbers"][0])
        evidence["batches"][0]["request_body"] = "\n".join(evidence["batches"][0]["docdb_numbers"])
        evidence["call_receipt"] = VALIDATOR._m4_v2_receipt(evidence)
        (attempt_dir / "evidence/epo_abstracts.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        with self.assertRaises(ASSEMBLER.AssemblyError):
            ASSEMBLER.assemble(root, attempt_dir, feature_path, semantic_path, query_dir, "search:round_001", "attempt_001")
        self.assertFalse((attempt_dir / "enriched_candidates.json").exists())

    def test_accepted_post_epo_chronology_failure_cleans_log_and_output(self):
        root, attempt_dir, feature_path, query_dir, semantic_path, _, _ = self.accepted_fixture()
        epo_path = attempt_dir / "evidence/epo_abstracts.json"
        evidence = json.loads(epo_path.read_text(encoding="utf-8"))
        evidence["recorded_at"] = "2026-08-09T23:59:59Z"
        evidence["call_receipt"] = VALIDATOR._m4_v2_receipt(evidence)
        epo_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        output = attempt_dir / "result.preflight.json"
        with self.assertRaises(ASSEMBLER.AssemblyError):
            ASSEMBLER.assemble(root, attempt_dir, feature_path, semantic_path, query_dir, "search:round_001", "attempt_001")
        self.assertFalse((attempt_dir / "enriched_candidates.json").exists())
        self.assertFalse(output.exists())

    def test_accepted_result_validation_failure_cleans_log_and_output(self):
        root, attempt_dir, feature_path, query_dir, semantic_path, _, _ = self.accepted_fixture()
        output = attempt_dir / "result.preflight.json"
        with patch.object(ASSEMBLER.VALIDATOR, "validate_search_v3_attempt", return_value=None):
            with self.assertRaises(ASSEMBLER.AssemblyError):
                ASSEMBLER.assemble(root, attempt_dir, feature_path, semantic_path, query_dir, "search:round_001", "attempt_001")
        self.assertFalse((attempt_dir / "enriched_candidates.json").exists())
        self.assertFalse(output.exists())

    def test_cli_output_write_failure_cleans_new_log_and_output(self):
        root, attempt_dir, feature_path, query_dir, semantic_path, _, _ = self.accepted_fixture()
        output = attempt_dir / "result.preflight.json"
        argv = [
            "assemble_search_v3_draft.py",
            "--task", str(root),
            "--attempt-dir", str(attempt_dir),
            "--feature", str(feature_path),
            "--semantic", str(semantic_path),
            "--query-dir", str(query_dir),
            "--task-key", "search:round_001",
            "--attempt-id", "attempt_001",
            "--output", str(output),
        ]
        with patch.object(sys, "argv", argv), patch.object(ASSEMBLER.os, "link", side_effect=OSError("synthetic output write failure")):
            self.assertEqual(ASSEMBLER.main(), 1)
        self.assertFalse((attempt_dir / "enriched_candidates.json").exists())
        self.assertFalse(output.exists())
        self.assertEqual(list(attempt_dir.glob(".result.preflight.json.*.tmp")), [])

    def test_accepted_log_immutability_and_semantic_mechanical_fields_fail_closed(self):
        root, attempt_dir, feature_path, query_dir, semantic_path, _, _ = self.accepted_fixture()
        log_path = attempt_dir / "enriched_candidates.json"
        original = b'{"preexisting":"do-not-touch"}\n'
        log_path.write_bytes(original)
        with self.assertRaises(ASSEMBLER.AssemblyError):
            ASSEMBLER.assemble(root, attempt_dir, feature_path, semantic_path, query_dir, "search:round_001", "attempt_001")
        self.assertEqual(log_path.read_bytes(), original)

        root, attempt_dir, feature_path, query_dir, semantic_path, _, _ = self.accepted_fixture()
        semantic = json.loads(semantic_path.read_text(encoding="utf-8"))
        semantic["enrichment_manifest"] = {}
        semantic_path.write_text(json.dumps(semantic) + "\n", encoding="utf-8")
        with self.assertRaises(ASSEMBLER.AssemblyError):
            ASSEMBLER.assemble(root, attempt_dir, feature_path, semantic_path, query_dir, "search:round_001", "attempt_001")

    def test_query_file_identity_and_attempt_binding_fail_closed(self):
        root, attempt_dir, feature_path, query_dir, semantic_path = self.fixture()
        duplicate = Path(self.tempdir.name) / "duplicate-query-suite"
        shutil.copytree(query_dir, duplicate)
        (duplicate / "copy").mkdir()
        shutil.copy2(duplicate / "patsnap_en_machine.json", duplicate / "copy/patsnap_en_machine.json")
        with self.assertRaises(ASSEMBLER.AssemblyError):
            ASSEMBLER.assemble(root, attempt_dir, feature_path, semantic_path, duplicate, "search:round_001", "attempt_001")

        renamed = Path(self.tempdir.name) / "renamed-query-suite"
        shutil.copytree(query_dir, renamed)
        (renamed / "patsnap_en_native.json").rename(renamed / "renamed.json")
        with self.assertRaises(ASSEMBLER.AssemblyError):
            ASSEMBLER.assemble(root, attempt_dir, feature_path, semantic_path, renamed, "search:round_001", "attempt_001")

        other_attempt = Path(self.tempdir.name) / "other-attempt"
        other_attempt.mkdir()
        with self.assertRaises(ASSEMBLER.AssemblyError):
            ASSEMBLER.assemble(root, other_attempt, feature_path, query_dir, semantic_path, "search:round_001", "attempt_001")

    def test_evidence_identity_receipt_and_hash_closures_fail_closed(self):
        for mutation in ("unknown", "receipt", "request", "response", "validation"):
            with self.subTest(mutation=mutation):
                root, attempt_dir, feature_path, query_dir, semantic_path = self.fixture()
                path = attempt_dir / "evidence/zh_probe.json"
                evidence = json.loads(path.read_text(encoding="utf-8"))
                if mutation == "unknown":
                    evidence["unexpected"] = True
                elif mutation == "receipt":
                    evidence["call_receipt"] = "broken"
                elif mutation == "request":
                    body = json.loads(evidence["request"]["body"])
                    body["query_text"] = f"TACD:(tampered) AND PBDT:[* TO {VALIDATOR._v3_pbdt_upper_bound('20240201')}]"
                    evidence["request"]["body"] = json.dumps(body, separators=(",", ":"))
                elif mutation == "response":
                    evidence["response"]["body"] = "{}"
                else:
                    evidence["query_validation"]["normalized_query"] = "tampered"
                path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                with self.assertRaises(ASSEMBLER.AssemblyError):
                    ASSEMBLER.assemble(root, attempt_dir, feature_path, query_dir, semantic_path, "search:round_001", "attempt_001")

    def test_final_publish_is_no_replace_and_preserves_competitor(self):
        parent = Path(self.tempdir.name) / "attempt"
        parent.mkdir()
        output = parent / "result.preflight.json"
        real_link = ASSEMBLER.os.link

        def competitor_race(source, destination, **kwargs):
            output.write_text("competitor\n", encoding="utf-8")
            return real_link(source, destination, **kwargs)

        with patch.object(ASSEMBLER.os, "link", side_effect=competitor_race):
            with self.assertRaises(ASSEMBLER.AssemblyError):
                ASSEMBLER._write_atomic(output, b"new\n")
        self.assertEqual(output.read_text(encoding="utf-8"), "competitor\n")
        self.assertEqual(list(parent.glob(".result.preflight.json.*.tmp")), [])

    def test_final_identity_mismatch_after_link_fails_and_preserves_competitor(self):
        parent = Path(self.tempdir.name) / "attempt"
        parent.mkdir()
        output = parent / "result.preflight.json"
        real_link = ASSEMBLER.os.link

        def competitor_after_link(source, destination, **kwargs):
            result = real_link(source, destination, **kwargs)
            output.unlink()
            output.write_text("competitor\n", encoding="utf-8")
            return result

        with patch.object(ASSEMBLER.os, "link", side_effect=competitor_after_link):
            with self.assertRaises(ASSEMBLER.AssemblyError):
                ASSEMBLER._write_atomic(output, b"ours\n")
        self.assertEqual(output.read_text(encoding="utf-8"), "competitor\n")
        self.assertEqual(list(parent.glob(".result.preflight.json.*.tmp")), [])

    def test_post_publish_failure_does_not_delete_replaced_competitor(self):
        parent = Path(self.tempdir.name) / "attempt"
        parent.mkdir()
        output = parent / "result.preflight.json"
        real_verify = ASSEMBLER._verify_write_guards
        verify_calls = [0]

        def replace_and_fail(path, parent_fd, guards):
            verify_calls[0] += 1
            if verify_calls[0] == 3:
                output.unlink()
                output.write_text("competitor\n", encoding="utf-8")
                raise ASSEMBLER.AssemblyError("synthetic post-publish failure")
            return real_verify(path, parent_fd, guards)

        with patch.object(ASSEMBLER, "_verify_write_guards", side_effect=replace_and_fail):
            with self.assertRaises(ASSEMBLER.AssemblyError):
                ASSEMBLER._write_atomic(output, b"ours\n")
        self.assertEqual(output.read_text(encoding="utf-8"), "competitor\n")
        self.assertEqual(list(parent.glob(".result.preflight.json.*.tmp")), [])

    def test_ancestor_swap_rejects_final_and_enriched_publications(self):
        workspace_parent = Path(self.tempdir.name) / "workspace-parent"
        workspace = workspace_parent / "task"
        parent = workspace / "attempt"
        workspace.mkdir(parents=True)
        parent.mkdir()
        outside = Path(self.tempdir.name) / "outside"
        (outside / "task" / "attempt").mkdir(parents=True)
        moved = Path(self.tempdir.name) / "workspace-parent-moved"
        real_open_directory = ASSEMBLER.CONVERTER._open_directory

        for writer, name in (
            (ASSEMBLER._write_atomic, "result.preflight.json"),
            (ASSEMBLER._write_immutable, "enriched_candidates.json"),
        ):
            with self.subTest(name=name):
                def swap_ancestor(path):
                    if Path(path) == parent:
                        workspace_parent.rename(moved)
                        workspace_parent.symlink_to(outside, target_is_directory=True)
                    return real_open_directory(path)

                try:
                    with patch.object(ASSEMBLER.CONVERTER, "_open_directory", side_effect=swap_ancestor):
                        with self.assertRaises(ASSEMBLER.AssemblyError):
                            writer(parent / name, b"new\n")
                    self.assertFalse((outside / "task" / "attempt" / name).exists())
                finally:
                    if workspace_parent.is_symlink():
                        workspace_parent.unlink()
                    if moved.exists():
                        moved.rename(workspace_parent)


if __name__ == "__main__":
    unittest.main()
