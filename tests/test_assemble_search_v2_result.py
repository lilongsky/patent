import copy
import importlib.util
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from tests import test_prepare_agent_dispatch as dispatch_fixture


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "assemble_search_v2_result.py"
SPEC = importlib.util.spec_from_file_location("assemble_search_v2_result_test_subject", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
SUBJECT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SUBJECT)

BATCH_SPEC = importlib.util.spec_from_file_location(
    "prepare_screen_batch_for_v2_test",
    ROOT / "scripts" / "prepare_screen_batch.py",
)
assert BATCH_SPEC is not None and BATCH_SPEC.loader is not None
BATCH = importlib.util.module_from_spec(BATCH_SPEC)
BATCH_SPEC.loader.exec_module(BATCH)

FIXTURE_SPEC = importlib.util.spec_from_file_location(
    "validate_workflow_contract_fixtures_for_v2_test",
    ROOT / "tests" / "test_validate_workflow_contract.py",
)
assert FIXTURE_SPEC is not None and FIXTURE_SPEC.loader is not None
FIXTURES = importlib.util.module_from_spec(FIXTURE_SPEC)
FIXTURE_SPEC.loader.exec_module(FIXTURES)


class SearchV2AssemblyTests(unittest.TestCase):
    task_key = "search:round_001"
    attempt_id = "attempt_001"

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.attempt_dir = self.root / "attempts/search_round_001/attempt_001"
        self.evidence_dir = self.attempt_dir / "evidence"
        self.evidence_dir.mkdir(parents=True)
        (self.root / "attempts/feature/attempt_001").mkdir(parents=True)
        self._write_json(
            self.root / "task_info.json",
            {"prior_art_cutoff_date": "20260920", "claims": [{"claim_number": 1}]},
        )
        self._write_json(
            self.root / "attempts/feature/attempt_001/result.json",
            {
                "retrieval_contract_version": 3,
                "feature_scope": "claim_only",
                "atomic_features": [
                    {"id": "F1", "feature_native_en": "sensor", "translation_variants_en": ["sensor"]},
                    {"id": "F2", "feature_native_en": "controller", "translation_variants_en": ["controller"]},
                    {"id": "F3", "feature_native_en": "rule", "translation_variants_en": ["rule"]},
                ],
            },
        )

        self.raw_specs = [
            ("q_machine", "machine_translation_proximity", "translation", 0, [], 1),
            ("q_native", "native_expression_proximity", "sensor AND controller", 6, ["CN100001A", "CN100002A", "CN100003A", "CN100004A", "CN100005A", "CN100006A"], 1),
            ("q_functional", "functional_chain", "sensor AND rule", 0, [], 1),
        ]
        artifact_files = []
        for query_id, _purpose, cql, total, candidates, provider_calls in self.raw_specs:
            relative = f"attempts/search_round_001/attempt_001/evidence/{query_id}.json"
            path = self.root / relative
            self._write_json(path, self._raw(query_id, cql, total, candidates, provider_calls))
            artifact_files.append(relative)
        # A local argument check can leave a diagnostic artifact without an
        # upstream EPO SearchOutput.  It is registered for auditability but
        # must not become a fabricated fourth provider call.
        local_invalid = "attempts/search_round_001/attempt_001/evidence/local-invalid.json"
        self._write_json(
            self.root / local_invalid,
            {
                "evidence_schema_version": 3,
                "status": "local_invalid",
                "upstream_called": False,
                "request": {"normalized_cql": "never sent upstream"},
                "error": "invalid local arguments",
            },
        )
        artifact_files.append(local_invalid)

        feature_relative = "attempts/feature/attempt_001/result.json"
        attempt = {
            "attempt_id": self.attempt_id,
            "status": "running",
            "attempt_dir": "attempts/search_round_001/attempt_001",
            "output_file": "attempts/search_round_001/attempt_001/result.json",
            "input_files": ["task_info.json", feature_relative],
            "artifact_files": artifact_files,
            "epo_candidate_policy": "screen_batches_320_v1",
            "provider_calls_used": 3,
            "completed_substantive_rounds": 1,
            "failure": {
                "error_code": "EPO_EMPTY_ARGUMENT_EOF",
                "failure_origin": "runtime",
                "preserved_valid_evidence": True,
                "provider_calls_used": 3,
            },
        }
        feature_attempt = {
            "attempt_id": "attempt_001",
            "status": "completed",
            "attempt_dir": "attempts/feature/attempt_001",
            "output_file": feature_relative,
            "input_files": ["task_info.json"],
            "artifact_files": [],
        }
        state = {
            "task_id": "case-test",
            "prior_art_cutoff_date": "20260920",
            "tasks": {
                self.task_key: {
                    "agent": "search",
                    "search_goal": "novelty_search",
                    "round_id": "round_001",
                    "status": "running",
                    "selected_attempt": None,
                    "attempts": [attempt],
                },
                "feature:case": {
                    "agent": "feature",
                    "status": "completed",
                    "selected_attempt": "attempt_001",
                    "attempts": [feature_attempt],
                },
            },
            "rounds": {
                "round_001": {
                    "round_id": "round_001",
                    "search_task_key": self.task_key,
                    "search_goal": "novelty_search",
                    "retrieval_contract_version": 2,
                    "epo_candidate_policy": "screen_batches_320_v1",
                    "provider_calls_used": 3,
                    "completed_substantive_rounds": 1,
                }
            },
            "running_tasks": [
                {
                    "task_key": self.task_key,
                    "agent": "search",
                    "attempt_id": self.attempt_id,
                    "attempt_dir": attempt["attempt_dir"],
                    "output_file": attempt["output_file"],
                    "input_files": attempt["input_files"],
                    "status": "running",
                }
            ],
        }
        self._write_json(self.root / "workflow_state.json", state)
        self.plan_path = self.attempt_dir / "semantic-search.json"
        self._write_json(self.plan_path, self._plan())
        self.output = self.attempt_dir / "result.preflight.json"

    def tearDown(self):
        self.tempdir.cleanup()

    def _write_json(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def _raw(self, query_id, cql, total, candidates, provider_calls, unavailable_positions=None):
        results = [
            {"id": candidate, "title": f"Title {candidate}", "abstract": f"Abstract {candidate}", "rank": index}
            for index, candidate in enumerate(candidates, start=1)
        ]
        request = {
            "original_keywords": cql,
            "normalized_cql": cql,
            "cutoff": "20260920",
            "max_results": 80,
            "start_position": 1,
            "output_path": str((self.evidence_dir / f"{query_id}.json").resolve()),
        }
        output = {
            "evidence_schema_version": 3,
            "provider": "epo",
            "tool": "search_patents",
            "query_id": query_id,
            "request": request,
            "results": results,
            "total_results": total,
            "range": f"1-{len(results)}" if results else "1-0",
            "provider_calls_used": provider_calls,
            "retrieved_through": total,
        }
        if unavailable_positions is not None:
            output["unavailable_positions"] = unavailable_positions
        return output

    def _plan(self):
        def query(purpose, expression_source, basis, groups, cql, covered):
            return {
                "purpose": purpose,
                "expression_source": expression_source,
                "basis_feature_ids": basis,
                "term_groups": groups,
                "mandatory_terms_not_in_feature": [],
                "cql": cql,
                "covered_feature_ids": covered,
            }

        return {
            "task_id": "case-test",
            "round_id": "round_001",
            "search_goal": "novelty_search",
            "feedback_basis": {"source": "selected_feature", "base_docs": []},
            "target_features": ["F1", "F2", "F3"],
            "base_docs": [],
            "search_queries": {
                "epo": [
                    query(
                        "machine_translation_proximity",
                        "translation_variants_en",
                        ["F1"],
                        [{"terms": ["translation"], "source": "F1.translation_variants_en"}],
                        "translation",
                        ["F1"],
                    ),
                    query(
                        "native_expression_proximity",
                        "feature_native_en+synonyms_en",
                        ["F1", "F2"],
                        [
                            {"terms": ["sensor"], "source": "F1.feature_native_en"},
                            {"terms": ["controller"], "source": "F2.feature_native_en"},
                        ],
                        "sensor AND controller",
                        ["F1", "F2"],
                    ),
                    query(
                        "functional_chain",
                        "atomic_features",
                        ["F1", "F3"],
                        [
                            {"terms": ["sensor"], "source": "F1.feature_native_en"},
                            {"terms": ["rule"], "source": "F3.feature_native_en"},
                        ],
                        "sensor AND rule",
                        ["F1", "F3"],
                    ),
                ],
                "non_patent": "disabled",
            },
            "excluded_doc_ids": [],
        }

    def _register_dispatch_inputs(self):
        state_path = self.root / "workflow_state.json"
        state = json.loads(state_path.read_text())
        attempt = state["tasks"][self.task_key]["attempts"][0]
        attempt.update({
            "semantic_handoff_file": str(self.plan_path.relative_to(self.root)),
            "feature_result_file": "attempts/feature/attempt_001/result.json",
            "task_info_file": "task_info.json",
            "known_doc_ids": [],
        })
        task_info = json.loads((self.root / "task_info.json").read_text())
        task_info["publication_number"] = "CN123A"
        self._write_json(self.root / "task_info.json", task_info)
        self._write_json(state_path, state)
        return state

    def _dispatch(self):
        return dispatch_fixture.DISPATCH.prepare_dispatch(
            self.root / "workflow_state.json", workspace_root=self.root,
            task_key=self.task_key, attempt_id=self.attempt_id,
        )

    def test_dispatch_receipt_drives_search_handoff_and_assembler_cli(self):
        self._register_dispatch_inputs()
        state_before = (self.root / "workflow_state.json").read_bytes()
        self.plan_path.unlink()  # The semantic output does not exist at dispatch time.
        receipt = self._dispatch()
        self.assertEqual(receipt["status"], "ready")
        for field, expected in (
            ("semantic_handoff_file", self.plan_path),
            ("feature_result_file", self.root / "attempts/feature/attempt_001/result.json"),
            ("task_info_file", self.root / "task_info.json"),
        ):
            self.assertEqual(receipt[field], str(expected.resolve()))
        self.assertEqual(receipt["publication_number"], "CN123A")
        self.assertEqual(receipt["prior_art_cutoff_date"], "20260920")
        self.assertEqual(receipt["known_doc_ids"], [])
        # Model-owned query semantics stay in the fixture; all dispatch identity
        # and path data come verbatim from the receipt, as the role instructs.
        plan = self._plan()
        for field in ("task_id", "round_id", "search_goal"):
            plan[field] = receipt[field]
        self._write_json(Path(receipt["semantic_handoff_file"]), plan)
        self.assertEqual(SUBJECT.main([
            "--mode", "draft", "--task", receipt["workspace_root"],
            "--task-key", receipt["task_key"], "--attempt-id", receipt["attempt_id"],
            "--plan", receipt["semantic_handoff_file"],
            "--output", str(Path(receipt["attempt_dir_path"]) / "result.preflight.json"),
        ]), 0)
        result = json.loads(self.output.read_text())
        self.assertEqual(result["task_id"], "case-test")
        self.assertEqual(result["round_id"], "round_001")
        self.assertEqual((self.root / "workflow_state.json").read_bytes(), state_before)
        self.assertFalse(Path(receipt["output_file_path"]).exists())

    def test_dispatch_preserves_registered_feedback_and_common_knowledge_input(self):
        state = self._register_dispatch_inputs()
        task = state["tasks"][self.task_key]
        attempt = task["attempts"][0]
        task["search_goal"] = "common_knowledge_evidence"
        state["rounds"]["round_001"]["search_goal"] = task["search_goal"]
        pointers = ["feedback/screen-two.json", "feedback/screen-one.json", "feedback/compare.json", "feedback/judge.json"]
        for pointer in pointers:
            self._write_json(self.root / pointer, {})
        attempt["input_files"].extend(pointers)
        state["running_tasks"][0]["input_files"] = list(attempt["input_files"])
        attempt.update({
            "previous_round_id": "round_000",
            "previous_d_result_files": pointers[:2],
            "previous_a_result_files": [pointers[2]],
            "previous_a_confirmation": {"confirmed": True, "notes": "keep exact feedback"},
            "judge_result_file": pointers[3],
        })
        self._write_json(self.root / "workflow_state.json", state)
        receipt = self._dispatch()
        self.assertEqual(receipt["previous_d_result_files"], [str((self.root / p).resolve()) for p in pointers[:2]])
        self.assertEqual(receipt["previous_a_result_files"], [str((self.root / pointers[2]).resolve())])
        self.assertEqual(receipt["judge_result_file"], str((self.root / pointers[3]).resolve()))
        self.assertEqual(receipt["previous_a_confirmation"], attempt["previous_a_confirmation"])
        # Historical single-Screen feedback is an explicit alias, not a guessed path.
        attempt["previous_d_result_file"] = attempt.pop("previous_d_result_files")[0]
        attempt["previous_a_result_files"] = []
        self._write_json(self.root / "workflow_state.json", state)
        receipt = self._dispatch()
        self.assertEqual(receipt["previous_d_result_files"], [receipt["previous_d_result_file"]])
        self.assertEqual(receipt["previous_a_result_files"], [])
        attempt["judge_result_file"] = None
        self._write_json(self.root / "workflow_state.json", state)
        with self.assertRaises(dispatch_fixture.DISPATCH.DispatchError):
            self._dispatch()

    def test_dispatch_rejects_incomplete_conflicting_or_unregistered_search_inputs(self):
        baseline = self._register_dispatch_inputs()
        bad_values = [
            ("semantic_handoff_file", None),
            ("semantic_handoff_file", "attempts/search_round_001/attempt_002/plan.json"),
            ("semantic_handoff_file", "attempts/search_round_001/attempt_001/result.json"),
            ("semantic_handoff_file", "attempts/search_round_001/attempt_001/result.preflight.json"),
            ("semantic_handoff_file", "../outside.json"),
            ("semantic_handoff_file", str(self.plan_path.resolve())),
            ("feature_result_file", "unregistered-feature.json"),
            ("task_info_file", "unregistered-task.json"),
            ("round_id", "round_999"),
            ("search_goal", "common_knowledge_evidence"),
            ("prior_art_cutoff_date", "20000101"),
            ("previous_d_result_files", ["unregistered-feedback.json"]),
            ("previous_a_result_files", "not-a-list"),
            ("previous_round_id", "round_000"),  # Missing required feedback.
            ("known_doc_ids", None),
        ]
        for field, value in bad_values:
            with self.subTest(field=field, value=value):
                state = copy.deepcopy(baseline)
                attempt = state["tasks"][self.task_key]["attempts"][0]
                if value is None:
                    attempt.pop(field, None)
                else:
                    attempt[field] = value
                self._write_json(self.root / "workflow_state.json", state)
                before = (self.root / "workflow_state.json").read_bytes()
                with self.assertRaises(dispatch_fixture.DISPATCH.DispatchError):
                    self._dispatch()
                self.assertEqual((self.root / "workflow_state.json").read_bytes(), before)

    def _assemble(self):
        return SUBJECT.assemble(self.root, self.task_key, self.attempt_id, self.plan_path, self.output)

    def test_assembles_0_6_0_and_counts_only_registered_provider_calls(self):
        result = self._assemble()

        queries = result["search_queries"]["epo"]
        self.assertEqual([query["total_results"] for query in queries], [0, 6, 0])
        self.assertEqual([query["accepted"] for query in queries], [False, True, False])
        self.assertEqual(result["api_calls"]["epo_search"], 3)
        self.assertEqual(result["provider_calls_used"], 3)
        self.assertEqual(result["epo_results"]["count"], 6)
        self.assertEqual(len(result["epo_results"]["preview"]), 6)
        self.assertTrue(all(len(query["raw_sha256"]) == 64 for query in queries))
        self.assertIn("runtime_failure", result)
        self.assertFalse(self.output.exists(), "assemble() must not install a draft")

    def test_unavailable_positions_make_mixed_v2_result_partial_and_reach_screen_diagnostics(self):
        state_path = self.root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"][self.task_key]["attempts"][0].pop("failure")
        self._write_json(state_path, state)
        raw_path = self.root / "attempts/search_round_001/attempt_001/evidence/q_native.json"
        self._write_json(
            raw_path,
            self._raw(
                "q_native",
                "sensor AND controller",
                8,
                ["CN100001A", "CN100002A", "CN100003A", "CN100004A", "CN100005A", "CN100006A"],
                1,
                unavailable_positions=[2, 4],
            ),
        )

        result = self._assemble()
        native = next(query for query in result["search_queries"]["epo"] if query["query_id"] == "q_native")
        self.assertTrue(native["accepted"])
        self.assertEqual(native["status"], "partial")
        self.assertEqual(native["outcome"], "accepted")
        self.assertEqual(native["unavailable_positions"], [2, 4])
        self.assertEqual(result["status"], "partial")
        self.assertNotIn("runtime_failure", result)
        self.assertEqual(result["epo_results"]["count"], 6)
        self.assertEqual(
            result["query_diagnostics"]["unavailable_positions"],
            [{"query_id": "q_native", "positions": [2, 4]}],
        )

        # Exercise the actual bounded v2 Screen handoff: candidate_input.json
        # must carry the Search diagnostics, while the Screen still partitions
        # only real publication IDs (never unavailable provider slots).
        state_path = self.root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        search_task = state["tasks"][self.task_key]
        search_task["selected_attempt"] = self.attempt_id
        search_task["status"] = "completed"
        search_task["attempts"][0]["status"] = "completed"
        search_result_path = self.attempt_dir / "result.json"
        self._write_json(search_result_path, result)
        search_task["attempts"][0]["result_sha256"] = hashlib.sha256(search_result_path.read_bytes()).hexdigest()

        screen_key = "screen:round_001:1"
        screen_attempt_dir = self.root / "attempts/screen_round_001/attempt_001"
        screen_attempt = {
            "attempt_id": "attempt_001",
            "status": "running",
            "attempt_dir": str(screen_attempt_dir.relative_to(self.root)),
            "output_file": str((screen_attempt_dir / "result.json").relative_to(self.root)),
            "input_files": [],
            "artifact_files": [],
            "epo_candidate_policy": "screen_batches_320_v1",
        }
        state["rounds"]["round_001"]["screen_task_keys"] = [screen_key]
        state["tasks"][screen_key] = {
            "agent": "screen",
            "status": "running",
            "selected_attempt": None,
            "attempts": [screen_attempt],
        }
        self._write_json(state_path, state)
        prepared = BATCH.prepare(self.root, screen_key, "attempt_001")
        screen_attempt["input_files"] = prepared["input_files"]

        screen = FIXTURES.valid_screen_result()
        screen.update({
            "task_key": screen_key,
            "attempt_id": "attempt_001",
            "round_id": "round_001",
            "epo_candidate_policy": "screen_batches_320_v1",
            "coverage_gap_exists": True,
            "coverage_complete": False,
        })
        screen.update(FIXTURES.screen_business([
            "CN100001A", "CN100002A", "CN100003A", "CN100004A", "CN100005A", "CN100006A",
        ]))
        screen["unassessed"] = []
        screen_path = screen_attempt_dir / "result.preflight.json"
        self._write_json(screen_path, screen)
        state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

        screen_errors: list[str] = []
        SUBJECT.VALIDATOR._m4_validate_v2_screen_candidates(
            self.root,
            screen_path,
            state,
            screen_attempt,
            screen,
            screen_errors,
            round_state=state["rounds"]["round_001"],
        )
        self.assertEqual(screen_errors, [])
        candidate_input = json.loads((screen_attempt_dir / "candidate_input.json").read_text(encoding="utf-8"))
        self.assertEqual(
            candidate_input["search_diagnostics"]["unavailable_positions"],
            [{"query_id": "q_native", "positions": [2, 4]}],
        )

    def test_all_unavailable_v2_page_is_typed_gap_not_zero_or_substantive(self):
        state_path = self.root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        attempt = state["tasks"][self.task_key]["attempts"][0]
        attempt.pop("failure")
        attempt["completed_substantive_rounds"] = 0
        state["rounds"]["round_001"]["completed_substantive_rounds"] = 0
        state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        raw_path = self.root / "attempts/search_round_001/attempt_001/evidence/q_native.json"
        self._write_json(
            raw_path,
            self._raw(
                "q_native",
                "sensor AND controller",
                8,
                [],
                1,
                unavailable_positions=list(range(1, 9)),
            ),
        )

        result = self._assemble()
        native = next(query for query in result["search_queries"]["epo"] if query["query_id"] == "q_native")
        self.assertFalse(native["accepted"])
        self.assertEqual(native["outcome"], "unavailable_results")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["epo_results"]["count"], 0)
        self.assertEqual(result["query_diagnostics"]["unavailable_positions"][0]["positions"], list(range(1, 9)))
        attempt["completed_substantive_rounds"] = 1
        self._write_json(state_path, state)
        with self.assertRaisesRegex(SUBJECT.AssemblyError, "completed_substantive_rounds"):
            self._assemble()

    def test_install_is_immutable_and_does_not_clobber(self):
        result = self._assemble()
        SUBJECT._install_draft(self.output, result)
        self.assertEqual(SUBJECT.VALIDATOR.validate_search_attempt_draft(self.root, self.output), [])
        original = self.output.read_bytes()
        with self.assertRaises(SUBJECT.AssemblyError):
            SUBJECT._install_draft(self.output, result)
        self.assertEqual(self.output.read_bytes(), original)

    def test_publisher_accepts_screen_batches_track_advisories(self):
        state_path = self.root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        attempt = state["tasks"][self.task_key]["attempts"][0]
        native_relative = "attempts/search_round_001/attempt_001/evidence/q_native.json"
        attempt["artifact_files"] = [native_relative]
        attempt["provider_calls_used"] = 1
        attempt["failure"] = {
            "error_code": "EPO_EMPTY_ARGUMENT_EOF",
            "failure_origin": "runtime",
            "preserved_valid_evidence": True,
            "provider_calls_used": 1,
        }
        state["rounds"]["round_001"]["provider_calls_used"] = 1
        state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

        plan = json.loads(self.plan_path.read_text(encoding="utf-8"))
        plan["search_queries"]["epo"] = [plan["search_queries"]["epo"][1]]
        self.plan_path.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")

        result = self._assemble()
        self.assertEqual(result["runtime_failure"]["provider_calls_used"], 1)
        SUBJECT._install_draft(self.output, result)
        draft_errors = SUBJECT.VALIDATOR.validate_search_attempt_draft(self.root, self.output)
        self.assertTrue(draft_errors)
        self.assertEqual(SUBJECT.VALIDATOR._hard_validation_errors(draft_errors), [])
        self.assertTrue(all("producer label advisory:" in error for error in draft_errors))

        self.assertEqual(SUBJECT.VALIDATOR.publish_search_attempt_draft(self.root, self.output), [])
        self.assertEqual((self.attempt_dir / "result.json").read_bytes(), self.output.read_bytes())
        published = (self.attempt_dir / "result.json").read_bytes()
        self.assertTrue(SUBJECT.VALIDATOR.publish_search_attempt_draft(self.root, self.output))
        self.assertEqual((self.attempt_dir / "result.json").read_bytes(), published)

    def test_publisher_still_blocks_screen_batches_hard_errors(self):
        result = self._assemble()
        result["search_queries"]["epo"][1]["cql"] = "sensor AND altered"
        SUBJECT._install_draft(self.output, result)

        draft_errors = SUBJECT.VALIDATOR.validate_search_attempt_draft(self.root, self.output)
        self.assertTrue(SUBJECT.VALIDATOR._hard_validation_errors(draft_errors))
        publish_errors = SUBJECT.VALIDATOR.publish_search_attempt_draft(self.root, self.output)
        self.assertTrue(SUBJECT.VALIDATOR._hard_validation_errors(publish_errors))
        self.assertFalse((self.attempt_dir / "result.json").exists())

    def test_unregistered_raw_is_refused(self):
        state_path = self.root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"][self.task_key]["attempts"][0]["artifact_files"].pop()
        state["tasks"][self.task_key]["attempts"][0]["provider_calls_used"] = 2
        state["tasks"][self.task_key]["attempts"][0]["failure"]["provider_calls_used"] = 2
        state["rounds"]["round_001"]["provider_calls_used"] = 2
        state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        with self.assertRaises(SUBJECT.AssemblyError):
            self._assemble()

    def test_semantic_plan_cannot_supply_mechanical_fields(self):
        plan = json.loads(self.plan_path.read_text(encoding="utf-8"))
        plan["search_queries"]["epo"][0]["accepted"] = True
        self.plan_path.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
        with self.assertRaises(SUBJECT.AssemblyError):
            self._assemble()

    def test_input_feature_must_be_the_selected_feature_attempt(self):
        state_path = self.root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["feature:case"]["selected_attempt"] = None
        state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        with self.assertRaises(SUBJECT.AssemblyError):
            self._assemble()

    def test_requires_one_exact_running_attempt(self):
        state_path = self.root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        duplicate = dict(state["tasks"][self.task_key]["attempts"][0])
        duplicate["attempt_id"] = "attempt_002"
        state["tasks"][self.task_key]["attempts"].append(duplicate)
        state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        with self.assertRaises(SUBJECT.AssemblyError):
            self._assemble()

    def test_runtime_binding_must_match_running_marker(self):
        state_path = self.root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"][self.task_key]["attempts"][0].update(
            runtime_task_id="runtime-search-001", runtime_generation=1
        )
        state["running_tasks"][0].update(
            runtime_task_id="runtime-search-other", runtime_generation=1
        )
        state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        with self.assertRaises(SUBJECT.AssemblyError):
            self._assemble()

    def test_requires_selected_claim_only_feature_v3(self):
        feature_path = self.root / "attempts/feature/attempt_001/result.json"
        feature = json.loads(feature_path.read_text(encoding="utf-8"))
        feature["retrieval_contract_version"] = 2
        feature_path.write_text(json.dumps(feature, indent=2) + "\n", encoding="utf-8")
        with self.assertRaises(SUBJECT.AssemblyError):
            self._assemble()

    def test_semantic_source_must_reference_selected_feature(self):
        plan = json.loads(self.plan_path.read_text(encoding="utf-8"))
        plan["search_queries"]["epo"][0]["term_groups"][0]["source"] = "F999.translation_variants_en"
        self.plan_path.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
        with self.assertRaises(SUBJECT.AssemblyError):
            self._assemble()

    def test_all_registered_epo_raws_must_be_bound_by_plan(self):
        extra_relative = "attempts/search_round_001/attempt_001/evidence/q_extra.json"
        self._write_json(
            self.root / extra_relative,
            self._raw("q_extra", "extra", 0, [], 1),
        )
        state_path = self.root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"][self.task_key]["attempts"][0]["artifact_files"].append(extra_relative)
        state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        with self.assertRaises(SUBJECT.AssemblyError):
            self._assemble()

    def test_publish_checks_cli_identity_and_preserves_publisher(self):
        result = self._assemble()
        SUBJECT._install_draft(self.output, result)
        with self.assertRaises(SUBJECT.AssemblyError):
            SUBJECT.publish(self.root, self.output, self.task_key, "wrong_attempt")
        self.assertFalse((self.attempt_dir / "result.json").exists())

        SUBJECT.publish(self.root, self.output, self.task_key, self.attempt_id)
        self.assertEqual(
            (self.attempt_dir / "result.json").read_bytes(),
            self.output.read_bytes(),
        )

    def test_screen_batches_continuation_binds_two_windows_and_deduplicates_union(self):
        state_path = self.root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        attempt = state["tasks"][self.task_key]["attempts"][0]
        first_relative = "attempts/search_round_001/attempt_001/evidence/q_native.json"
        second_relative = "attempts/search_round_001/attempt_001/evidence/q_native:161.json"
        first_path = self.root / first_relative
        second_path = self.root / second_relative

        first = self._raw(
            "q_native",
            "sensor AND controller",
            320,
            [f"EP{index}A1" for index in range(1, 161)],
            2,
        )
        first["request"].update({"max_results": 160, "start_position": 1})
        first["retrieved_through"] = 160
        self._write_json(first_path, first)
        second = self._raw(
            "q_native:161",
            "sensor AND controller",
            320,
            [f"EP{index}A1" for index in range(161, 321)],
            2,
        )
        second["request"].update({"max_results": 160, "start_position": 161})
        second["retrieved_through"] = 320
        self._write_json(second_path, second)

        attempt["artifact_files"] = [first_relative, second_relative]
        attempt["provider_calls_used"] = 4
        attempt.pop("failure")
        state["rounds"]["round_001"]["provider_calls_used"] = 4
        state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

        plan = json.loads(self.plan_path.read_text(encoding="utf-8"))
        native = plan["search_queries"]["epo"][1]
        continuation = json.loads(json.dumps(native))
        continuation["start_position"] = 161
        plan["search_queries"]["epo"] = [native, continuation]
        self.plan_path.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")

        result = self._assemble()
        queries = result["search_queries"]["epo"]
        self.assertEqual([query["query_id"] for query in queries], ["q_native", "q_native:161"])
        self.assertEqual([query["provider_calls_used"] for query in queries], [2, 2])
        self.assertEqual([query["retrieved_through"] for query in queries], [160, 320])
        self.assertEqual(result["api_calls"]["epo_search"], 4)
        self.assertEqual(result["provider_calls_used"], 4)
        self.assertEqual(result["epo_results"]["count"], 320)
        self.assertEqual(result["query_diagnostics"]["truncated_query_ids"], [])

        # A provider continuation can repeat a publication at a window
        # boundary.  Keep the raw windows immutable and prove that the
        # assembled candidate union remains stable and within the 320 budget.
        deduplicated_second = self._raw(
            "q_native:161",
            "sensor AND controller",
            320,
            ["EP160A1"] + [f"EP{index}A1" for index in range(161, 320)],
            2,
        )
        deduplicated_second["request"].update({"max_results": 160, "start_position": 161})
        deduplicated_second["retrieved_through"] = 320
        self._write_json(second_path, deduplicated_second)
        deduplicated_result = self._assemble()
        self.assertEqual(deduplicated_result["epo_results"]["count"], 319)
        self.assertLessEqual(deduplicated_result["epo_results"]["count"], 320)


if __name__ == "__main__":
    unittest.main()
