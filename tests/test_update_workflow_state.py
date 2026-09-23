import importlib.util
import hashlib
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "update_workflow_state.py"
SPEC = importlib.util.spec_from_file_location("update_workflow_state", SCRIPT)
UPDATER = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(UPDATER)


class WorkflowStateUpdateTest(unittest.TestCase):
    @staticmethod
    def runtime_state(status="running", *, bound=False):
        attempt = {
            "attempt_id": "attempt_001",
            "status": status,
            "attempt_dir": "attempts/compare_D1/attempt_001",
            "output_file": "attempts/compare_D1/attempt_001/result.json",
            "input_files": ["attempts/fetch_D1/attempt_001/result.json"],
            "artifact_files": [],
        }
        marker = {
            "task_key": "compare_D1",
            "agent": "compare",
            "attempt_id": "attempt_001",
            "attempt_dir": attempt["attempt_dir"],
            "output_file": attempt["output_file"],
            "input_files": attempt["input_files"],
            "status": "running",
        }
        if bound:
            attempt.update({"runtime_task_id": "ses_runtime_1", "runtime_generation": 1})
            marker.update({"runtime_task_id": "ses_runtime_1", "runtime_generation": 1})
        return {
            "revision": 1,
            "tasks": {"compare_D1": {
                "agent": "compare",
                "status": status,
                "selected_attempt": None,
                "attempts": [attempt],
            }},
            "running_tasks": [marker] if status == "running" else [],
        }

    @staticmethod
    def fetch_history_failure_state():
        """Build the narrow existing-output case emitted by a failed Web History call."""
        state = WorkflowStateUpdateTest.runtime_state(bound=True)
        task = state["tasks"].pop("compare_D1")
        task_key = "fetch_NPL_web_q1"
        task["agent"] = "fetch"
        state["tasks"][task_key] = task
        attempt = task["attempts"][0]
        marker = state["running_tasks"][0]
        attempt_dir = f"attempts/{task_key}/attempt_001"
        output_file = f"{attempt_dir}/result.json"
        attempt.update({"attempt_dir": attempt_dir, "output_file": output_file})
        marker.update({"task_key": task_key, "agent": "fetch", "attempt_dir": attempt_dir, "output_file": output_file})
        payload = {
            "task_key": task_key,
            "task_id": "fetch_task_001",
            "attempt_id": "attempt_001",
            "status": "failed",
            "error_code": "web_history_service_failure",
            "error": "mcp__web_history__check_web_history failed before receipt creation",
            "method": "archive_snapshot",
            "mode": "external_document",
            "source_type": "web_search",
            "source_path": "redacted/source.json",
            "file_path": None,
            "char_count": None,
            "archive_evidence": None,
            "web_history_contract_version": None,
        }
        return state, task_key, payload

    def web_fetch_failure_state(self, status="failed", *, invalid=False):
        """Build a state-bound external_document Web Fetch terminal result."""
        fixture_path = Path(__file__).with_name("test_web_fallback_acceptance.py")
        fixture_spec = importlib.util.spec_from_file_location(
            "web_fallback_fixture_for_update_state", fixture_path
        )
        assert fixture_spec and fixture_spec.loader
        fixture_module = importlib.util.module_from_spec(fixture_spec)
        fixture_spec.loader.exec_module(fixture_module)
        fixture = fixture_module.WebFallbackAcceptanceTest("runTest")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        root, state, web_result, web_result_path, _receipt_bytes = fixture._core_web_workspace()
        result, result_path, _compare, _compare_path = fixture._add_web_bound_compare_chain(
            root, state, web_result, web_result_path
        )
        task_key = result["task_key"]
        task = state["tasks"][task_key]
        attempt = task["attempts"][0]
        identity_fields = (
            "task_id", "external_doc_id", "doc_id", "mode", "source_type", "source_path",
        )
        for field in identity_fields:
            task[field] = result[field]
            attempt[field] = result[field]
        task["round_id"] = result["web_search_binding"]["round_id"]
        attempt["round_id"] = task["round_id"]
        task.update(status="running", selected_attempt=None)
        attempt.update(status="running", runtime_task_id="ses_web_fetch_1", runtime_generation=1)
        trace_file = root / attempt["attempt_dir"] / "failure-trace.json"
        trace_file.write_text(json.dumps({"status": status}), encoding="utf-8")
        trace_rel = str(trace_file.relative_to(root))
        attempt["artifact_files"] = [trace_rel]

        result.update(
            status=status,
            file_path=None,
            char_count=0,
            error_code="source_unavailable" if status == "failed" else "FETCH_PROVENANCE_VALIDATION_FAILED",
            error="The exact source did not produce a complete readable document.",
        )
        result["attempts"][0].update(
            status=status,
            complete=False,
            error_code=result["error_code"],
            error=result["error"],
        )
        if invalid:
            result["web_search_binding"]["result_sha256"] = "0" * 64
        result_path.write_text(json.dumps(result, ensure_ascii=False) + "\n", encoding="utf-8")
        attempt["result_sha256"] = hashlib.sha256(result_path.read_bytes()).hexdigest()
        marker = {
            "task_key": task_key,
            "agent": "fetch",
            "attempt_id": "attempt_001",
            "attempt_dir": attempt["attempt_dir"],
            "output_file": attempt["output_file"],
            "input_files": attempt["input_files"],
            "status": "running",
            "runtime_task_id": "ses_web_fetch_1",
            "runtime_generation": 1,
        }
        state["revision"] = 1
        state["running_tasks"] = [marker]
        state_path = root / "workflow_state.json"
        state_path.write_text(json.dumps(state, ensure_ascii=False) + "\n", encoding="utf-8")
        return state_path, task_key, result_path, result_path.read_bytes()

    @staticmethod
    def write_web_search_service_failure_fixture(root: Path):
        """Write one strict contract-6 service-failure result on a running task."""
        task_key = "web_search:novelty_search"
        attempt_dir = "attempts/web_search/attempt_001"
        output_file = f"{attempt_dir}/result.json"
        receipt_file = f"{attempt_dir}/evidence/q1.json"
        query = "F1 public technical relation"
        receipt = {
            "schema_version": 1,
            "evidence_schema_version": 1,
            "provider": "minimax",
            "tool": "mcp__minimax__web_search",
            "recorded_at": "2026-09-21T00:00:00Z",
            "query": query,
            "query_sha256": hashlib.sha256(query.encode()).hexdigest(),
            "provider_status": "error",
            "outcome": "service_failure",
            "organic": [],
            "provider_raw": {"malformed": True},
            "error": "MiniMax response organic field must be an array",
        }
        receipt_bytes = (json.dumps(receipt, sort_keys=True) + "\n").encode()
        result = {
            "retrieval_contract_version": 1,
            "task_key": task_key,
            "attempt_id": "attempt_001",
            "round_id": "web_round_001",
            "source": "web",
            "search_goal": "novelty_search",
            "gap_route_id": None,
            "retrieval_target_feature_ids": ["F1"],
            "prior_art_cutoff_date": "20240201",
            "provider": "minimax",
            "tool": "mcp__minimax__web_search",
            "provider_status": "error",
            "status": "failed",
            "outcome": "service_failure",
            "queries": [{
                "query_id": "q1",
                "query": query,
                "status": "failed",
                "outcome": "service_failure",
                "receipt_file": receipt_file,
                "receipt_sha256": hashlib.sha256(receipt_bytes).hexdigest(),
                "candidates": [],
            }],
        }
        result_bytes = (json.dumps(result, sort_keys=True) + "\n").encode()
        attempt = {
            "attempt_id": "attempt_001",
            "status": "running",
            "attempt_dir": attempt_dir,
            "output_file": output_file,
            "input_files": [],
            "artifact_files": [receipt_file],
            "runtime_task_id": "ses_web_1",
            "runtime_generation": 1,
        }
        state = {
            "revision": 1,
            "contract_version": 6,
            "prior_art_cutoff_date": "20240201",
            "coverage_gap_exists": True,
            "search_work_pending": False,
            "search_loops": {"novelty_search": {"status": "completed"}},
            "paper_search_loops": {"novelty_search": {"status": "completed"}},
            "web_search_loops": {
                "novelty_search": {
                    "status": "running",
                    "round_id": "web_round_001",
                },
            },
            "web_search_rounds": {
                "web_round_001": {
                    "source": "web",
                    "search_goal": "novelty_search",
                    "retrieval_contract_version": 1,
                    "web_search_task_key": task_key,
                    "gap_route_id": None,
                    "target_feature_ids": ["F1"],
                    "result_file": output_file,
                    "status": "running",
                },
            },
            "gap_source_routes": {},
            "tasks": {
                "feature:round_001": {
                    "agent": "feature",
                    "status": "completed",
                    "selected_attempt": "attempt_001",
                    "attempts": [{
                        "attempt_id": "attempt_001",
                        "status": "completed",
                        "attempt_dir": "attempts/feature/attempt_001",
                        "output_file": "attempts/feature/attempt_001/result.json",
                        "artifact_files": [],
                    }],
                },
                task_key: {
                    "agent": "search",
                    "search_source": "web",
                    "status": "running",
                    "selected_attempt": None,
                    "attempts": [attempt],
                },
            },
            "running_tasks": [{
                "task_key": task_key,
                "agent": "search",
                "attempt_id": "attempt_001",
                "attempt_dir": attempt_dir,
                "output_file": output_file,
                "input_files": [],
                "status": "running",
                "runtime_task_id": "ses_web_1",
                "runtime_generation": 1,
            }],
        }
        (root / receipt_file).parent.mkdir(parents=True, exist_ok=True)
        (root / receipt_file).write_bytes(receipt_bytes)
        (root / output_file).write_bytes(result_bytes)
        (root / "task_info.json").write_text(
            json.dumps({"prior_art_cutoff_date": "20240201"}), encoding="utf-8"
        )
        feature_path = root / "attempts/feature/attempt_001/result.json"
        feature_path.parent.mkdir(parents=True, exist_ok=True)
        feature_path.write_text(json.dumps({
            "retrieval_contract_version": 3,
            "feature_scope": "claim_only",
            "atomic_features": [{"id": "F1"}],
        }), encoding="utf-8")
        return state, task_key, result, output_file, result_bytes

    @staticmethod
    def gap_route_state(*, contract_version=5, pending=False, routes=None):
        return {
            "revision": 1,
            "contract_version": contract_version,
            "prior_art_cutoff_date": "20240201",
            "search_source_priority": {
                "status": "resolved",
                "preferred": "patent",
                "fallback": "paper",
                "basis": "feature_recommendation",
            },
            "search_gap_exists": True,
            "search_gap_source_files": ["gap-source.json"],
            "search_work_pending": pending,
            "gap_source_routes": (
                {} if routes is None else routes
            ),
            "checkpoint": "before",
        }

    @staticmethod
    def gap_route(*, contract_version=5):
        route = {
            "status": "running",
            "target_feature_ids": ["F1"],
            "source_files": ["gap-source.json"],
            "preferred": "patent",
            "fallback": "paper",
            "confidence": "high",
            "reason_codes": ["device_structure_or_relationship"],
            "source_progress": {"patent": "completed", "paper": "not_started"},
            "completion_reason": None,
        }
        if contract_version >= 6:
            route["remaining_feature_ids"] = ["F1"]
            route["source_progress"]["web"] = "not_started"
        return {"gap_route_001": route}

    def test_contract5_pending_without_route_is_rejected_before_publish(self):
        cases = {
            "new_pending_with_empty_routes": (
                self.gap_route_state(),
                [
                    {"op": "replace", "path": "/search_work_pending", "value": True},
                ],
            ),
            "existing_invalid_pending_state": (
                self.gap_route_state(pending=True),
                [
                    {"op": "replace", "path": "/checkpoint", "value": "after"},
                ],
            ),
            "missing_routes": (
                self.gap_route_state(),
                [
                    {"op": "remove", "path": "/gap_source_routes"},
                    {"op": "replace", "path": "/search_work_pending", "value": True},
                ],
            ),
            "wrong_route_type": (
                self.gap_route_state(),
                [
                    {"op": "replace", "path": "/gap_source_routes", "value": []},
                    {"op": "replace", "path": "/search_work_pending", "value": True},
                ],
            ),
            "contract6_clears_existing_route": (
                self.gap_route_state(
                    contract_version=6,
                    pending=True,
                    routes=self.gap_route(contract_version=6),
                ),
                [
                    {"op": "replace", "path": "/gap_source_routes", "value": {}},
                ],
            ),
        }
        for label, (state, operations) in cases.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                state_path = Path(directory) / "workflow_state.json"
                state_path.write_text(json.dumps(state), encoding="utf-8")
                before = state_path.read_bytes()

                with self.assertRaisesRegex(ValueError, r"^GAP_SOURCE_ROUTE_REQUIRED:"):
                    UPDATER.update_state(state_path, 1, operations)

                self.assertEqual(state_path.read_bytes(), before)

    def test_contract5_route_registration_and_pending_flag_commit_as_one_projection(self):
        state = self.gap_route_state()
        operations = [
            {"op": "replace", "path": "/search_work_pending", "value": True},
            {"op": "replace", "path": "/gap_source_routes", "value": self.gap_route()},
        ]
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text(json.dumps(state), encoding="utf-8")

            self.assertEqual(UPDATER.update_state(state_path, 1, operations), 2)
            updated = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertTrue(updated["search_work_pending"])
            self.assertEqual(updated["gap_source_routes"], self.gap_route())

    def test_contract5_invalid_pending_checkpoint_can_be_repaired_atomically(self):
        state = self.gap_route_state(pending=True)
        operations = [
            {"op": "replace", "path": "/gap_source_routes", "value": self.gap_route()},
        ]
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text(json.dumps(state), encoding="utf-8")

            self.assertEqual(UPDATER.update_state(state_path, 1, operations), 2)
            updated = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertTrue(updated["search_work_pending"])
            self.assertEqual(updated["gap_source_routes"], self.gap_route())

    def test_legacy_contract_or_non_pending_state_remains_compatible(self):
        cases = {
            "legacy_contract": self.gap_route_state(contract_version=4, pending=True),
            "new_contract_not_pending": self.gap_route_state(contract_version=5, pending=False),
        }
        for label, state in cases.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                state_path = Path(directory) / "workflow_state.json"
                state_path.write_text(json.dumps(state), encoding="utf-8")

                self.assertEqual(
                    UPDATER.update_state(
                        state_path,
                        1,
                        [{"op": "replace", "path": "/checkpoint", "value": "after"}],
                    ),
                    2,
                )
                updated = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(updated["checkpoint"], "after")

    def test_runtime_binding_is_persisted_on_attempt_and_running_marker(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text(json.dumps(self.runtime_state()), encoding="utf-8")

            revision = UPDATER.bind_runtime_task(
                state_path, 1, "compare_D1", "attempt_001", "ses_runtime_1"
            )

            updated = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(revision, 2)
            attempt = updated["tasks"]["compare_D1"]["attempts"][0]
            marker = updated["running_tasks"][0]
            self.assertEqual(
                (attempt["runtime_task_id"], attempt["runtime_generation"]),
                ("ses_runtime_1", 1),
            )
            self.assertEqual(
                (marker["runtime_task_id"], marker["runtime_generation"]),
                ("ses_runtime_1", 1),
            )
            before_retry = state_path.read_bytes()
            self.assertEqual(
                UPDATER.bind_runtime_task(
                    state_path, 2, "compare_D1", "attempt_001", "ses_runtime_1"
                ),
                2,
            )
            self.assertEqual(state_path.read_bytes(), before_retry)

    def test_interrupted_attempt_can_resume_with_the_same_runtime_tuple(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = self.runtime_state(status="interrupted", bound=True)
            attempt = state["tasks"]["compare_D1"]["attempts"][0]
            attempt_dir = root / attempt["attempt_dir"]
            attempt_dir.mkdir(parents=True)
            (attempt_dir / "result.preflight.json").write_text(
                json.dumps({"task_key": "compare_D1", "attempt_id": "attempt_001"}),
                encoding="utf-8",
            )
            (attempt_dir / "result.preflight.state.json").write_text(
                json.dumps({
                    "schema": "codex-agent-result-preflight-state",
                    "version": 1,
                    "task_key": "compare_D1",
                    "attempt_id": "attempt_001",
                    "terminal": None,
                    "seen_hashes": [],
                    "repair_count": 0,
                    "init_snapshot": {
                        "runtime_binding": {
                            "runtime_task_id": "ses_runtime_1",
                            "runtime_generation": 1,
                        },
                    },
                }),
                encoding="utf-8",
            )
            state_path = root / "workflow_state.json"
            state_path.write_text(json.dumps(state), encoding="utf-8")

            revision = UPDATER.resume_interrupted_attempt(
                state_path, 1, "compare_D1", "attempt_001", "ses_runtime_1", 1
            )

            self.assertEqual(revision, 2)
            updated = json.loads(state_path.read_text(encoding="utf-8"))
            task = updated["tasks"]["compare_D1"]
            self.assertEqual(task["status"], "running")
            self.assertEqual(task["attempts"][0]["status"], "running")
            self.assertEqual(
                (task["attempts"][0]["runtime_task_id"], task["attempts"][0]["runtime_generation"]),
                ("ses_runtime_1", 1),
            )
            self.assertEqual(len(updated["running_tasks"]), 1)
            self.assertEqual(
                (updated["running_tasks"][0]["runtime_task_id"], updated["running_tasks"][0]["runtime_generation"]),
                ("ses_runtime_1", 1),
            )

    def test_interrupted_resume_restores_old_reply_marker_and_preserves_repair_progress(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = self.runtime_state(status="interrupted", bound=True)
            task = state["tasks"].pop("compare_D1")
            task["agent"] = "feature"
            attempt = task["attempts"][0]
            attempt.update({
                "attempt_dir": "attempts/reply_feature_oa_03/attempt_001",
                "output_file": "attempts/reply_feature_oa_03/attempt_001/result.json",
                "input_files": ["task_info.json"],
            })
            state["tasks"]["reply-feature:oa_03"] = task
            task["attempts"][0]["status"] = "interrupted"
            marker = {
                "task_key": "reply-feature:oa_03",
                "agent": "feature",
                "attempt_id": "attempt_001",
                "attempt_dir": attempt["attempt_dir"],
                "output_file": attempt["output_file"],
                "input_files": list(attempt["input_files"]),
                "status": "running",
                "runtime_task_id": "ses_runtime_1",
                "runtime_generation": 1,
                "dispatch_nonce": "reply-feature-resume-17",
            }
            tracking = {
                "schema": "codex-agent-result-preflight-state",
                "version": 1,
                "task_key": "reply-feature:oa_03",
                "attempt_id": "attempt_001",
                "terminal": None,
                "seen_hashes": ["a" * 64, "b" * 64],
                "repair_count": 1,
                "init_snapshot": {
                    "runtime_binding": {
                        "runtime_task_id": "ses_runtime_1",
                        "runtime_generation": 1,
                    },
                    "running_marker": marker,
                },
            }
            attempt_dir = root / attempt["attempt_dir"]
            attempt_dir.mkdir(parents=True)
            draft = attempt_dir / "result.preflight.json"
            tracking_path = attempt_dir / "result.preflight.state.json"
            draft.write_bytes(b'{"partial": true}\n')
            tracking_path.write_text(json.dumps(tracking), encoding="utf-8")
            state_path = root / "workflow_state.json"
            state_path.write_text(json.dumps(state), encoding="utf-8")
            before_draft = draft.read_bytes()
            before_tracking = tracking_path.read_bytes()

            revision = UPDATER.resume_interrupted_attempt(
                state_path, 1, "reply-feature:oa_03", "attempt_001", "ses_runtime_1", 1
            )

            self.assertEqual(revision, 2)
            updated = json.loads(state_path.read_text(encoding="utf-8"))
            resumed_task = updated["tasks"]["reply-feature:oa_03"]
            self.assertEqual(resumed_task["status"], "running")
            self.assertEqual(resumed_task["attempts"][0]["status"], "running")
            self.assertNotIn(UPDATER.RECOVERY_MARKER_FIELD, resumed_task["attempts"][0])
            self.assertEqual(updated["running_tasks"], [marker])
            self.assertEqual(draft.read_bytes(), before_draft)
            self.assertEqual(tracking_path.read_bytes(), before_tracking)
            self.assertEqual(
                json.loads(tracking_path.read_text(encoding="utf-8"))["repair_count"], 1
            )

    def test_interrupted_resume_allows_fetch_without_preflight_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = self.runtime_state(status="interrupted", bound=True)
            task = state["tasks"].pop("compare_D1")
            task["agent"] = "fetch"
            attempt = task["attempts"][0]
            attempt.update({
                "attempt_dir": "attempts/fetch_D1/attempt_001",
                "output_file": "attempts/fetch_D1/attempt_001/result.json",
                "input_files": ["task_info.json"],
            })
            state["tasks"]["fetch_D1"] = task
            attempt["status"] = "interrupted"
            (root / attempt["attempt_dir"]).mkdir(parents=True)
            state_path = root / "workflow_state.json"
            state_path.write_text(json.dumps(state), encoding="utf-8")

            revision = UPDATER.resume_interrupted_attempt(
                state_path, 1, "fetch_D1", "attempt_001", "ses_runtime_1", 1
            )

            self.assertEqual(revision, 2)
            updated = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(updated["tasks"]["fetch_D1"]["status"], "running")
            self.assertEqual(len(updated["running_tasks"]), 1)
            self.assertEqual(updated["running_tasks"][0]["task_key"], "fetch_D1")

    def test_interrupted_resume_accepts_existing_output_without_registered_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = self.runtime_state(status="interrupted", bound=True)
            attempt = state["tasks"]["compare_D1"]["attempts"][0]
            attempt_dir = root / attempt["attempt_dir"]
            attempt_dir.mkdir(parents=True)
            output = attempt_dir / "result.json"
            output_bytes = b'{"task_key": "compare_D1", "attempt_id": "attempt_001"}\n'
            output.write_bytes(output_bytes)
            attempt.pop("result_sha256", None)
            state_path = root / "workflow_state.json"
            state_path.write_text(json.dumps(state), encoding="utf-8")

            revision = UPDATER.resume_interrupted_attempt(
                state_path, 1, "compare_D1", "attempt_001", "ses_runtime_1", 1
            )

            self.assertEqual(revision, 2)
            updated = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(updated["tasks"]["compare_D1"]["selected_attempt"], None)
            self.assertEqual(updated["tasks"]["compare_D1"]["status"], "running")
            self.assertEqual(output.read_bytes(), output_bytes)

    def test_runtime_binding_rejects_a_second_session_or_generation(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text(json.dumps(self.runtime_state(bound=True)), encoding="utf-8")
            before = state_path.read_bytes()

            for runtime_task_id, generation in (("ses_runtime_2", 1), ("ses_runtime_1", 2)):
                with self.subTest(runtime_task_id=runtime_task_id, generation=generation):
                    with self.assertRaisesRegex(ValueError, "another runtime execution"):
                        UPDATER.bind_runtime_task(
                            state_path, 1, "compare_D1", "attempt_001", runtime_task_id, generation
                        )
                    self.assertEqual(state_path.read_bytes(), before)

    def test_bind_runtime_cli_defaults_local_generation_to_one(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text(json.dumps(self.runtime_state()), encoding="utf-8")
            argv = [
                "update_workflow_state.py",
                "--state", str(state_path),
                "--expected-revision", "1",
                "--bind-runtime",
                "--task-key", "compare_D1",
                "--attempt-id", "attempt_001",
                "--runtime-task-id", "ses_runtime_1",
            ]
            with (
                mock.patch.object(UPDATER, "state_path", side_effect=Path),
                mock.patch.object(UPDATER.sys, "argv", argv),
                mock.patch("builtins.print"),
            ):
                self.assertEqual(UPDATER.main(), 0)
            updated = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(
                updated["tasks"]["compare_D1"]["attempts"][0]["runtime_generation"],
                1,
            )

    def test_runtime_task_id_cannot_be_reused_for_a_second_attempt(self):
        def resumed_state(previous_status):
            state = self.runtime_state(status=previous_status, bound=True)
            attempt = {
                "attempt_id": "attempt_001",
                "status": "running",
                "attempt_dir": "attempts/compare_D2/attempt_001",
                "output_file": "attempts/compare_D2/attempt_001/result.json",
                "input_files": ["attempts/fetch_D2/attempt_001/result.json"],
                "artifact_files": [],
            }
            state["tasks"]["compare_D2"] = {
                "agent": "compare",
                "status": "running",
                "selected_attempt": None,
                "attempts": [attempt],
            }
            state["running_tasks"].append({
                "task_key": "compare_D2",
                "agent": "compare",
                "attempt_id": "attempt_001",
                "attempt_dir": attempt["attempt_dir"],
                "output_file": attempt["output_file"],
                "input_files": attempt["input_files"],
                "status": "running",
            })
            return state

        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            for previous_status in ("completed", "running"):
                with self.subTest(previous_status=previous_status):
                    state_path.write_text(
                        json.dumps(resumed_state(previous_status)), encoding="utf-8"
                    )
                    before = state_path.read_bytes()
                    with self.assertRaisesRegex(ValueError, "already bound to another attempt"):
                        UPDATER.bind_runtime_task(
                            state_path, 1, "compare_D2", "attempt_001", "ses_runtime_1"
                        )
                    self.assertEqual(state_path.read_bytes(), before)

    def test_new_runtime_binding_rejects_generation_greater_than_one(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text(json.dumps(self.runtime_state()), encoding="utf-8")
            before = state_path.read_bytes()

            with self.assertRaisesRegex(ValueError, "new runtime binding must use runtime_generation 1"):
                UPDATER.bind_runtime_task(
                    state_path, 1, "compare_D1", "attempt_001", "ses_runtime_2", 2
                )

            self.assertEqual(state_path.read_bytes(), before)

    def test_generic_patch_cannot_bypass_fresh_runtime_binding_rules(self):
        second_attempt = {
            "attempt_id": "attempt_001",
            "status": "running",
            "attempt_dir": "attempts/compare_D2/attempt_001",
            "output_file": "attempts/compare_D2/attempt_001/result.json",
            "input_files": ["attempts/fetch_D2/attempt_001/result.json"],
            "artifact_files": [],
        }
        second_marker = {
            "task_key": "compare_D2",
            "agent": "compare",
            "attempt_id": "attempt_001",
            "attempt_dir": second_attempt["attempt_dir"],
            "output_file": second_attempt["output_file"],
            "input_files": second_attempt["input_files"],
            "status": "running",
        }
        state = self.runtime_state(bound=True)
        state["tasks"]["compare_D2"] = {
            "agent": "compare",
            "status": "running",
            "selected_attempt": None,
            "attempts": [second_attempt],
        }
        state["running_tasks"].append(second_marker)

        for label, runtime_task_id, runtime_generation in (
            (
                "used runtime ID",
                "ses_runtime_1",
                1,
            ),
            (
                "generation greater than one",
                "ses_runtime_2",
                2,
            ),
        ):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                state_path = Path(directory) / "workflow_state.json"
                state_path.write_text(json.dumps(state), encoding="utf-8")
                operations = [
                    {
                        "op": "add",
                        "path": "/tasks/compare_D2/attempts/0/runtime_task_id",
                        "value": runtime_task_id,
                    },
                    {
                        "op": "add",
                        "path": "/tasks/compare_D2/attempts/0/runtime_generation",
                        "value": runtime_generation,
                    },
                    {
                        "op": "add",
                        "path": "/running_tasks/1/runtime_task_id",
                        "value": runtime_task_id,
                    },
                    {
                        "op": "add",
                        "path": "/running_tasks/1/runtime_generation",
                        "value": runtime_generation,
                    },
                ]
                before = state_path.read_bytes()
                with self.assertRaises(ValueError):
                    UPDATER.update_state(state_path, 1, operations)
                self.assertEqual(state_path.read_bytes(), before)

    def test_unrelated_update_accepts_historical_reused_runtime_generations(self):
        state = self.runtime_state(status="completed", bound=True)
        state["tasks"]["compare_D1"]["attempts"].append({
            "attempt_id": "attempt_002",
            "status": "completed",
            "attempt_dir": "attempts/compare_D1/attempt_002",
            "output_file": "attempts/compare_D1/attempt_002/result.json",
            "input_files": ["attempts/fetch_D1/attempt_002/result.json"],
            "artifact_files": [],
            "runtime_task_id": "ses_runtime_1",
            "runtime_generation": 2,
        })
        state["checkpoint"] = "before"

        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text(json.dumps(state), encoding="utf-8")

            revision = UPDATER.update_state(
                state_path,
                1,
                [{"op": "replace", "path": "/checkpoint", "value": "after"}],
            )

            updated = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(revision, 2)
            self.assertEqual(updated["checkpoint"], "after")
            attempts = updated["tasks"]["compare_D1"]["attempts"]
            self.assertEqual(
                [(attempt["runtime_task_id"], attempt["runtime_generation"]) for attempt in attempts],
                [("ses_runtime_1", 1), ("ses_runtime_1", 2)],
            )

    def test_terminal_attempt_cannot_be_relaunched_with_its_runtime(self):
        state = self.runtime_state(status="completed", bound=True)
        marker = {
            "task_key": "compare_D1",
            "agent": "compare",
            "attempt_id": "attempt_001",
            "attempt_dir": "attempts/compare_D1/attempt_001",
            "output_file": "attempts/compare_D1/attempt_001/result.json",
            "input_files": ["attempts/fetch_D1/attempt_001/result.json"],
            "status": "running",
            "runtime_task_id": "ses_runtime_1",
            "runtime_generation": 1,
        }
        operations = [
            {"op": "replace", "path": "/tasks/compare_D1/status", "value": "running"},
            {"op": "replace", "path": "/tasks/compare_D1/attempts/0/status", "value": "running"},
            {"op": "add", "path": "/running_tasks/-", "value": marker},
        ]
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text(json.dumps(state), encoding="utf-8")
            before = state_path.read_bytes()

            with self.assertRaisesRegex(ValueError, "cannot be relaunched"):
                UPDATER.update_state(state_path, 1, operations)

            self.assertEqual(state_path.read_bytes(), before)
            with self.assertRaisesRegex(ValueError, "runtime binding is immutable"):
                UPDATER.update_state(state_path, 1, [
                    {"op": "remove", "path": "/tasks/compare_D1/attempts/0/runtime_task_id"},
                    {"op": "remove", "path": "/tasks/compare_D1/attempts/0/runtime_generation"},
                ])
            self.assertEqual(state_path.read_bytes(), before)

    def test_legacy_unbound_running_attempt_remains_compatible(self):
        state = self.runtime_state()
        state["checkpoint"] = "before-runtime-binding"
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text(json.dumps(state), encoding="utf-8")

            revision = UPDATER.update_state(
                state_path,
                1,
                [{"op": "replace", "path": "/checkpoint", "value": "still-compatible"}],
            )

            updated = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(revision, 2)
            self.assertEqual(updated["checkpoint"], "still-compatible")
            self.assertNotIn("runtime_task_id", updated["running_tasks"][0])

    def test_generic_patch_cannot_terminalize_a_modern_running_attempt(self):
        operations = [
            {"op": "replace", "path": "/tasks/compare_D1/status", "value": "interrupted"},
            {
                "op": "replace",
                "path": "/tasks/compare_D1/attempts/0/status",
                "value": "interrupted",
            },
            {"op": "remove", "path": "/running_tasks/0"},
        ]
        for bound in (False, True):
            with self.subTest(bound=bound), tempfile.TemporaryDirectory() as directory:
                state_path = Path(directory) / "workflow_state.json"
                state_path.write_text(json.dumps(self.runtime_state(bound=bound)), encoding="utf-8")
                before = state_path.read_bytes()

                with self.assertRaisesRegex(ValueError, "must be bound and explicitly terminalized"):
                    UPDATER.update_state(
                        state_path, 1, operations, protect_reply_selection=True
                    )

                self.assertEqual(state_path.read_bytes(), before)

    def test_modern_task_cannot_append_a_second_running_attempt_or_switch_marker(self):
        second = {
            "attempt_id": "attempt_002",
            "status": "running",
            "attempt_dir": "attempts/compare_D1/attempt_002",
            "output_file": "attempts/compare_D1/attempt_002/result.json",
            "input_files": ["attempts/fetch_D1/attempt_001/result.json"],
            "artifact_files": [],
        }
        marker = {
            "task_key": "compare_D1",
            "agent": "compare",
            "attempt_id": "attempt_002",
            "attempt_dir": second["attempt_dir"],
            "output_file": second["output_file"],
            "input_files": second["input_files"],
            "status": "running",
        }
        operations = [
            {"op": "add", "path": "/tasks/compare_D1/attempts/-", "value": second},
            {"op": "replace", "path": "/running_tasks/0", "value": marker},
        ]
        for bound in (False, True):
            with self.subTest(bound=bound), tempfile.TemporaryDirectory() as directory:
                state_path = Path(directory) / "workflow_state.json"
                state_path.write_text(json.dumps(self.runtime_state(bound=bound)), encoding="utf-8")
                before = state_path.read_bytes()

                with self.assertRaisesRegex(ValueError, "at most one attempt may be running"):
                    UPDATER.update_state(state_path, 1, operations)

                self.assertEqual(state_path.read_bytes(), before)

    def test_full_identity_running_attempt_requires_a_marker(self):
        state = self.runtime_state()
        state["running_tasks"] = []
        state["checkpoint"] = "unchanged"
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text(json.dumps(state), encoding="utf-8")
            before = state_path.read_bytes()

            with self.assertRaisesRegex(ValueError, "requires one exact marker"):
                UPDATER.update_state(state_path, 1, [
                    {"op": "replace", "path": "/checkpoint", "value": "changed"},
                ])

            self.assertEqual(state_path.read_bytes(), before)

    def test_true_legacy_marker_and_missing_running_tasks_remain_compatible(self):
        legacy = {
            "revision": 1,
            "tasks": {"search": {
                "status": "running",
                "attempts": [{"attempt_id": "attempt_001", "status": "running"}],
            }},
            "running_tasks": [{"agent": "search", "attempt_id": "attempt_001", "status": "running"}],
        }
        for state in ({"revision": 1}, {"revision": 1, "running_tasks": None}, legacy):
            with self.subTest(state=state):
                UPDATER.validate_runtime_binding_transition(state, state)

    def test_terminalize_runtime_cli_checks_exact_binding_and_clears_marker(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text(json.dumps(self.runtime_state(bound=True)), encoding="utf-8")
            (Path(directory) / "attempts/compare_D1/attempt_001").mkdir(parents=True)
            before = state_path.read_bytes()
            with self.assertRaisesRegex(ValueError, "does not exactly match"):
                UPDATER.terminalize_runtime_task(
                    state_path, 1, "compare_D1", "attempt_001", "wrong_runtime", 1,
                    "interrupted",
                )
            self.assertEqual(state_path.read_bytes(), before)

            argv = [
                "update_workflow_state.py",
                "--state", str(state_path),
                "--expected-revision", "1",
                "--terminalize-runtime",
                "--task-key", "compare_D1",
                "--attempt-id", "attempt_001",
                "--runtime-task-id", "ses_runtime_1",
                "--runtime-generation", "1",
                "--terminal-status", "interrupted",
            ]
            with (
                mock.patch.object(UPDATER, "state_path", side_effect=Path),
                mock.patch.object(UPDATER.sys, "argv", argv),
                mock.patch("builtins.print"),
            ):
                self.assertEqual(UPDATER.main(), 0)
            updated = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(updated["revision"], 2)
            self.assertEqual(updated["tasks"]["compare_D1"]["status"], "interrupted")
            self.assertEqual(
                updated["tasks"]["compare_D1"]["attempts"][0]["status"],
                "interrupted",
            )
            self.assertEqual(updated["running_tasks"], [])

    def test_terminalize_runtime_accepts_missing_attempt_dir_without_output(self):
        for terminal_status in ("failed", "interrupted"):
            with self.subTest(terminal_status=terminal_status), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                state_path = root / "workflow_state.json"
                state_path.write_text(json.dumps(self.runtime_state(bound=True)), encoding="utf-8")
                attempt = self.runtime_state(bound=True)["tasks"]["compare_D1"]["attempts"][0]
                attempt_dir = root / attempt["attempt_dir"]
                output = root / attempt["output_file"]
                self.assertFalse(attempt_dir.exists())
                self.assertFalse(output.exists())

                revision = UPDATER.terminalize_runtime_task(
                    state_path,
                    1,
                    "compare_D1",
                    "attempt_001",
                    "ses_runtime_1",
                    1,
                    terminal_status,
                )

                self.assertEqual(revision, 2)
                updated = json.loads(state_path.read_text(encoding="utf-8"))
                task = updated["tasks"]["compare_D1"]
                self.assertEqual(task["status"], terminal_status)
                self.assertEqual(task["attempts"][0]["status"], terminal_status)
                self.assertEqual(updated["running_tasks"], [])
                recovery_marker = task["attempts"][0].get("recovery_marker")
                self.assertIsInstance(recovery_marker, dict)
                self.assertEqual(recovery_marker["runtime_task_id"], "ses_runtime_1")
                self.assertEqual(recovery_marker["runtime_generation"], 1)
                self.assertFalse(output.exists())
                self.assertFalse((attempt_dir / "result.preflight.json").exists())
                self.assertFalse((attempt_dir / "result.preflight.state.json").exists())

    def test_terminalize_runtime_rejects_existing_or_unsafe_output(self):
        for case in ("existing", "escape", "symlink_parent"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                state = self.runtime_state(bound=True)
                attempt = state["tasks"]["compare_D1"]["attempts"][0]
                marker = state["running_tasks"][0]
                if case == "escape":
                    attempt["output_file"] = marker["output_file"] = "../outside.json"
                else:
                    attempt_dir = root / attempt["attempt_dir"]
                    if case == "symlink_parent":
                        attempt_dir.parent.mkdir(parents=True)
                        outside = root / "outside"
                        outside.mkdir()
                        attempt_dir.symlink_to(outside, target_is_directory=True)
                    else:
                        attempt_dir.mkdir(parents=True)
                        (root / attempt["output_file"]).write_text("{}", encoding="utf-8")
                state_path = root / "workflow_state.json"
                state_path.write_text(json.dumps(state), encoding="utf-8")
                before = state_path.read_bytes()

                with self.assertRaisesRegex(ValueError, "output_file"):
                    UPDATER.terminalize_runtime_task(
                        state_path, 1, "compare_D1", "attempt_001", "ses_runtime_1", 1,
                        "failed",
                    )

                self.assertEqual(state_path.read_bytes(), before)

    def test_terminalize_known_invalid_outputs_preserves_bytes_and_requires_identity(self):
        for agent in ("screen", "paper"):
            for case in ("accepted", "wrong_identity", "unrecognized", "no_opt_in", "interrupted"):
                with self.subTest(agent=agent, case=case), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    state = self.runtime_state(bound=True)
                    task = state["tasks"].pop("compare_D1")
                    task["agent"] = agent
                    state["tasks"][agent] = task
                    attempt = task["attempts"][0]
                    marker = state["running_tasks"][0]
                    marker.update(task_key=agent, agent=agent)
                    attempt["attempt_dir"] = marker["attempt_dir"] = f"attempts/{agent}/attempt_001"
                    attempt["output_file"] = marker["output_file"] = attempt["attempt_dir"] + "/result.json"
                    payload = {"task_key": agent, "attempt_id": "attempt_001"}
                    if agent == "screen":
                        payload["need_fulltext"] = [{"d_result_file": attempt["attempt_dir"] + "/result.preflight.json"}]
                    else:
                        payload.update(status="failed_mcp_unavailable", error={"code": "failed_mcp_unavailable"})
                    if case == "wrong_identity":
                        payload["attempt_id"] = "attempt_002"
                    elif case == "unrecognized":
                        payload = {"task_key": agent, "attempt_id": "attempt_001"}
                    output = root / attempt["output_file"]
                    output.parent.mkdir(parents=True)
                    output.write_text(json.dumps(payload))
                    before_output = output.read_bytes()
                    state_path = root / "workflow_state.json"
                    state_path.write_text(json.dumps(state))
                    before_state = state_path.read_bytes()
                    args = (state_path, 1, agent, "attempt_001", "ses_runtime_1", 1,
                            "interrupted" if case == "interrupted" else "failed", case != "no_opt_in")
                    if case == "accepted":
                        self.assertEqual(UPDATER.terminalize_runtime_task(*args), 2)
                        updated = json.loads(state_path.read_text())
                        self.assertEqual(updated["tasks"][agent]["attempts"][0]["status"], "failed")
                        self.assertIsNone(updated["tasks"][agent]["selected_attempt"])
                        self.assertEqual(updated["running_tasks"], [])
                    else:
                        with self.assertRaises(ValueError):
                            UPDATER.terminalize_runtime_task(*args)
                        self.assertEqual(state_path.read_bytes(), before_state)
                    self.assertEqual(output.read_bytes(), before_output)

    def test_terminalize_fetch_history_failure_preserves_result_and_clears_runtime(self):
        state, task_key, payload = self.fetch_history_failure_state()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = root / "workflow_state.json"
            state_path.write_text(json.dumps(state), encoding="utf-8")
            output = root / state["tasks"][task_key]["attempts"][0]["output_file"]
            output.parent.mkdir(parents=True)
            output_bytes = (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
            output.write_bytes(output_bytes)
            result_hash = hashlib.sha256(output_bytes).hexdigest()
            state_path.write_text(json.dumps(state), encoding="utf-8")
            before_output = output.read_bytes()

            revision = UPDATER.terminalize_runtime_task(
                state_path,
                1,
                task_key,
                "attempt_001",
                "ses_runtime_1",
                1,
                "failed",
                True,
            )

            self.assertEqual(revision, 2)
            updated = json.loads(state_path.read_text(encoding="utf-8"))
            task = updated["tasks"][task_key]
            self.assertEqual(task["status"], "failed")
            self.assertEqual(task["attempts"][0]["status"], "failed")
            self.assertIsNone(task["selected_attempt"])
            self.assertEqual(updated["running_tasks"], [])
            marker = task["attempts"][0]["recovery_marker"]
            self.assertEqual(marker["task_key"], task_key)
            self.assertEqual(marker["attempt_id"], "attempt_001")
            self.assertEqual(marker["runtime_task_id"], "ses_runtime_1")
            self.assertEqual(marker["runtime_generation"], 1)
            self.assertEqual(task["attempts"][0]["result_sha256"], result_hash)
            self.assertEqual(output.read_bytes(), before_output)
            self.assertEqual(hashlib.sha256(output.read_bytes()).hexdigest(), result_hash)

    def test_terminalize_fetch_history_failure_accepts_matching_registered_hash(self):
        state, task_key, payload = self.fetch_history_failure_state()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = root / "workflow_state.json"
            output = root / state["tasks"][task_key]["attempts"][0]["output_file"]
            output.parent.mkdir(parents=True)
            output_bytes = (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
            output.write_bytes(output_bytes)
            result_hash = hashlib.sha256(output_bytes).hexdigest()
            state["tasks"][task_key]["attempts"][0]["result_sha256"] = result_hash
            state_path.write_text(json.dumps(state), encoding="utf-8")

            self.assertEqual(
                UPDATER.terminalize_runtime_task(
                    state_path,
                    1,
                    task_key,
                    "attempt_001",
                    "ses_runtime_1",
                    1,
                    "failed",
                    True,
                ),
                2,
            )
            updated = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(updated["tasks"][task_key]["attempts"][0]["result_sha256"], result_hash)
            self.assertEqual(output.read_bytes(), output_bytes)

    def test_terminalize_fetch_existing_output_requires_unselected_typed_failure_and_binding(self):
        cases = {
            "selected": {"selected": True},
            "successful_result": {"status": "completed", "error_code": None},
            "arbitrary_failure": {"error_code": "other_fetch_failure"},
            "wrong_registered_hash": {"result_sha256": "0" * 64},
            "wrong_runtime": {"runtime_task_id": "other_runtime"},
            "wrong_attempt": {"attempt_id": "attempt_002"},
            "wrong_task": {"task_key": "fetch_other"},
        }
        for label, changes in cases.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                state, task_key, payload = self.fetch_history_failure_state()
                if "status" in changes:
                    payload["status"] = changes["status"]
                if "error_code" in changes:
                    payload["error_code"] = changes["error_code"]
                if changes.get("selected"):
                    state["tasks"][task_key]["selected_attempt"] = "attempt_001"
                if "result_sha256" in changes:
                    state["tasks"][task_key]["attempts"][0]["result_sha256"] = changes["result_sha256"]
                state_path = root / "workflow_state.json"
                output = root / state["tasks"][task_key]["attempts"][0]["output_file"]
                output.parent.mkdir(parents=True)
                output.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
                state_path.write_text(json.dumps(state), encoding="utf-8")
                before_state = state_path.read_bytes()
                before_output = output.read_bytes()
                runtime_id = changes.get("runtime_task_id", "ses_runtime_1")
                call_attempt_id = changes.get("attempt_id", "attempt_001")
                call_task_key = changes.get("task_key", task_key)

                with self.assertRaises(ValueError):
                    UPDATER.terminalize_runtime_task(
                        state_path,
                        1,
                        call_task_key,
                        call_attempt_id,
                        runtime_id,
                        1,
                        "failed",
                        True,
                    )

                self.assertEqual(state_path.read_bytes(), before_state)
                self.assertEqual(output.read_bytes(), before_output)

    def test_terminalize_web_fetch_failure_or_validator_rejection_preserves_bytes(self):
        for status, invalid in (("failed", False), ("partial", True), ("unverified", True)):
            with self.subTest(status=status):
                state_path, task_key, output_path, output_bytes = self.web_fetch_failure_state(
                    status, invalid=invalid
                )
                before_state = state_path.read_bytes()
                expected_marker = json.loads(before_state)["running_tasks"][0]
                revision = UPDATER.terminalize_runtime_task(
                    state_path,
                    1,
                    task_key,
                    "attempt_001",
                    "ses_web_fetch_1",
                    1,
                    "failed",
                    True,
                )

                self.assertEqual(revision, 2)
                updated = json.loads(state_path.read_text(encoding="utf-8"))
                task = updated["tasks"][task_key]
                attempt = task["attempts"][0]
                self.assertEqual(task["status"], "failed")
                self.assertIsNone(task["selected_attempt"])
                self.assertEqual(attempt["status"], "failed")
                self.assertEqual(updated["running_tasks"], [])
                self.assertEqual(attempt["recovery_marker"], expected_marker)
                self.assertEqual(
                    attempt["result_sha256"], hashlib.sha256(output_bytes).hexdigest()
                )
                self.assertEqual(output_path.read_bytes(), output_bytes)
                if invalid:
                    rejection = attempt[UPDATER.FETCH_VALIDATION_REJECTION_FIELD]
                    self.assertEqual(rejection["validator"], "validate_fetch_attempt")
                    self.assertEqual(rejection["classification"], "hard_validation_errors")
                    self.assertTrue(rejection["errors"])
                    self.assertEqual(rejection["errors"], rejection["hard_errors"])
                else:
                    self.assertNotIn(UPDATER.FETCH_VALIDATION_REJECTION_FIELD, attempt)
                self.assertNotEqual(before_state, state_path.read_bytes())

    def test_terminalize_web_fetch_requires_invalid_opt_in_and_exact_failure_shape(self):
        cases = ("no_opt_in", "partial_without_hard_error", "success", "selected", "wrong_hash", "wrong_runtime", "unsafe_path")
        for case in cases:
            with self.subTest(case=case):
                status = "partial" if case == "partial_without_hard_error" else "failed"
                state_path, task_key, output_path, output_bytes = self.web_fetch_failure_state(
                    status, invalid=False
                )
                state = json.loads(state_path.read_text(encoding="utf-8"))
                attempt = state["tasks"][task_key]["attempts"][0]
                marker = state["running_tasks"][0]
                if case == "success":
                    result = json.loads(output_path.read_text(encoding="utf-8"))
                    result.update(
                        status="success",
                        file_path=f"{attempt['attempt_dir']}/fulltext.md",
                        char_count=1,
                        error_code=None,
                        error=None,
                    )
                    result["attempts"][0].update(status="success", complete=True, error_code=None, error=None)
                    output_path.write_text(json.dumps(result) + "\n", encoding="utf-8")
                    attempt["result_sha256"] = hashlib.sha256(output_path.read_bytes()).hexdigest()
                elif case == "selected":
                    state["tasks"][task_key]["selected_attempt"] = "attempt_001"
                elif case == "wrong_hash":
                    attempt["result_sha256"] = "0" * 64
                elif case == "unsafe_path":
                    attempt["output_file"] = marker["output_file"] = "../outside.json"
                state_path.write_text(json.dumps(state) + "\n", encoding="utf-8")
                before_state = state_path.read_bytes()
                before_output = output_path.read_bytes()
                allow = case not in {"no_opt_in"}
                runtime_id = "wrong_runtime" if case == "wrong_runtime" else "ses_web_fetch_1"
                with self.assertRaises(ValueError):
                    UPDATER.terminalize_runtime_task(
                        state_path,
                        1,
                        task_key,
                        "attempt_001",
                        runtime_id,
                        1,
                        "failed",
                        allow,
                    )
                self.assertEqual(state_path.read_bytes(), before_state)
                self.assertEqual(output_path.read_bytes(), before_output)

    def test_terminalize_web_search_service_failure_uses_strict_validator_and_preserves_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state, task_key, _result, output_file, output_bytes = self.write_web_search_service_failure_fixture(root)
            state_path = root / "workflow_state.json"
            state_path.write_text(json.dumps(state), encoding="utf-8")
            before_state = state_path.read_bytes()

            with self.assertRaisesRegex(ValueError, "output_file"):
                UPDATER.terminalize_runtime_task(
                    state_path, 1, task_key, "attempt_001", "ses_web_1", 1,
                    "failed",
                )
            self.assertEqual(state_path.read_bytes(), before_state)
            self.assertEqual((root / output_file).read_bytes(), output_bytes)

            self.assertEqual(
                UPDATER.terminalize_runtime_task(
                    state_path, 1, task_key, "attempt_001", "ses_web_1", 1,
                    "failed", True,
                ),
                2,
            )
            updated = json.loads(state_path.read_text(encoding="utf-8"))
            attempt = updated["tasks"][task_key]["attempts"][0]
            self.assertEqual(updated["tasks"][task_key]["status"], "failed")
            self.assertEqual(attempt["status"], "failed")
            self.assertEqual(updated["running_tasks"], [])
            self.assertEqual(
                attempt["result_sha256"], hashlib.sha256(output_bytes).hexdigest()
            )
            self.assertEqual((root / output_file).read_bytes(), output_bytes)

    def test_terminalize_web_search_service_failure_rejects_success_mixed_identity_hash_and_selection(self):
        cases = {
            "success": lambda state, result, attempt: (
                result.update(provider_status="success", status="completed", outcome="accepted"),
                result["queries"][0].update(status="completed", outcome="accepted"),
            ),
            "mixed_candidates": lambda state, result, attempt: result["queries"][0]["candidates"].append({
                "candidate_id": "web:q1:0",
                "title": "unbound",
                "url": "https://example.test/unbound",
                "snippet": "candidate",
            }),
            "wrong_identity": lambda state, result, attempt: result.update(attempt_id="attempt_002"),
            "wrong_receipt_hash": lambda state, result, attempt: result["queries"][0].update(receipt_sha256="0" * 64),
            "unregistered_receipt": lambda state, result, attempt: attempt.update(artifact_files=[]),
            "receipt_path_escape": lambda state, result, attempt: result["queries"][0].update(receipt_file="../outside.json"),
            "round_mismatch": lambda state, result, attempt: result.update(round_id="web_round_999"),
            "wrong_result_hash": lambda state, result, attempt: attempt.update(result_sha256="0" * 64),
            "selected": lambda state, result, attempt: state["tasks"][result["task_key"]].update(selected_attempt="attempt_001"),
            "escaped_output": lambda state, result, attempt: (
                attempt.update(output_file="../outside.json"),
                state["running_tasks"][0].update(output_file="../outside.json"),
            ),
        }
        for label, mutate in cases.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                state, task_key, result, output_file, output_bytes = self.write_web_search_service_failure_fixture(root)
                attempt = state["tasks"][task_key]["attempts"][0]
                mutate(state, result, attempt)
                (root / output_file).write_text(json.dumps(result, sort_keys=True) + "\n", encoding="utf-8")
                state_path = root / "workflow_state.json"
                state_path.write_text(json.dumps(state), encoding="utf-8")
                before_state = state_path.read_bytes()
                before_output = (root / output_file).read_bytes()

                with self.assertRaises(ValueError):
                    UPDATER.terminalize_runtime_task(
                        state_path, 1, task_key, "attempt_001", "ses_web_1", 1,
                        "failed", True,
                    )
                self.assertEqual(state_path.read_bytes(), before_state)
                if (root / output_file).exists():
                    self.assertEqual((root / output_file).read_bytes(), before_output)

    def test_terminalize_validated_patent_failure_preserves_immutable_result(self):
        for mode in ("comparative_docs", "target_patent"):
            for scenario in ("valid", "wrong_case", "wrong_document", "wrong_attempt", "success", "partial", "body_pointer", "missing_schema_field", "wrong_hash", "no_opt_in", "wrong_runtime"):
                with self.subTest(mode=mode, scenario=scenario), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    state = self.runtime_state(bound=True)
                    task = state["tasks"].pop("compare_D1")
                    case_id = "CN115345132A"
                    doc_id = "CN108132916A" if mode == "comparative_docs" else case_id
                    key = f"fetch_{doc_id}" if mode == "comparative_docs" else "target_patent"
                    state["task_id"] = case_id
                    state["tasks"][key] = task
                    task.update(agent="fetch", mode=mode, doc_id=doc_id)
                    attempt = task["attempts"][0]
                    attempt_dir = f"attempts/{key}/attempt_001"
                    attempt.update(mode=mode, doc_id=doc_id, attempt_dir=attempt_dir,
                                   output_file=f"{attempt_dir}/result.json", input_files=["task_info.json"])
                    marker = state["running_tasks"][0]
                    marker.update(task_key=key, agent="fetch", attempt_dir=attempt_dir,
                                  output_file=attempt["output_file"], input_files=attempt["input_files"])
                    validator = UPDATER._load_report_validator().FETCH_VALIDATOR
                    payload = validator.template_for_mode(
                        mode, validator.load_contract(),
                        input_origin="screen_selected" if mode == "comparative_docs" else None,
                        task_id=case_id,
                    )
                    payload.update(task_key=key, attempt_id="attempt_001", doc_id=doc_id,
                                   status="failed", error_code="PUBLIC_SOURCE_UNAVAILABLE",
                                   error="Google returned HTTP 503", method=None,
                                   attempts=[{"source": "google_patents", "status": "failed", "error": "HTTP 503"}])
                    if mode == "comparative_docs":
                        identity = {"input_origin": "screen_selected", "batch_id": "screen:round_001:1",
                                    "source_round_id": "round_001", "search_goal": "novelty_search",
                                    "d_result_file": "screen.json"}
                        task.update(identity); attempt.update(identity); payload.update(identity)
                        attempt["input_files"].append("screen.json")
                        queue = {field: payload[field] for field in ("doc_id", "source_round_id", "search_goal", "d_result_file")}
                        queue["doc_type"] = "patent"
                        (root / "screen.json").write_text(json.dumps({"optional_fulltext": [queue]}))
                    else:
                        payload["application_identity_status"] = "not_requested"
                    (root / "task_info.json").write_text(json.dumps({"publication_number": case_id}))
                    if scenario == "wrong_case": payload["task_id"] = "CN999999999A"
                    elif scenario == "wrong_document": payload["doc_id"] = "CN999999998A"
                    elif scenario == "wrong_attempt": payload["attempt_id"] = "attempt_002"
                    elif scenario in {"success", "partial"}: payload["status"] = scenario
                    elif scenario == "body_pointer": payload["file_path"] = f"{attempt_dir}/fulltext.md"
                    elif scenario == "missing_schema_field": del payload["attempts"]
                    elif scenario == "wrong_hash": attempt["result_sha256"] = "0" * 64
                    output = root / attempt["output_file"]
                    output.parent.mkdir(parents=True)
                    output.write_text(json.dumps(payload))
                    state_path = root / "workflow_state.json"
                    state_path.write_text(json.dumps(state))
                    before_output, before_state = output.read_bytes(), state_path.read_bytes()
                    args = (state_path, 1, key, "attempt_001",
                            "wrong" if scenario == "wrong_runtime" else "ses_runtime_1",
                            1, "failed", scenario != "no_opt_in")
                    if scenario == "valid":
                        self.assertEqual(UPDATER.terminalize_runtime_task(*args), 2)
                        updated = json.loads(state_path.read_text())
                        record = updated["tasks"][key]["attempts"][0]
                        self.assertEqual(record["status"], "failed")
                        self.assertEqual(record["result_sha256"], hashlib.sha256(before_output).hexdigest())
                        self.assertEqual(updated["running_tasks"], [])
                        self.assertIsNone(updated["tasks"][key]["selected_attempt"])
                    else:
                        with self.assertRaises(ValueError): UPDATER.terminalize_runtime_task(*args)
                        self.assertEqual(state_path.read_bytes(), before_state)
                    self.assertEqual(output.read_bytes(), before_output)

    def test_new_comparative_fetch_origin_is_required_and_immutable(self):
        base = {"revision": 1, "tasks": {}, "running_tasks": []}
        task = {
            "agent": "fetch",
            "status": "running",
            "selected_attempt": None,
            "attempts": [{
                "attempt_id": "attempt_001",
                "status": "running",
                "attempt_dir": "attempts/fetch_CN2A/attempt_001",
                "output_file": "attempts/fetch_CN2A/attempt_001/result.json",
                "input_files": [],
                "artifact_files": [],
            }],
        }
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text(json.dumps(base), encoding="utf-8")
            operation = {"op": "add", "path": "/tasks/fetch_CN2A", "value": task}
            marker = {
                "task_key": "fetch_CN2A",
                "agent": "fetch",
                **{
                    field: task["attempts"][0][field]
                    for field in ("attempt_id", "attempt_dir", "output_file", "input_files", "status")
                },
            }
            operations = [
                operation,
                {"op": "add", "path": "/running_tasks/-", "value": marker},
            ]
            with self.assertRaisesRegex(ValueError, "requires a valid input_origin"):
                UPDATER.update_state(state_path, 1, operations)
            with self.assertRaisesRegex(ValueError, "requires a valid input_origin"):
                UPDATER.update_state(state_path, 1, [{
                    "op": "add",
                    "path": "/tasks/fetch_EP4002363A1",
                    "value": {**task, "attempts": [
                        {**task["attempts"][0], "attempt_dir": "attempts/fetch_EP4002363A1/attempt_001"}
                    ]},
                }])

            task["attempts"][0]["input_origin"] = "user_publication_id"
            self.assertEqual(UPDATER.update_state(state_path, 1, operations), 2)
            before = state_path.read_bytes()
            for mutation in (
                [{"op": "remove", "path": "/tasks/fetch_CN2A/attempts/0/input_origin"}],
                [{
                    "op": "replace",
                    "path": "/tasks/fetch_CN2A/attempts/0/input_origin",
                    "value": "screen_selected",
                }],
            ):
                with self.subTest(mutation=mutation[0]["op"]):
                    with self.assertRaisesRegex(ValueError, "input_origin.*immutable"):
                        UPDATER.update_state(state_path, 2, mutation)
                    self.assertEqual(state_path.read_bytes(), before)

            legacy = json.loads(json.dumps(base))
            legacy["tasks"]["fetch_CN2A"] = json.loads(json.dumps(task))
            del legacy["tasks"]["fetch_CN2A"]["attempts"][0]["input_origin"]
            legacy["tasks"]["fetch_CN2A"]["status"] = "completed"
            legacy["tasks"]["fetch_CN2A"]["attempts"][0]["status"] = "completed"
            legacy["checkpoint"] = "old"
            state_path.write_text(json.dumps(legacy), encoding="utf-8")
            self.assertEqual(UPDATER.update_state(state_path, 1, [
                {"op": "replace", "path": "/checkpoint", "value": "resumed"},
            ]), 2)
            with self.assertRaisesRegex(ValueError, "input_origin.*immutable"):
                UPDATER.update_state(state_path, 2, [{
                    "op": "add",
                    "path": "/tasks/fetch_CN2A/attempts/0/input_origin",
                    "value": "user_publication_id",
                }])

    def test_concurrent_stale_revision_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text(
                '{"revision": 7, "left": 0, "right": 0}',
                encoding="utf-8",
            )
            first_locked = threading.Event()
            second_waiting = threading.Event()
            release_first = threading.Event()
            call_guard = threading.Lock()
            flock_calls = 0
            real_flock = UPDATER.fcntl.flock
            real_replace = UPDATER.os.replace

            def observed_flock(descriptor, operation):
                nonlocal flock_calls
                with call_guard:
                    flock_calls += 1
                    call_number = flock_calls
                if call_number == 1:
                    result = real_flock(descriptor, operation)
                    first_locked.set()
                    return result
                second_waiting.set()
                return real_flock(descriptor, operation)

            def delayed_replace(source, destination, **kwargs):
                self.assertTrue(release_first.wait(2))
                return real_replace(source, destination, **kwargs)

            with (
                mock.patch.object(UPDATER.fcntl, "flock", side_effect=observed_flock),
                mock.patch.object(UPDATER.os, "replace", side_effect=delayed_replace),
                ThreadPoolExecutor(max_workers=2) as pool,
            ):
                first = pool.submit(
                    UPDATER.update_state,
                    state_path,
                    7,
                    [{"op": "replace", "path": "/left", "value": 1}],
                )
                self.assertTrue(first_locked.wait(2))
                second = pool.submit(
                    UPDATER.update_state,
                    state_path,
                    7,
                    [{"op": "replace", "path": "/right", "value": 1}],
                )
                self.assertTrue(second_waiting.wait(2))
                release_first.set()
                self.assertEqual(first.result(), 8)
                with self.assertRaisesRegex(ValueError, "expected revision 7, found 8"):
                    second.result()

            self.assertEqual(
                json.loads(state_path.read_text(encoding="utf-8")),
                {"revision": 8, "left": 1, "right": 0},
            )

    def test_interruption_before_replace_preserves_entire_state(self):
        original = {
            "revision": 7,
            "tasks": {"search": {"status": "running"}},
            "running_tasks": [{"task_key": "search"}],
            "paper_rounds": {"round_001": {"status": "running"}},
        }
        operations = [
            {"op": "replace", "path": "/tasks/search/status", "value": "completed"},
            {"op": "remove", "path": "/running_tasks/0"},
            {"op": "replace", "path": "/paper_rounds/round_001/status", "value": "completed"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text(json.dumps(original), encoding="utf-8")
            original_bytes = state_path.read_bytes()

            with mock.patch.object(UPDATER.os, "replace", side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    UPDATER.update_state(state_path, 7, operations)

            self.assertEqual(state_path.read_bytes(), original_bytes)
            self.assertEqual(list(state_path.parent.glob(".workflow_state.json.*.tmp")), [])

            self.assertEqual(UPDATER.update_state(state_path, 7, operations), 8)
            updated = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(updated["revision"], 8)
            self.assertEqual(updated["tasks"]["search"]["status"], "completed")
            self.assertEqual(updated["running_tasks"], [])
            self.assertEqual(updated["paper_rounds"]["round_001"]["status"], "completed")

    def test_before_replace_parent_swap_cannot_delete_external_temp_victim(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parent = root / "task"
            parent.mkdir()
            outside = root / "outside"
            outside.mkdir()
            state_path = parent / "workflow_state.json"
            state_path.write_text('{"revision": 1, "phase": "old"}', encoding="utf-8")
            before = state_path.read_bytes()
            moved = root / "task.moved"
            victim = None

            def attack():
                nonlocal victim
                temporary = next(parent.glob(".workflow_state.json.*.tmp"))
                victim = outside / temporary.name
                parent.rename(moved)
                parent.symlink_to(outside, target_is_directory=True)
                victim.write_bytes(b"outside victim")
                raise RuntimeError("abort before replace")

            try:
                with self.assertRaisesRegex(RuntimeError, "abort before replace"):
                    UPDATER.update_state_checked(
                        state_path,
                        1,
                        lambda _snapshot: [{"op": "replace", "path": "/phase", "value": "new"}],
                        before_replace=attack,
                    )
                self.assertIsNotNone(victim)
                self.assertEqual(victim.read_bytes(), b"outside victim")
                self.assertEqual((moved / state_path.name).read_bytes(), before)
                self.assertEqual(list(moved.glob(".workflow_state.json.*.tmp")), [])
            finally:
                if parent.is_symlink():
                    parent.unlink()
                if moved.exists():
                    moved.rename(parent)

    def test_after_replace_parent_swap_rolls_back_on_pinned_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parent = root / "task"
            parent.mkdir()
            outside = root / "outside"
            outside.mkdir()
            state_path = parent / "workflow_state.json"
            state_path.write_text('{"revision": 1, "phase": "old"}', encoding="utf-8")
            before = state_path.read_bytes()
            moved = root / "task.moved"
            victim = outside / state_path.name
            victim_bytes = b"outside state victim"
            victim.write_bytes(victim_bytes)

            def attack():
                parent.rename(moved)
                parent.symlink_to(outside, target_is_directory=True)
                raise RuntimeError("abort after replace")

            try:
                with self.assertRaisesRegex(RuntimeError, "abort after replace"):
                    UPDATER.update_state_checked(
                        state_path,
                        1,
                        lambda _snapshot: [{"op": "replace", "path": "/phase", "value": "new"}],
                        after_replace=attack,
                    )
                self.assertEqual(victim.read_bytes(), victim_bytes)
                self.assertEqual((moved / state_path.name).read_bytes(), before)
                self.assertEqual(json.loads((moved / state_path.name).read_text()), {"revision": 1, "phase": "old"})
            finally:
                if parent.is_symlink():
                    parent.unlink()
                if moved.exists():
                    moved.rename(parent)

    def test_after_replace_failure_retries_one_failed_rollback_and_keeps_old_state(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            original = b'{"revision": 7, "selected": "old"}\n'
            state_path.write_bytes(original)
            real_replace = UPDATER.os.replace
            state_replace_calls = 0

            def fail_first_rollback(source, destination, **kwargs):
                nonlocal state_replace_calls
                if Path(destination).name == state_path.name:
                    state_replace_calls += 1
                    if state_replace_calls == 2:
                        raise OSError("injected rollback failure")
                return real_replace(source, destination, **kwargs)

            with mock.patch.object(UPDATER.os, "replace", side_effect=fail_first_rollback):
                with self.assertRaisesRegex(RuntimeError, "dependency check failed"):
                    UPDATER.update_state_checked(
                        state_path,
                        7,
                        lambda _snapshot: [{"op": "replace", "path": "/selected", "value": "new"}],
                        after_replace=lambda: (_ for _ in ()).throw(RuntimeError("dependency check failed")),
                    )

            self.assertEqual(state_path.read_bytes(), original)
            self.assertFalse((state_path.parent / ".workflow_state.json.recovery").exists())
            self.assertEqual(list(state_path.parent.glob(".workflow_state.json.*")), [])

    def test_persistent_rollback_failure_retains_marker_and_is_recoverable(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            original = b'{"revision": 7, "selected": "old"}\n'
            state_path.write_bytes(original)
            real_replace = UPDATER.os.replace
            state_replace_calls = 0

            def fail_all_rollback_replaces(source, destination, **kwargs):
                nonlocal state_replace_calls
                if Path(destination).name == state_path.name:
                    state_replace_calls += 1
                    if state_replace_calls >= 2:
                        raise OSError("persistent rollback failure")
                return real_replace(source, destination, **kwargs)

            with mock.patch.object(UPDATER.os, "replace", side_effect=fail_all_rollback_replaces):
                with self.assertRaisesRegex(
                    UPDATER.StateRecoveryError,
                    "workflow state rollback failed; recovery marker retained",
                ):
                    UPDATER.update_state_checked(
                        state_path,
                        7,
                        lambda _snapshot: [{"op": "replace", "path": "/selected", "value": "new"}],
                        after_replace=lambda: (_ for _ in ()).throw(RuntimeError("dependency check failed")),
                    )

            self.assertNotEqual(state_path.read_bytes(), original)
            self.assertTrue((state_path.parent / ".workflow_state.json.recovery").exists())
            self.assertEqual(list(state_path.parent.glob(".workflow_state.json.rollback.*.tmp")), [])
            with self.assertRaisesRegex(UPDATER.StateRecoveryError, "read-only validation stopped"):
                UPDATER.read_state_readonly(state_path)

            payload, _mode = UPDATER.read_recovered_state(state_path)
            self.assertEqual(payload, original)
            self.assertFalse((state_path.parent / ".workflow_state.json.recovery").exists())

    def test_rollback_refuses_unrecognized_state_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_bytes(b'{"revision": 7, "selected": "old"}\n')
            unexpected = b'{"revision": 99, "selected": "external"}\n'

            def replace_state_then_external_write():
                state_path.write_bytes(unexpected)
                raise RuntimeError("dependency check failed")

            with self.assertRaisesRegex(
                UPDATER.StateRecoveryError,
                "workflow state rollback failed; recovery marker retained",
            ):
                UPDATER.update_state_checked(
                    state_path,
                    7,
                    lambda _snapshot: [{"op": "replace", "path": "/selected", "value": "new"}],
                    after_replace=replace_state_then_external_write,
                )

            self.assertEqual(state_path.read_bytes(), unexpected)
            self.assertTrue((state_path.parent / ".workflow_state.json.recovery").exists())

    def test_committed_marker_clear_failure_keeps_committed_state(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text('{"revision": 7, "selected": "old"}\n', encoding="utf-8")
            marker_name = ".workflow_state.json.recovery"
            real_unlink = UPDATER.os.unlink
            clear_failures = 0

            def fail_first_marker_unlink(name, **kwargs):
                nonlocal clear_failures
                if Path(name).name == marker_name:
                    clear_failures += 1
                    if clear_failures == 1:
                        raise OSError("injected marker cleanup failure")
                return real_unlink(name, **kwargs)

            with mock.patch.object(UPDATER.os, "unlink", side_effect=fail_first_marker_unlink):
                self.assertEqual(
                    UPDATER.update_state(
                        state_path,
                        7,
                        [{"op": "replace", "path": "/selected", "value": "new"}],
                    ),
                    8,
                )

            self.assertEqual(json.loads(state_path.read_text(encoding="utf-8"))["selected"], "new")
            self.assertFalse((state_path.parent / marker_name).exists())
            self.assertEqual(clear_failures, 2)

    def test_readonly_accepts_verified_committed_marker_without_clearing_it(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text('{"revision": 7, "selected": "old"}\n', encoding="utf-8")
            marker_name = ".workflow_state.json.recovery"
            real_unlink = UPDATER.os.unlink

            def refuse_marker_unlink(name, **kwargs):
                if Path(name).name == marker_name:
                    raise OSError("persistent marker cleanup failure")
                return real_unlink(name, **kwargs)

            with mock.patch.object(UPDATER.os, "unlink", side_effect=refuse_marker_unlink):
                with self.assertWarns(RuntimeWarning):
                    self.assertEqual(
                        UPDATER.update_state(
                            state_path,
                            7,
                            [{"op": "replace", "path": "/selected", "value": "new"}],
                        ),
                        8,
                    )
                before = state_path.read_bytes()
                payload, _mode = UPDATER.read_state_readonly(state_path)
                self.assertEqual(payload, before)
                self.assertTrue((state_path.parent / marker_name).exists())

            UPDATER.recover_state(state_path)
            self.assertFalse((state_path.parent / marker_name).exists())

    def test_corrupt_or_mismatched_marker_fails_closed_without_state_change(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            original = b'{"revision": 7, "selected": "old"}\n'
            state_path.write_bytes(original)
            marker = state_path.parent / ".workflow_state.json.recovery"

            marker.write_bytes(b"not a recovery record")
            with self.assertRaisesRegex(UPDATER.StateRecoveryError, "recovery marker is invalid"):
                UPDATER.read_state_readonly(state_path)
            self.assertEqual(state_path.read_bytes(), original)

            marker.write_bytes(
                UPDATER._recovery_bytes(
                    state_path.name,
                    "committed",
                    original,
                    b'{"revision": 8, "selected": "new"}\n',
                    0o600,
                )
            )
            with self.assertRaisesRegex(UPDATER.StateRecoveryError, "does not match state"):
                UPDATER.read_state_readonly(state_path)
            self.assertEqual(state_path.read_bytes(), original)

    def test_recovery_marker_reverts_state_after_post_replace_termination(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            original = b'{"revision": 7, "selected": "old"}\n'
            state_path.write_bytes(original)

            def terminate_after_publish():
                raise KeyboardInterrupt

            with self.assertRaises(KeyboardInterrupt):
                UPDATER.update_state_checked(
                    state_path,
                    7,
                    lambda _snapshot: [{"op": "replace", "path": "/selected", "value": "new"}],
                    after_replace=terminate_after_publish,
                )

            self.assertNotEqual(state_path.read_bytes(), original)
            self.assertTrue((state_path.parent / ".workflow_state.json.recovery").exists())
            with self.assertRaisesRegex(UPDATER.StateRecoveryError, "read-only validation stopped"):
                UPDATER.read_state_readonly(state_path)
            self.assertNotEqual(state_path.read_bytes(), original)

            payload, _mode = UPDATER.read_recovered_state(state_path)
            self.assertEqual(payload, original)
            self.assertFalse((state_path.parent / ".workflow_state.json.recovery").exists())

    def test_fresh_failed_update_leaves_no_sidecar_lock_or_temp(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory) / "task"
            parent.mkdir()
            state_path = parent / "workflow_state.json"
            state_path.write_text('{"revision": 1, "phase": "old"}', encoding="utf-8")
            before = state_path.read_bytes()

            def reject(_snapshot):
                raise ValueError("candidate rejected")

            with self.assertRaisesRegex(ValueError, "candidate rejected"):
                UPDATER.update_state_checked(
                    state_path,
                    1,
                    reject,
                )

            self.assertEqual(state_path.read_bytes(), before)
            self.assertFalse((parent / ".workflow_state.json.lock").exists())
            self.assertEqual(list(parent.glob(".workflow_state.json.*")), [])

    def test_revision_conflict_preserves_state(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text('{"revision": 3, "phase": "search"}', encoding="utf-8")
            original_bytes = state_path.read_bytes()

            with self.assertRaisesRegex(ValueError, "expected revision 2"):
                UPDATER.update_state(
                    state_path,
                    2,
                    [{"op": "replace", "path": "/phase", "value": "judge"}],
                )

            self.assertEqual(state_path.read_bytes(), original_bytes)

    def test_invalid_path_preserves_state(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text('{"revision": 3, "tasks": {}}', encoding="utf-8")
            original_bytes = state_path.read_bytes()

            with self.assertRaisesRegex(ValueError, "path does not exist"):
                UPDATER.update_state(
                    state_path,
                    3,
                    [{"op": "replace", "path": "/tasks/missing/status", "value": "running"}],
                )

            self.assertEqual(state_path.read_bytes(), original_bytes)

    def test_checked_callback_cannot_mutate_or_partially_write_state(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text('{"revision": 3, "phase": "search"}', encoding="utf-8")
            before = state_path.read_bytes()

            def invalid_builder(snapshot):
                snapshot["phase"] = "judge"
                raise ValueError("candidate rejected")

            with self.assertRaisesRegex(ValueError, "candidate rejected"):
                UPDATER.update_state_checked(state_path, 3, invalid_builder)
            self.assertEqual(before, state_path.read_bytes())

    def test_generic_cli_guard_reserves_reply_selection_transitions(self):
        forbidden = [
            {"op": "replace", "path": "/tasks", "value": {}},
            {"op": "replace", "path": "/tasks/reply~1oa_03/status", "value": "completed"},
            {"op": "add", "path": "/tasks/reply-review~1oa_03/selected_attempt", "value": "attempt_001"},
            {"op": "add", "path": "/tasks/reply-review-precheck~1oa_03/selected_attempt", "value": "attempt_001"},
            {"op": "replace", "path": "/tasks/amendment-review~1oa_03/attempts/0/status", "value": "completed"},
            {"op": "add", "path": "/reply_rounds/oa_03_reply/selected_reply", "value": {}},
            {"op": "add", "path": "/reply_rounds/oa_03_reply/selected_reply_precheck", "value": {}},
            {"op": "add", "path": "/reply_rounds/oa_03_reply/selected_case_documents", "value": {}},
            {"op": "add", "path": "/reply_rounds/oa_03_reply/selected_evidence_recheck", "value": {}},
            {"op": "replace", "path": "/reply_rounds/oa_03_reply/status", "value": "reply_prechecked"},
            {"op": "replace", "path": "/reply_rounds/oa_03_reply/status", "value": "drafted"},
            {"op": "add", "path": "/reply_rounds/oa_03_reply", "value": {"status": "completed"}},
            {"op": "replace", "path": "/reply_rounds", "value": {}},
        ]
        for operation in forbidden:
            with self.subTest(path=operation["path"]):
                with self.assertRaisesRegex(ValueError, "reserved for validate_reply_candidate --apply"):
                    UPDATER.reject_cli_reply_selection_operations([operation])

        for operation in [
            {"op": "add", "path": "/tasks/amendment-review~1oa_03/attempts/0/input_files/-", "value": "anchor.json"},
            {"op": "replace", "path": "/tasks/amendment-review~1oa_03/attempts/0/claim_anchor_sha256", "value": "0" * 64},
        ]:
            with self.assertRaisesRegex(ValueError, "metadata"):
                UPDATER.reject_cli_reply_selection_operations([operation])
        UPDATER.reject_cli_reply_selection_operations([
            {"op": "replace", "path": "/reply_rounds/oa_03_reply/status", "value": "input_ready"},
            {"op": "add", "path": "/reply_rounds/oa_03_reply", "value": {"status": "input_ready"}},
        ])

    def test_generic_cli_guard_rejects_existing_reply_round_identity(self):
        original = {
            "revision": 1,
            "reply_rounds": {"oa_03_reply": {
                "notice_round": 3,
                "application_number": "CN2024000001A",
                "status": "completed",
                "input_manifest_file": "reply_rounds/oa_03_reply/input_manifests/manifest.json",
                "input_manifest_sha256": "0" * 64,
                "input_manifest_snapshot_file": ".reply-snapshots/" + "0" * 64 + ".json",
                "oa_task_info_file": "reply_rounds/oa_03_reply/oa_03_task_info.json",
                "oa_task_info_sha256": "1" * 64,
                "oa_task_info_snapshot_file": ".reply-snapshots/" + "1" * 64 + ".json",
                "selected_reply": {"task_key": "reply:oa_03", "attempt_id": "attempt_001"},
            }},
        }
        for field in (
            "notice_round", "application_number", "input_manifest_file", "input_manifest_sha256",
            "input_manifest_snapshot_file", "oa_task_info_file", "oa_task_info_sha256",
            "oa_task_info_snapshot_file",
        ):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as directory:
                state_path = Path(directory) / "workflow_state.json"
                state_path.write_text(json.dumps(original), encoding="utf-8")
                before = state_path.read_bytes()
                with self.assertRaisesRegex(ValueError, "round identity is immutable"):
                    UPDATER.update_state(
                        state_path, 1,
                        [{"op": "replace", "path": f"/reply_rounds/oa_03_reply/{field}", "value": "changed"}],
                        protect_reply_selection=True,
                    )
                self.assertEqual(state_path.read_bytes(), before)

    def test_generic_cli_rejects_move_copy_from_reply_round_identity(self):
        original = {
            "revision": 1,
            "misc": "unchanged",
            "reply_rounds": {"oa_03_reply": {
                "application_number": "CN2024000001A",
            }},
        }
        for operation in (
            {
                "op": "move",
                "from": "/reply_rounds/oa_03_reply/application_number",
                "path": "/misc",
            },
            {
                "op": "copy",
                "from": "/reply_rounds/oa_03_reply/application_number",
                "path": "/misc",
            },
        ):
            with self.subTest(operation=operation["op"]), tempfile.TemporaryDirectory() as directory:
                state_path = Path(directory) / "workflow_state.json"
                state_path.write_text(json.dumps(original), encoding="utf-8")
                before = state_path.read_bytes()
                with self.assertRaisesRegex(ValueError, "operations require op=add\\|replace\\|remove"):
                    UPDATER.update_state(state_path, 1, [operation], protect_reply_selection=True)
                self.assertEqual(state_path.read_bytes(), before)

    def test_generic_cli_guard_rejects_overlapping_paths_and_terminal_round_rewrites(self):
        state = {
            "tasks": {"reply-review:oa_03": {"status": "completed", "attempts": [{"status": "completed"}]}},
            "reply_rounds": {"oa_03_reply": {
                "status": "completed",
                "selected_case_documents": {"current_claims": {"result_file": "old"}},
                "selected_evidence_recheck": {"judge": {"result_file": "old"}},
                "selected_reply": {"result_file": "old"},
            }},
        }
        forbidden = [
            {"op": "replace", "path": "/tasks/reply-review:oa_03/status/child", "value": "running"},
            {"op": "replace", "path": "/tasks/reply-review:oa_03/selected_attempt/child", "value": "attempt_002"},
            {"op": "replace", "path": "/tasks/reply-review:oa_03/attempts/0/status/child", "value": "running"},
            {"op": "replace", "path": "/reply_rounds/oa_03_reply/selected_reply/result_file", "value": "new"},
            {"op": "replace", "path": "/reply_rounds/oa_03_reply/selected_case_documents", "value": {}},
            {"op": "replace", "path": "/reply_rounds/oa_03_reply/selected_case_documents/current_claims/result_file", "value": "new"},
            {"op": "replace", "path": "/reply_rounds/oa_03_reply/selected_evidence_recheck/judge/result_file", "value": "new"},
            {"op": "remove", "path": "/reply_rounds/oa_03_reply/status"},
            {"op": "replace", "path": "/reply_rounds/oa_03_reply/status", "value": "input_ready"},
            {"op": "replace", "path": "/reply_rounds/oa_03_reply", "value": {"status": "input_ready"}},
        ]
        for operation in forbidden:
            with self.subTest(path=operation["path"]):
                with tempfile.TemporaryDirectory() as directory:
                    state_path = Path(directory) / "workflow_state.json"
                    state_path.write_text(json.dumps({"revision": 1, **state}), encoding="utf-8")
                    before = state_path.read_bytes()
                    with self.assertRaisesRegex(ValueError, "reserved for validate_reply_candidate --apply"):
                        UPDATER.update_state(state_path, 1, [operation], protect_reply_selection=True)
                    self.assertEqual(state_path.read_bytes(), before)
                    self.assertEqual(json.loads(state_path.read_text(encoding="utf-8"))["revision"], 1)

    def test_generic_cli_guard_reserves_all_reply_v1_task_namespaces(self):
        roots = [
            "/tasks/case-document:oa_03:current_claims",
            "/tasks/case-document~1oa_03~1current_claims",
            "/tasks/reply-feature:oa_03",
            "/tasks/reply-feature~1oa_03",
            "/tasks/reply-compare:oa_03:D1",
            "/tasks/reply-compare~1oa_03~1D1",
            "/tasks/reply-judge:oa_03",
            "/tasks/reply-judge~1oa_03",
        ]
        suffixes = ("", "/selected_attempt", "/status", "/attempts", "/attempts/0", "/attempts/0/status")
        for root in roots:
            for suffix in suffixes:
                operation = {"op": "replace", "path": root + suffix, "value": {}}
                with self.subTest(path=operation["path"]):
                    with self.assertRaisesRegex(ValueError, "reserved for validate_reply_candidate --apply"):
                        UPDATER.reject_cli_reply_selection_operations([operation])

    def test_generic_cli_guard_reserves_reply_v1_running_markers_and_preserves_state(self):
        original = {
            "revision": 1,
            "tasks": {"reply-feature:oa_03": {"status": "running"}},
            "running_tasks": [{"task_key": "reply-feature:oa_03", "status": "running"}],
        }
        forbidden = [
            {"op": "remove", "path": "/running_tasks/0"},
            {"op": "replace", "path": "/running_tasks/0", "value": {"task_key": "search"}},
            {"op": "replace", "path": "/running_tasks/0/status", "value": "done"},
            {"op": "replace", "path": "/running_tasks", "value": []},
            {"op": "add", "path": "/running_tasks/-", "value": {"task_key": "reply-judge:oa_03"}},
        ]
        for operation in forbidden:
            with self.subTest(path=operation["path"]):
                with tempfile.TemporaryDirectory() as directory:
                    state_path = Path(directory) / "workflow_state.json"
                    state_path.write_text(json.dumps(original), encoding="utf-8")
                    before = state_path.read_bytes()
                    with self.assertRaisesRegex(ValueError, "running marker is reserved"):
                        UPDATER.update_state(state_path, 1, [operation], protect_reply_selection=True)
                    self.assertEqual(state_path.read_bytes(), before)
                    self.assertEqual(json.loads(state_path.read_text(encoding="utf-8"))["revision"], 1)

    def test_generic_cli_guard_rejects_running_marker_index_shift_transaction(self):
        original = {
            "revision": 1,
            "tasks": {},
            "running_tasks": [{"task_key": "search"}, {"task_key": "reply-feature:oa_03"}],
        }
        operations = [
            {"op": "remove", "path": "/running_tasks/0"},
            {"op": "remove", "path": "/running_tasks/0"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text(json.dumps(original), encoding="utf-8")
            before = state_path.read_bytes()
            with self.assertRaisesRegex(ValueError, "running marker is reserved"):
                UPDATER.update_state(state_path, 1, operations, protect_reply_selection=True)
            self.assertEqual(state_path.read_bytes(), before)
            self.assertEqual(json.loads(state_path.read_text(encoding="utf-8"))["revision"], 1)

    def test_generic_cli_guard_rejects_reply_v1_identity_and_attempt_parents(self):
        original = {
            "revision": 1,
            "tasks": {
                "reply-feature:oa_03": {
                    "agent": "feature",
                    "reply_round_id": "oa_03_reply",
                    "status": "running",
                    "attempts": [{
                        "attempt_id": "attempt_001",
                        "attempt_dir": "attempts/reply_feature_oa_03/attempt_001",
                        "output_file": "attempts/reply_feature_oa_03/attempt_001/result.json",
                        "status": "running",
                        "input_files": [],
                        "artifact_files": [],
                    }],
                }
            },
            "running_tasks": [],
        }
        forbidden_paths = [
            "/tasks/reply-feature:oa_03",
            "/tasks/reply-feature~1oa_03",
            "/tasks/reply-feature:oa_03/agent",
            "/tasks/reply-feature~1oa_03/reply_round_id",
            "/tasks/reply-feature:oa_03/attempts",
            "/tasks/reply-feature~1oa_03/attempts/0",
            "/tasks/reply-feature:oa_03/attempts/-",
            "/tasks/reply-feature:oa_03/attempts/0/attempt_id",
            "/tasks/reply-feature~1oa_03/attempts/0/attempt_dir",
            "/tasks/reply-feature:oa_03/attempts/0/output_file",
            "/tasks/reply-feature:oa_03/attempts/0/delivery_file",
            "/tasks/reply-feature:oa_03/attempts/0/task_key",
            "/tasks/reply-feature:oa_03/attempts/00/attempt_id",
            "/tasks/case-document~1oa_03~1current_claims/agent",
            "/tasks/reply-compare~1oa_03~1D1/attempts/0/output_file",
            "/tasks/reply-judge:oa_03/attempts/0/status/child",
            "/tasks/reply-feature:oa_03/attempts/0/input_files/0/extra",
        ]
        for path in forbidden_paths:
            with self.subTest(path=path):
                with tempfile.TemporaryDirectory() as directory:
                    state_path = Path(directory) / "workflow_state.json"
                    state_path.write_text(json.dumps(original), encoding="utf-8")
                    before = state_path.read_bytes()
                    with self.assertRaisesRegex(ValueError, "Reply V1 task identity/selection"):
                        UPDATER.update_state(
                            state_path, 1,
                            [{"op": "replace", "path": path, "value": {}}],
                            protect_reply_selection=True,
                        )
                    self.assertEqual(state_path.read_bytes(), before)
                    self.assertEqual(json.loads(state_path.read_text(encoding="utf-8"))["revision"], 1)

    def test_running_marker_index_shift_is_rejected_by_guard_function(self):
        state = {
            "running_tasks": [{"task_key": "search"}, {"task_key": "reply-feature:oa_03"}],
        }
        operations = [
            {"op": "remove", "path": "/running_tasks/0"},
            {"op": "remove", "path": "/running_tasks/0"},
        ]
        with self.assertRaisesRegex(ValueError, "running marker is reserved"):
            UPDATER.reject_cli_reply_selection_operations(operations, state)

    def test_checked_candidate_path_can_update_lifecycle_and_marker(self):
        original = {
            "revision": 1,
            "tasks": {
                "reply-feature:oa_03": {
                    "status": "running",
                    "selected_attempt": None,
                    "attempts": [{"status": "running"}],
                }
            },
            "running_tasks": [{"task_key": "reply-feature:oa_03", "status": "running"}],
        }
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text(json.dumps(original), encoding="utf-8")

            revision = UPDATER.update_state_checked(
                state_path,
                1,
                lambda _snapshot: [
                    {"op": "replace", "path": "/tasks/reply-feature:oa_03/status", "value": "completed"},
                    {"op": "replace", "path": "/tasks/reply-feature:oa_03/selected_attempt", "value": "attempt_001"},
                    {"op": "replace", "path": "/tasks/reply-feature:oa_03/attempts/0/status", "value": "completed"},
                    {"op": "remove", "path": "/running_tasks/0"},
                ],
            )
            updated = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(revision, 2)
            self.assertEqual(updated["revision"], 2)
            self.assertEqual(updated["tasks"]["reply-feature:oa_03"]["status"], "completed")
            self.assertEqual(updated["tasks"]["reply-feature:oa_03"]["selected_attempt"], "attempt_001")
            self.assertEqual(updated["running_tasks"], [])

    def test_generic_cli_allows_first_running_result_hash_registration(self):
        original = {
            "revision": 1,
            "tasks": {
                "reply-feature:oa_03": {
                    "agent": "feature",
                    "reply_round_id": "oa_03_reply",
                    "status": "running",
                    "attempts": [{
                        "attempt_id": "attempt_001",
                        "status": "running",
                        "input_files": [],
                        "artifact_files": [],
                        "attempt_dir": "attempts/reply_feature_oa_03/attempt_001",
                        "output_file": "attempts/reply_feature_oa_03/attempt_001/result.json",
                    }],
                }
            },
            "running_tasks": [{
                "task_key": "reply-feature:oa_03",
                "agent": "feature",
                "attempt_id": "attempt_001",
                "attempt_dir": "attempts/reply_feature_oa_03/attempt_001",
                "output_file": "attempts/reply_feature_oa_03/attempt_001/result.json",
                "input_files": [],
                "status": "running",
            }],
        }
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text(json.dumps(original), encoding="utf-8")
            revision = UPDATER.update_state(
                state_path,
                1,
                [
                    {"op": "add", "path": "/tasks/reply-feature:oa_03/attempts/0/result_sha256", "value": "0" * 64},
                ],
                protect_reply_selection=True,
            )
            updated = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(revision, 2)
            self.assertEqual(updated["tasks"]["reply-feature:oa_03"]["attempts"][0]["result_sha256"], "0" * 64)
            before_retry = state_path.read_bytes()
            with self.assertRaisesRegex(ValueError, "metadata"):
                UPDATER.update_state(
                    state_path,
                    2,
                    [{"op": "replace", "path": "/tasks/reply-feature:oa_03/attempts/0/result_sha256", "value": "1" * 64}],
                    protect_reply_selection=True,
                )
            self.assertEqual(state_path.read_bytes(), before_retry)
            state_path.write_text(json.dumps(original), encoding="utf-8")
            before_duplicate = state_path.read_bytes()
            with self.assertRaisesRegex(ValueError, "only once per transaction"):
                UPDATER.update_state(
                    state_path,
                    1,
                    [
                        {"op": "add", "path": "/tasks/reply-feature:oa_03/attempts/0/result_sha256", "value": "0" * 64},
                        {"op": "add", "path": "/tasks/reply-feature:oa_03/attempts/0/result_sha256", "value": "1" * 64},
                    ],
                    protect_reply_selection=True,
                )
            self.assertEqual(state_path.read_bytes(), before_duplicate)

    def test_generic_root_selection_binds_feature_compare_judge_snapshots(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = {}
            for task_key, agent in (("feature", "feature"), ("compare_D1", "compare"), ("judge", "judge")):
                output = root / f"attempts/{task_key}/attempt_001/result.json"
                output.parent.mkdir(parents=True, exist_ok=True)
                payload = {"task_key": task_key, "attempt_id": "attempt_001"}
                if agent == "feature":
                    payload.update({
                        "retrieval_contract_version": 2,
                        "atomic_features": [{"id": "F1", "translation_variants_en": ["one", "two"]}],
                    })
                output.write_text(json.dumps(payload), encoding="utf-8")
                tasks[task_key] = {
                    "agent": agent,
                    "status": "completed",
                    "attempts": [{
                        "attempt_id": "attempt_001",
                        "status": "completed",
                        "attempt_dir": str(output.parent.relative_to(root)),
                        "output_file": str(output.relative_to(root)),
                        "result_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
                    }],
                }
            state_path = root / "workflow_state.json"
            state_path.write_text(json.dumps({"revision": 1, "tasks": tasks}), encoding="utf-8")
            operations = [{
                "op": "add",
                "path": f"/tasks/{task_key}/selected_attempt",
                "value": "attempt_001",
            } for task_key in tasks]

            self.assertEqual(
                UPDATER.update_state(state_path, 1, operations, protect_reply_selection=True),
                2,
            )
            updated = json.loads(state_path.read_text(encoding="utf-8"))
            for task_key in tasks:
                attempt = updated["tasks"][task_key]["attempts"][0]
                snapshot = attempt["result_snapshot_file"]
                self.assertEqual(snapshot, f".reply-snapshots/{attempt['result_sha256']}.json")
                self.assertEqual((root / snapshot).read_bytes(), (root / attempt["output_file"]).read_bytes())

    def test_generic_root_selection_snapshot_validation_is_atomic(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "attempts/feature/attempt_001/result.json"
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(
                json.dumps({
                    "task_key": "feature",
                    "attempt_id": "attempt_001",
                    "retrieval_contract_version": 2,
                    "atomic_features": [{"id": "F1", "translation_variants_en": ["one", "two"]}],
                }),
                encoding="utf-8",
            )
            state_path = root / "workflow_state.json"
            state_path.write_text(json.dumps({
                "revision": 1,
                "tasks": {"feature": {
                    "agent": "feature", "status": "completed",
                    "attempts": [{
                        "attempt_id": "attempt_001", "status": "completed",
                        "attempt_dir": "attempts/feature/attempt_001",
                        "output_file": "attempts/feature/attempt_001/result.json",
                        "result_sha256": "0" * 64,
                    }],
                }},
            }), encoding="utf-8")
            before_state = state_path.read_bytes()
            before_snapshots = set((root / ".reply-snapshots").glob("*") if (root / ".reply-snapshots").is_dir() else ())
            with self.assertRaisesRegex(ValueError, "result SHA-256 mismatch"):
                UPDATER.update_state(
                    state_path,
                    1,
                    [{"op": "add", "path": "/tasks/feature/selected_attempt", "value": "attempt_001"}],
                    protect_reply_selection=True,
                )
            self.assertEqual(state_path.read_bytes(), before_state)
            after_snapshots = set((root / ".reply-snapshots").glob("*") if (root / ".reply-snapshots").is_dir() else ())
            self.assertEqual(after_snapshots, before_snapshots)

    def test_generic_root_selection_preflights_feature_result(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "attempts/feature/attempt_001/result.json"
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(
                json.dumps({
                    "task_key": "feature",
                    "attempt_id": "attempt_001",
                    "retrieval_contract_version": 2,
                    "atomic_features": [{"id": "F1", "translation_variants_en": ["one"]}],
                }),
                encoding="utf-8",
            )
            state_path = root / "workflow_state.json"
            state_path.write_text(json.dumps({
                "revision": 1,
                "tasks": {"feature": {
                    "agent": "feature", "status": "running", "selected_attempt": None,
                    "attempts": [{
                        "attempt_id": "attempt_001", "status": "running",
                        "attempt_dir": "attempts/feature/attempt_001",
                        "output_file": "attempts/feature/attempt_001/result.json",
                        "result_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
                    }],
                }},
            }), encoding="utf-8")
            before = state_path.read_bytes()
            with self.assertRaisesRegex(ValueError, "Feature candidate failed validation"):
                UPDATER.update_state(
                    state_path,
                    1,
                    [
                        {"op": "replace", "path": "/tasks/feature/attempts/0/status", "value": "completed"},
                        {"op": "replace", "path": "/tasks/feature/status", "value": "completed"},
                        {"op": "add", "path": "/tasks/feature/selected_attempt", "value": "attempt_001"},
                    ],
                    protect_reply_selection=True,
                )
            self.assertEqual(state_path.read_bytes(), before)

    def test_generic_root_selection_allows_feature_warnings_but_rejects_hard_errors(self):
        def build_workspace(root, *, bad_anchor=False):
            claim = {
                "claim_number": 1,
                "type": "independent",
                "category": "method",
                "text": "数据聚合",
            }
            task_info = {
                "task_id": "CN123A",
                "publication_number": "CN123A",
                "claims": [claim],
            }
            task_info_path = root / "task_info.json"
            task_info_path.write_text(
                json.dumps(task_info, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
            output = root / "attempts/feature/attempt_001/result.json"
            output.parent.mkdir(parents=True, exist_ok=True)
            feature = {
                "id": "F1",
                "source_claim": 1,
                "source_claim_type": "independent",
                "source_claim_category": "method",
                "claim_quote": claim["text"],
                "claim_anchor": {"start": 0, "end": 3 if bad_anchor else len(claim["text"])},
                "feature_cn": claim["text"],
                "feature_en": "data aggregation",
                "feature_native_en": "data aggregation",
                "synonyms_cn": ["数据汇总"],
                "key_terms_cn": ["数据统计"],
                "synonyms_en": ["data aggregation"],
                "translation_variants_en": ["data aggregation"],
                "key_terms_en": ["data"],
                "is_essential": True,
            }
            result = {
                "retrieval_contract_version": 3,
                "feature_scope": "claim_only",
                "task_id": "CN123A",
                "task_key": "feature",
                "attempt_id": "attempt_001",
                "publication_number": "CN123A",
                "task_info_file": "task_info.json",
                "task_info_sha256": hashlib.sha256(task_info_path.read_bytes()).hexdigest(),
                "claims_sha256": hashlib.sha256(
                    json.dumps(
                        task_info["claims"],
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8")
                ).hexdigest(),
                "atomic_features": [feature],
                "claim_feature_sets": [{
                    "claim_number": 1,
                    "own_feature_ids": ["F1"],
                    "inherited_feature_ids": [],
                    "necessary_feature_ids": ["F1"],
                }],
            }
            output.write_text(
                json.dumps(result, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
            output_hash = hashlib.sha256(output.read_bytes()).hexdigest()
            state_path = root / "workflow_state.json"
            state_path.write_text(json.dumps({
                "revision": 1,
                "tasks": {"feature": {
                    "agent": "feature",
                    "status": "completed",
                    "selected_attempt": None,
                    "attempts": [{
                        "attempt_id": "attempt_001",
                        "status": "completed",
                        "attempt_dir": "attempts/feature/attempt_001",
                        "output_file": "attempts/feature/attempt_001/result.json",
                        "input_files": ["task_info.json"],
                        "artifact_files": [],
                        "result_sha256": output_hash,
                    }],
                }},
            }), encoding="utf-8")
            return state_path

        with tempfile.TemporaryDirectory() as directory:
            state_path = build_workspace(Path(directory))
            revision = UPDATER.update_state(
                state_path,
                1,
                [{"op": "add", "path": "/tasks/feature/selected_attempt", "value": "attempt_001"}],
                protect_reply_selection=True,
            )
            self.assertEqual(revision, 2)
            updated = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(updated["tasks"]["feature"]["selected_attempt"], "attempt_001")
            self.assertIn(
                "result_snapshot_file",
                updated["tasks"]["feature"]["attempts"][0],
            )

        with tempfile.TemporaryDirectory() as directory:
            state_path = build_workspace(Path(directory), bad_anchor=True)
            before = state_path.read_bytes()
            with self.assertRaisesRegex(ValueError, "Feature candidate failed validation"):
                UPDATER.update_state(
                    state_path,
                    1,
                    [{"op": "add", "path": "/tasks/feature/selected_attempt", "value": "attempt_001"}],
                    protect_reply_selection=True,
                )
            self.assertEqual(state_path.read_bytes(), before)

    def test_user_can_copy_and_accept_feature_past_automatic_attempt_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "attempts/feature/attempt_001/result.json"
            copied = root / "attempts/feature/attempt_003/result.json"
            source.parent.mkdir(parents=True, exist_ok=True)
            copied.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "task_key": "feature",
                "attempt_id": "attempt_001",
                "retrieval_contract_version": 2,
                "atomic_features": [{"id": "F1", "translation_variants_en": ["one"]}],
            }
            source.write_text(json.dumps(payload), encoding="utf-8")
            payload["attempt_id"] = "attempt_003"
            copied.write_text(json.dumps(payload), encoding="utf-8")
            source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
            copied_hash = hashlib.sha256(copied.read_bytes()).hexdigest()
            state_path = root / "workflow_state.json"
            state_path.write_text(json.dumps({
                "revision": 1,
                "tasks": {"feature": {
                    "agent": "feature", "status": "failed", "selected_attempt": None,
                    "attempts": [
                        {
                            "attempt_id": "attempt_001", "status": "failed",
                            "attempt_dir": "attempts/feature/attempt_001",
                            "output_file": "attempts/feature/attempt_001/result.json",
                            "input_files": ["task_info.json"], "artifact_files": [],
                            "result_sha256": source_hash,
                        },
                        {
                            "attempt_id": "attempt_002", "status": "interrupted",
                            "attempt_dir": "attempts/feature/attempt_002",
                            "output_file": "attempts/feature/attempt_002/result.json",
                            "input_files": ["task_info.json"], "artifact_files": [],
                        },
                    ],
                }},
            }), encoding="utf-8")
            accepted = {
                "attempt_id": "attempt_003", "status": "completed",
                "attempt_dir": "attempts/feature/attempt_003",
                "output_file": "attempts/feature/attempt_003/result.json",
                "input_files": ["task_info.json"], "artifact_files": [],
                "result_sha256": copied_hash,
                "copied_from_attempt_id": "attempt_001",
                "copied_from_result_sha256": source_hash,
                "user_authorized_override": {
                    "authorized_by": "user",
                    "scope": ["retry_limit", "attempt_copy", "manual_accept"],
                    "reason": "accept attempt_001 directly",
                    "executor": "coordinator",
                },
            }

            self.assertEqual(UPDATER.update_state(
                state_path,
                1,
                [
                    {"op": "add", "path": "/tasks/feature/attempts/-", "value": accepted},
                    {"op": "replace", "path": "/tasks/feature/status", "value": "completed"},
                    {"op": "replace", "path": "/tasks/feature/selected_attempt", "value": "attempt_003"},
                ],
                protect_reply_selection=True,
            ), 2)
            updated = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(updated["tasks"]["feature"]["selected_attempt"], "attempt_003")
            self.assertIn("result_snapshot_file", updated["tasks"]["feature"]["attempts"][2])

    def test_generic_root_selection_rejects_failed_or_interrupted_attempt_revival(self):
        for status in ("failed", "interrupted"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                output = root / "attempts/feature/attempt_001/result.json"
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_text(json.dumps({
                    "task_key": "feature",
                    "attempt_id": "attempt_001",
                    "retrieval_contract_version": 2,
                    "atomic_features": [{"id": "F1", "translation_variants_en": ["one", "two"]}],
                }), encoding="utf-8")
                state_path = root / "workflow_state.json"
                state_path.write_text(json.dumps({
                    "revision": 1,
                    "tasks": {"feature": {
                        "agent": "feature", "status": "failed", "selected_attempt": None,
                        "attempts": [{
                            "attempt_id": "attempt_001", "status": status,
                            "attempt_dir": "attempts/feature/attempt_001",
                            "output_file": "attempts/feature/attempt_001/result.json",
                            "result_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
                        }],
                    }},
                }), encoding="utf-8")
                before = state_path.read_bytes()
                operations = [
                    {"op": "replace", "path": "/tasks/feature/attempts/0/status", "value": "completed"},
                    {"op": "replace", "path": "/tasks/feature/status", "value": "completed"},
                    {"op": "add", "path": "/tasks/feature/selected_attempt", "value": "attempt_001"},
                ]
                message = (
                    "failed attempts are immutable"
                    if status == "failed"
                    else "interrupted attempts may only remain interrupted"
                )
                with self.assertRaisesRegex(ValueError, message):
                    UPDATER.update_state(state_path, 1, operations, protect_reply_selection=True)
                self.assertEqual(state_path.read_bytes(), before)

    def test_user_can_revalidate_unchanged_search_after_validator_fix(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "attempts/search_round_001/attempt_001/result.json"
            output.parent.mkdir(parents=True)
            query = lambda purpose, source, terms, term_source, cql: {
                "purpose": purpose, "expression_source": source,
                "basis_feature_ids": ["F1"],
                "term_groups": [{"terms": terms, "source": term_source}],
                "mandatory_terms_not_in_feature": [], "cql": cql,
                "total_results": 1, "accepted": True,
            }
            result = {
                "task_key": "search:round_001", "attempt_id": "attempt_001",
                "round_id": "round_001", "retrieval_contract_version": 2,
                "search_goal": "novelty_search",
                "search_queries": {"epo": [
                    query("machine_translation_proximity", "translation_variants_en", ["form"], "F1.translation_variants_en", "ta=form"),
                    query("native_expression_proximity", "feature_native_en+synonyms_en", ["interface"], "F1.feature_native_en", "ta=interfac*"),
                    query("functional_chain", "atomic_features", ["generating"], "F1.feature_native_en", "ta=generat*"),
                ]},
                "query_diversity": {
                    "machine_translation_track_attempted": True,
                    "native_expression_track_attempted": True,
                    "functional_chain_track_attempted": True,
                    "claim_scope_recall_query_present": True,
                    "narrowing_terms_required_by_all_accepted_queries": [],
                },
            }
            output.write_text(json.dumps(result), encoding="utf-8")
            state_path = root / "workflow_state.json"
            attempt = {
                "attempt_id": "attempt_001", "status": "failed",
                "attempt_dir": "attempts/search_round_001/attempt_001",
                "output_file": "attempts/search_round_001/attempt_001/result.json",
                "input_files": [], "artifact_files": [],
                "result_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
                "reason": "workflow_contract_validation_failed_search_query_term_cql_mismatch",
            }
            state_path.write_text(json.dumps({
                "revision": 1, "running_tasks": [],
                "tasks": {"search:round_001": {
                    "agent": "search", "status": "failed", "selected_attempt": None,
                    "attempts": [attempt],
                }},
            }), encoding="utf-8")
            override = {
                "authorized_by": "user", "scope": ["validator_revalidation"],
                "reason": "accept valid wildcard CQL after validator fix",
                "executor": "coordinator",
            }
            revision = UPDATER.update_state(state_path, 1, [
                {"op": "replace", "path": "/tasks/search:round_001/attempts/0/status", "value": "completed"},
                {"op": "add", "path": "/tasks/search:round_001/attempts/0/user_authorized_override", "value": override},
                {"op": "replace", "path": "/tasks/search:round_001/status", "value": "completed"},
                {"op": "replace", "path": "/tasks/search:round_001/selected_attempt", "value": "attempt_001"},
            ])
            updated = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(revision, 2)
            self.assertEqual(updated["tasks"]["search:round_001"]["selected_attempt"], "attempt_001")
            self.assertEqual(updated["tasks"]["search:round_001"]["attempts"][0]["status"], "completed")

    def test_generic_patch_cannot_revive_failed_attempt_in_two_transactions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "attempts/feature/attempt_001/result.json"
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps({"task_key": "feature", "attempt_id": "attempt_001"}), encoding="utf-8")
            state_path = root / "workflow_state.json"
            state_path.write_text(json.dumps({
                "revision": 1,
                "tasks": {"feature": {
                    "agent": "feature", "status": "failed", "selected_attempt": None,
                    "attempts": [{
                        "attempt_id": "attempt_001", "status": "failed",
                        "attempt_dir": "attempts/feature/attempt_001",
                        "output_file": "attempts/feature/attempt_001/result.json",
                    }],
                }},
            }), encoding="utf-8")
            before = state_path.read_bytes()
            with self.assertRaisesRegex(ValueError, "failed attempts are immutable"):
                UPDATER.update_state(
                    state_path,
                    1,
                    [{"op": "replace", "path": "/tasks/feature/attempts/0/status", "value": "completed"}],
                )
            self.assertEqual(state_path.read_bytes(), before)

            with self.assertRaisesRegex(ValueError, "selected attempt is incomplete"):
                UPDATER.update_state(
                    state_path,
                    1,
                    [
                        {"op": "replace", "path": "/tasks/feature/status", "value": "completed"},
                        {"op": "add", "path": "/tasks/feature/selected_attempt", "value": "attempt_001"},
                    ],
                )
            self.assertEqual(state_path.read_bytes(), before)

    def test_generic_patch_allows_interrupted_attempt_to_become_late_completed(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text(json.dumps({
                "revision": 1,
                "tasks": {"feature": {
                    "attempts": [{"attempt_id": "attempt_001", "status": "interrupted"}],
                }},
            }), encoding="utf-8")

            self.assertEqual(
                UPDATER.update_state(
                    state_path,
                    1,
                    [{"op": "replace", "path": "/tasks/feature/attempts/0/status", "value": "late_completed"}],
                ),
                2,
            )
            updated = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(updated["tasks"]["feature"]["attempts"][0]["status"], "late_completed")

    def test_prelaunch_attempt_can_be_superseded_only_by_checked_transition(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = root / "workflow_state.json"
            state_path.write_text(json.dumps({
                "revision": 1,
                "tasks": {"compare_D1": {
                    "agent": "compare",
                    "status": "completed",
                    "selected_attempt": "attempt_003",
                    "attempts": [
                        {
                            "attempt_id": "attempt_002",
                            "status": "interrupted",
                            "attempt_dir": "attempts/compare_D1/attempt_002",
                            "output_file": "attempts/compare_D1/attempt_002/result.json",
                            "input_files": ["task_info.json"],
                            "artifact_files": [],
                            "error_code": "CONTRACT_CORRECTION_NOT_STARTED",
                            "reason": "pre-registered without runtime",
                            "recovery_marker": {
                                "task_key": "compare_D1",
                                "agent": "compare",
                                "attempt_id": "attempt_002",
                                "attempt_dir": "attempts/compare_D1/attempt_002",
                                "output_file": "attempts/compare_D1/attempt_002/result.json",
                                "input_files": ["task_info.json"],
                                "status": "running",
                            },
                        },
                        {
                            "attempt_id": "attempt_003",
                            "status": "completed",
                            "attempt_dir": "attempts/compare_D1/attempt_003",
                            "output_file": "attempts/compare_D1/attempt_003/result.json",
                            "input_files": ["task_info.json"],
                            "artifact_files": [],
                        },
                    ],
                }},
                "running_tasks": [],
            }), encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "interrupted attempts may only remain interrupted"):
                UPDATER.update_state(
                    state_path,
                    1,
                    [{"op": "replace", "path": "/tasks/compare_D1/attempts/0/status", "value": "superseded"}],
                )

            revision = UPDATER.supersede_prelaunch_attempt(
                state_path,
                1,
                "compare_D1",
                "attempt_002",
                "attempt_003",
                "Pre-registered without runtime; superseded before invocation.",
                "User authorized contract correction for the selected successor.",
            )
            self.assertEqual(revision, 2)
            updated = json.loads(state_path.read_text(encoding="utf-8"))
            attempt = updated["tasks"]["compare_D1"]["attempts"][0]
            self.assertEqual(attempt["status"], "superseded")
            self.assertEqual(attempt["superseded_by_attempt"], "attempt_003")
            self.assertNotIn("result_sha256", attempt)
            self.assertEqual(
                set(attempt["supersession_authorization"]["scope"]),
                {"attempt_supersession", "contract_correction"},
            )

    def test_prelaunch_supersession_rejects_existing_result(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "attempts/compare_D1/attempt_002/result.json"
            output.parent.mkdir(parents=True)
            output.write_text("{}", encoding="utf-8")
            state_path = root / "workflow_state.json"
            state_path.write_text(json.dumps({
                "revision": 1,
                "tasks": {"compare_D1": {
                    "agent": "compare",
                    "status": "completed",
                    "selected_attempt": "attempt_003",
                    "attempts": [
                        {
                            "attempt_id": "attempt_002",
                            "status": "interrupted",
                            "attempt_dir": "attempts/compare_D1/attempt_002",
                            "output_file": "attempts/compare_D1/attempt_002/result.json",
                            "input_files": [],
                            "artifact_files": [],
                            "error_code": "CONTRACT_CORRECTION_NOT_STARTED",
                        },
                        {
                            "attempt_id": "attempt_003",
                            "status": "completed",
                            "attempt_dir": "attempts/compare_D1/attempt_003",
                            "output_file": "attempts/compare_D1/attempt_003/result.json",
                            "input_files": [],
                            "artifact_files": [],
                        },
                    ],
                }},
                "running_tasks": [],
            }), encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "no formal result file"):
                UPDATER.supersede_prelaunch_attempt(
                    state_path,
                    1,
                    "compare_D1",
                    "attempt_002",
                    "attempt_003",
                    "Pre-registered without runtime; superseded before invocation.",
                    "User authorized contract correction for the selected successor.",
                )

    def test_generic_patch_cannot_revive_failed_attempt_through_parent_paths(self):
        for path, value in (
            (
                "/tasks/feature/attempts/0",
                {"attempt_id": "attempt_001", "status": "completed"},
            ),
            (
                "/tasks/feature/attempts",
                [{"attempt_id": "attempt_001", "status": "completed"}],
            ),
            (
                "/tasks/feature",
                {
                    "agent": "feature",
                    "status": "completed",
                    "selected_attempt": "attempt_001",
                    "attempts": [{"attempt_id": "attempt_001", "status": "completed"}],
                },
            ),
        ):
            with self.subTest(path=path), tempfile.TemporaryDirectory() as directory:
                state_path = Path(directory) / "workflow_state.json"
                state_path.write_text(json.dumps({
                    "revision": 1,
                    "tasks": {"feature": {
                        "agent": "feature", "status": "failed", "selected_attempt": None,
                        "attempts": [{"attempt_id": "attempt_001", "status": "failed"}],
                    }},
                }), encoding="utf-8")
                before = state_path.read_bytes()
                with self.assertRaisesRegex(ValueError, "failed attempts are immutable"):
                    UPDATER.update_state(state_path, 1, [{"op": "replace", "path": path, "value": value}])
                self.assertEqual(state_path.read_bytes(), before)

    def test_generic_root_selection_requires_output_inside_attempt_dir(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            attempt_dir = root / "attempts/feature/attempt_001"
            attempt_dir.mkdir(parents=True)
            output = attempt_dir / "result.json"
            payload = {"task_key": "feature", "attempt_id": "attempt_001"}
            output.write_text(json.dumps(payload), encoding="utf-8")
            other = root / "attempts/feature/other/result.json"
            other.parent.mkdir(parents=True)
            other.write_bytes(output.read_bytes())
            another_attempt = root / "attempts/feature/attempt_002/result.json"
            another_attempt.parent.mkdir(parents=True)
            another_attempt.write_bytes(output.read_bytes())
            symlink = attempt_dir / "symlink.json"
            symlink.symlink_to(output)
            hardlink = attempt_dir / "hardlink.json"
            os.link(output, hardlink)
            output_hash = hashlib.sha256(output.read_bytes()).hexdigest()
            base = {
                "revision": 1,
                "tasks": {"feature": {
                    "agent": "feature", "status": "completed",
                    "attempts": [{
                        "attempt_id": "attempt_001", "status": "completed",
                        "attempt_dir": "attempts/feature/attempt_001",
                        "output_file": "attempts/feature/attempt_001/result.json",
                        "result_sha256": output_hash,
                    }],
                }},
            }
            cases = {
                "sibling": "attempts/feature/other/result.json",
                "another_attempt": "attempts/feature/attempt_002/result.json",
                "attempt_dir": "attempts/feature/attempt_001",
                "parent_traversal": "attempts/feature/attempt_001/../attempt_002/result.json",
                "absolute": str(other.resolve()),
                "symlink": str(symlink.relative_to(root)),
                "hardlink": str(hardlink.relative_to(root)),
                "dot_prefix": "./attempts/feature/attempt_001/result.json",
                "dot_component": "attempts/feature/attempt_001/./result.json",
                "double_slash": "attempts//feature/attempt_001/result.json",
                "trailing_slash": "attempts/feature/attempt_001/result.json/",
                "backslash": "attempts\\feature\\attempt_001\\result.json",
                "windows_drive": "C:/attempts/feature/attempt_001/result.json",
            }
            for label, output_file in cases.items():
                with self.subTest(path=label):
                    state_path = root / "workflow_state.json"
                    state_path.write_text(json.dumps(base), encoding="utf-8")
                    before_state = state_path.read_bytes()
                    before_snapshots = set(
                        (root / ".reply-snapshots").glob("*")
                        if (root / ".reply-snapshots").is_dir() else ()
                    )
                    current = json.loads(before_state)
                    current["tasks"]["feature"]["attempts"][0]["output_file"] = output_file
                    state_path.write_text(json.dumps(current), encoding="utf-8")
                    before_state = state_path.read_bytes()
                    with self.assertRaises(ValueError):
                        UPDATER.update_state(
                            state_path,
                            1,
                            [{
                                "op": "add",
                                "path": "/tasks/feature/selected_attempt",
                                "value": "attempt_001",
                            }],
                            protect_reply_selection=True,
                        )
                    self.assertEqual(state_path.read_bytes(), before_state)
                    after_snapshots = set(
                        (root / ".reply-snapshots").glob("*")
                        if (root / ".reply-snapshots").is_dir() else ()
                    )
                    self.assertEqual(after_snapshots, before_snapshots)

    def test_generic_root_selection_publish_failure_removes_unreferenced_snapshots(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "attempts/feature/attempt_001/result.json"
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(
                json.dumps({
                    "task_key": "feature",
                    "attempt_id": "attempt_001",
                    "retrieval_contract_version": 2,
                    "atomic_features": [{"id": "F1", "translation_variants_en": ["one", "two"]}],
                }),
                encoding="utf-8",
            )
            state_path = root / "workflow_state.json"
            state_path.write_text(json.dumps({
                "revision": 1,
                "tasks": {"feature": {
                    "agent": "feature", "status": "completed",
                    "attempts": [{
                        "attempt_id": "attempt_001", "status": "completed",
                        "attempt_dir": "attempts/feature/attempt_001",
                        "output_file": "attempts/feature/attempt_001/result.json",
                        "result_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
                    }],
                }},
            }), encoding="utf-8")
            before_state = state_path.read_bytes()
            before_snapshots = set((root / ".reply-snapshots").glob("*") if (root / ".reply-snapshots").is_dir() else ())

            def fail_before_publish():
                raise OSError("injected publish failure")

            with self.assertRaisesRegex(OSError, "injected publish failure"):
                UPDATER.update_state_checked(
                    state_path,
                    1,
                    lambda _snapshot: [{
                        "op": "add",
                        "path": "/tasks/feature/selected_attempt",
                        "value": "attempt_001",
                    }],
                    before_replace=fail_before_publish,
                )

            self.assertEqual(state_path.read_bytes(), before_state)
            after_snapshots = set((root / ".reply-snapshots").glob("*") if (root / ".reply-snapshots").is_dir() else ())
            self.assertEqual(after_snapshots, before_snapshots)

    def test_generic_cli_rejects_reply_metadata_without_state_change(self):
        base = {
            "revision": 1,
            "tasks": {"reply-feature:oa_03": {
                "agent": "feature", "reply_round_id": "oa_03_reply", "status": "running",
                "attempts": [{
                    "attempt_id": "attempt_001", "status": "running",
                    "attempt_dir": "attempts/reply_feature_oa_03/attempt_001",
                    "output_file": "attempts/reply_feature_oa_03/attempt_001/result.json",
                    "input_files": [], "artifact_files": [],
                }],
            }},
            "running_tasks": [{
                "task_key": "reply-feature:oa_03", "agent": "feature", "attempt_id": "attempt_001",
                "attempt_dir": "attempts/reply_feature_oa_03/attempt_001",
                "output_file": "attempts/reply_feature_oa_03/attempt_001/result.json",
                "input_files": [], "status": "running",
            }],
        }
        forbidden = [
            {"op": "add", "path": "/tasks/reply-feature:oa_03/attempts/0/input_files/-", "value": "x"},
            {"op": "add", "path": "/tasks/reply-feature:oa_03/attempts/0/artifact_files/-", "value": "x"},
            {"op": "add", "path": "/tasks/reply-feature:oa_03/attempts/0/claim_anchor_sha256", "value": "0" * 64},
        ]
        for operation in forbidden:
            with self.subTest(path=operation["path"]):
                with tempfile.TemporaryDirectory() as directory:
                    state_path = Path(directory) / "workflow_state.json"
                    state_path.write_text(json.dumps(base), encoding="utf-8")
                    before = state_path.read_bytes()
                    with self.assertRaisesRegex(ValueError, "metadata"):
                        UPDATER.update_state(state_path, 1, [operation], protect_reply_selection=True)
                    self.assertEqual(state_path.read_bytes(), before)

        operation = {"op": "add", "path": "/tasks/reply-feature:oa_03/attempts/0/result_sha256", "value": "0" * 64}
        for task_status, attempt_status, selected_attempt in [
            ("completed", "completed", "attempt_001"),
            ("interrupted", "interrupted", None),
            ("failed", "failed", None),
        ]:
            with self.subTest(task_status=task_status):
                historical = json.loads(json.dumps(base))
                historical["tasks"]["reply-feature:oa_03"].update(
                    {"status": task_status, "selected_attempt": selected_attempt}
                )
                historical["tasks"]["reply-feature:oa_03"]["attempts"][0]["status"] = attempt_status
                with tempfile.TemporaryDirectory() as directory:
                    state_path = Path(directory) / "workflow_state.json"
                    state_path.write_text(json.dumps(historical), encoding="utf-8")
                    before = state_path.read_bytes()
                    with self.assertRaisesRegex(ValueError, "metadata"):
                        UPDATER.update_state(state_path, 1, [operation], protect_reply_selection=True)
                    self.assertEqual(state_path.read_bytes(), before)

        mismatched = json.loads(json.dumps(base))
        mismatched["running_tasks"][0]["input_files"] = ["desync"]
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "workflow_state.json"
            state_path.write_text(json.dumps(mismatched), encoding="utf-8")
            before = state_path.read_bytes()
            with self.assertRaisesRegex(ValueError, "metadata"):
                UPDATER.update_state(state_path, 1, [operation], protect_reply_selection=True)
            self.assertEqual(state_path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
