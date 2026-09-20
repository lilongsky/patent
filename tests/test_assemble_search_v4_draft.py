import hashlib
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


FIXTURES = load_module("v4_test_fixtures", ROOT / "tests/test_validate_workflow_contract.py")
VALIDATOR = load_module("v4_validator", ROOT / "scripts/validate_workflow_contract.py")
ASSEMBLER = load_module("v4_assembler", ROOT / "scripts/assemble_search_v4_draft.py")


class SearchV4Fixture:
    def __init__(self, raw_specs, *, policy=None):
        # macOS exposes the default temp directory through /var -> /private;
        # use the real prefix so task-local path comparisons remain exact.
        self.root = Path(tempfile.mkdtemp(prefix="search-v4-", dir="/private/tmp"))
        FIXTURES.canonical_v3_fixture(self.root, zh_total=0, en_total=0, search_selected="attempt_001")
        self.state_path = self.root / "workflow_state.json"
        self.state = json.loads(self.state_path.read_text(encoding="utf-8"))
        round_state = self.state["rounds"]["round_001"]
        round_state.update({
            "retrieval_contract_version": 4,
            "status": "running",
            "business_round_completed": False,
            "substantive_round_completed": False,
        })
        if policy is not None:
            round_state["epo_candidate_policy"] = policy
        self.search_task = self.state["tasks"]["search:round_001"]
        self.search_task.update({"selected_attempt": None, "status": "running"})
        self.attempt = self.search_task["attempts"][0]
        self.attempt.update({"status": "running", "input_files": []})
        if policy is not None:
            self.attempt["epo_candidate_policy"] = policy
        self.attempt_dir = self.root / self.attempt["attempt_dir"]
        evidence_dir = self.attempt_dir / "evidence"
        self.raw_paths = []
        semantic_queries = []
        for index, spec in enumerate(raw_specs, start=1):
            raw_path = evidence_dir / f"epo_q{index}.json"
            FIXTURES.write_epo_search_output(
                raw_path,
                spec["ids"],
                total_results=spec.get("total", len(spec["ids"])),
                keywords=spec["cql"],
                normalized_query=spec["cql"],
                cutoff="20240201",
                max_results=spec.get("max_results", 80),
            )
            if spec.get("failure_class"):
                raw = json.loads(raw_path.read_text(encoding="utf-8"))
                raw.update({
                    "status": "failed",
                    "failure_class": spec["failure_class"],
                    "error": spec.get("error", "EPO provider failure"),
                })
                raw_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            if spec.get("blank_ids"):
                raw = json.loads(raw_path.read_text(encoding="utf-8"))
                for item in raw["results"]:
                    if item["id"] in spec["blank_ids"]:
                        item["abstract"] = ""
                raw_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            if "unavailable_positions" in spec:
                raw = json.loads(raw_path.read_text(encoding="utf-8"))
                raw["unavailable_positions"] = spec["unavailable_positions"]
                if policy == VALIDATOR.EPO_CANDIDATE_POLICY_SCREEN_BATCHES:
                    raw["provider_calls_used"] = spec.get("provider_calls_used", 1)
                    raw["retrieved_through"] = spec.get(
                        "retrieved_through",
                        min(spec.get("total", len(spec["ids"])), spec.get("max_results", 80)),
                    )
                if spec.get("continuation_error"):
                    raw["provider_calls_used"] = spec.get("provider_calls_used", 2)
                    raw["continuation_error"] = spec["continuation_error"]
                    raw["status"] = "partial"
                raw_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            if policy == VALIDATOR.EPO_CANDIDATE_POLICY_SCREEN_BATCHES and spec.get("max_results", 80) > 100 and "retrieved_through" in spec and "unavailable_positions" not in spec:
                raw = json.loads(raw_path.read_text(encoding="utf-8"))
                raw["provider_calls_used"] = spec.get("provider_calls_used", 1)
                raw["retrieved_through"] = spec["retrieved_through"]
                raw_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            self.raw_paths.append(raw_path)
            semantic_queries.append({
                "purpose": spec["purpose"],
                "basis_feature_ids": ["F1"],
                "term_groups": [{"terms": [spec["term"]], "source": spec["source"]}],
                "mandatory_terms_not_in_feature": [],
                "cql": spec["cql"],
            })
        self.attempt["artifact_files"] = [str(path.relative_to(self.root)) for path in self.raw_paths]
        self.state["running_tasks"] = [{
            "task_key": "search:round_001",
            "agent": "search",
            "attempt_id": "attempt_001",
            "attempt_dir": self.attempt["attempt_dir"],
            "output_file": self.attempt["output_file"],
            "input_files": [],
            "status": "running",
        }]
        self.state_path.write_text(json.dumps(self.state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.semantic_path = self.root / "semantic.json"
        self.semantic_path.write_text(json.dumps({
            "gap_route_id": "gap_route_001",
            "target_feature_ids": ["F1"],
            "retrieval_target_feature_ids": ["F1"],
            "search_queries": {"epo": semantic_queries},
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.feature_path = self.root / "attempts/feature_round_001/attempt_001/result.json"

    def assemble(self):
        result = ASSEMBLER.assemble(
            self.root,
            self.attempt_dir,
            self.feature_path,
            self.semantic_path,
            task_key="search:round_001",
            attempt_id="attempt_001",
        )
        self.preflight_path = self.attempt_dir / "result.preflight.json"
        self.preflight_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return result

    def select_search(self, result):
        result_path = self.attempt_dir / "result.json"
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.search_task.update({"selected_attempt": "attempt_001", "status": "completed"})
        self.attempt["status"] = "completed"
        self.state["running_tasks"] = []
        self.state["rounds"]["round_001"]["screen_task_key"] = "screen:round_001"
        self.state["tasks"]["screen:round_001"] = {
            "agent": "screen",
            "selected_attempt": "attempt_001",
            "status": "completed",
            "attempts": [{
                "attempt_id": "attempt_001",
                "attempt_dir": "attempts/screen_round_001/attempt_001",
                "output_file": "attempts/screen_round_001/attempt_001/result.json",
                "artifact_files": [],
                "status": "completed",
            }],
        }
        self.state_path.write_text(json.dumps(self.state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return result_path

    def screen(self, result, rankings, high_ids, *, unassessed=None):
        result_path = self.attempt_dir / "result.json"
        screen_dir = self.root / "attempts/screen_round_001/attempt_001"
        screen_path = screen_dir / "result.json"
        screen = FIXTURES.valid_screen_result()
        screen.update({
            "retrieval_contract_version": 4,
            "task_key": "screen:round_001",
            "attempt_id": "attempt_001",
            "round_id": "round_001",
            "search_goal": "gap_search",
            "input_search": {
                "task_key": "search:round_001",
                "attempt_id": "attempt_001",
                "result_file": str(result_path.relative_to(self.root)),
                "sha256": hashlib.sha256(result_path.read_bytes()).hexdigest(),
            },
            "candidate_rankings": rankings,
        })
        screen.update(FIXTURES.screen_business(high_ids))
        accepted = any(query["accepted"] for query in result["search_queries"]["epo"])
        accepted_purposes = {query["purpose"] for query in result["search_queries"]["epo"] if query["accepted"]}
        attempted_purposes = {query["purpose"] for query in result["search_queries"]["epo"]}
        screen["coverage_observations"].update({
            "machine_translation_track_attempted": "machine_translation_proximity" in attempted_purposes,
            "machine_translation_track_accepted": "machine_translation_proximity" in accepted_purposes,
            "native_expression_track_attempted": "native_expression_proximity" in attempted_purposes,
            "native_expression_track_accepted": "native_expression_proximity" in accepted_purposes,
            "functional_chain_track_attempted": False,
            "functional_chain_track_accepted": False,
            "claim_scope_recall_query_present": False,
            "narrowing_terms_required_by_all_accepted_queries": [],
            "covered_feature_ids": ["F1"] if accepted else [],
            "unsearched_essential_feature_ids": [] if accepted else ["F1"],
            "gap_features_for_search": [] if accepted else ["F1"],
            "ungrounded_covered_feature_ids": [],
        })
        if unassessed:
            screen["unassessed"] = [{"doc_id": item, "reason": "abstract_unavailable"} for item in unassessed]
        screen_dir.mkdir(parents=True, exist_ok=True)
        screen_path.write_text(json.dumps(screen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return screen_path, screen


class SearchV4DraftTest(unittest.TestCase):
    def test_accepted_only_results_are_the_only_screen_rankings(self):
        fixture = SearchV4Fixture([
            {
                "purpose": "machine_translation_proximity",
                "term": "data aggregation",
                "source": "F1.translation_variants_en",
                "cql": 'ta="data aggregation"',
                "ids": [],
                "total": 0,
            },
            {
                "purpose": "native_expression_proximity",
                "term": "data summarization",
                "source": "F1.synonyms_en",
                "cql": 'ta="data summarization"',
                "ids": ["EP456A1"],
            },
        ])
        result = fixture.assemble()
        queries = result["search_queries"]["epo"]
        self.assertFalse(queries[0]["accepted"])
        self.assertTrue(queries[1]["accepted"])
        self.assertEqual(result["outcome"], "accepted")
        self.assertEqual(VALIDATOR.validate_search_attempt_draft(fixture.root, fixture.preflight_path), [])

        search_validation_errors = []
        expected, _, _, _ = VALIDATOR.validate_search_v4_attempt(
            fixture.root,
            fixture.attempt_dir,
            fixture.preflight_path,
            "search:round_001",
            "attempt_001",
            fixture.search_task,
            fixture.attempt,
            fixture.state,
            result,
            search_validation_errors,
        )
        self.assertEqual(search_validation_errors, [])
        self.assertEqual(len(expected), 1)
        self.assertEqual(expected[0][2], "EP456A1")

        search_path = fixture.select_search(result)
        q = queries[1]
        rankings = [{
            "provider": "epo",
            "query_id": q["query_id"],
            "candidate_key": "EP456A1",
            "rank": 1,
            "evidence_file": q["evidence_file"],
        }]
        screen_path, screen = fixture.screen(result, rankings, ["EP456A1"])
        screen_task = fixture.state["tasks"]["screen:round_001"]
        screen_attempt = screen_task["attempts"][0]
        errors = []
        VALIDATOR.validate_screen_v4_attempt(
            fixture.root,
            screen_path.parent,
            screen_path,
            "screen:round_001",
            "attempt_001",
            screen_task,
            screen_attempt,
            fixture.state,
            screen,
            errors,
        )
        self.assertEqual(errors, [])

    def test_cross_query_duplicate_is_deduplicated_for_screen_and_missing_abstract_is_unassessed(self):
        fixture = SearchV4Fixture([
            {
                "purpose": "machine_translation_proximity",
                "term": "data aggregation",
                "source": "F1.translation_variants_en",
                "cql": 'ta="data aggregation"',
                "ids": ["EP123A1", "EP456A1"],
                "blank_ids": ["EP123A1"],
            },
            {
                "purpose": "native_expression_proximity",
                "term": "data summarization",
                "source": "F1.synonyms_en",
                "cql": 'ta="data summarization"',
                "ids": ["EP123A1", "EP789A1"],
                "blank_ids": ["EP123A1"],
            },
        ])
        result = fixture.assemble()
        errors = []
        expected, _, _, _ = VALIDATOR.validate_search_v4_attempt(
            fixture.root,
            fixture.attempt_dir,
            fixture.preflight_path,
            "search:round_001",
            "attempt_001",
            fixture.search_task,
            fixture.attempt,
            fixture.state,
            result,
            errors,
        )
        self.assertEqual(errors, [])
        self.assertEqual([item[2] for item in expected], ["EP123A1", "EP456A1", "EP789A1"])
        self.assertEqual([item[1] for item in expected], [result["search_queries"]["epo"][0]["query_id"], result["search_queries"]["epo"][0]["query_id"], result["search_queries"]["epo"][1]["query_id"]])

        fixture.select_search(result)
        queries = result["search_queries"]["epo"]
        rankings = [
            {"provider": "epo", "query_id": queries[0]["query_id"], "candidate_key": "EP123A1", "rank": 1, "evidence_file": queries[0]["evidence_file"]},
            {"provider": "epo", "query_id": queries[0]["query_id"], "candidate_key": "EP456A1", "rank": 2, "evidence_file": queries[0]["evidence_file"]},
            {"provider": "epo", "query_id": queries[1]["query_id"], "candidate_key": "EP789A1", "rank": 2, "evidence_file": queries[1]["evidence_file"]},
        ]
        screen_path, screen = fixture.screen(result, rankings, ["EP456A1", "EP789A1"], unassessed=["EP123A1"])
        screen_task = fixture.state["tasks"]["screen:round_001"]
        errors = []
        VALIDATOR.validate_screen_v4_attempt(
            fixture.root,
            screen_path.parent,
            screen_path,
            "screen:round_001",
            "attempt_001",
            screen_task,
            screen_task["attempts"][0],
            fixture.state,
            screen,
            errors,
        )
        self.assertEqual(errors, [])

        screen["candidate_rankings"].append(dict(rankings[0], query_id=queries[1]["query_id"], evidence_file=queries[1]["evidence_file"]))
        errors = []
        VALIDATOR.validate_screen_v4_attempt(
            fixture.root,
            screen_path.parent,
            screen_path,
            "screen:round_001",
            "attempt_001",
            screen_task,
            screen_task["attempts"][0],
            fixture.state,
            screen,
            errors,
        )
        self.assertTrue(any("rankings" in error or "exactly cover" in error for error in errors), errors)

    def test_typed_epo_failure_is_a_checkpoint_without_business_completion(self):
        fixture = SearchV4Fixture([
            {
                "purpose": "machine_translation_proximity",
                "term": "data aggregation",
                "source": "F1.translation_variants_en",
                "cql": 'ta="data aggregation"',
                "ids": [],
                "total": 0,
                "failure_class": "service_failure",
                "error": "EPO HTTP 503: unavailable",
            },
            {
                "purpose": "native_expression_proximity",
                "term": "data summarization",
                "source": "F1.synonyms_en",
                "cql": 'ta="data summarization"',
                "ids": [],
                "total": 0,
            },
        ])
        result = fixture.assemble()
        self.assertFalse(result["accepted"])
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["outcome"], "service_failure")
        self.assertFalse(result["business_round_completed"])
        self.assertFalse(result["substantive_round_completed"])
        self.assertEqual(VALIDATOR.validate_search_attempt_draft(fixture.root, fixture.preflight_path), [])

    def test_unavailable_positions_keep_usable_candidates_and_mark_search_partial(self):
        fixture = SearchV4Fixture([
            {
                "purpose": "machine_translation_proximity",
                "term": "data aggregation",
                "source": "F1.translation_variants_en",
                "cql": 'ta="data aggregation"',
                "ids": ["EP123A1", "EP456A1"],
                "total": 3,
                "max_results": 3,
                "unavailable_positions": [2],
            },
            {
                "purpose": "native_expression_proximity",
                "term": "data summarization",
                "source": "F1.synonyms_en",
                "cql": 'ta="data summarization"',
                "ids": [],
                "total": 0,
                "max_results": 3,
            },
        ], policy=VALIDATOR.EPO_CANDIDATE_POLICY_SCREEN_BATCHES)
        result = fixture.assemble()
        query = result["search_queries"]["epo"][0]
        self.assertTrue(query["accepted"])
        self.assertEqual(query["outcome"], "accepted")
        self.assertEqual(query["status"], "partial")
        self.assertEqual(query["unavailable_positions"], [2])
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["outcome"], "accepted")
        self.assertEqual(
            result["query_diagnostics"]["unavailable_positions"],
            [{"query_id": query["query_id"], "positions": [2]}],
        )
        self.assertEqual(VALIDATOR.validate_search_attempt_draft(fixture.root, fixture.preflight_path), [])

    def test_all_unavailable_positions_are_not_zero_or_over_limit(self):
        positions = list(range(1, 101))
        fixture = SearchV4Fixture([
            {
                "purpose": "machine_translation_proximity",
                "term": "data aggregation",
                "source": "F1.translation_variants_en",
                "cql": 'ta="data aggregation"',
                "ids": [],
                "total": 130,
                "max_results": 100,
                "unavailable_positions": positions,
                "retrieved_through": 100,
            },
            {
                "purpose": "native_expression_proximity",
                "term": "data summarization",
                "source": "F1.synonyms_en",
                "cql": 'ta="data summarization"',
                "ids": [],
                "total": 0,
                "max_results": 100,
            },
        ], policy=VALIDATOR.EPO_CANDIDATE_POLICY_SCREEN_BATCHES)
        result = fixture.assemble()
        self.assertFalse(result["accepted"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["outcome"], "unavailable_results")
        query = result["search_queries"]["epo"][0]
        self.assertFalse(query["accepted"])
        self.assertEqual(query["outcome"], "unavailable_results")
        self.assertEqual(query["unavailable_positions"], positions)
        self.assertEqual(VALIDATOR.validate_search_attempt_draft(fixture.root, fixture.preflight_path), [])

    def test_all_unavailable_positions_must_cover_every_read_slot(self):
        fixture = SearchV4Fixture([
            {
                "purpose": "machine_translation_proximity",
                "term": "data aggregation",
                "source": "F1.translation_variants_en",
                "cql": 'ta="data aggregation"',
                "ids": [],
                "total": 130,
                "max_results": 100,
                "unavailable_positions": [1],
                "retrieved_through": 100,
            },
            {
                "purpose": "native_expression_proximity",
                "term": "data summarization",
                "source": "F1.synonyms_en",
                "cql": 'ta="data summarization"',
                "ids": [],
                "total": 0,
                "max_results": 100,
            },
        ], policy=VALIDATOR.EPO_CANDIDATE_POLICY_SCREEN_BATCHES)
        with self.assertRaises(ASSEMBLER.AssemblyError) as raised:
            fixture.assemble()
        self.assertIn("every covered provider position", str(raised.exception))

    def test_all_unavailable_first_window_with_failed_continuation_stays_partial_failure(self):
        fixture = SearchV4Fixture([
            {
                "purpose": "machine_translation_proximity",
                "term": "data aggregation",
                "source": "F1.translation_variants_en",
                "cql": 'ta="data aggregation"',
                "ids": [],
                "total": 130,
                "max_results": 160,
                "unavailable_positions": list(range(1, 101)),
                "retrieved_through": 100,
                "provider_calls_used": 2,
                "continuation_error": "invalid arguments: EOF",
            },
            {
                "purpose": "native_expression_proximity",
                "term": "data summarization",
                "source": "F1.synonyms_en",
                "cql": 'ta="data summarization"',
                "ids": [],
                "total": 0,
                "max_results": 160,
                "retrieved_through": 0,
            },
        ], policy=VALIDATOR.EPO_CANDIDATE_POLICY_SCREEN_BATCHES)
        result = fixture.assemble()
        self.assertFalse(result["accepted"])
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["outcome"], "partial_failure")
        query = result["search_queries"]["epo"][0]
        self.assertEqual(query["status"], "partial")
        self.assertEqual(query["outcome"], "unavailable_results")
        self.assertEqual(query["retrieved_through"], 100)
        self.assertEqual(VALIDATOR.validate_search_attempt_draft(fixture.root, fixture.preflight_path), [])

    def test_screen_must_retain_unavailable_position_coverage_gap(self):
        screen = FIXTURES.valid_screen_result()
        screen.update({
            "retrieval_contract_version": 4,
            "search_goal": "gap_search",
            "is_valid_round": False,
            "coverage_gap_exists": True,
            "coverage_complete": False,
            "candidate_rankings": [],
        })
        diagnostics = {
            "claim_scope_recall_query_present": True,
            "narrowing_terms_required_by_all_accepted_queries": [],
            "unavailable_positions": [{"query_id": "q1", "positions": [58]}],
        }
        errors = []
        VALIDATOR._m4_validate_screen_business(
            Path("/tmp/screen-result.json").parent,
            Path("/tmp/screen-result.json"),
            screen,
            errors,
            candidate_aliases={},
            query_diagnostics=diagnostics,
        )
        self.assertEqual(errors, [])

        screen["coverage_gap_exists"] = False
        errors = []
        VALIDATOR._m4_validate_screen_business(
            Path("/tmp/screen-result.json").parent,
            Path("/tmp/screen-result.json"),
            screen,
            errors,
            candidate_aliases={},
            query_diagnostics=diagnostics,
        )
        self.assertTrue(any("coverage_gap_exists=true" in error for error in errors), errors)

    def test_registered_empty_argument_runtime_failure_preserves_partial_acceptance(self):
        raw_specs = [
            {
                "purpose": "machine_translation_proximity",
                "term": "data aggregation",
                "source": "F1.translation_variants_en",
                "cql": 'ta="data aggregation"',
                "ids": ["EP123A1", "EP456A1", "EP789A1", "EP999A1"],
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
        clean = SearchV4Fixture(raw_specs)
        clean_result = clean.assemble()
        self.assertEqual(clean_result["status"], "completed")
        self.assertEqual(clean_result["outcome"], "accepted")
        self.assertEqual(clean_result["provider_calls_used"], 2)

        failed = SearchV4Fixture(raw_specs)
        failed.attempt["failure"] = {
            "error_code": VALIDATOR.V4_RUNTIME_FAILURE_CODE,
            "message": "third serialized EPO query call failed with invalid arguments: EOF",
            "native_operation": "mcp__epo__search_patents",
            "preserved_valid_evidence": True,
            "provider_calls_used": 2,
            "stage": "search",
        }
        failed.state_path.write_text(json.dumps(failed.state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        result = failed.assemble()
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["outcome"], "accepted")
        self.assertEqual(result["provider_calls_used"], 2)
        self.assertEqual(result["failure_reason"], VALIDATOR.V4_RUNTIME_FAILURE_CODE)
        self.assertEqual(result["runtime_failure"], {
            "error_code": VALIDATOR.V4_RUNTIME_FAILURE_CODE,
            "failure_origin": "runtime",
            "preserved_valid_evidence": True,
            "provider_calls_used": 2,
        })
        self.assertEqual(VALIDATOR.validate_search_attempt_draft(failed.root, failed.preflight_path), [])

        historical = SearchV4Fixture(raw_specs)
        historical_result = historical.assemble()
        historical.select_search(historical_result)
        historical.attempt["failure"] = dict(failed.attempt["failure"])
        historical.state_path.write_text(json.dumps(historical.state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        errors = []
        VALIDATOR.validate_search_v4_attempt(
            historical.root,
            historical.attempt_dir,
            historical.attempt_dir / "result.json",
            "search:round_001",
            "attempt_001",
            historical.search_task,
            historical.attempt,
            historical.state,
            historical_result,
            errors,
        )
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
