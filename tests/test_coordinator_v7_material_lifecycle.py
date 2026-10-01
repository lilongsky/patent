"""End-to-end material normalization and identity recovery transitions."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import unittest
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "material_lifecycle_acceptance_fixture", ROOT / "tests" / "test_coordinator_v7_acceptance.py"
)
assert SPEC and SPEC.loader
FIXTURE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(FIXTURE)
MATERIAL_SPEC = importlib.util.spec_from_file_location(
    "material_lifecycle_transition", ROOT / "scripts" / "material_intake.py"
)
assert MATERIAL_SPEC and MATERIAL_SPEC.loader
MATERIAL = importlib.util.module_from_spec(MATERIAL_SPEC)
MATERIAL_SPEC.loader.exec_module(MATERIAL)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class CoordinatorV7MaterialLifecycleTest(unittest.TestCase):
    def setUp(self) -> None:
        self.case = FIXTURE.CoordinatorV7AcceptanceTest()
        self.case.setUp()

    def tearDown(self) -> None:
        self.case.tearDown()

    def _register_pdf(self, *, requested_actions: list[str] | None = None) -> str:
        source = self.case.case / "manual_inputs/lifecycle/source.pdf"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b"%PDF-1.7\nopaque original material bytes\n")
        receipt = self.case.run_action("register-material", {
            "source": str(source),
            "source_kind": "file",
            "source_type": "user",
            "purposes": ["document_review"],
            **({"requested_actions": requested_actions} if requested_actions is not None else {}),
            **({"required_by": "user_explicit_all"} if requested_actions is not None else {}),
        })
        return receipt["material_id"]

    def _accept_normalization(
        self, material_id: str, text: str, execution_id: str,
    ) -> dict[str, Any]:
        dispatch = self.case.run_action("start", {
            "agent": "fetch",
            "mode": "material_normalization",
            "material_id": material_id,
            "purpose": "document_review",
            "executor": {"mode": "coordinator", "execution_id": execution_id},
        })["dispatch"]
        state = self.case.read_state()
        material = state["coordination"]["materials"][material_id]
        attempt = next(
            item for item in state["tasks"][dispatch["task_key"]]["attempts"]
            if item["attempt_id"] == dispatch["attempt_id"]
        )
        normalized_path = attempt["fulltext_output_file"]
        encoded = text.encode("utf-8")
        normalized_sha = _sha(encoded)
        (self.case.case / normalized_path).write_bytes(encoded)
        result = {
            "task_key": dispatch["task_key"],
            "attempt_id": dispatch["attempt_id"],
            "task_id": FIXTURE.PUBLICATION,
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
            "fulltext_sha256": normalized_sha,
        }
        (self.case.case / attempt["output_file"]).write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        accepted = self.case.run_action("accept", {
            "task_key": dispatch["task_key"], "attempt_id": dispatch["attempt_id"],
        })
        self.assertEqual(accepted["status"], "accepted")
        return {
            "dispatch": dispatch,
            "normalized_path": normalized_path,
            "normalized_sha": normalized_sha,
        }

    def test_failed_fetch_after_identity_resolution_keeps_recovery_blocker(self) -> None:
        registered = self.case.run_action("register-material", {
            "source": "A controlled citation title with a stable identity",
            "source_kind": "reference",
            "source_type": "user",
            "purposes": ["document_review"],
            "requested_actions": ["fetch", "compare"],
            "required_by": "user_explicit_all",
        })
        candidate_id = registered["candidate_ids"][0]
        task_key = f"fetch_candidate_{candidate_id}"
        failed_output = f"attempts/{task_key}/attempt_001/result.json"
        failed_payload = {
            "task_key": task_key,
            "attempt_id": "attempt_001",
            "status": "failed",
            "error_code": "fulltext_not_accessible",
        }
        output = self.case.case / failed_output
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(failed_payload) + "\n", encoding="utf-8")
        state = self.case.read_state()
        state["tasks"][task_key] = {
            "agent": "fetch",
            "status": "failed",
            "selected_attempt": None,
            "attempts": [{
                "attempt_id": "attempt_001",
                "status": "failed",
                "contract_version": 7,
                "attempt_dir": f"attempts/{task_key}/attempt_001",
                "output_file": failed_output,
                "result_sha256": _sha(output.read_bytes()),
                "executor": {"mode": "coordinator", "execution_id": "lifecycle-failed-fetch"},
            }],
        }
        self.case.write_state(state)

        evidence = self.case.case / "evidence/identity.txt"
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence_bytes = b"Independent identity evidence for the controlled citation.\n"
        evidence.write_bytes(evidence_bytes)
        self.case.run_action("intervene", {
            "kind": "resolve_identity",
            "candidate_id": candidate_id,
            "reason": "the exact evidence verifies the citation identity",
            "verification": {
                "status": "verified",
                "resolved_identity": {"kind": "bibliographic", "value": "A controlled citation title"},
                "evidence_path": "evidence/identity.txt",
                "evidence_sha256": _sha(evidence_bytes),
                "source": "controlled local identity receipt",
            },
        })
        state = self.case.read_state()
        fetch = state["coordination"]["obligations"][f"obl_{candidate_id}_fetch"]
        self.assertEqual(fetch["status"], "blocked")
        self.assertEqual(fetch["blocker"], "failed_attempt")
        self.assertEqual(fetch["failure_task_key"], task_key)
        self.assertEqual(fetch["failure_attempt_id"], "attempt_001")
        self.assertIn("fulltext_not_accessible", fetch["reason"])
        self.assertEqual(fetch["next_step"], f"review:failed_attempt:{task_key}/attempt_001")
        inspected = self.case.run_action("inspect")
        self.assertIn(f"review:failed_attempt:{task_key}/attempt_001", inspected["ready"])
        self.assertTrue(
            any(item.get("kind") == "resolve_identity" and item.get("identity_preserved_failures")
                    for item in state["coordination"]["decisions"])
        )

    def test_changed_failed_result_file_falls_back_to_generic_recovery_code(self) -> None:
        registered = self.case.run_action("register-material", {
            "source": "A second controlled citation title",
            "source_kind": "reference", "source_type": "user",
            "purposes": ["document_review"],
            "requested_actions": ["fetch"], "required_by": "user_explicit_all",
        })
        candidate_id = registered["candidate_ids"][0]
        task_key = f"fetch_candidate_{candidate_id}"
        output = self.case.case / f"attempts/{task_key}/attempt_001/result.json"
        output.parent.mkdir(parents=True, exist_ok=True)
        original = json.dumps({"status": "failed", "error_code": "fulltext_not_accessible"}) + "\n"
        output.write_text(original, encoding="utf-8")
        state = self.case.read_state()
        state["tasks"][task_key] = {
            "agent": "fetch", "status": "failed", "selected_attempt": None,
            "attempts": [{
                "attempt_id": "attempt_001", "status": "failed", "contract_version": 7,
                "attempt_dir": f"attempts/{task_key}/attempt_001",
                "output_file": output.relative_to(self.case.case).as_posix(),
                "result_sha256": _sha(original.encode("utf-8")),
                "executor": {"mode": "coordinator", "execution_id": "lifecycle-mutated-failure"},
            }],
        }
        self.case.write_state(state)
        output.write_text(
            json.dumps({"status": "failed", "error_code": "forged_after_terminalization"}) + "\n",
            encoding="utf-8",
        )
        evidence = self.case.case / "evidence/identity-second.txt"
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence_bytes = b"Independent evidence for the second citation.\n"
        evidence.write_bytes(evidence_bytes)
        self.case.run_action("intervene", {
            "kind": "resolve_identity", "candidate_id": candidate_id,
            "reason": "the exact evidence verifies the second citation identity",
            "verification": {
                "status": "verified",
                "resolved_identity": {"kind": "bibliographic", "value": "A second controlled citation title"},
                "evidence_path": "evidence/identity-second.txt",
                "evidence_sha256": _sha(evidence_bytes),
            },
        })
        obligation = self.case.read_state()["coordination"]["obligations"][f"obl_{candidate_id}_fetch"]
        self.assertEqual(obligation["failure_code"], "task_failed")
        self.assertNotIn("forged_after_terminalization", obligation["reason"])

    def test_pdf_retry_deduplicates_same_hash_and_preserves_first_candidate_binding(self) -> None:
        material_id = self._register_pdf(requested_actions=["fetch", "compare"])
        text = "# Accepted text\n\nCited CN115034454A in the exact normalized artifact.\n"
        first = self._accept_normalization(material_id, text, "lifecycle-normalize-1")
        state = self.case.read_state()
        candidates = state["coordination"]["candidates"]
        self.assertEqual(len(candidates), 1)
        candidate_id, first_candidate = next(iter(candidates.items()))
        first_material = state["coordination"]["materials"][material_id]
        first_receipt = first_material["normalization"]
        first_obligations = {
            key: value for key, value in state["coordination"]["obligations"].items()
            if value.get("candidate_id") == candidate_id
        }

        self.case.run_action("intervene", {
            "kind": "reopen_selection",
            "task_key": first["dispatch"]["task_key"],
            "reason": "retry the same normalized bytes after a recoverable local interruption",
        })
        second = self._accept_normalization(material_id, text, "lifecycle-normalize-2")
        state = self.case.read_state()
        self.assertEqual(list(state["coordination"]["candidates"]), [candidate_id])
        self.assertEqual(
            state["coordination"]["candidates"][candidate_id]["source_artifact"],
            first_candidate["source_artifact"],
        )
        self.assertEqual(
            state["coordination"]["candidates"][candidate_id]["identity_resolution"],
            first_candidate["identity_resolution"],
        )
        self.assertEqual(
            {key: value for key, value in state["coordination"]["obligations"].items()
             if value.get("candidate_id") == candidate_id},
            first_obligations,
        )
        material = state["coordination"]["materials"][material_id]
        self.assertEqual(material["normalization"]["normalized_sha256"], first_receipt["normalized_sha256"])
        self.assertEqual(material["normalization"]["normalized_file"], second["normalized_path"])
        self.assertIn(first_receipt, material["normalization_history"])
        self.assertEqual(len(material["normalization_history"]), 1)
        review_id = next(
            key for key, value in state["coordination"]["obligations"].items()
            if value.get("material_id") == material_id and value.get("candidate_id") is None
            and value.get("action") == "review"
        )
        self.assertEqual(
            state["coordination"]["obligations"][review_id]["source_artifact"],
            first_candidate["source_artifact"],
        )

    def test_registered_text_candidate_is_immutable_when_normalization_adds_occurrence(self) -> None:
        source = self.case.case / "manual_inputs/lifecycle/already-registered.md"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("A source citation: CN115034454A\n", encoding="utf-8")
        registered = self.case.run_action("register-material", {
            "source": str(source),
            "source_kind": "file",
            "source_type": "user",
            "purposes": ["document_review"],
            "requested_actions": ["fetch", "compare"],
            "required_by": "user_explicit_all",
        })
        raw_id = registered["candidate_ids"][0]
        self.case.run_action("intervene", {
            "kind": "candidate_disposition",
            "candidate_id": raw_id,
            "disposition": "out_of_scope",
            "reason": "the original material occurrence was excluded before normalization",
        })
        before = self.case.read_state()["coordination"]["candidates"][raw_id]
        self._accept_normalization(material_id=registered["material_id"], text=source.read_text(), execution_id="lifecycle-text-normalize")
        state = self.case.read_state()
        self.assertEqual(len(state["coordination"]["candidates"]), 2)
        self.assertEqual(state["coordination"]["candidates"][raw_id], before)
        normalized = [
            candidate for candidate_id, candidate in state["coordination"]["candidates"].items()
            if candidate_id != raw_id
        ]
        self.assertEqual(len(normalized), 1)
        self.assertEqual(normalized[0]["source_artifact"]["kind"], "material_normalization")
        self.assertNotEqual(normalized[0]["source_artifact"], before.get("source_artifact"))
        per_item = [
            item for item in state["coordination"]["obligations"].values()
            if item.get("candidate_id") in {raw_id, normalized[0]["candidate_id"]}
            and item.get("action") in {"fetch", "compare"}
        ]
        self.assertEqual(len(per_item), 4)
        self.assertEqual(
            _sha(source.read_bytes()),
            state["coordination"]["materials"][registered["material_id"]]["sha256"],
        )

    def test_scope_narrowing_before_acceptance_does_not_resurrect_actions(self) -> None:
        material_id = self._register_pdf(requested_actions=["fetch", "compare"])
        started = self.case.run_action("start", {
            "agent": "fetch",
            "mode": "material_normalization",
            "material_id": material_id,
            "purpose": "document_review",
            "executor": {"mode": "coordinator", "execution_id": "lifecycle-narrowing"},
        })["dispatch"]
        self.case.run_action("record-intent", {
            "instruction": "Defer all actions for this material until manual review.",
            "scope": "specified_materials",
            "material_ids": [material_id],
            "requested_actions": [],
        })
        state = self.case.read_state()
        review_id = f"obl_{material_id}_review"
        self.assertEqual(state["coordination"]["obligations"][review_id]["requested_actions"], ["fetch", "compare"])

        attempt = next(
            item for item in state["tasks"][started["task_key"]]["attempts"]
            if item["attempt_id"] == started["attempt_id"]
        )
        material = state["coordination"]["materials"][material_id]
        text = "# Deferred review\n\nExact citation CN115034454A remains for later review.\n"
        encoded = text.encode("utf-8")
        normalized_path = attempt["fulltext_output_file"]
        (self.case.case / normalized_path).write_bytes(encoded)
        result = {
            "task_key": started["task_key"], "attempt_id": started["attempt_id"],
            "task_id": FIXTURE.PUBLICATION, "mode": "material_normalization", "status": "success",
            "method": "existing_file", "file_path": normalized_path, "char_count": len(text),
            "attempts": [{"source": "existing_file", "status": "success",
                          "raw_evidence_path": material["path"], "raw_evidence_sha256": material["sha256"]}],
            "error_code": None, "error": None, "fetch_contract_version": 7,
            "source": attempt["source"], "purpose": "document_review",
            "fulltext_sha256": _sha(encoded),
        }
        (self.case.case / attempt["output_file"]).write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        self.case.run_action("accept", {"task_key": started["task_key"], "attempt_id": started["attempt_id"]})
        state = self.case.read_state()
        candidate_id = next(iter(state["coordination"]["candidates"]))
        candidate = state["coordination"]["candidates"][candidate_id]
        self.assertEqual(candidate["requested_actions"], [])
        self.assertFalse(any(
            item.get("candidate_id") == candidate_id and item.get("action") in {"fetch", "compare"}
            for item in state["coordination"]["obligations"].values()
        ))
        review = next(
            value for value in state["coordination"]["obligations"].values()
            if value.get("material_id") == material_id and value.get("candidate_id") is None
            and value.get("action") == "review"
        )
        self.assertEqual(review["status"], "required")
        self.assertEqual(review["requested_actions"], [])
        inspected = self.case.run_action("inspect")
        self.assertIn(f"review:normalized_material_candidates:{material_id}", inspected["ready"])

    def test_no_citation_keeps_exact_artifact_review_actionable(self) -> None:
        material_id = self._register_pdf(requested_actions=[])
        self._accept_normalization(material_id, "# OCR text\nNo bibliographic citation was recovered.\n", "lifecycle-no-citation")
        state = self.case.read_state()
        self.assertEqual(state["coordination"]["candidates"], {})
        review = next(
            value for value in state["coordination"]["obligations"].values()
            if value.get("material_id") == material_id and value.get("candidate_id") is None
            and value.get("action") == "review"
        )
        self.assertEqual(review["status"], "required")
        self.assertEqual(review["candidate_ids"], [])
        inspected = self.case.run_action("inspect")
        self.assertIn(f"review:normalized_material:{material_id}", inspected["ready"])

    def test_transition_A_B_same_B_new_path_keeps_one_artifact_bound_candidate(self) -> None:
        material_id = _sha(b"%PDF transition source")
        state = {"coordination": {
            "materials": {material_id: {"material_id": material_id, "source_type": "user"}},
            "candidates": {}, "obligations": {},
        }}
        records: list[dict[str, Any]] = []
        for text, path in (
            ("CN115034454A alpha", "attempts/norm/attempt_001/fulltext.md"),
            ("CN115034454A bravo", "attempts/norm/attempt_002/fulltext.md"),
            ("CN115034454A bravo", "attempts/norm/attempt_003/fulltext.md"),
        ):
            digest = _sha(text.encode("utf-8"))
            material = state["coordination"]["materials"][material_id]
            material["normalization"] = {
                "status": "completed", "normalized_file": path, "normalized_sha256": digest,
            }
            extraction = MATERIAL.extract_normalized_candidates(
                material, text, normalized_path=path, normalized_sha256=digest,
                requested_actions=["fetch", "compare"], required_by="user_explicit_all",
            )
            records.append(extraction["candidate_records"][0])
            MATERIAL.register_normalized_candidates(
                state, extraction, requested_actions=["fetch", "compare"], required_by="user_explicit_all",
            )
        self.assertEqual(len(state["coordination"]["candidates"]), 2)
        bravo = next(
            candidate for candidate in state["coordination"]["candidates"].values()
            if candidate["source_artifact"]["sha256"] == _sha(b"CN115034454A bravo")
        )
        self.assertEqual(bravo["source_artifact"]["path"], "attempts/norm/attempt_002/fulltext.md")

    def test_transition_A_B_same_B_new_path_keeps_terminal_B_review_immutable(self) -> None:
        material_id = _sha(b"%PDF transition review source")
        state = {"coordination": {
            "materials": {material_id: {"material_id": material_id, "source_type": "user"}},
            "candidates": {}, "obligations": {},
        }}
        for text, path in (
            ("no citation alpha", "attempts/norm/attempt_001/fulltext.md"),
            ("no citation bravo", "attempts/norm/attempt_002/fulltext.md"),
        ):
            digest = _sha(text.encode("utf-8"))
            material = state["coordination"]["materials"][material_id]
            material["normalization"] = {
                "status": "completed", "normalized_file": path, "normalized_sha256": digest,
            }
            extraction = MATERIAL.extract_normalized_candidates(
                material, text, normalized_path=path, normalized_sha256=digest,
                requested_actions=["fetch", "compare"], required_by="user_explicit_all",
            )
            MATERIAL.register_normalized_candidates(
                state, extraction, requested_actions=["fetch", "compare"], required_by="user_explicit_all",
            )
            review_id = next(
                key for key, value in state["coordination"]["obligations"].items()
                if value.get("candidate_id") is None and value.get("action") == "review"
                and value.get("source_artifact", {}).get("sha256") == digest
            )
            state["coordination"]["obligations"][review_id]["status"] = "fulfilled"
        b_review_id = next(
            key for key, value in state["coordination"]["obligations"].items()
            if value.get("source_artifact", {}).get("sha256") == _sha(b"no citation bravo")
        )
        before = json.loads(json.dumps(state["coordination"]["obligations"][b_review_id]))
        text, path = "no citation bravo", "attempts/norm/attempt_003/fulltext.md"
        digest = _sha(text.encode("utf-8"))
        material = state["coordination"]["materials"][material_id]
        material["normalization"] = {
            "status": "completed", "normalized_file": path, "normalized_sha256": digest,
        }
        extraction = MATERIAL.extract_normalized_candidates(
            material, text, normalized_path=path, normalized_sha256=digest,
            requested_actions=["fetch", "compare"], required_by="user_explicit_all",
        )
        MATERIAL.register_normalized_candidates(
            state, extraction, requested_actions=["fetch", "compare"], required_by="user_explicit_all",
        )
        self.assertEqual(state["coordination"]["obligations"][b_review_id], before)


if __name__ == "__main__":
    unittest.main()
