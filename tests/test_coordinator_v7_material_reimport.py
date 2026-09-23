"""CLI coverage for immutable material re-import with additive purposes."""

from __future__ import annotations

import hashlib
import importlib.util
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "material_reimport_acceptance_fixture", ROOT / "tests" / "test_coordinator_v7_acceptance.py"
)
assert SPEC and SPEC.loader
FIXTURE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(FIXTURE)


class CoordinatorV7MaterialReimportTest(unittest.TestCase):
    def setUp(self) -> None:
        self.case = FIXTURE.CoordinatorV7AcceptanceTest()
        self.case.setUp()

    def tearDown(self) -> None:
        self.case.tearDown()

    def register_title_material(self, purposes: list[str]) -> dict:
        return self.case.run_action("register-material", {
            "source": "A controlled paper title with a stable identity",
            "source_kind": "reference",
            "source_type": "user",
            "purposes": purposes,
        })

    def test_reimport_adds_purpose_and_preserves_resolved_disposition_and_obligation(self) -> None:
        first = self.register_title_material(["document_review"])
        candidate_id = first["candidate_ids"][0]
        material_id = first["material_id"]
        state = self.case.read_state()
        candidate = state["coordination"]["candidates"][candidate_id]
        obligation_id = f"obl_{candidate_id}_resolve"
        self.assertEqual(state["coordination"]["obligations"][obligation_id]["status"], "required")

        evidence_relative = "manual_inputs/identity_receipts/resolved_title.txt"
        evidence = self.case.case / evidence_relative
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence_bytes = b"Controlled bibliographic identity receipt for the supplied title.\n"
        evidence.write_bytes(evidence_bytes)
        verification = {
            "status": "verified",
            "resolved_identity": {
                "kind": "bibliographic", "value": "A controlled paper title",
                "title": "A controlled paper title", "authors": ["A. Example"], "year": 2021,
            },
            "publication_date_status": "verified",
            "publication_date": "2021-05-01",
            "evidence_path": evidence_relative,
            "evidence_sha256": hashlib.sha256(evidence_bytes).hexdigest(),
            "source": "controlled local identity receipt",
            "observed_at": "2026-09-23T00:00:00Z",
        }
        self.case.run_action("intervene", {
            "kind": "resolve_identity", "candidate_id": candidate_id,
            "reason": "the exact receipt resolves this supplied title",
            "verification": verification,
        })
        self.case.run_action("intervene", {
            "kind": "candidate_disposition", "candidate_id": candidate_id,
            "disposition": "out_of_scope", "reason": "reviewed and excluded for this pass",
        })

        before = self.case.read_state()
        before_candidate = before["coordination"]["candidates"][candidate_id]
        before_obligation = before["coordination"]["obligations"][obligation_id]
        self.assertEqual(before_obligation["status"], "fulfilled")
        original = self.case.case / before["coordination"]["materials"][material_id]["path"]
        original_hash = hashlib.sha256(original.read_bytes()).hexdigest()

        second = self.register_title_material(["document_review", "novelty_search"])
        self.assertEqual(second["status"], "registered")
        self.assertEqual(second["candidate_ids_reused"], [candidate_id])
        self.assertEqual(second["candidate_ids_new"], [])
        self.assertEqual(second["purposes"], ["document_review", "novelty_search"])
        after = self.case.read_state()
        self.assertEqual(after["coordination"]["candidates"][candidate_id], before_candidate)
        self.assertEqual(after["coordination"]["obligations"][obligation_id], before_obligation)
        self.assertEqual(
            hashlib.sha256(original.read_bytes()).hexdigest(), original_hash,
            "re-import must retain the original content-addressed bytes",
        )

        retry = self.register_title_material(["document_review", "novelty_search"])
        self.assertEqual(retry["candidate_ids_reused"], [candidate_id])
        after_retry = self.case.read_state()
        self.assertEqual(after_retry["coordination"]["candidates"][candidate_id], before_candidate)
        self.assertEqual(after_retry["coordination"]["obligations"][obligation_id], before_obligation)
        self.assertEqual(after_retry["coordination"]["materials"][material_id]["purposes"], ["document_review", "novelty_search"])

    def test_reimport_rejects_candidate_source_conflict(self) -> None:
        first = self.register_title_material(["document_review"])
        candidate_id = first["candidate_ids"][0]
        state = self.case.read_state()
        state["coordination"]["candidates"][candidate_id]["quote"] = "a forged quote"
        self.case.write_state(state)

        refused = self.case.run_action(
            "register-material", {
                "source": "A controlled paper title with a stable identity",
                "source_kind": "reference", "source_type": "user",
                "purposes": ["document_review", "novelty_search"],
            }, success=False,
        )
        self.assertIn("already registered with different source content", refused["error"])
        after = self.case.read_state()
        self.assertEqual(after["coordination"]["materials"][first["material_id"]]["purposes"], ["document_review"])

    def test_two_candidate_reimport_promotes_explicit_actions_without_losing_second_candidate(self) -> None:
        source = self.case.case / "manual_inputs/reimport/two-candidates.txt"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            "First item: CN115034454A\nSecond item: CN115659845A\n",
            encoding="utf-8",
        )
        first = self.case.run_action("register-material", {
            "source": str(source), "source_kind": "file", "source_type": "user",
            "purposes": ["document_review"], "requested_actions": ["fetch"],
            "required_by": "coordinator_judgment",
        })
        candidate_ids = first["candidate_ids"]
        self.assertEqual(len(candidate_ids), 2)
        for index, candidate_id in enumerate(candidate_ids):
            self.case.run_action("intervene", {
                "kind": "candidate_disposition", "candidate_id": candidate_id,
                "disposition": "out_of_scope", "reason": f"initial coordinator exclusion {index + 1}",
            })
            self.case.run_action("intervene", {
                "kind": "explain_obligation", "obligation_id": f"obl_{candidate_id}_fetch",
                "reason": f"initial discretionary decision {index + 1}",
            })

        before = self.case.read_state()
        discretionary_retry = self.case.run_action("register-material", {
            "source": str(source), "source_kind": "file", "source_type": "user",
            "purposes": ["document_review", "novelty_search"],
            "requested_actions": ["fetch"], "required_by": "coordinator_judgment",
        })
        self.assertEqual(discretionary_retry["candidate_ids_reused"], candidate_ids)
        after_discretionary_retry = self.case.read_state()
        for index, candidate_id in enumerate(candidate_ids):
            preserved = after_discretionary_retry["coordination"]["obligations"][f"obl_{candidate_id}_fetch"]
            self.assertEqual(preserved["status"], "explained")
            self.assertEqual(preserved["required_by"], "coordinator_judgment")
            self.assertEqual(preserved["reason"], f"initial discretionary decision {index + 1}")

        second = self.case.run_action("register-material", {
            "source": str(source), "source_kind": "file", "source_type": "user",
            "purposes": ["document_review", "novelty_search"],
            "requested_actions": ["fetch", "compare"], "required_by": "user_explicit_all",
        })
        self.assertEqual(second["candidate_ids_reused"], candidate_ids)
        self.assertEqual(second["candidate_ids_new"], [])
        state = self.case.read_state()
        for index, candidate_id in enumerate(candidate_ids):
            candidate = state["coordination"]["candidates"][candidate_id]
            self.assertEqual(candidate["disposition"], "out_of_scope")
            self.assertEqual(candidate["reason"], f"initial coordinator exclusion {index + 1}")
            self.assertEqual(candidate["required_by"], "user_explicit_all")
            self.assertEqual(candidate["requested_actions"], ["fetch", "compare"])
            fetch_obligation = state["coordination"]["obligations"][f"obl_{candidate_id}_fetch"]
            compare_obligation = state["coordination"]["obligations"][f"obl_{candidate_id}_compare"]
            self.assertEqual(fetch_obligation["required_by"], "user_explicit_all")
            self.assertEqual(fetch_obligation["status"], "required")
            self.assertEqual(fetch_obligation["previous_explanation"], f"initial discretionary decision {index + 1}")
            self.assertEqual(compare_obligation["required_by"], "user_explicit_all")
            self.assertEqual(compare_obligation["status"], "required")
        self.assertEqual(
            state["coordination"]["materials"][first["material_id"]]["purposes"],
            ["document_review", "novelty_search"],
        )
        self.assertEqual(
            state["coordination"]["materials"][first["material_id"]]["sha256"],
            before["coordination"]["materials"][first["material_id"]]["sha256"],
        )


if __name__ == "__main__":
    unittest.main()
