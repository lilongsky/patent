import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]


def tree_snapshot(root):
    snapshot = {}
    for path in sorted(root.rglob("*")):
        relative = str(path.relative_to(root))
        if path.is_symlink():
            snapshot[relative] = ("symlink", os.readlink(path))
        elif path.is_dir():
            snapshot[relative] = ("directory",)
        elif path.is_file():
            snapshot[relative] = ("file", path.read_bytes())
    return snapshot


def load_module(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


STARTER = load_module("reply_stage_starter", "scripts/start_reply_stage_attempt.py")
WORKFLOW = load_module("reply_stage_workflow", "scripts/validate_workflow_contract.py")


class ReplyStageAttemptStartTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = (Path(self.tempdir.name) / "workspace" / "CN2024000001A").resolve()
        self.root.mkdir(parents=True)
        self.original_workspace = STARTER.WORKSPACE
        STARTER.WORKSPACE = self.root.parent
        self.state_path = self.root / "workflow_state.json"
        self.files = {
            "case": "selected/case.md",
            "amendment": "selected/amendment.json",
            "review": "selected/review.json",
            "d1": "selected/d1.md",
            "d1_receipt": "selected/d1.json",
            "d2": "selected/d2.md",
            "d2_receipt": "selected/d2.json",
        }
        for relative in self.files.values():
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}", encoding="utf-8")
        self.write_state(self.state_for("amendment-review"))

    def tearDown(self):
        STARTER.WORKSPACE = self.original_workspace
        self.tempdir.cleanup()

    def write_state(self, state):
        self.state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

    def read_state(self):
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def state_for(self, stage):
        status = {
            "amendment-review": "input_ready",
            "reply-review-precheck": "amendment_reviewed",
            "reply-review": "amendment_reviewed",
            "reply": "reply_reviewed",
        }[stage]
        round_state = {
            "notice_round": 3,
            "application_number": "CN2024000001A",
            "status": status,
            "selected_case_documents": {},
        }
        if stage != "amendment-review":
            round_state["selected_amendment_review"] = {
                "task_key": "amendment-review:oa_03",
                "attempt_id": "attempt_001",
                "result_file": self.files["amendment"],
            }
        if stage == "reply":
            round_state["selected_reply_review"] = {
                "task_key": "reply-review:oa_03",
                "attempt_id": "attempt_001",
                "result_file": self.files["review"],
            }
        return {
            "revision": 0,
            "contract_version": 5,
            "tasks": {},
            "running_tasks": [],
            "reply_rounds": {"oa_03_reply": round_state},
        }

    def selected_json(self, _root, _state, _round, field, _agent, _notice_round):
        if field == "selected_amendment_review":
            return {"gate": {"status": "proceed"}}, self.files["amendment"]
        if field == "selected_reply_review":
            return {"outcome": "negative"}, self.files["review"]
        self.fail(f"unexpected selected JSON field: {field}")

    def stage_patches(self):
        return (
            mock.patch.object(STARTER, "preflight_state", return_value=None),
            mock.patch.object(STARTER, "_selected_case_document_inputs", return_value=[self.files["case"]]),
            mock.patch.object(STARTER, "_selected_json_input", side_effect=self.selected_json),
            mock.patch.object(
                STARTER,
                "_selected_prior_art_inputs",
                return_value=(
                    [self.files["d1"], self.files["d1_receipt"], self.files["d2"], self.files["d2_receipt"]],
                    ["D1", "D2"],
                ),
            ),
            mock.patch.object(STARTER, "_selected_root_review_inputs", return_value=[]),
        )

    def start(self, stage, attempt_id="attempt_001"):
        with self.stage_patches()[0], self.stage_patches()[1], self.stage_patches()[2], self.stage_patches()[3], self.stage_patches()[4], self.legal_prerequisite():
            return STARTER.start_attempt(self.state_path, self.read_state()["revision"], stage, 3, attempt_id)

    def legal_prerequisite(self):
        # This unit checks registration markers with selected-input helpers
        # stubbed; substantive selected-Judge admission has separate CLI tests.
        return mock.patch.object(STARTER.REPLY_VALIDATOR, "validate_final_judge_consistency", return_value={
            "claims_allowable": False, "rejection_type": "novelty",
            "claim_results": [{"claim_number": 1, "claims_allowable": False, "rejection_type": "novelty"}],
        })

    def verify(self, stage, attempt_id="attempt_001", require_ready=True):
        with self.stage_patches()[1], self.stage_patches()[2], self.stage_patches()[3], self.stage_patches()[4], self.legal_prerequisite():
            return STARTER.verify_attempt(
                self.state_path, stage, 3, attempt_id, require_ready=require_ready
            )

    def test_starts_each_stage_with_exact_running_marker(self):
        for stage in ("amendment-review", "reply-review-precheck", "reply-review", "reply"):
            with self.subTest(stage=stage):
                shutil.rmtree(self.root / "attempts", ignore_errors=True)
                self.write_state(self.state_for(stage))
                context = self.start(stage)
                state = self.read_state()
                task = state["tasks"][context["task_key"]]
                attempt = task["attempts"][0]
                marker = state["running_tasks"][0]
                self.assertEqual(task["status"], "running")
                self.assertEqual(attempt["status"], "running")
                self.assertEqual(marker["agent"], "reply-review" if stage == "reply-review-precheck" else stage)
                self.assertEqual(marker["attempt_dir"], attempt["attempt_dir"])
                self.assertEqual(marker["output_file"], attempt["output_file"])
                self.assertEqual(marker["input_files"], attempt["input_files"])
                self.assertTrue((self.root / context["attempt_dir"]).is_dir())
                if stage == "reply":
                    self.assertEqual(context["required_legal_conclusions"], ["权利要求1：维持新颖性审查意见。"])
                if stage == "amendment-review":
                    with self.assertRaisesRegex(ValueError, "claim_anchor_file"):
                        self.verify(stage)
                else:
                    self.assertEqual(self.verify(stage)["attempt_dir"], context["attempt_dir"])
                errors = []
                WORKFLOW.validate_reply_stage_attempt_directories(self.root, state, errors)
                self.assertEqual(errors, [])

    def test_first_office_action_starts_stage_in_oa_01_namespace(self):
        state = self.state_for("amendment-review")
        round_state = state["reply_rounds"].pop("oa_03_reply")
        round_state["notice_round"] = 1
        state["reply_rounds"]["oa_01_reply"] = round_state
        self.write_state(state)

        patches = self.stage_patches()
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            context = STARTER.start_attempt(
                self.state_path, 0, "amendment-review", 1, "attempt_001"
            )

        self.assertEqual(context["task_key"], "amendment-review:oa_01")
        self.assertEqual(
            context["attempt_dir"], "attempts/amendment_review_oa_01/attempt_001"
        )
        self.assertTrue((self.root / context["attempt_dir"]).is_dir())
        marker = self.read_state()["running_tasks"][0]
        self.assertEqual(marker["task_key"], "amendment-review:oa_01")
        self.assertNotIn("oa_02", context["attempt_dir"])

    def test_amendment_stage_registers_selected_prior_review_files(self):
        prior = [self.files["d1_receipt"], self.files["d2_receipt"]]
        patches = self.stage_patches()
        with patches[0], patches[1], patches[2], patches[3], mock.patch.object(
            STARTER, "_selected_root_review_inputs", return_value=prior
        ):
            context = STARTER.start_attempt(self.state_path, 0, "amendment-review", 3, "attempt_001")
        self.assertEqual(context["prior_review_files"], prior)
        self.assertEqual(context["input_files"], [self.files["case"], *prior])
        self.assertEqual(
            self.read_state()["tasks"]["amendment-review:oa_03"]["attempts"][0]["input_files"],
            [self.files["case"], *prior],
        )

    def test_selected_task_output_rejects_noncanonical_paths(self):
        output = "attempts/feature/attempt_001/result.json"
        path = self.root / output
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n", encoding="utf-8")
        state = {"tasks": {"feature": {
            "agent": "feature",
            "reply_round_id": None,
            "selected_attempt": "attempt_001",
            "attempts": [{
                "attempt_id": "attempt_001",
                "status": "completed",
                "attempt_dir": "attempts/feature/attempt_001",
                "output_file": output,
            }],
        }}}
        for candidate in (
            output,
            f"./{output}",
            "attempts/feature/attempt_001/./result.json",
            "attempts//feature/attempt_001/result.json",
            f"{output}/",
        ):
            with self.subTest(output_file=candidate):
                state["tasks"]["feature"]["attempts"][0]["output_file"] = candidate
                if candidate == output:
                    self.assertEqual(STARTER._selected_task_output(self.root, state, "feature"), output)
                else:
                    with self.assertRaisesRegex(ValueError, "canonical|components|paths are not safely relative"):
                        STARTER._selected_task_output(self.root, state, "feature")

    def test_amendment_verify_accepts_exact_registered_claim_anchor(self):
        context = self.start("amendment-review")
        anchor = f"{context['attempt_dir']}/claim_anchors.json"
        anchor_path = self.root / anchor
        anchor_path.write_text("{}\n", encoding="utf-8")
        state = self.read_state()
        attempt = state["tasks"][context["task_key"]]["attempts"][0]
        attempt["input_files"].append(anchor)
        attempt["artifact_files"].append(anchor)
        attempt["claim_anchor_file"] = anchor
        attempt["claim_anchor_sha256"] = hashlib.sha256(anchor_path.read_bytes()).hexdigest()
        state["running_tasks"][0]["input_files"] = attempt["input_files"]
        self.write_state(state)

        verified = self.verify("amendment-review")

        self.assertEqual(verified["input_files"], attempt["input_files"])

    def test_amendment_can_interrupt_before_claim_anchor_is_registered(self):
        context = self.start("amendment-review")
        patches = self.stage_patches()
        with patches[1], patches[2], patches[3], patches[4]:
            verified = STARTER.verify_attempt(
                self.state_path, "amendment-review", 3, "attempt_001", require_ready=False
            )

        revision = STARTER.mark_interrupted(
            self.state_path, verified["revision"], context["task_key"], "attempt_001"
        )

        state = self.read_state()
        self.assertEqual(revision, 2)
        self.assertEqual(state["tasks"][context["task_key"]]["status"], "interrupted")
        self.assertEqual(state["running_tasks"], [])

    def test_interrupt_recovers_registration_when_mkdir_was_not_observed(self):
        self.write_state(self.state_for("reply-review"))
        context = self.start("reply-review")
        shutil.rmtree(self.root / context["attempt_dir"])
        verified = self.verify("reply-review", "attempt_001", require_ready=False)
        revision = STARTER.mark_interrupted(
            self.state_path, verified["revision"], context["task_key"], "attempt_001"
        )
        state = self.read_state()
        self.assertEqual(revision, 2)
        self.assertEqual(state["tasks"][context["task_key"]]["status"], "interrupted")
        self.assertEqual(state["running_tasks"], [])

    def test_interrupt_rejects_runtime_binding_on_attempt_or_marker(self):
        self.write_state(self.state_for("reply-review"))
        context = self.start("reply-review")
        base = self.read_state()

        for location in ("attempt", "marker"):
            with self.subTest(location=location):
                state = json.loads(json.dumps(base))
                record = (
                    state["tasks"][context["task_key"]]["attempts"][0]
                    if location == "attempt"
                    else state["running_tasks"][0]
                )
                record["runtime_task_id"] = "ses_live"
                record["runtime_generation"] = 1
                self.write_state(state)
                before = self.state_path.read_bytes()

                with self.assertRaisesRegex(ValueError, "terminalize-runtime"):
                    STARTER.mark_interrupted(
                        self.state_path, context["revision"], context["task_key"], "attempt_001"
                    )

                self.assertEqual(before, self.state_path.read_bytes())

    def test_rejects_wrong_prerequisite_and_non_next_attempt_without_mutating_state(self):
        before = self.state_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "amendment_reviewed"):
            self.start("reply-review")
        self.assertEqual(before, self.state_path.read_bytes())
        self.assertFalse((self.root / "attempts/reply_review_oa_03/attempt_001").exists())

        state = self.state_for("reply-review")
        state["tasks"]["reply-review:oa_03"] = {
            "agent": "reply-review",
            "reply_round_id": "oa_03_reply",
            "status": "interrupted",
            "attempts": [
                {"attempt_id": "attempt_001", "status": "interrupted", "attempt_dir": "attempts/reply_review_oa_03/attempt_001", "output_file": "attempts/reply_review_oa_03/attempt_001/result.json", "input_files": [], "artifact_files": []},
                {"attempt_id": "attempt_002", "status": "interrupted", "attempt_dir": "attempts/reply_review_oa_03/attempt_002", "output_file": "attempts/reply_review_oa_03/attempt_002/result.json", "input_files": [], "artifact_files": []},
            ],
        }
        self.write_state(state)
        before = self.state_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "next safe id attempt_003"):
            self.start("reply-review", "attempt_002")
        self.assertEqual(before, self.state_path.read_bytes())
        context = self.start("reply-review", "attempt_003")
        self.assertEqual(context["attempt_id"], "attempt_003")

    def test_string_running_marker_is_not_a_verifiable_stage_registration(self):
        self.write_state(self.state_for("reply-review"))
        self.start("reply-review")
        state = self.read_state()
        state["running_tasks"] = ["malformed"]
        self.write_state(state)
        with self.assertRaisesRegex(ValueError, "running marker"):
            self.verify("reply-review")
        errors = []
        WORKFLOW.validate_reply_stage_attempt_directories(self.root, self.read_state(), errors)
        self.assertTrue(any("lacks marker" in error for error in errors))
        full_errors = WORKFLOW.validate_task_workspace(self.root)
        self.assertTrue(any("running task must be an object" in error for error in full_errors))

    def test_orphan_stage_directory_is_rejected(self):
        orphan = self.root / "attempts/reply_review_oa_03/attempt_003"
        orphan.mkdir(parents=True)
        errors = []
        WORKFLOW.validate_reply_stage_attempt_directories(self.root, self.read_state(), errors)
        self.assertTrue(any("unregistered reply stage attempt directory" in error for error in errors))

    def test_symlink_attempt_family_is_rejected_without_state_change(self):
        family = self.root / "attempts/amendment_review_oa_03"
        family.parent.mkdir(parents=True)
        outside = self.root.parent / "outside"
        outside.mkdir()
        try:
            family.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlinks unavailable: {exc}")
        before = self.state_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "untrusted symlink"):
            self.start("amendment-review")
        self.assertEqual(before, self.state_path.read_bytes())
        self.assertFalse((outside / "attempt_001").exists())

    def test_mkdir_failure_leaves_state_unchanged(self):
        before = self.state_path.read_bytes()
        with mock.patch.object(STARTER, "create_attempt_dir", side_effect=OSError("mkdir failed")):
            with self.assertRaisesRegex(OSError, "mkdir failed"):
                self.start("amendment-review")
        state = self.read_state()
        self.assertEqual(before, self.state_path.read_bytes())
        self.assertEqual(state["revision"], 0)
        self.assertNotIn("amendment-review:oa_03", state["tasks"])
        self.assertEqual(state["running_tasks"], [])
        self.assertFalse((self.root / "attempts/amendment_review_oa_03/attempt_001").exists())

    def test_parent_swap_does_not_create_stage_attempt_outside_workspace(self):
        attempts = self.root / "attempts"
        attempts.mkdir()
        moved = self.root / "attempts-moved"
        outside = self.root.parent / "outside"
        outside.mkdir()
        before = self.state_path.read_bytes()
        real_make_directory = STARTER.SECURITY.make_directory
        swapped = False

        def swap_parent(root, relative, **kwargs):
            nonlocal swapped
            if not swapped:
                swapped = True
                attempts.rename(moved)
                attempts.symlink_to(outside, target_is_directory=True)
            return real_make_directory(root, relative, **kwargs)

        try:
            with mock.patch.object(STARTER.SECURITY, "make_directory", side_effect=swap_parent):
                with self.assertRaisesRegex(ValueError, "untrusted symlink|not safely openable"):
                    self.start("amendment-review")
        finally:
            if attempts.is_symlink():
                attempts.unlink()
            if moved.exists():
                moved.rename(attempts)
        self.assertTrue(swapped)
        self.assertEqual(before, self.state_path.read_bytes())
        self.assertFalse((outside / "amendment_review_oa_03").exists())

    def test_state_commit_failure_removes_only_new_empty_attempt_directory(self):
        lock_path = self.state_path.with_name(".workflow_state.json.lock")
        before = self.state_path.read_bytes()
        entries = tree_snapshot(self.root)
        with mock.patch.object(STARTER.UPDATER, "_write_state", side_effect=OSError("state write failed")):
            with self.assertRaisesRegex(OSError, "state write failed"):
                self.start("amendment-review")
        self.assertEqual(before, self.state_path.read_bytes())
        self.assertEqual(entries, tree_snapshot(self.root))
        self.assertFalse(lock_path.exists())
        self.assertFalse((self.root / "attempts").exists())
        self.assertFalse((self.root / "attempts/amendment_review_oa_03/attempt_001").exists())

    def _subprocess_fixture(self):
        fixture_module = load_module("reply_round_start_fixture", "tests/test_validate_reply_round.py")
        fixture = fixture_module.ReplyRoundValidationTest("runTest")
        fixture.setUp()
        amendment_path, _task_info, _feature_path, _compare_path, _judge_path = fixture.enable_material_recheck()
        root = fixture.root
        round_state = fixture.state["reply_rounds"][fixture.round_id]
        round_state.pop("selected_evidence_recheck", None)
        round_state.pop("selected_reply_review", None)
        round_state.pop("selected_reply", None)
        round_state["status"] = "reply_prechecked"
        fixture.state.update({
            "revision": 7,
            "contract_version": 5,
            "search_source_priority": {"status": "pending"},
            "search_gap_exists": False,
            "search_gap_source_files": [],
            "running_tasks": [],
        })
        precheck = root / "attempts/reply_review_precheck_oa_03/attempt_001/result.json"
        precheck.parent.mkdir(parents=True, exist_ok=True)
        precheck.write_text(json.dumps({
            "schema_version": 2,
            "phase": "precheck", "task_key": "reply-review-precheck:oa_03", "attempt_id": "attempt_001",
            "reply_round_id": fixture.round_id, "notice_round": 3, "application_number": "CN2024000001A",
            "input_manifest_file": fixture.manifest_file, "input_manifest_sha256": fixture.manifest_sha,
            "input_hashes": fixture.input_hashes,
            "amendment_review_file": str(amendment_path.relative_to(root)),
            "amendment_review_sha256": hashlib.sha256(amendment_path.read_bytes()).hexdigest(),
            "basis_ids": ["ck-1"],
            "points": [{
                "point_id": 1, "basis_id": "ck-1", "challenge_status": "none",
                "used_in_prior_office_action": True, "argument_summary": "point", "claim_basis": "explicit",
                "argument_merit": "unsupported", "outcome_impact": "none", "chain_coverage": "covered",
            }],
            "route": "rerun_feature_compare_judge", "uses_new_prior_art": False, "automatic_search": False,
        }), encoding="utf-8")
        precheck_file = str(precheck.relative_to(root))
        precheck_sha = hashlib.sha256(precheck.read_bytes()).hexdigest()
        round_state["selected_reply_precheck"] = {
            "task_key": "reply-review-precheck:oa_03", "attempt_id": "attempt_001",
            "result_file": precheck_file, "result_sha256": precheck_sha,
        }
        fixture.state["tasks"]["reply-review-precheck:oa_03"] = {
            "agent": "reply-review", "reply_round_id": fixture.round_id,
            "selected_attempt": "attempt_001", "status": "completed", "attempts": [{
                "attempt_id": "attempt_001", "status": "completed",
                "attempt_dir": "attempts/reply_review_precheck_oa_03/attempt_001",
                "output_file": precheck_file, "result_sha256": precheck_sha,
                "input_files": [], "artifact_files": [],
            }],
        }
        for key in ("reply-feature:oa_03", "reply-compare:oa_03:D1", "reply-judge:oa_03"):
            fixture.state["tasks"].pop(key, None)
        for family in ("reply_feature_oa_03", "reply_compare_oa_03_D1", "reply_judge_oa_03"):
            shutil.rmtree(root / "attempts" / family, ignore_errors=True)
        fixture.save_state()
        case = ROOT / "workspace" / ".p1-6-start-feature"
        shutil.rmtree(case, ignore_errors=True)
        shutil.copytree(root, case)
        return fixture, case

    def _anchor_subprocess_fixture(self):
        fixture_module = load_module("reply_anchor_start_fixture", "tests/test_validate_reply_round.py")
        fixture = fixture_module.ReplyRoundValidationTest("runTest")
        fixture.setUp()
        fixture.build("negative")
        root = fixture.root
        round_state = fixture.state["reply_rounds"][fixture.round_id]
        round_state["status"] = "input_ready"
        for field in ("selected_amendment_review", "selected_reply_precheck", "selected_reply_review", "selected_reply"):
            round_state.pop(field, None)
        task_key = "amendment-review:oa_03"
        task = fixture.state["tasks"][task_key]
        attempt = task["attempts"][0]
        (root / attempt["claim_anchor_file"]).unlink()
        task["status"] = "running"
        task.pop("selected_attempt", None)
        attempt["status"] = "running"
        for field in ("claim_anchor_file", "claim_anchor_sha256"):
            attempt.pop(field, None)
        fixture.state["revision"] = 1
        original_workspace = STARTER.WORKSPACE
        STARTER.WORKSPACE = root.parent
        try:
            context = STARTER.stage_context(
                root / "workflow_state.json", fixture.state, "amendment-review", 3, "attempt_001"
            )
        finally:
            STARTER.WORKSPACE = original_workspace
        attempt["input_files"] = context["input_files"]
        attempt["artifact_files"] = []
        fixture.state["running_tasks"] = [{
            "task_key": task_key,
            "agent": "amendment-review",
            "attempt_id": "attempt_001",
            "attempt_dir": attempt["attempt_dir"],
            "output_file": attempt["output_file"],
            "input_files": list(attempt["input_files"]),
            "status": "running",
        }]
        fixture.save_state()
        case = ROOT / "workspace" / ".p1-6-anchor-bind"
        shutil.rmtree(case, ignore_errors=True)
        shutil.copytree(root, case)
        statement = fixture.case_document_files["applicant_statement"]
        authority = fixture.case_document_files["amended_claims"]
        fixture.tearDown()
        return case, statement, authority

    @staticmethod
    def _run_start(case, stage, revision, attempt_id="attempt_001", doc_id=None, interrupt=False):
        command = [
            sys.executable, "scripts/start_reply_stage_attempt.py", "--state", str(case / "workflow_state.json"),
            "--stage", stage, "--notice-round", "3", "--attempt-id", attempt_id,
            "--expected-revision", str(revision),
        ]
        if doc_id is not None:
            command.extend(("--doc-id", doc_id))
        if interrupt:
            command.append("--interrupt")
        return subprocess.run(command, capture_output=True, text=True)

    def test_recheck_subprocess_start_interrupt_recovery_and_task_shapes(self):
        fixture, case = self._subprocess_fixture()
        try:
            command = [
                sys.executable, "scripts/start_reply_stage_attempt.py", "--state",
                str(case / "workflow_state.json"), "--stage", "reply-feature",
                "--notice-round", "3", "--attempt-id", "attempt_001", "--expected-revision", "7",
            ]
            processes = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
            results = [process.communicate() + (process.returncode,) for process in processes]
            self.assertEqual(sorted(item[2] for item in results), [0, 1], results)
            state = json.loads((case / "workflow_state.json").read_text())
            self.assertEqual(len(state["tasks"]["reply-feature:oa_03"]["attempts"]), 1)
            self.assertEqual(len(state["running_tasks"]), 1)

            interrupted = self._run_start(case, "reply-feature", 8, interrupt=True)
            self.assertEqual(interrupted.returncode, 0, interrupted.stderr)
            restarted = self._run_start(case, "reply-feature", 9, "attempt_002")
            self.assertEqual(restarted.returncode, 0, restarted.stderr)
            state = json.loads((case / "workflow_state.json").read_text())
            self.assertEqual(state["tasks"]["reply-feature:oa_03"]["attempts"][0]["status"], "interrupted")
            self.assertEqual(state["running_tasks"][0]["task_key"], "reply-feature:oa_03")
            self.assertEqual(state["running_tasks"][0]["attempt_id"], "attempt_002")
            errors = []
            WORKFLOW.validate_reply_stage_attempt_directories(case, state, errors)
            self.assertEqual(errors, [])
        finally:
            shutil.rmtree(case, ignore_errors=True)
            fixture.tearDown()

    def test_recheck_task_key_shapes(self):
        state = self.state_for("reply-review")
        state["reply_rounds"]["oa_03_reply"]["status"] = "reply_prechecked"
        precheck = self.files["review"]
        with mock.patch.object(
            STARTER,
            "_recheck_context",
            return_value=([self.files["case"], precheck], ["D1"], "rerun_feature_compare_judge"),
        ):
            compare = STARTER.stage_context(
                self.state_path, state, "reply-compare", 3, "attempt_001", "D1"
            )
            judge = STARTER.stage_context(
                self.state_path, state, "reply-judge", 3, "attempt_001"
            )
        self.assertEqual(compare["task_key"], "reply-compare:oa_03:D1")
        self.assertEqual(compare["attempt_dir"], "attempts/reply_compare_oa_03_D1/attempt_001")
        self.assertEqual(judge["task_key"], "reply-judge:oa_03")
        self.assertEqual(judge["attempt_dir"], "attempts/reply_judge_oa_03/attempt_001")
        self.assertIn(precheck, judge["input_files"])

    def test_claim_anchor_subprocess_bind_and_verify_is_single_transaction(self):
        case, statement, authority = self._anchor_subprocess_fixture()
        try:
            claim_command = [
                sys.executable, "scripts/claim_anchor.py",
                "--task-key", "amendment-review:oa_03",
                "--attempt-id", "attempt_001",
                "--attempt-dir", "attempts/amendment_review_oa_03/attempt_001",
                "--applicant-statement", statement,
                "--authority", authority,
                "--workspace", str(case),
            ]
            generated = subprocess.run(claim_command, capture_output=True, text=True)
            self.assertEqual(generated.returncode, 0, generated.stderr)
            bind_command = [
                sys.executable, "scripts/start_reply_stage_attempt.py",
                "--state", str(case / "workflow_state.json"),
                "--stage", "amendment-review", "--notice-round", "3",
                "--attempt-id", "attempt_001", "--expected-revision", "1",
                "--bind-claim-anchor",
            ]
            processes = [subprocess.Popen(bind_command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
            results = [process.communicate() + (process.returncode,) for process in processes]
            self.assertEqual(sorted(item[2] for item in results), [0, 1], results)
            state_path = case / "workflow_state.json"
            state = json.loads(state_path.read_text())
            attempt = state["tasks"]["amendment-review:oa_03"]["attempts"][0]
            marker = state["running_tasks"][0]
            anchor = "attempts/amendment_review_oa_03/attempt_001/claim_anchors.json"
            self.assertEqual(attempt["input_files"].count(anchor), 1)
            self.assertEqual(attempt["artifact_files"], [anchor])
            self.assertEqual(attempt["claim_anchor_file"], anchor)
            self.assertEqual(marker["input_files"], attempt["input_files"])
            before_duplicate = state_path.read_bytes()
            duplicate_command = list(bind_command)
            duplicate_command[duplicate_command.index("--expected-revision") + 1] = "2"
            duplicate = subprocess.run(duplicate_command, capture_output=True, text=True)
            self.assertNotEqual(duplicate.returncode, 0)
            self.assertEqual(before_duplicate, state_path.read_bytes())
            verify_command = [
                sys.executable, "scripts/start_reply_stage_attempt.py",
                "--state", str(state_path), "--stage", "amendment-review",
                "--notice-round", "3", "--attempt-id", "attempt_001", "--verify",
            ]
            verified = subprocess.run(verify_command, capture_output=True, text=True)
            self.assertEqual(verified.returncode, 0, verified.stderr)
        finally:
            shutil.rmtree(case, ignore_errors=True)

    def test_claim_anchor_binding_rejects_wrong_revision_and_marker_shape(self):
        anchor_rel = "attempts/amendment_review_oa_03/attempt_001/claim_anchors.json"
        anchor_path = self.root / anchor_rel
        anchor_path.parent.mkdir(parents=True, exist_ok=True)
        anchor_path.write_text("{}\n", encoding="utf-8")
        base_attempt = {
            "attempt_id": "attempt_001", "status": "running",
            "attempt_dir": "attempts/amendment_review_oa_03/attempt_001",
            "output_file": "attempts/amendment_review_oa_03/attempt_001/result.json",
            "input_files": [self.files["case"]], "artifact_files": [],
        }
        base_marker = {
            "task_key": "amendment-review:oa_03", "agent": "amendment-review",
            "attempt_id": "attempt_001", "attempt_dir": base_attempt["attempt_dir"],
            "output_file": base_attempt["output_file"], "input_files": [self.files["case"]],
            "status": "running",
        }

        def write_binding_state(marker):
            self.write_state({
                "revision": 1,
                "tasks": {"amendment-review:oa_03": {
                    "agent": "amendment-review", "reply_round_id": "oa_03_reply",
                    "status": "running", "attempts": [dict(base_attempt)],
                }},
                "running_tasks": [marker],
            })

        write_binding_state(dict(base_marker))
        before = self.state_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "expected revision"):
            STARTER.bind_claim_anchor(self.state_path, 0, 3, "attempt_001")
        self.assertEqual(before, self.state_path.read_bytes())

        malformed_marker = dict(base_marker)
        malformed_marker["input_files"] = []
        write_binding_state(malformed_marker)
        before = self.state_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "input/artifact shape"):
            STARTER.bind_claim_anchor(self.state_path, 1, 3, "attempt_001")
        self.assertEqual(before, self.state_path.read_bytes())

        write_binding_state(dict(base_marker))
        outside = self.root / "anchor-alias-source"
        outside.write_text("{}\n", encoding="utf-8")
        anchor_path.unlink()
        try:
            anchor_path.hardlink_to(outside)
        except OSError as exc:
            self.skipTest(f"hardlinks unavailable: {exc}")
        before = self.state_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "unique regular file"):
            STARTER.bind_claim_anchor(self.state_path, 1, 3, "attempt_001")
        self.assertEqual(before, self.state_path.read_bytes())


if __name__ == "__main__":
    unittest.main()
