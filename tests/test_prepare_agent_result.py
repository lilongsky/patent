import contextlib
import hashlib
import importlib.util
import io
import json
import os
import queue
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "prepare_agent_result.py"
SPEC = importlib.util.spec_from_file_location("prepare_agent_result_test_module", SCRIPT)
assert SPEC and SPEC.loader
PREPARE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PREPARE)
CF_SPEC = importlib.util.spec_from_file_location(
    "prepare_agent_result_cf_fixture", ROOT / "tests" / "test_cf_top_level_contract.py"
)
assert CF_SPEC and CF_SPEC.loader
CF_FIXTURE = importlib.util.module_from_spec(CF_SPEC)
CF_SPEC.loader.exec_module(CF_FIXTURE)
WF_SPEC = importlib.util.spec_from_file_location(
    "prepare_agent_result_workflow_fixture", ROOT / "tests" / "test_validate_workflow_contract.py"
)
assert WF_SPEC and WF_SPEC.loader
WF_FIXTURE = importlib.util.module_from_spec(WF_SPEC)
WF_SPEC.loader.exec_module(WF_FIXTURE)
BATCH_SPEC = importlib.util.spec_from_file_location(
    "prepare_agent_result_batch_helper", ROOT / "scripts" / "prepare_screen_batch.py"
)
assert BATCH_SPEC and BATCH_SPEC.loader
BATCH = importlib.util.module_from_spec(BATCH_SPEC)
BATCH_SPEC.loader.exec_module(BATCH)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class PrepareAgentResultTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.mkdtemp(prefix="prepare-agent-result-")
        self.root = Path(self.temp)
        self.attempt_dir = self.root / "attempts" / "feature" / "attempt_001"
        self.input_path = self.root / "task_info.json"
        self.input_path.write_text(json.dumps({"task_id": "T1", "claims": []}) + "\n", encoding="utf-8")
        self.state_path = self.root / "workflow_state.json"
        attempt = {
            "attempt_id": "attempt_001",
            "status": "running",
            "attempt_dir": "attempts/feature/attempt_001",
            "output_file": "attempts/feature/attempt_001/result.json",
            "input_files": ["task_info.json"],
            "artifact_files": [],
            "runtime_task_id": "runtime-feature-001",
            "runtime_generation": 1,
        }
        marker = {
            "task_key": "feature",
            "agent": "feature",
            "attempt_id": "attempt_001",
            "attempt_dir": attempt["attempt_dir"],
            "output_file": attempt["output_file"],
            "input_files": ["task_info.json"],
            "runtime_task_id": attempt["runtime_task_id"],
            "runtime_generation": attempt["runtime_generation"],
            "status": "running",
        }
        self.state = {
            "revision": 1,
            "tasks": {"feature": {"agent": "feature", "status": "running", "selected_attempt": None, "attempts": [attempt]}},
            "running_tasks": [marker],
        }
        self.state_path.write_text(json.dumps(self.state, indent=2) + "\n", encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.temp, ignore_errors=True)

    def call_for(self, root, task_key, attempt_id, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = PREPARE.main(["--task", str(root), "--task-key", task_key, "--attempt-id", attempt_id, *args])
        return code, json.loads(output.getvalue())

    def call(self, *args):
        return self.call_for(self.root, "feature", "attempt_001", *args)

    def call_bounded(self, function, timeout=2.0):
        results = queue.Queue()

        def run():
            try:
                results.put((True, function()))
            except BaseException as exc:  # surfaced in the test thread
                results.put((False, exc))

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(timeout)
        self.assertFalse(thread.is_alive(), "operation deadlocked on workflow_state lock")
        ok, value = results.get_nowait()
        if not ok:
            raise value
        return value

    @contextlib.contextmanager
    def instant_binding_timeout(self):
        """Exercise the bounded missing-binding wait without wall-clock sleep."""
        clock = [0.0]

        def monotonic():
            return clock[0]

        def sleep(_seconds):
            clock[0] = PREPARE.INIT_BINDING_WAIT_SECONDS

        with mock.patch.object(PREPARE.time, "monotonic", side_effect=monotonic), mock.patch.object(
            PREPARE.time, "sleep", side_effect=sleep
        ):
            yield

    @contextlib.contextmanager
    def minimal_contract(self, *, agent="feature", task_regex="^feature$", authoritative=None, template_id="test.minimal"):
        entry = {
            "id": template_id,
            "path": "ignored.json",
            "selector": {
                "task_agent": agent,
                "task_key_regex": task_regex,
                "authoritative": authoritative or [],
            },
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["task_key", "attempt_id", "value"],
                "properties": {
                    "task_key": {"type": "string"},
                    "attempt_id": {"type": "string"},
                    "value": {"type": "string"},
                },
            },
        }
        catalog = {"schema": "test", "templates": [entry], "$defs": {}}
        template = b'{"task_key":"__REQUIRED__","attempt_id":"__REQUIRED__","value":"__REQUIRED__"}\n'
        with mock.patch.object(PREPARE, "_load_catalog", return_value=catalog), mock.patch.object(PREPARE, "_validate_template", return_value=template):
            yield entry

    def test_init_is_no_replace(self):
        code, receipt = self.call("--init")
        self.assertEqual(code, 0)
        self.assertEqual(receipt["status"], "initialized")
        self.assertEqual(receipt["template_id"], "feature.root.v3")
        self.assertTrue(self.attempt_dir.is_dir())
        draft = self.attempt_dir / "result.preflight.json"
        before = draft.read_bytes()
        code, receipt = self.call("--init")
        self.assertNotEqual(code, 0)
        self.assertEqual(receipt["status"], "fatal")
        self.assertEqual(before, draft.read_bytes())

    def test_init_prefills_identity_and_hashes_without_loading_body_into_receipt(self):
        claims = [{"number": 1, "text": "一种处理方法。" * 10000}]
        info = {"task_id": "T1", "publication_number": "CN123456789A", "claims": claims}
        self.input_path.write_text(json.dumps(info, ensure_ascii=False, indent=2) + "\n")
        state_before = self.state_path.read_bytes()
        code, receipt = self.call("--init")
        self.assertEqual(code, 0)
        draft = json.loads((self.attempt_dir / "result.preflight.json").read_text())
        self.assertEqual(draft["task_key"], "feature")
        self.assertEqual(draft["attempt_id"], "attempt_001")
        self.assertEqual(draft["task_id"], "T1")
        self.assertEqual(draft["task_info_file"], "task_info.json")
        self.assertEqual(draft["task_info_sha256"], digest(self.input_path.read_bytes()))
        expected_claims = digest(json.dumps(claims, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())
        self.assertEqual(draft["claims_sha256"], expected_claims)
        self.assertEqual(draft["atomic_features"][0]["claim_quote"], "__REQUIRED__")
        inventory = receipt["input_inventory"]
        self.assertEqual(inventory["files"], [{"path": "task_info.json", "sha256": draft["task_info_sha256"], "bytes": self.input_path.stat().st_size}])
        self.assertFalse(inventory["content_included"])
        self.assertFalse(inventory["context_fit_assessed"])
        self.assertEqual(inventory["total_bytes"], self.input_path.stat().st_size)
        self.assertLess(len(json.dumps(receipt)), 1500)
        self.assertEqual(state_before, self.state_path.read_bytes())

    def test_prefill_does_not_guess_an_ambiguous_or_explicit_missing_input(self):
        other = self.root / "other.json"
        other.write_text(json.dumps({"task_id": "other", "claims": []}))
        snapshots = []
        for path in (self.input_path, other):
            snap = PREPARE.SECURITY.read_path(path, "test input")
            snapshots.append({"path": path.name, "sha256": snap.digest, "snapshot": snap})
        context = {"reply_context": None, "agent": "feature", "task_key": "feature", "attempt_id": "attempt_001", "task": {}, "attempt": {}, "input_snapshots": snapshots}
        template = (ROOT / ".codex/result-templates/feature-root-v3.json").read_bytes()
        for registration in ({}, {"task_info_file": "not-registered.json"}):
            context["attempt"] = registration
            value = json.loads(PREPARE._mechanical_template_prefill(self.root, context, template))
            self.assertEqual(value["task_info_file"], "__REQUIRED__")
            self.assertEqual(value["claims_sha256"], "__REQUIRED__")
        context["attempt"] = {"task_info_file": "other.json"}
        value = json.loads(PREPARE._mechanical_template_prefill(self.root, context, template))
        self.assertEqual(value["task_id"], "other")
        context["reply_context"] = ("reply-feature", 1, None)
        self.assertEqual(PREPARE._mechanical_template_prefill(self.root, context, template), template)

    def test_compare_prefill_preserves_all_analytical_placeholders(self):
        feature = self.root / "feature.json"
        feature.write_text(json.dumps({"atomic_features": [{"id": "F1", "claim_quote": "原文"}]}))
        fulltext = self.root / "fulltext.md"
        fulltext.write_text("Selected document body\n")
        snapshots = []
        for path in (self.input_path, feature, fulltext):
            snap = PREPARE.SECURITY.read_path(path, "test input")
            snapshots.append({"path": path.name, "sha256": snap.digest, "snapshot": snap})
        context = {"reply_context": None, "agent": "compare", "task_key": "compare_CN123456789A", "attempt_id": "attempt_001", "output_rel": "attempts/compare_CN123456789A/attempt_001/result.json", "task": {"doc_id": "CN123456789A"}, "attempt": {"selected_fulltext_file": "fulltext.md", "feature_result_file": "feature.json"}, "input_snapshots": snapshots}
        template = (ROOT / ".codex/result-templates/compare-root.json").read_bytes()
        value = json.loads(PREPARE._mechanical_template_prefill(self.root, context, template))
        self.assertEqual(value["selected_fulltext_sha256"], digest(fulltext.read_bytes()))
        self.assertEqual(value["feature_result_sha256"], digest(feature.read_bytes()))
        self.assertEqual(value["a_result_file"], context["output_rel"])
        self.assertEqual(value["doc_id"], "CN123456789A")
        original = json.loads(template)
        for field in ("feature_matrix", "claim_results", "quote_from_text", "confidence", "reasoning", "novelty_destroyed", "inventive_step_concern"):
            self.assertEqual(value[field], original[field])

    def test_runtime_binding_missing_invalid_and_mismatch_are_rejected(self):
        base = json.loads(json.dumps(self.state))

        def missing_attempt(state):
            state["tasks"]["feature"]["attempts"][0].pop("runtime_task_id")

        def missing_marker(state):
            state["running_tasks"][0].pop("runtime_generation")

        def invalid_attempt(state):
            state["tasks"]["feature"]["attempts"][0]["runtime_task_id"] = ""

        def invalid_marker(state):
            state["running_tasks"][0]["runtime_generation"] = 0

        def mismatched_marker(state):
            state["running_tasks"][0]["runtime_task_id"] = "runtime-other"

        def task_not_running(state):
            state["tasks"]["feature"]["status"] = "completed"

        cases = (
            (missing_attempt, "runtime_binding_missing", "/tasks/feature/attempts/0/runtime_task_id"),
            (missing_marker, "runtime_binding_missing", "/running_tasks/0/runtime_generation"),
            (invalid_attempt, "runtime_binding_invalid", "/tasks/feature/attempts/0/runtime_task_id"),
            (invalid_marker, "runtime_binding_invalid", "/running_tasks/0/runtime_generation"),
            (mismatched_marker, "runtime_binding_mismatch", "/running_tasks/0/runtime_task_id"),
            (task_not_running, "task_not_running", "/tasks/feature/status"),
        )
        for mutate, expected_code, expected_pointer in cases:
            with self.subTest(expected_code=expected_code, expected_pointer=expected_pointer):
                state = json.loads(json.dumps(base))
                mutate(state)
                self.state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
                wait_context = (
                    self.instant_binding_timeout()
                    if expected_code == "runtime_binding_missing"
                    else mock.patch.object(PREPARE.time, "sleep", side_effect=AssertionError("unexpected retry"))
                )
                with wait_context:
                    code, receipt = self.call("--init")
                self.assertNotEqual(code, 0)
                self.assertEqual(receipt["issues"][0], {"code": expected_code, "pointer": expected_pointer})
                self.assertFalse((self.attempt_dir / "result.preflight.json").exists())

    def test_init_reloads_state_for_delayed_runtime_binding_before_creating_preflight(self):
        missing = json.loads(json.dumps(self.state))
        missing["tasks"]["feature"]["attempts"][0].pop("runtime_task_id")
        missing["tasks"]["feature"]["attempts"][0].pop("runtime_generation")
        missing["running_tasks"][0].pop("runtime_task_id")
        missing["running_tasks"][0].pop("runtime_generation")
        self.state_path.write_text(json.dumps(missing, indent=2) + "\n", encoding="utf-8")
        self.assertFalse(self.attempt_dir.exists())

        clock = [0.0]
        sleeps = []

        def monotonic():
            return clock[0]

        def sleep(seconds):
            sleeps.append(seconds)
            self.assertFalse(self.attempt_dir.exists())
            self.assertFalse((self.attempt_dir / PREPARE.DRAFT_NAME).exists())
            self.state_path.write_text(json.dumps(self.state, indent=2) + "\n", encoding="utf-8")
            clock[0] += seconds

        with mock.patch.object(PREPARE.time, "monotonic", side_effect=monotonic), mock.patch.object(
            PREPARE.time, "sleep", side_effect=sleep
        ):
            code, receipt = self.call("--init")

        self.assertEqual(code, 0)
        self.assertEqual(receipt["status"], "initialized")
        self.assertEqual(len(sleeps), 1)
        self.assertTrue(self.attempt_dir.is_dir())
        self.assertTrue((self.attempt_dir / PREPARE.DRAFT_NAME).is_file())

    def test_init_missing_runtime_binding_times_out_with_typed_error(self):
        missing = json.loads(json.dumps(self.state))
        missing["tasks"]["feature"]["attempts"][0].pop("runtime_task_id")
        missing["tasks"]["feature"]["attempts"][0].pop("runtime_generation")
        missing["running_tasks"][0].pop("runtime_task_id")
        missing["running_tasks"][0].pop("runtime_generation")
        self.state_path.write_text(json.dumps(missing, indent=2) + "\n", encoding="utf-8")

        with self.instant_binding_timeout():
            code, receipt = self.call("--init")

        self.assertNotEqual(code, 0)
        self.assertEqual(receipt["status"], "fatal")
        self.assertEqual(
            receipt["issues"],
            [{"code": "runtime_binding_missing", "pointer": "/tasks/feature/attempts/0/runtime_task_id"}],
        )
        self.assertFalse(self.attempt_dir.exists())

    def test_runtime_binding_is_persisted_and_rechecked(self):
        self.assertEqual(self.call("--init")[1]["status"], "initialized")
        attempt = self.state["tasks"]["feature"]["attempts"][0]
        marker = self.state["running_tasks"][0]
        attempt["runtime_task_id"] = marker["runtime_task_id"] = "runtime-feature-002"
        attempt["runtime_generation"] = marker["runtime_generation"] = 2
        self.state_path.write_text(json.dumps(self.state, indent=2) + "\n", encoding="utf-8")
        code, receipt = self.call("--publish")
        self.assertNotEqual(code, 0)
        self.assertEqual(receipt["issues"][0], {"code": "runtime_binding_mismatch", "pointer": "/runtime_binding"})

    def test_compare_binding_survives_unrelated_running_marker_index_shift(self):
        """A sibling task may finish while this attempt is preparing output."""
        valid = b'{"task_key":"feature","attempt_id":"attempt_001","value":"ok"}\n'
        with self.minimal_contract(), mock.patch.object(
            PREPARE.WORKFLOW, "validate_feature_attempt_draft", return_value=[]
        ):
            self.assertEqual(self.call("--init")[1]["status"], "initialized")
            (self.attempt_dir / "result.preflight.json").write_bytes(valid)

            sibling_attempt = {
                "attempt_id": "attempt_001",
                "status": "running",
                "attempt_dir": "attempts/sibling/attempt_001",
                "output_file": "attempts/sibling/attempt_001/result.json",
                "input_files": ["task_info.json"],
                "artifact_files": [],
                "runtime_task_id": "runtime-sibling-001",
                "runtime_generation": 1,
            }
            sibling_task = {
                "agent": "screen",
                "status": "running",
                "selected_attempt": None,
                "attempts": [sibling_attempt],
            }
            sibling_marker = {
                "task_key": "sibling",
                "agent": "screen",
                **{
                    field: sibling_attempt[field]
                    for field in (
                        "attempt_id", "attempt_dir", "output_file", "input_files",
                    )
                },
                "runtime_task_id": "runtime-sibling-001",
                "runtime_generation": 1,
                "status": "running",
            }
            self.state["tasks"]["sibling"] = sibling_task
            # Insert the sibling ahead of the target, which changes the target
            # marker's array index while leaving its identity untouched.
            self.state["running_tasks"].insert(0, sibling_marker)
            self.state_path.write_text(json.dumps(self.state, indent=2) + "\n", encoding="utf-8")

            code, receipt = self.call("--publish")

        self.assertEqual(code, 0)
        self.assertEqual(receipt["status"], "published")
        self.assertEqual(receipt["result_sha256"], digest(valid))
        self.assertEqual(receipt["result_bytes"], len(valid))
        self.assertEqual((self.attempt_dir / "result.json").read_bytes(), valid)

    def test_real_compare_sibling_exit_publishes_and_identity_drift_rejects(self):
        """The Compare path binds marker identity, not its array position."""

        def prepare_compare(harness):
            root, draft_path = harness.running_compare_draft()
            payload = json.loads(draft_path.read_text(encoding="utf-8"))
            payload.update({
                "feature_found": True,
                "confidence": 0.9,
                "quote_from_text": "第一步骤；第二步骤。",
                "reasoning": "fixture compare",
                "d1_candidate_strength": "high",
                "distinguishing_features_if_d1": [],
                "novelty_destroyed": True,
                "inventive_step_concern": False,
                "inventive_step_reason": "fixture compare",
            })
            draft_bytes = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            draft_path.unlink()
            state_path = root / "workflow_state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            attempt = state["tasks"]["compare_D1"]["attempts"][0]
            marker = state["running_tasks"][0]
            attempt["runtime_task_id"] = marker["runtime_task_id"] = "runtime-compare-001"
            attempt["runtime_generation"] = marker["runtime_generation"] = 1

            sibling_attempt = {
                "attempt_id": "attempt_001",
                "status": "running",
                "attempt_dir": "attempts/sibling/attempt_001",
                "output_file": "attempts/sibling/attempt_001/result.json",
                "input_files": ["task_info.json"],
                "artifact_files": [],
                "runtime_task_id": "runtime-sibling-001",
                "runtime_generation": 1,
            }
            state["tasks"]["sibling"] = {
                "agent": "screen",
                "status": "running",
                "selected_attempt": None,
                "attempts": [sibling_attempt],
            }
            state["running_tasks"].insert(0, {
                "task_key": "sibling",
                "agent": "screen",
                **{field: sibling_attempt[field] for field in ("attempt_id", "attempt_dir", "output_file", "input_files")},
                "runtime_task_id": "runtime-sibling-001",
                "runtime_generation": 1,
                "status": "running",
            })
            state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
            self.assertEqual(PREPARE._init(root, "compare_D1", "attempt_001")["status"], "initialized")
            (root / attempt["attempt_dir"] / "result.preflight.json").write_bytes(draft_bytes)
            return root, state_path, attempt, draft_bytes

        harness = CF_FIXTURE.CFTopLevelContractTest("runTest")
        harness.setUp()
        try:
            root, state_path, attempt, _draft_bytes = prepare_compare(harness)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["tasks"]["sibling"]["status"] = "completed"
            state["tasks"]["sibling"]["attempts"][0]["status"] = "completed"
            state["running_tasks"] = [marker for marker in state["running_tasks"] if marker["task_key"] != "sibling"]
            state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
            published = PREPARE._publish(root, "compare_D1", "attempt_001")
            self.assertEqual(published["status"], "published")
            self.assertTrue((root / attempt["output_file"]).is_file())
        finally:
            harness.tearDown()

        harness = CF_FIXTURE.CFTopLevelContractTest("runTest")
        harness.setUp()
        try:
            root, _state_path, attempt, _draft_bytes = prepare_compare(harness)
            original = PREPARE._business_validator
            swapped = False

            def validate_then_swap(*args, **kwargs):
                nonlocal swapped
                errors = original(*args, **kwargs)
                if not errors and not swapped:
                    swapped = True
                    current = root / attempt["attempt_dir"]
                    parked = current.with_name("attempt_001.parked")
                    os.rename(current, parked)
                    current.mkdir()
                    for leaf in ("result.preflight.json", "result.preflight.state.json"):
                        shutil.copy2(parked / leaf, current / leaf)
                return errors

            with mock.patch.object(PREPARE, "_business_validator", side_effect=validate_then_swap):
                with self.assertRaises(PREPARE.FatalError) as caught:
                    PREPARE._publish(root, "compare_D1", "attempt_001")
            self.assertEqual(caught.exception.code, "attempt_dir_drift")
            self.assertFalse((root / attempt["output_file"]).exists())
        finally:
            harness.tearDown()

    def test_nested_global_preflight_filenames_are_rejected(self):
        cases = (
            ({"evidence": {"records": [{"path": "other/result.preflight.json"}]}}, "/evidence/records/0/path"),
            ({"selected": {"snapshot": "other/result.preflight.state.json"}}, "/selected/snapshot"),
        )
        for addition, pointer in cases:
            with self.subTest(pointer=pointer):
                state = json.loads(json.dumps(self.state))
                state.update(addition)
                self.state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
                code, receipt = self.call("--init")
                self.assertNotEqual(code, 0)
                self.assertEqual(receipt["issues"][0], {"code": "preflight_registered", "pointer": pointer})

    def test_schema_placeholder_and_nested_pointer(self):
        catalog = {"$defs": {}, "templates": []}
        schema = {"type": "object", "additionalProperties": False, "required": ["a"], "properties": {"a": {"type": "array", "items": {"type": "object", "required": ["x"], "properties": {"x": {"type": "string"}}}}}}
        self.assertEqual(PREPARE._schema_issues(catalog, {"a": [{"x": 3}]}, schema)[0]["pointer"], "/a/0/x")
        self.assertEqual(PREPARE._placeholder_issues({"a": [{"x": "__REQUIRED__"}]})[0]["pointer"], "/a/0/x")

    def test_repair_baseline_duplicate_and_exhaustion(self):
        self.call("--init")
        draft = self.attempt_dir / "result.preflight.json"
        with mock.patch.object(PREPARE.WORKFLOW, "validate_feature_attempt_draft", return_value=["bad"]):
            for expected_status in ("repair_required", "repair_required", "repair_required", "repair_exhausted"):
                code, receipt = self.call("--publish")
                self.assertNotEqual(code, 0)
                self.assertEqual(receipt["status"], expected_status)
                if expected_status != "repair_exhausted":
                    payload = json.loads(draft.read_text(encoding="utf-8"))
                    payload["x"] = payload.get("x", 0) + 1
                    draft.write_text(json.dumps(payload), encoding="utf-8")

    def test_valid_schema_projection_helpers(self):
        catalog = json.loads((ROOT / ".codex/result-templates/catalog.json").read_text(encoding="utf-8"))
        context = {"task": {"agent": "feature", "task_key": "feature"}}
        projection = {"task": context["task"], "state": {"reply_round_id": None}, "input": {"retrieval_contract_version": 3, "feature_scope": "claim_only"}}
        self.assertEqual(PREPARE._select_template(catalog, projection)["id"], "feature.root.v3")

    def test_all_catalog_routes_select_uniquely(self):
        catalog = json.loads((ROOT / ".codex/result-templates/catalog.json").read_text(encoding="utf-8"))
        contexts = [
            ("feature.root.v3", {"task": {"agent": "feature", "task_key": "feature"}, "state": {"reply_round_id": None}, "input": {"retrieval_contract_version": 3, "feature_scope": "claim_only"}}),
            ("screen.root.v2", {"task": {"agent": "screen", "task_key": "screen:round_001"}, "state": {"round_entry": {"retrieval_contract_version": 2}}, "input": {"search_result": {"retrieval_contract_version": 2}}}),
            ("screen.v3.patsnap", {"task": {"agent": "screen", "task_key": "screen:round_001"}, "state": {"current_patent_gap_round_id": "round_001", "round_entry": {"source": "patent", "retrieval_contract_version": 3, "search_goal": "gap_search"}}, "input": {"search_result": {"retrieval_contract_version": 3, "search_goal": "gap_search", "enrichment_manifest": {}}}}),
            ("screen.v3.epo-fallback", {"task": {"agent": "screen", "task_key": "screen:round_001"}, "state": {"current_patent_gap_round_id": "round_001", "round_entry": {"source": "patent", "retrieval_contract_version": 3, "search_goal": "gap_search"}}, "input": {"search_result": {"retrieval_contract_version": 3, "search_goal": "gap_search", "fallback_reason": "provider_unavailable"}}}),
            ("screen.v4.epo", {"task": {"agent": "screen", "task_key": "screen:round_001"}, "state": {"current_patent_gap_round_id": "round_001", "round_entry": {"source": "patent", "retrieval_contract_version": 4, "search_goal": "gap_search"}}, "input": {"search_result": {"retrieval_contract_version": 4, "search_goal": "gap_search"}}}),
            ("compare.root", {"task": {"agent": "compare", "task_key": "compare_D1"}, "state": {"reply_round_id": None}, "input": {"feature_result": {"retrieval_contract_version": 3, "feature_scope": "claim_only"}}}),
            ("judge.root", {"task": {"agent": "judge", "task_key": "judge"}, "state": {"reply_round_id": None}, "input": {"feature_result": {"retrieval_contract_version": 3, "feature_scope": "claim_only"}}}),
            ("reply.feature.v2", {"task": {"agent": "feature", "task_key": "reply-feature:oa_03"}, "state": {"reply_round_id": "oa_03_reply"}, "input": {"reply_precheck": {"route": "rerun_feature_compare_judge"}, "recheck_mode": "full"}}),
            ("reply.compare", {"task": {"agent": "compare", "task_key": "reply-compare:oa_03:D1"}, "state": {"reply_round_id": "oa_03_reply"}, "input": {"reply_precheck": {"route": "rerun_feature_compare_judge"}, "recheck_mode": "full"}}),
            ("reply.judge.rerun_feature_compare_judge", {"task": {"agent": "judge", "task_key": "reply-judge:oa_03"}, "state": {"reply_round_id": "oa_03_reply"}, "input": {"reply_precheck": {"route": "rerun_feature_compare_judge"}, "recheck_mode": "full"}}),
            ("reply.judge.judge_only", {"task": {"agent": "judge", "task_key": "reply-judge:oa_03"}, "state": {"reply_round_id": "oa_03_reply"}, "input": {"reply_precheck": {"route": "reuse_feature_compare_rerun_judge"}, "recheck_mode": "judge_only"}}),
        ]
        self.assertEqual([PREPARE._select_template(catalog, projection)["id"] for _expected, projection in contexts], [expected for expected, _projection in contexts])

    def test_root_publish_has_no_nested_lock_and_allows_unrelated_state_change(self):
        valid = b'{"task_key":"feature","attempt_id":"attempt_001","value":"exact bytes"}\n'
        with self.minimal_contract(), mock.patch.object(PREPARE.WORKFLOW, "validate_feature_attempt_draft") as validator:
            self.assertEqual(self.call("--init")[1]["status"], "initialized")
            (self.attempt_dir / "result.preflight.json").write_bytes(valid)
            self.state["revision"] = 99
            self.state["unrelated_parallel_task"] = {"status": "completed"}
            self.state_path.write_text(json.dumps(self.state, indent=2) + "\n", encoding="utf-8")

            def validate(_root, _draft):
                PREPARE.STATE.read_state_readonly(self.state_path)
                print("validator chatter")
                return []

            validator.side_effect = validate
            code, receipt = self.call_bounded(lambda: self.call("--publish"))
        self.assertEqual(code, 0)
        self.assertEqual(receipt["status"], "published")
        self.assertEqual((self.attempt_dir / "result.json").read_bytes(), valid)

    def test_root_advisory_only_messages_publish(self):
        valid = b'{"task_key":"feature","attempt_id":"attempt_001","value":"ok"}\n'
        advisories = [
            "producer label advisory: feature 'F1' recommends 2-5 clean synonyms_cn items; a Chinese fallback is sufficient",
            "producer label advisory: feature 'F2' recommends 2-5 clean synonyms_cn items; a Chinese fallback is sufficient",
        ]
        with self.minimal_contract(), mock.patch.object(
            PREPARE.WORKFLOW,
            "validate_feature_attempt_draft",
            return_value=advisories,
        ):
            self.assertEqual(self.call("--init")[1]["status"], "initialized")
            (self.attempt_dir / "result.preflight.json").write_bytes(valid)
            code, receipt = self.call("--publish")
        self.assertEqual(code, 0)
        self.assertEqual(receipt["status"], "published")
        self.assertEqual((self.attempt_dir / "result.json").read_bytes(), valid)

    def test_root_hard_validator_message_requires_repair(self):
        valid = b'{"task_key":"feature","attempt_id":"attempt_001","value":"ok"}\n'
        with self.minimal_contract(), mock.patch.object(
            PREPARE.WORKFLOW,
            "validate_feature_attempt_draft",
            return_value=["Feature result violates a required identity binding"],
        ):
            self.assertEqual(self.call("--init")[1]["status"], "initialized")
            (self.attempt_dir / "result.preflight.json").write_bytes(valid)
            code, receipt = self.call("--publish")
        self.assertNotEqual(code, 0)
        self.assertEqual(receipt["status"], "repair_required")
        self.assertEqual(receipt["issues"], [{"code": "business_validation", "pointer": ""}])
        self.assertFalse((self.attempt_dir / "result.json").exists())

    def test_input_and_registered_path_drift_are_fatal(self):
        self.assertEqual(self.call("--init")[1]["status"], "initialized")
        self.input_path.write_text('{"changed":true}\n', encoding="utf-8")
        code, receipt = self.call("--publish")
        self.assertNotEqual(code, 0)
        self.assertEqual(receipt["issues"][0], {"code": "input_hash_drift", "pointer": "/input_files/0"})

        shutil.rmtree(self.temp, ignore_errors=True)
        self.setUp()
        self.assertEqual(self.call("--init")[1]["status"], "initialized")
        alternate = self.root / "alternate.json"
        alternate.write_text('{}\n', encoding="utf-8")
        self.state["tasks"]["feature"]["attempts"][0]["input_files"] = ["alternate.json"]
        self.state["running_tasks"][0]["input_files"] = ["alternate.json"]
        self.state_path.write_text(json.dumps(self.state, indent=2) + "\n", encoding="utf-8")
        code, receipt = self.call("--publish")
        self.assertNotEqual(code, 0)
        self.assertEqual(receipt["issues"][0]["code"], "input_path_drift")

    def test_validator_exception_is_fatal_without_consuming_repair(self):
        valid = b'{"task_key":"feature","attempt_id":"attempt_001","value":"ok"}\n'
        with self.minimal_contract(), mock.patch.object(PREPARE.WORKFLOW, "validate_feature_attempt_draft", side_effect=RuntimeError("boom")):
            self.assertEqual(self.call("--init")[1]["status"], "initialized")
            (self.attempt_dir / "result.preflight.json").write_bytes(valid)
            code, receipt = self.call("--publish")
        self.assertNotEqual(code, 0)
        self.assertEqual(receipt["issues"][0]["code"], "business_validator_error")
        tracking = json.loads((self.attempt_dir / "result.preflight.state.json").read_text(encoding="utf-8"))
        self.assertEqual(tracking["repair_count"], 0)
        self.assertEqual(tracking["seen_hashes"], [])

    def test_state_fifo_swap_during_business_validation_is_state_untrusted(self):
        valid = b'{"task_key":"feature","attempt_id":"attempt_001","value":"ok"}\n'
        saved_state = self.root / "workflow_state.saved.json"

        def replace_state_with_fifo(_root, _draft):
            os.rename(self.state_path, saved_state)
            os.mkfifo(self.state_path)
            return []

        try:
            with self.minimal_contract(), mock.patch.object(
                PREPARE.WORKFLOW,
                "validate_feature_attempt_draft",
                side_effect=replace_state_with_fifo,
            ):
                self.assertEqual(self.call("--init")[1]["status"], "initialized")
                (self.attempt_dir / "result.preflight.json").write_bytes(valid)
                code, receipt = self.call_bounded(lambda: self.call("--publish"))
            self.assertNotEqual(code, 0)
            self.assertEqual(
                receipt["issues"][0],
                {"code": "state_untrusted", "pointer": "/workflow_state.json"},
            )
            self.assertFalse((self.attempt_dir / "result.json").exists())
        finally:
            if self.state_path.exists():
                self.state_path.unlink()
            if saved_state.exists():
                os.rename(saved_state, self.state_path)

    def test_validator_draft_mutation_is_detected_before_publish(self):
        valid = b'{"task_key":"feature","attempt_id":"attempt_001","value":"before"}\n'
        changed = b'{"task_key":"feature","attempt_id":"attempt_001","value":"after"}\n'
        with self.minimal_contract(), mock.patch.object(PREPARE.WORKFLOW, "validate_feature_attempt_draft") as validator:
            self.assertEqual(self.call("--init")[1]["status"], "initialized")
            draft = self.attempt_dir / "result.preflight.json"
            draft.write_bytes(valid)
            validator.side_effect = lambda _root, _path: (draft.write_bytes(changed), [])[1]
            code, receipt = self.call("--publish")
        self.assertNotEqual(code, 0)
        self.assertEqual(receipt["issues"][0]["code"], "draft_changed")
        self.assertFalse((self.attempt_dir / "result.json").exists())

    def test_draft_aba_restore_is_fatal(self):
        original = b'{"task_key":"feature","attempt_id":"attempt_001","value":"original"}\n'
        accepted = b'{"task_key":"feature","attempt_id":"attempt_001","value":"accepted"}\n'
        with self.minimal_contract(), mock.patch.object(PREPARE.WORKFLOW, "validate_feature_attempt_draft") as validator:
            self.assertEqual(self.call("--init")[1]["status"], "initialized")
            draft = self.attempt_dir / "result.preflight.json"
            draft.write_bytes(original)

            def aba(_root, _path):
                before = draft.stat()
                draft.write_bytes(accepted)
                draft.write_bytes(original)
                os.utime(draft, ns=(before.st_atime_ns, before.st_mtime_ns))
                return []

            validator.side_effect = aba
            code, receipt = self.call("--publish")
        self.assertNotEqual(code, 0)
        self.assertEqual(receipt["issues"][0]["code"], "draft_changed")
        self.assertFalse((self.attempt_dir / "result.json").exists())

    def test_input_aba_restore_is_fatal(self):
        valid = b'{"task_key":"feature","attempt_id":"attempt_001","value":"ok"}\n'
        with self.minimal_contract(), mock.patch.object(PREPARE.WORKFLOW, "validate_feature_attempt_draft") as validator:
            self.assertEqual(self.call("--init")[1]["status"], "initialized")
            (self.attempt_dir / "result.preflight.json").write_bytes(valid)

            def aba(_root, _path):
                original = self.input_path.read_bytes()
                before = self.input_path.stat()
                self.input_path.write_bytes(b'{"task_id":"accepted","claims":[]}\n')
                self.input_path.write_bytes(original)
                os.utime(self.input_path, ns=(before.st_atime_ns, before.st_mtime_ns))
                return []

            validator.side_effect = aba
            code, receipt = self.call("--publish")
        self.assertNotEqual(code, 0)
        self.assertEqual(receipt["issues"][0]["code"], "input_identity_drift")
        self.assertFalse((self.attempt_dir / "result.json").exists())

    def test_attempt_directory_aba_restore_is_fatal(self):
        valid = b'{"task_key":"feature","attempt_id":"attempt_001","value":"ok"}\n'
        with self.minimal_contract(), mock.patch.object(PREPARE.WORKFLOW, "validate_feature_attempt_draft") as validator:
            self.assertEqual(self.call("--init")[1]["status"], "initialized")
            (self.attempt_dir / "result.preflight.json").write_bytes(valid)

            def aba(_root, _path):
                parked = self.attempt_dir.with_name("attempt_001.parked")
                os.rename(self.attempt_dir, parked)
                self.attempt_dir.mkdir()
                self.attempt_dir.rmdir()
                os.rename(parked, self.attempt_dir)
                return []

            validator.side_effect = aba
            code, receipt = self.call("--publish")
        self.assertNotEqual(code, 0)
        self.assertEqual(receipt["issues"][0]["code"], "attempt_dir_changed")
        self.assertFalse((self.attempt_dir / "result.json").exists())

    def test_equal_byte_output_install_race_is_collision(self):
        valid = b'{"task_key":"feature","attempt_id":"attempt_001","value":"ok"}\n'
        with self.minimal_contract(), mock.patch.object(PREPARE.WORKFLOW, "validate_feature_attempt_draft", return_value=[]):
            self.assertEqual(self.call("--init")[1]["status"], "initialized")
            (self.attempt_dir / "result.preflight.json").write_bytes(valid)
            original_install = PREPARE._install_attempt_leaf

            def collide(context, leaf, data):
                if leaf == "result.json":
                    (context["attempt_dir"] / leaf).write_bytes(data)
                    raise FileExistsError(context["attempt_dir"] / leaf)
                return original_install(context, leaf, data)

            with mock.patch.object(PREPARE, "_install_attempt_leaf", side_effect=collide):
                code, receipt = self.call("--publish")
        self.assertNotEqual(code, 0)
        self.assertEqual(receipt["issues"][0]["code"], "output_collision")
        self.assertEqual((self.attempt_dir / "result.json").read_bytes(), valid)

    def test_tracking_check_replace_race_is_detected(self):
        valid = b'{"task_key":"feature","attempt_id":"attempt_001","value":"ok"}\n'
        with self.minimal_contract(), mock.patch.object(PREPARE.WORKFLOW, "validate_feature_attempt_draft", return_value=[]):
            self.assertEqual(self.call("--init")[1]["status"], "initialized")
            (self.attempt_dir / "result.preflight.json").write_bytes(valid)
            original_exchange = PREPARE._tracking_exchange

            def race(context, temporary, expected):
                tracking_path = context["attempt_dir"] / "result.preflight.state.json"
                changed = json.loads(tracking_path.read_text(encoding="utf-8"))
                changed["race_marker"] = True
                tracking_path.write_text(json.dumps(changed) + "\n", encoding="utf-8")
                return original_exchange(context, temporary, expected)

            with mock.patch.object(PREPARE, "_tracking_exchange", side_effect=race):
                code, receipt = self.call("--publish")
        self.assertNotEqual(code, 0)
        self.assertEqual(receipt["issues"][0]["code"], "tracking_changed")
        self.assertFalse((self.attempt_dir / "result.json").exists())

    def test_output_collision_does_not_clobber(self):
        self.assertEqual(self.call("--init")[1]["status"], "initialized")
        output = self.attempt_dir / "result.json"
        output.write_bytes(b"owned elsewhere\n")
        code, receipt = self.call("--publish")
        self.assertNotEqual(code, 0)
        self.assertEqual(receipt["issues"][0]["code"], "output_collision")
        self.assertEqual(output.read_bytes(), b"owned elsewhere\n")

    def make_reply_case(self, route="rerun_feature_compare_judge", name="reply-case"):
        root = self.root / name
        root.mkdir()
        (root / "task_info.json").write_text('{}\n', encoding="utf-8")
        attempt_dir = root / "attempts" / "reply_judge_oa_03" / "attempt_007"
        attempt_dir.mkdir(parents=True)
        precheck = root / "attempts" / "reply_precheck" / "attempt_001" / "result.json"
        precheck.parent.mkdir(parents=True)
        precheck.write_text(json.dumps({"route": route}) + "\n", encoding="utf-8")
        precheck_rel = str(precheck.relative_to(root))
        attempt = {
            "attempt_id": "attempt_007", "status": "running",
            "attempt_dir": str(attempt_dir.relative_to(root)),
            "output_file": str((attempt_dir / "result.json").relative_to(root)),
            "input_files": ["task_info.json"], "artifact_files": [],
            "runtime_task_id": "runtime-reply-judge-007", "runtime_generation": 1,
        }
        marker = {"task_key": "reply-judge:oa_03", "agent": "judge", **attempt}
        marker.pop("artifact_files")
        state = {
            "revision": 1,
            "tasks": {"reply-judge:oa_03": {"agent": "judge", "reply_round_id": "oa_03_reply", "status": "running", "selected_attempt": None, "attempts": [attempt]}},
            "running_tasks": [marker],
            "reply_rounds": {"oa_03_reply": {"notice_round": 3, "status": "reply_prechecked", "selected_evidence_recheck": None, "selected_reply_precheck": {"task_key": "reply-review-precheck:oa_03", "attempt_id": "attempt_001", "result_file": precheck_rel, "result_sha256": digest(precheck.read_bytes())}}},
        }
        state_path = root / "workflow_state.json"
        state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        return root, attempt_dir, state_path

    def make_screen_case(self, name="screen-case", *, version=3):
        root = self.root / name
        root.mkdir()
        search = root / "search.json"
        search_payload = {
            "retrieval_contract_version": version,
            "search_goal": "gap_search",
        }
        if version == 3:
            search_payload["enrichment_manifest"] = {}
        search.write_text(json.dumps(search_payload) + "\n", encoding="utf-8")
        task_key = "screen:round_001"
        attempt_dir = root / "attempts" / "screen_round_001" / "attempt_001"
        attempt = {
            "attempt_id": "attempt_001",
            "status": "running",
            "attempt_dir": str(attempt_dir.relative_to(root)),
            "output_file": str((attempt_dir / "result.json").relative_to(root)),
            "input_files": ["search.json"],
            "artifact_files": [],
            "runtime_task_id": "runtime-screen-001",
            "runtime_generation": 1,
        }
        marker = {"task_key": task_key, "agent": "screen", **attempt}
        marker.pop("artifact_files")
        state = {
            "revision": 1,
            "current_patent_gap_round_id": "round_001",
            "rounds": {"round_001": {
                "source": "patent",
                "retrieval_contract_version": version,
                "search_goal": "gap_search",
            }},
            "tasks": {task_key: {
                "agent": "screen",
                "status": "running",
                "selected_attempt": None,
                "attempts": [attempt],
            }},
            "running_tasks": [marker],
        }
        state_path = root / "workflow_state.json"
        state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        return root, attempt_dir, state_path

    def make_modern_v2_screen_batches_case(self, *, placeholder_inputs=True):
        root = self.root / "screen-v2-batches"
        root.mkdir()
        (root / "task_info.json").write_text(
            json.dumps({"task_id": "T-v2", "claims": []}) + "\n",
            encoding="utf-8",
        )
        feature_rel = "attempts/feature/attempt_001/result.json"
        feature_path = root / feature_rel
        feature_path.parent.mkdir(parents=True)
        feature_path.write_text(
            json.dumps({
                "retrieval_contract_version": 3,
                "feature_scope": "claim_only",
                "atomic_features": [],
            }) + "\n",
            encoding="utf-8",
        )
        selected_search_rel = "attempts/search_novelty_search/attempt_004/result.json"
        selected_search_path = root / selected_search_rel
        selected_search_path.parent.mkdir(parents=True)
        selected_search_path.write_text(
            json.dumps({
                "retrieval_contract_version": 2,
                "search_goal": "novelty_search",
            }) + "\n",
            encoding="utf-8",
        )

        tasks = {}
        running_tasks = []
        attempt_dirs = {}
        screen_task_keys = []
        for batch in (1, 2):
            task_key = f"screen:round_001:{batch}"
            screen_task_keys.append(task_key)
            attempt_dir_rel = f"attempts/screen_round_001/batch_{batch}/attempt_001"
            attempt_dir = root / attempt_dir_rel
            attempt_dir.mkdir(parents=True)
            candidate_rel = f"{attempt_dir_rel}/candidate_input.json"
            if placeholder_inputs:
                (root / candidate_rel).write_text(
                    json.dumps({"batch": batch, "candidates": []}) + "\n",
                    encoding="utf-8",
                )
            input_files = [
                "task_info.json",
                feature_rel,
                selected_search_rel,
                candidate_rel,
            ]
            output_rel = f"{attempt_dir_rel}/result.json"
            attempt = {
                "attempt_id": "attempt_001",
                "status": "running",
                "attempt_dir": attempt_dir_rel,
                "output_file": output_rel,
                "input_files": input_files,
                "artifact_files": [],
                "runtime_task_id": f"runtime-screen-v2-{batch}",
                "runtime_generation": 1,
            }
            tasks[task_key] = {
                "agent": "screen",
                "status": "running",
                "round_id": "round_001",
                "search_goal": "novelty_search",
                "retrieval_contract_version": 2,
                "selected_attempt": None,
                "attempts": [attempt],
            }
            running_tasks.append({
                "task_key": task_key,
                "agent": "screen",
                **{field: attempt[field] for field in ("attempt_id", "attempt_dir", "output_file", "input_files")},
                "runtime_task_id": attempt["runtime_task_id"],
                "runtime_generation": 1,
                "status": "running",
            })
            attempt_dirs[task_key] = attempt_dir

        state = {
            "revision": 1,
            "rounds": {
                "round_001": {
                    "status": "d_running",
                    "source": "patent",
                    "search_goal": "novelty_search",
                    "retrieval_contract_version": 2,
                    "screen_task_keys": screen_task_keys,
                }
            },
            "tasks": tasks,
            "running_tasks": running_tasks,
        }
        (root / "workflow_state.json").write_text(
            json.dumps(state, indent=2) + "\n",
            encoding="utf-8",
        )
        return root, attempt_dirs

    def make_modern_v2_screen_publish_case(self):
        """Build one bounded v2 Screen batch with real EPO evidence bindings."""
        root, attempt_dirs = self.make_modern_v2_screen_batches_case(placeholder_inputs=False)
        root = Path(root)
        task_key = "screen:round_001:1"
        search_task_key = "search:round_001"
        policy = "screen_batches_320_v1"
        cutoff = "20240201"
        search_attempt_id = "attempt_004"
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        round_state = state["rounds"]["round_001"]
        round_state.update(
            epo_candidate_policy=policy,
            search_task_key=search_task_key,
            retrieval_contract_version=2,
            search_goal="novelty_search",
            screen_task_keys=[task_key],
        )
        state["prior_art_cutoff_date"] = cutoff
        state["tasks"].pop("screen:round_001:2")
        state["running_tasks"] = [
            marker for marker in state["running_tasks"] if marker["task_key"] == task_key
        ]

        search_rel = "attempts/search_novelty_search/attempt_004/result.json"
        search_attempt_dir = root / "attempts/search_novelty_search/attempt_004"
        evidence_path = search_attempt_dir / "evidence/search-1.json"
        raw = WF_FIXTURE.write_epo_search_output(
            evidence_path,
            ["EP0001A1"],
            total_results=1,
            keywords="ta=fixture",
            normalized_query="ta=fixture",
            cutoff=cutoff,
            max_results=80,
        )
        raw.update(provider_calls_used=1, retrieved_through=1, status="completed")
        evidence_path.write_text(
            json.dumps(raw, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        evidence_rel = str(evidence_path.relative_to(root))
        query = {
            "query_id": raw["query_id"],
            "cql": "ta=fixture",
            "original_keywords": "ta=fixture",
            "cutoff": cutoff,
            "max_results": 80,
            "start_position": 1,
            "total_results": 1,
            "evidence_file": evidence_rel,
            "raw_sha256": digest(evidence_path.read_bytes()),
            "returned_results": 1,
            "truncated": False,
            "provider_calls_used": 1,
            "retrieved_through": 1,
            "accepted": True,
            "status": "completed",
            "outcome": "accepted",
        }
        search_path = root / search_rel
        search_path.write_text(
            json.dumps(
                {
                    "retrieval_contract_version": 2,
                    "task_key": search_task_key,
                    "attempt_id": search_attempt_id,
                    "round_id": "round_001",
                    "search_goal": "novelty_search",
                    "prior_art_cutoff_date": cutoff,
                    "epo_candidate_policy": policy,
                    "api_calls": {"epo_search": 1},
                    "search_queries": {"epo": [query]},
                    "query_diagnostics": {"truncated_query_ids": [], "truncated": False},
                    "orderedPN": ["EP0001A1"],
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        state["tasks"][search_task_key] = {
            "agent": "search",
            "status": "completed",
            "selected_attempt": search_attempt_id,
            "attempts": [{
                "attempt_id": search_attempt_id,
                "status": "completed",
                "attempt_dir": str(search_attempt_dir.relative_to(root)),
                "output_file": search_rel,
                "input_files": [],
                "artifact_files": [evidence_rel],
                "epo_candidate_policy": policy,
            }],
        }

        screen_attempt = state["tasks"][task_key]["attempts"][0]
        candidate_rel = str(
            (root / screen_attempt["attempt_dir"] / "candidate_input.json").relative_to(root)
        )
        screen_attempt["input_files"] = [
            "task_info.json",
            "attempts/feature/attempt_001/result.json",
            search_rel,
            candidate_rel,
        ]
        state["running_tasks"][0]["input_files"] = list(screen_attempt["input_files"])
        state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        BATCH.prepare(root, task_key, "attempt_001")
        return root, task_key, attempt_dirs[task_key]

    def test_modern_v2_multi_batch_screen_init_uses_registered_round(self):
        root, attempt_dirs = self.make_modern_v2_screen_batches_case()
        for batch in (1, 2):
            task_key = f"screen:round_001:{batch}"
            with self.subTest(task_key=task_key):
                code, receipt = self.call_for(root, task_key, "attempt_001", "--init")
                self.assertEqual(code, 0, receipt)
                self.assertEqual(receipt["status"], "initialized")
                self.assertEqual(receipt["template_id"], "screen.root.v2")
                draft_path = attempt_dirs[task_key] / PREPARE.DRAFT_NAME
                self.assertTrue(draft_path.is_file())
                draft = json.loads(draft_path.read_text(encoding="utf-8"))
                self.assertEqual(draft["retrieval_contract_version"], 2)
                self.assertEqual(draft["task_key"], "__REQUIRED__")

    def test_modern_v2_screen_batch_init_and_publish_accepts_unassessed(self):
        root, task_key, attempt_dir = self.make_modern_v2_screen_publish_case()
        code, receipt = self.call_for(root, task_key, "attempt_001", "--init")
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt["template_id"], "screen.root.v2")
        draft_path = attempt_dir / PREPARE.DRAFT_NAME
        result = {
            "retrieval_contract_version": 2,
            "task_id": "T-v2",
            "task_key": task_key,
            "attempt_id": "attempt_001",
            "round_id": "round_001",
            "search_goal": "novelty_search",
            "target_features": [],
            "is_valid_round": True,
            "re_search_needed": False,
            "novelty_stop_blocker": False,
            "coverage_observations": {
                "covered_feature_ids": [],
                "unsearched_essential_feature_ids": [],
                "gap_features_for_search": [],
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
            "re_search_suggestion": {
                "reason": "none",
                "keyword_adjustment": "none",
                "proximity_adjustment": "none",
                "goal_specific_adjustment": "none",
            },
            "high_relevance": [],
            "low_relevance": [],
            "not_relevant": [{"doc_id": "EP0001A1"}],
            "duplicate_doc_ids": [],
            "unassessed": [],
            "excluded_results": [],
            "new_candidate_doc_ids": ["EP0001A1"],
            "summary": "Coverage complete for this selected gap round.",
            "need_fulltext": [],
            "optional_fulltext": [],
        }
        draft_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        code, receipt = self.call_for(root, task_key, "attempt_001", "--publish")
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt["status"], "published")
        self.assertEqual((attempt_dir / "result.json").read_bytes(), draft_path.read_bytes())

    def test_real_cli_selects_v4_and_keeps_historical_v3_selectable(self):
        v3_root, _v3_attempt_dir, _v3_state_path = self.make_screen_case("screen-v3-history", version=3)
        v3_code, v3_receipt = self.call_for(v3_root, "screen:round_001", "attempt_001", "--init")
        self.assertEqual(v3_code, 0)
        self.assertEqual(v3_receipt["status"], "initialized")
        self.assertEqual(v3_receipt["template_id"], "screen.v3.patsnap")

        v4_root, v4_attempt_dir, _v4_state_path = self.make_screen_case("screen-v4-direct-epo", version=4)
        with mock.patch.object(PREPARE.WORKFLOW, "validate_screen_attempt_draft", return_value=[]):
            code, receipt = self.call_for(v4_root, "screen:round_001", "attempt_001", "--init")
            self.assertEqual(code, 0)
            self.assertEqual(receipt["status"], "initialized")
            self.assertEqual(receipt["template_id"], "screen.v4.epo")

            payload = WF_FIXTURE.valid_screen_result()
            payload.update({
                "retrieval_contract_version": 4,
                "task_key": "screen:round_001",
                "attempt_id": "attempt_001",
                "round_id": "round_001",
                "search_goal": "gap_search",
                "input_search": {
                    "task_key": "search:round_001",
                    "attempt_id": "attempt_001",
                    "result_file": "search.json",
                    "sha256": "0" * 64,
                },
                "candidate_rankings": [],
                "unassessed": [],
            })
            draft_bytes = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            (v4_attempt_dir / "result.preflight.json").write_bytes(draft_bytes)
            publish_code, publish_receipt = self.call_for(v4_root, "screen:round_001", "attempt_001", "--publish")

        self.assertEqual(publish_code, 0, publish_receipt)
        self.assertEqual(publish_receipt["status"], "published")
        self.assertEqual((v4_attempt_dir / "result.json").read_bytes(), draft_bytes)

    def test_reply_publish_no_deadlock_and_dispatches_exact_identity(self):
        root, attempt_dir, state_path = self.make_reply_case()
        auth = [
            {"path": "state.reply_round_id", "condition": "present"},
            {"path": "input.reply_precheck.route", "condition": "equals", "value": "rerun_feature_compare_judge"},
            {"path": "input.recheck_mode", "condition": "equals", "value": "full"},
        ]
        seen = []

        def verify(*_args, **_kwargs):
            PREPARE.STATE.read_state_readonly(state_path)
            return {}

        def validate(task_root, draft, task_key, attempt_id):
            PREPARE.STATE.read_state_readonly(state_path)
            seen.append((task_root, draft, task_key, attempt_id))
            return []

        with self.minimal_contract(agent="judge", task_regex=r"^reply-judge:oa_03$", authoritative=auth, template_id="reply.test"), mock.patch.object(PREPARE.REPLY_START, "verify_attempt", side_effect=verify) as verifier, mock.patch.object(PREPARE.REPLY, "validate_reply_recheck_attempt_draft", side_effect=validate):
            self.assertEqual(self.call_for(root, "reply-judge:oa_03", "attempt_007", "--init")[1]["status"], "initialized")
            valid = b'{"task_key":"reply-judge:oa_03","attempt_id":"attempt_007","value":"ok"}\n'
            (attempt_dir / "result.preflight.json").write_bytes(valid)
            code, receipt = self.call_bounded(lambda: self.call_for(root, "reply-judge:oa_03", "attempt_007", "--publish"))
        self.assertEqual(code, 0)
        self.assertEqual(receipt["status"], "published")
        self.assertEqual(seen[0][2:], ("reply-judge:oa_03", "attempt_007"))
        self.assertGreaterEqual(verifier.call_count, 2)
        self.assertEqual((attempt_dir / "result.json").read_bytes(), valid)

    def test_reply_round_unrelated_field_is_not_bound(self):
        root, attempt_dir, state_path = self.make_reply_case(name="reply-unrelated")
        auth = [
            {"path": "state.reply_round_id", "condition": "present"},
            {"path": "input.reply_precheck.route", "condition": "equals", "value": "rerun_feature_compare_judge"},
            {"path": "input.recheck_mode", "condition": "equals", "value": "full"},
        ]
        with self.minimal_contract(agent="judge", task_regex=r"^reply-judge:oa_03$", authoritative=auth, template_id="reply.test"), mock.patch.object(PREPARE.REPLY_START, "verify_attempt", return_value={}), mock.patch.object(PREPARE.REPLY, "validate_reply_recheck_attempt_draft", return_value=[]):
            self.assertEqual(self.call_for(root, "reply-judge:oa_03", "attempt_007", "--init")[1]["status"], "initialized")
            valid = b'{"task_key":"reply-judge:oa_03","attempt_id":"attempt_007","value":"ok"}\n'
            (attempt_dir / "result.preflight.json").write_bytes(valid)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["reply_rounds"]["oa_03_reply"]["unrelated_diagnostic"] = "x"
            state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
            code, receipt = self.call_for(root, "reply-judge:oa_03", "attempt_007", "--publish")
        self.assertEqual(code, 0)
        self.assertEqual(receipt["status"], "published")

    def test_reply_selected_precheck_path_hash_and_route_drift_fail(self):
        auth = [
            {"path": "state.reply_round_id", "condition": "present"},
            {"path": "input.reply_precheck.route", "condition": "equals", "value": "rerun_feature_compare_judge"},
            {"path": "input.recheck_mode", "condition": "equals", "value": "full"},
        ]
        for mutation, expected_code in (
            ("path", "selector_dependency_path_drift"),
            ("hash", "selector_dependency_hash_mismatch"),
            ("route", "selector_no_match"),
        ):
            with self.subTest(mutation=mutation):
                root, _attempt_dir, state_path = self.make_reply_case(name=f"reply-drift-{mutation}")
                with self.minimal_contract(agent="judge", task_regex=r"^reply-judge:oa_03$", authoritative=auth, template_id="reply.test"), mock.patch.object(PREPARE.REPLY_START, "verify_attempt", return_value={}):
                    self.assertEqual(self.call_for(root, "reply-judge:oa_03", "attempt_007", "--init")[1]["status"], "initialized")
                    state = json.loads(state_path.read_text(encoding="utf-8"))
                    selected = state["reply_rounds"]["oa_03_reply"]["selected_reply_precheck"]
                    precheck = root / selected["result_file"]
                    if mutation == "path":
                        replacement = root / "attempts" / "reply_precheck_alt" / "attempt_001" / "result.json"
                        replacement.parent.mkdir(parents=True)
                        replacement.write_bytes(precheck.read_bytes())
                        selected["result_file"] = str(replacement.relative_to(root))
                        selected["result_sha256"] = digest(replacement.read_bytes())
                    elif mutation == "hash":
                        selected["result_sha256"] = "0" * 64
                    else:
                        precheck.write_text(json.dumps({"route": "reuse_feature_compare_rerun_judge"}) + "\n", encoding="utf-8")
                        selected["result_sha256"] = digest(precheck.read_bytes())
                    state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
                    code, receipt = self.call_for(root, "reply-judge:oa_03", "attempt_007", "--publish")
                self.assertNotEqual(code, 0)
                self.assertEqual(receipt["issues"][0]["code"], expected_code)

    def test_screen_round_unrelated_field_allowed_but_selector_drift_fails(self):
        auth = [
            {"path": "state.current_patent_gap_round_id", "condition": "present"},
            {"path": "state.round_entry.source", "condition": "equals", "value": "patent"},
            {"path": "state.round_entry.retrieval_contract_version", "condition": "equals", "value": 3},
            {"path": "state.round_entry.search_goal", "condition": "equals", "value": "gap_search"},
            {"path": "input.search_result.retrieval_contract_version", "condition": "equals", "value": 3},
            {"path": "input.search_result.search_goal", "condition": "equals", "value": "gap_search"},
            {"path": "input.search_result.enrichment_manifest", "condition": "present"},
        ]
        root, attempt_dir, state_path = self.make_screen_case("screen-unrelated")
        with self.minimal_contract(agent="screen", task_regex=r"^screen:round_001$", authoritative=auth, template_id="screen.test"), mock.patch.object(PREPARE.WORKFLOW, "validate_screen_attempt_draft", return_value=[]):
            self.assertEqual(self.call_for(root, "screen:round_001", "attempt_001", "--init")[1]["status"], "initialized")
            (attempt_dir / "result.preflight.json").write_bytes(b'{"task_key":"screen:round_001","attempt_id":"attempt_001","value":"ok"}\n')
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["rounds"]["round_001"]["unrelated_diagnostic"] = "x"
            state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
            code, receipt = self.call_for(root, "screen:round_001", "attempt_001", "--publish")
        self.assertEqual(code, 0)
        self.assertEqual(receipt["status"], "published")

        drift_root, _drift_attempt, drift_state_path = self.make_screen_case("screen-selector-drift")
        with self.minimal_contract(agent="screen", task_regex=r"^screen:round_001$", authoritative=auth, template_id="screen.test"), mock.patch.object(PREPARE.WORKFLOW, "validate_screen_attempt_draft", return_value=[]):
            self.assertEqual(self.call_for(drift_root, "screen:round_001", "attempt_001", "--init")[1]["status"], "initialized")
            state = json.loads(drift_state_path.read_text(encoding="utf-8"))
            state["rounds"]["round_001"]["source"] = "scholar"
            drift_state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
            code, receipt = self.call_for(drift_root, "screen:round_001", "attempt_001", "--publish")
        self.assertNotEqual(code, 0)
        self.assertEqual(receipt["issues"][0]["code"], "selector_no_match")

    def test_changed_draft_cannot_recover_published_output(self):
        draft_a = b'{"task_key":"feature","attempt_id":"attempt_001","value":"A"}\n'
        draft_b = b'{"task_key":"feature","attempt_id":"attempt_001","value":"B"}\n'
        with self.minimal_contract(), mock.patch.object(PREPARE.WORKFLOW, "validate_feature_attempt_draft", return_value=[]):
            self.assertEqual(self.call("--init")[1]["status"], "initialized")
            draft = self.attempt_dir / "result.preflight.json"
            draft.write_bytes(draft_a)
            self.assertEqual(self.call("--publish")[1]["status"], "published")
            self.assertEqual(self.call("--publish")[1]["status"], "published")
            draft.write_bytes(draft_b)
            code, receipt = self.call("--publish")
        self.assertNotEqual(code, 0)
        self.assertEqual(receipt["issues"][0]["code"], "draft_changed")
        self.assertEqual((self.attempt_dir / "result.json").read_bytes(), draft_a)

    def test_argument_error_prints_one_json_receipt(self):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = PREPARE.main(["--task", str(self.root), "--init"])
        lines = stdout.getvalue().splitlines()
        self.assertNotEqual(code, 0)
        self.assertEqual(len(lines), 1)
        receipt = json.loads(lines[0])
        self.assertEqual(receipt["status"], "fatal")
        self.assertEqual(receipt["task_key"], None)
        self.assertEqual(receipt["attempt_id"], None)
        self.assertEqual(receipt["issues"], [{"code": "argument_error", "pointer": ""}])
        self.assertIn("usage:", stderr.getvalue())

    def test_strict_json_rejects_nonfinite_and_duplicate_members(self):
        for value in (b"NaN", b"Infinity", b"-Infinity"):
            with self.assertRaises(PREPARE.InvalidJSONConstant):
                PREPARE.strict_json(value)
        with self.assertRaises(PREPARE.DuplicateJSONKey):
            PREPARE.strict_json(b'{"a":1,"a":2}')


if __name__ == "__main__":
    unittest.main()
