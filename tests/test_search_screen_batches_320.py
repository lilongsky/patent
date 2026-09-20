import json
import tempfile
import unittest
from pathlib import Path
import importlib.util


ROOT = Path(__file__).resolve().parents[1]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


VALIDATOR = load_module("screen_batches_validator", ROOT / "scripts/validate_workflow_contract.py")
ASSEMBLER_TESTS = load_module("screen_batches_assembler_tests", ROOT / "tests/test_assemble_search_v4_draft.py")


POLICY = VALIDATOR.EPO_CANDIDATE_POLICY_SCREEN_BATCHES


def write_raw(path: Path, ids: list[str], *, total: int, cql: str = 'ta="fixture"', max_results: int = 160,
              start_position: int = 1, provider_calls_used: int = 2, retrieved_through: int | None = None,
              continuation_error: str | None = None, unavailable_positions: list[int] | None = None) -> dict:
    results = [
        {"id": item, "title": f"Title {item}", "abstract": f"Abstract {item}", "rank": index}
        for index, item in enumerate(ids, start=1)
    ]
    if retrieved_through is None:
        retrieved_through = min(total, start_position - 1 + max_results) if start_position > 1 else min(total, max_results)
    output = {
        "evidence_schema_version": 3,
        "query_id": f"provider-query:{start_position}",
        "request": {
            "original_keywords": cql,
            "normalized_cql": cql,
            "cutoff": "20240201",
            "max_results": max_results,
            "output_path": str(path),
            "start_position": start_position,
        },
        "results": results,
        "total_results": total,
        "range": f"1-{len(results)}" if results else "1-0",
        "provider_calls_used": provider_calls_used,
        "retrieved_through": retrieved_through,
    }
    if continuation_error is not None:
        output.update({"continuation_error": continuation_error, "status": "partial"})
    if unavailable_positions is not None:
        output["unavailable_positions"] = unavailable_positions
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")
    return output


class SearchScreenBatchesRawTest(unittest.TestCase):
    def raw_call(self, output_name: str, ids: list[str], *, query_unavailable_positions=None, **kwargs):
        root = Path(tempfile.mkdtemp(prefix="screen-batches-", dir="/private/tmp"))
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        attempt_dir = root / "attempts/search_round_001/attempt_001"
        raw_path = attempt_dir / "evidence" / output_name
        raw = write_raw(raw_path, ids, **kwargs)
        relative = str(raw_path.relative_to(root))
        query = {
            "query_id": raw["query_id"],
            "cql": raw["request"]["normalized_cql"],
            "original_keywords": raw["request"]["original_keywords"],
            "cutoff": raw["request"]["cutoff"],
            "max_results": raw["request"]["max_results"],
            "total_results": raw["total_results"],
            "evidence_file": relative,
            "accepted": bool(ids),
            "returned_results": len(ids),
            "truncated": raw["total_results"] > raw["retrieved_through"],
            "status": "partial" if raw.get("continuation_error") else "completed",
            "outcome": "accepted" if ids else "zero_results",
            "provider_calls_used": raw["provider_calls_used"],
            "retrieved_through": raw["retrieved_through"],
            "start_position": raw["request"]["start_position"],
        }
        if raw.get("continuation_error"):
            query["continuation_error"] = raw["continuation_error"]
        if query_unavailable_positions is not None:
            query["unavailable_positions"] = query_unavailable_positions
        elif "unavailable_positions" in raw:
            query["unavailable_positions"] = raw["unavailable_positions"]
        attempt = {"artifact_files": [relative]}
        errors: list[str] = []
        record = VALIDATOR._v4_epo_raw_call(
            root,
            attempt_dir,
            attempt,
            attempt_dir / "result.preflight.json",
            {"evidence_file": relative},
            query,
            "20240201",
            set(),
            errors,
            POLICY,
        )
        return record, errors

    def test_single_160_window_without_hashes_is_accepted(self):
        record, errors = self.raw_call("q-1.json", [f"EP{n}A1" for n in range(1, 161)], total=160)
        self.assertEqual(errors, [])
        self.assertIsNotNone(record)
        self.assertTrue(record["accepted"])
        self.assertEqual(record["provider_calls_used"], 2)
        self.assertEqual(len(record["candidate_ids"]), 160)
        self.assertFalse(record["truncated"])

    def test_continuation_error_keeps_first_100_candidates_and_marks_partial(self):
        record, errors = self.raw_call(
            "q-1-partial.json",
            [f"EP{n}A1" for n in range(1, 101)],
            total=109,
            retrieved_through=100,
            continuation_error="second provider range failed",
        )
        self.assertEqual(errors, [])
        self.assertTrue(record["accepted"])
        self.assertEqual(record["status"], "partial")
        self.assertEqual(record["provider_calls_used"], 2)
        self.assertTrue(record["truncated"])

    def test_one_range_continuation_to_240_uses_absolute_provider_position(self):
        record, errors = self.raw_call(
            "q-161-240.json", [f"EP{n}A1" for n in range(161, 241)],
            total=297, start_position=161, max_results=80,
            provider_calls_used=1, retrieved_through=240,
        )
        self.assertEqual(errors, [])
        self.assertTrue(record["accepted"])
        self.assertEqual(record["retrieved_through"], 240)
        self.assertEqual(record["provider_calls_used"], 1)
        self.assertTrue(record["truncated"])

    def test_deduplicated_count_does_not_reopen_fully_read_provider_window(self):
        record, errors = self.raw_call(
            "q-deduplicated.json", [f"EP{n}A1" for n in range(1, 146)],
            total=160, retrieved_through=160,
        )
        self.assertEqual(errors, [])
        self.assertEqual(record["returned_results"], 145)
        self.assertFalse(record["truncated"])

    def test_second_raw_start_position_completes_first_raw_coverage(self):
        first = [f"EP{n}A1" for n in range(1, 161)]
        second = [f"EP{n}A1" for n in range(161, 298)]
        first_record, first_errors = self.raw_call("q-1.json", first, total=297, retrieved_through=160)
        second_record, second_errors = self.raw_call(
            "q-161.json", second, total=297, start_position=161, retrieved_through=297,
        )
        self.assertEqual(first_errors, [])
        self.assertEqual(second_errors, [])
        self.assertTrue(first_record["truncated"])
        self.assertFalse(second_record["truncated"])
        diagnostics = VALIDATOR._m4_query_diagnostics(
            {
                "q-1": {
                    "query_id": "q-1", "cql": 'ta="fixture"', "cutoff": "20240201",
                    "start_position": 1, "retrieved_through": 160, "total_results": 297,
                    "truncated": True,
                },
                "q-161": {
                    "query_id": "q-161", "cql": 'ta="fixture"', "cutoff": "20240201",
                    "start_position": 161, "retrieved_through": 297, "total_results": 297,
                    "truncated": False,
                },
            },
            {"q-1": {"last_accepted": first_record}, "q-161": {"last_accepted": second_record}},
            {"epo_candidate_policy": POLICY, "search_queries": {"epo": [
                {"query_id": "q-1", "purpose": "machine_translation_proximity", "accepted": True,
                 "cql": 'ta="fixture"', "cutoff": "20240201", "start_position": 1,
                 "retrieved_through": 160, "total_results": 297, "truncated": True,
                 "mandatory_terms_not_in_feature": []},
                {"query_id": "q-161", "purpose": "native_expression_proximity", "accepted": True,
                 "cql": 'ta="fixture"', "cutoff": "20240201", "start_position": 161,
                 "retrieved_through": 297, "total_results": 297, "truncated": False,
                 "mandatory_terms_not_in_feature": []},
            ]}},
        )
        self.assertEqual(diagnostics["truncated_query_ids"], [])
        self.assertFalse(diagnostics["truncated"])

    def test_unavailable_positions_are_typed_bounded_and_raw_bound(self):
        cases = (
            ("non-integer", ["42"], "non-empty array of positive integers"),
            ("outside-window", [101], "stay inside provider positions"),
            ("duplicate", [42, 42], "strictly increasing and unique"),
        )
        for name, positions, message in cases:
            with self.subTest(name=name):
                _record, errors = self.raw_call(
                    f"q-invalid-{name}.json",
                    ["EP1A1"],
                    total=100,
                    retrieved_through=100,
                    unavailable_positions=positions,
                )
                self.assertTrue(any(message in error for error in errors), errors)

        _record, errors = self.raw_call(
            "q-all-unavailable-missing-slot.json",
            [],
            total=100,
            retrieved_through=100,
            unavailable_positions=[42],
        )
        self.assertTrue(any("every covered provider position" in error for error in errors), errors)

        _record, errors = self.raw_call(
            "q-query-position-forgery.json",
            ["EP1A1"],
            total=100,
            retrieved_through=100,
            query_unavailable_positions=[42],
        )
        self.assertTrue(any("cannot invent unavailable_positions" in error for error in errors), errors)

    def test_v2_provider_budget_sums_two_provider_calls_per_raw(self):
        root = Path(tempfile.mkdtemp(prefix="screen-batches-v2-", dir="/private/tmp"))
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        ASSEMBLER_TESTS.FIXTURES.canonical_v3_fixture(root, search_selected=None)
        state = json.loads((root / "workflow_state.json").read_text(encoding="utf-8"))
        round_state = state["rounds"]["round_001"]
        round_state.update({
            "retrieval_contract_version": 2,
            "search_goal": "novelty_search",
            "epo_candidate_policy": POLICY,
        })
        attempt = state["tasks"]["search:round_001"]["attempts"][0]
        attempt.update({"status": "running", "epo_candidate_policy": POLICY, "artifact_files": []})
        attempt_dir = root / attempt["attempt_dir"]
        evidence_dir = attempt_dir / "evidence"
        first_ids = [f"EP{n}A1" for n in range(1, 161)]
        second_ids = [f"EP{n}A1" for n in range(161, 298)]
        queries = []
        for index, (start, ids, through) in enumerate(((1, first_ids, 160), (161, second_ids, 297)), start=1):
            path = evidence_dir / f"v2-{start}.json"
            raw = write_raw(path, ids, total=297, start_position=start, retrieved_through=through)
            relative = str(path.relative_to(root))
            attempt["artifact_files"].append(relative)
            queries.append({
                "query_id": raw["query_id"],
                "original_keywords": 'ta="fixture"',
                "cql": 'ta="fixture"',
                "cutoff": "20240201",
                "max_results": 160,
                "total_results": 297,
                "log_file": relative,
                "accepted": True,
                "returned_results": len(ids),
                "truncated": start == 1,
                "status": "completed",
                "outcome": "accepted",
                "provider_calls_used": 2,
                "retrieved_through": through,
                "start_position": start,
            })
        state["tasks"]["search:round_001"]["attempts"][0] = attempt
        (root / "workflow_state.json").write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        result = {
            "retrieval_contract_version": 2,
            "task_key": "search:round_001",
            "attempt_id": "attempt_001",
            "round_id": "round_001",
            "search_goal": "novelty_search",
            "prior_art_cutoff_date": "20240201",
            "search_queries": {"epo": queries},
            "api_calls": {"epo_search": 4},
            "epo_candidate_policy": POLICY,
            "query_diagnostics": {"truncated_query_ids": [], "truncated": False},
        }
        errors: list[str] = []
        accepted = VALIDATOR._m4_validate_v2_bounded_window(
            root, attempt_dir, attempt, round_state, root / "result.json", result, errors, "20240201",
        )
        self.assertEqual(errors, [])
        self.assertIsNotNone(accepted)
        self.assertEqual(len(accepted), 297)

    def test_assembler_accepts_one_160_candidate_query(self):
        fixture = ASSEMBLER_TESTS.SearchV4Fixture([{
            "purpose": "machine_translation_proximity",
            "term": "data aggregation",
            "source": "F1.translation_variants_en",
            "cql": 'ta="data aggregation"',
            "ids": [f"EP{n}A1" for n in range(1, 161)],
            "total": 160,
        }])
        fixture.state["rounds"]["round_001"]["epo_candidate_policy"] = POLICY
        fixture.attempt["epo_candidate_policy"] = POLICY
        raw_path = fixture.raw_paths[0]
        raw = json.loads(raw_path.read_text(encoding="utf-8"))
        raw["request"]["max_results"] = 160
        raw["query_id"] = "provider-query-1"
        raw.pop("query_sha256", None)
        raw.pop("request_sha256", None)
        raw["provider_calls_used"] = 2
        raw["retrieved_through"] = 160
        raw["request"]["start_position"] = 1
        raw_path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
        fixture.state_path.write_text(json.dumps(fixture.state, indent=2) + "\n", encoding="utf-8")

        result = fixture.assemble()
        self.assertEqual(result["epo_candidate_policy"], POLICY)
        self.assertEqual(result["provider_calls_used"], 2)
        self.assertEqual(result["search_queries"]["epo"][0]["cql"], 'ta="data aggregation"')
        self.assertEqual(result["search_queries"]["epo"][0]["returned_results"], 160)
        self.assertFalse(result["search_queries"]["epo"][0]["truncated"])
        draft_errors = VALIDATOR.validate_search_attempt_draft(fixture.root, fixture.preflight_path)
        self.assertEqual(VALIDATOR._hard_validation_errors(draft_errors), [])


if __name__ == "__main__":
    unittest.main()
