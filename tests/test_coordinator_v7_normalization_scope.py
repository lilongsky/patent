"""Regression coverage for normalization acceptance and user material scope."""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "normalization_scope_lifecycle_fixture",
    ROOT / "tests" / "test_coordinator_v7_material_lifecycle.py",
)
assert SPEC and SPEC.loader
FIXTURE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(FIXTURE)


class CoordinatorV7NormalizationScopeTest(unittest.TestCase):
    """Exercise scope resolution through the coordinator action interface."""

    def setUp(self) -> None:
        self.case = FIXTURE.CoordinatorV7MaterialLifecycleTest("runTest")
        self.case.setUp()

    def tearDown(self) -> None:
        self.case.tearDown()

    def test_late_exclusion_does_not_resurrect_old_actions_or_ready_fetch(self) -> None:
        material_a = self.case._register_pdf(requested_actions=["fetch", "compare"])
        first = self.case._accept_normalization(
            material_a, "CN115034454A alpha", "scope-a-first"
        )
        state = self.case.case.read_state()
        old_candidate_ids = {
            candidate_id
            for candidate_id, candidate in state["coordination"]["candidates"].items()
            if candidate.get("material_id") == material_a
        }
        self.assertEqual(len(old_candidate_ids), 1)
        old_candidate_id = next(iter(old_candidate_ids))
        old_candidate = copy.deepcopy(state["coordination"]["candidates"][old_candidate_id])

        registered_b = self.case.case.run_action("register-material", {
            "source": "CN999999999A",
            "source_kind": "publication_number",
            "source_type": "user",
            "purposes": ["document_review"],
            "requested_actions": ["fetch", "compare"],
            "required_by": "user_explicit_all",
        })
        material_b = registered_b["material_id"]
        self.case.case.run_action("intervene", {
            "kind": "reopen_selection",
            "task_key": first["dispatch"]["task_key"],
            "reason": "retry normalization before the later scope change",
        })

        original_run = self.case.case.run_action
        observed_scope: dict[str, object] = {}

        def run_then_change_scope(action, payload=None):
            result = original_run(action, payload)
            if (
                action == "start"
                and isinstance(payload, dict)
                and payload.get("executor", {}).get("execution_id") == "scope-a-second"
            ):
                original_run("record-intent", {
                    "instruction": "Only process material B now.",
                    "scope": "specified_materials",
                    "material_ids": [material_b],
                    "requested_actions": ["fetch", "compare"],
                })
                scoped_state = self.case.case.read_state()
                observed_scope["old_obligations"] = {
                    key: copy.deepcopy(value)
                    for key, value in scoped_state["coordination"]["obligations"].items()
                    if value.get("candidate_id") == old_candidate_id
                }
            return result

        self.case.case.run_action = run_then_change_scope
        try:
            second = self.case._accept_normalization(
                material_a, "CN115034454A bravo", "scope-a-second"
            )
        finally:
            self.case.case.run_action = original_run

        self.assertTrue(observed_scope.get("old_obligations"))
        state = self.case.case.read_state()
        candidates = state["coordination"]["candidates"]
        self.assertEqual(candidates[old_candidate_id], old_candidate)
        for obligation_id, before in observed_scope["old_obligations"].items():
            self.assertEqual(state["coordination"]["obligations"][obligation_id], before)
            self.assertEqual(before["status"], "withdrawn")

        new_candidate_ids = {
            candidate_id
            for candidate_id, candidate in candidates.items()
            if candidate.get("material_id") == material_a
        } - old_candidate_ids
        self.assertEqual(len(new_candidate_ids), 1)
        new_candidate_id = next(iter(new_candidate_ids))
        self.assertEqual(candidates[new_candidate_id]["requested_actions"], [])
        self.assertFalse(any(
            obligation.get("candidate_id") == new_candidate_id
            and obligation.get("action") in {"fetch", "compare"}
            for obligation in state["coordination"]["obligations"].values()
        ))

        material = state["coordination"]["materials"][material_a]
        self.assertIn(
            first["normalized_path"],
            [item.get("normalized_file") for item in material.get("normalization_history", [])],
        )
        self.assertEqual(
            candidates[old_candidate_id]["source_artifact"]["path"],
            first["normalized_path"],
        )
        self.assertEqual(
            hashlib.sha256(
                (self.case.case.case / first["normalized_path"]).read_bytes()
            ).hexdigest(),
            first["normalized_sha"],
        )
        ready = self.case.case.run_action("inspect")["ready"]
        self.assertNotIn(f"start:fetch_candidate:{new_candidate_id}", ready)
        self.assertNotIn(f"start:fetch_candidate:{old_candidate_id}", ready)
        self.assertEqual(second["normalized_sha"], material["normalization"]["normalized_sha256"])

    def test_explicit_empty_actions_remain_empty_at_acceptance(self) -> None:
        material_id = self.case._register_pdf(requested_actions=["fetch", "compare"])
        started = self.case.case.run_action("start", {
            "agent": "fetch",
            "mode": "material_normalization",
            "material_id": material_id,
            "purpose": "document_review",
            "executor": {"mode": "coordinator", "execution_id": "scope-explicit-empty"},
        })["dispatch"]
        self.case.case.run_action("record-intent", {
            "instruction": "Keep this material for review without follow-up actions.",
            "scope": "specified_materials",
            "material_ids": [material_id],
            "requested_actions": [],
        })
        self._finish_normalization(started, material_id, "CN115034454A explicit empty")
        state = self.case.case.read_state()
        candidate_id = next(iter(state["coordination"]["candidates"]))
        self.assertEqual(state["coordination"]["candidates"][candidate_id]["requested_actions"], [])
        self.assertFalse(any(
            obligation.get("candidate_id") == candidate_id
            and obligation.get("action") in {"fetch", "compare"}
            for obligation in state["coordination"]["obligations"].values()
        ))
        self.assertNotIn(f"start:fetch_candidate:{candidate_id}", self.case.case.run_action("inspect")["ready"])

    def test_without_an_explicit_scope_legacy_action_fallback_remains(self) -> None:
        material_id = self.case._register_pdf(requested_actions=["fetch", "compare"])
        self.case._accept_normalization(
            material_id, "CN115034454A without a new intent", "scope-no-new-intent"
        )
        state = self.case.case.read_state()
        candidate = next(iter(state["coordination"]["candidates"].values()))
        self.assertEqual(candidate["requested_actions"], ["fetch", "compare"])
        candidate_id = candidate["candidate_id"]
        self.assertEqual(
            state["coordination"]["obligations"][f"obl_{candidate_id}_fetch"]["status"],
            "required",
        )

    def _finish_normalization(self, dispatch: dict, material_id: str, text: str) -> None:
        state = self.case.case.read_state()
        material = state["coordination"]["materials"][material_id]
        attempt = next(
            item for item in state["tasks"][dispatch["task_key"]]["attempts"]
            if item["attempt_id"] == dispatch["attempt_id"]
        )
        encoded = text.encode("utf-8")
        normalized_path = attempt["fulltext_output_file"]
        (self.case.case.case / normalized_path).write_bytes(encoded)
        result = {
            "task_key": dispatch["task_key"],
            "attempt_id": dispatch["attempt_id"],
            "task_id": FIXTURE.FIXTURE.PUBLICATION,
            "mode": "material_normalization",
            "status": "success",
            "method": "existing_file",
            "file_path": normalized_path,
            "char_count": len(text),
            "attempts": [{
                "source": "existing_file",
                "status": "success",
                "raw_evidence_path": material["path"],
                "raw_evidence_sha256": material["sha256"],
            }],
            "error_code": None,
            "error": None,
            "fetch_contract_version": 7,
            "source": attempt["source"],
            "purpose": "document_review",
            "fulltext_sha256": hashlib.sha256(encoded).hexdigest(),
        }
        (self.case.case.case / attempt["output_file"]).write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        accepted = self.case.case.run_action("accept", {
            "task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"],
        })
        self.assertEqual(accepted["status"], "accepted")


if __name__ == "__main__":
    unittest.main()
