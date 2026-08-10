import hashlib
import importlib.util
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]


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
        with self.stage_patches()[0], self.stage_patches()[1], self.stage_patches()[2], self.stage_patches()[3], self.stage_patches()[4]:
            return STARTER.start_attempt(self.state_path, self.read_state()["revision"], stage, 3, attempt_id)

    def verify(self, stage, attempt_id="attempt_001"):
        with self.stage_patches()[1], self.stage_patches()[2], self.stage_patches()[3], self.stage_patches()[4]:
            return STARTER.verify_attempt(self.state_path, stage, 3, attempt_id)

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
                if stage == "amendment-review":
                    with self.assertRaisesRegex(ValueError, "claim_anchor_file"):
                        self.verify(stage)
                else:
                    self.assertEqual(self.verify(stage)["attempt_dir"], context["attempt_dir"])
                errors = []
                WORKFLOW.validate_reply_stage_attempt_directories(self.root, state, errors)
                self.assertEqual(errors, [])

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

    def test_mkdir_failure_marks_registered_stage_interrupted_and_clears_marker(self):
        with mock.patch.object(STARTER, "create_attempt_dir", side_effect=OSError("mkdir failed")):
            with self.assertRaisesRegex(OSError, "mkdir failed"):
                self.start("amendment-review")
        state = self.read_state()
        task = state["tasks"]["amendment-review:oa_03"]
        self.assertEqual(state["revision"], 2)
        self.assertEqual(task["status"], "interrupted")
        self.assertEqual(task["attempts"][0]["status"], "interrupted")
        self.assertEqual(state["running_tasks"], [])
        self.assertFalse((self.root / "attempts/amendment_review_oa_03/attempt_001").exists())


if __name__ == "__main__":
    unittest.main()
