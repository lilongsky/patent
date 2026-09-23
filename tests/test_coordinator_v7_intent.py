"""Black-box intent replacement tests through the locked v7 coordinator CLI."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
PUBLICATION = "CN116541649A"


class CoordinatorV7IntentTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="coordinator-v7-intent-", dir="/private/tmp")
        self.base = Path(self.temp.name)
        self.checkout = self.base / "checkout"
        self.checkout.mkdir()
        (self.checkout / ".git").write_text("gitdir: /tmp/coordinator-intent-test\n", encoding="utf-8")
        shutil.copytree(ROOT / "scripts", self.checkout / "scripts")
        shutil.copytree(
            ROOT / ".agents" / "skills" / "fetch-document",
            self.checkout / ".agents" / "skills" / "fetch-document",
        )
        shutil.copytree(ROOT / ".codex" / "result-templates", self.checkout / ".codex" / "result-templates")
        self.workspace = self.checkout / "workspace"
        self.workspace.mkdir()
        self.case = self.workspace / PUBLICATION
        initialized = subprocess.run(
            [
                "python3", str(self.checkout / "scripts" / "start_workflow_case.py"),
                "--workspace-root", str(self.case), "--publication-number", PUBLICATION,
            ],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(initialized.returncode, 0, initialized.stdout + initialized.stderr)
        self.state_path = self.case / "workflow_state.json"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def run_action(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        completed = subprocess.run(
            [
                "python3", str(self.checkout / "scripts" / "coordinator_action.py"),
                "--state", str(self.state_path), action,
                "--payload-json", json.dumps(payload, ensure_ascii=False),
            ],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        return json.loads(completed.stdout)

    def read_state(self) -> dict[str, Any]:
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def register_material(self, name: str, source: str) -> tuple[str, list[str]]:
        path = self.case / "seed" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
        receipt = self.run_action("register-material", {
            "source": str(path),
            "source_kind": "file",
            "source_type": "user",
            "purposes": ["document_review"],
        })
        return receipt["material_id"], receipt["candidate_ids"]

    def test_explicit_actions_replace_and_restore_user_obligations(self) -> None:
        all_actions = ["resolve", "fetch", "compare"]
        self.run_action("record-intent", {
            "instruction": "Fetch and compare each registered citation.",
            "scope": "all_registered_materials",
            "requested_actions": all_actions,
        })
        material_one, candidates_one = self.register_material("one.md", "CN115659845A\n")
        material_two, candidates_two = self.register_material("two.md", "CN114169714A\n")
        material_three, candidates_three = self.register_material(
            "three.md", "References\n1. Doe et al. 2022, A method paper\n"
        )
        candidate_one, candidate_two, candidate_three = (
            candidates_one[0], candidates_two[0], candidates_three[0]
        )

        state = self.read_state()
        obligations = state["coordination"]["obligations"]
        for candidate_id in (candidate_one, candidate_two):
            for action in all_actions:
                self.assertEqual(obligations[f"obl_{candidate_id}_{action}"]["required_by"], "user_explicit_all")
        for action in ("fetch", "compare"):
            self.assertEqual(obligations[f"obl_{candidate_three}_{action}"]["required_by"], "user_explicit_all")
        for candidate_id in (candidate_one, candidate_two):
            for action in all_actions:
                self.assertEqual(obligations[f"obl_{candidate_id}_{action}"]["status"], "required")
        self.assertEqual(obligations[f"obl_{candidate_three}_fetch"]["status"], "blocked")
        self.assertEqual(obligations[f"obl_{candidate_three}_compare"]["status"], "blocked")

        # Resolve one action through its real evidence-receipt path so a later
        # intent proves that fulfilled history remains byte-for-byte untouched.
        evidence = self.case / "evidence" / "identity-one.txt"
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence_bytes = b"Independently checked publication identity CN115659845A.\n"
        evidence.write_bytes(evidence_bytes)
        self.run_action("intervene", {
            "kind": "resolve_identity",
            "candidate_id": candidate_one,
            "reason": "identity receipt confirms the exact publication number",
            "verification": {
                "status": "verified",
                "resolved_identity": {"kind": "publication_number", "value": "CN115659845A"},
                "publication_date_status": "verified",
                "evidence_path": "evidence/identity-one.txt",
                "evidence_sha256": hashlib.sha256(evidence_bytes).hexdigest(),
                "observed_at": "2026-09-23T00:00:00Z",
            },
        })
        fulfilled_before = self.read_state()["coordination"]["obligations"][f"obl_{candidate_one}_resolve"]
        self.assertEqual(fulfilled_before["status"], "fulfilled")

        # Narrow the actions for every registered material. The completed
        # resolution stays intact while Compare is withdrawn with its cause.
        self.run_action("record-intent", {
            "instruction": "Fetch only; do not compare the references yet.",
            "scope": "all_registered_materials",
            "requested_actions": ["fetch"],
            "reason": "Compare is outside the current phase.",
        })
        state = self.read_state()
        obligations = state["coordination"]["obligations"]
        self.assertEqual(obligations[f"obl_{candidate_one}_resolve"], fulfilled_before)
        for candidate_id in (candidate_one, candidate_two, candidate_three):
            fetch = obligations[f"obl_{candidate_id}_fetch"]
            compare = obligations[f"obl_{candidate_id}_compare"]
            self.assertEqual(fetch["status"], "blocked" if candidate_id == candidate_three else "required")
            self.assertEqual(compare["status"], "withdrawn")
            self.assertEqual(compare["superseded_by_intent_id"], "intent_0002")
            self.assertTrue(compare["supersession_reason"])
            self.assertEqual(state["coordination"]["candidates"][candidate_id]["requested_actions"], ["fetch"])

        # A specified-material update also withdraws the old user obligations
        # for materials outside its scope.
        self.run_action("record-intent", {
            "instruction": "For the first source, fetch only.",
            "scope": "specified_materials",
            "material_ids": [material_one],
            "requested_actions": ["fetch"],
            "reason": "The second source is deferred.",
        })
        state = self.read_state()
        obligations = state["coordination"]["obligations"]
        self.assertEqual(obligations[f"obl_{candidate_two}_fetch"]["status"], "withdrawn")
        self.assertEqual(obligations[f"obl_{candidate_two}_fetch"]["superseded_by_intent_id"], "intent_0003")
        self.assertEqual(obligations[f"obl_{candidate_three}_fetch"]["status"], "withdrawn")
        self.assertEqual(obligations[f"obl_{candidate_three}_fetch"]["superseded_status"], "blocked")

        # Re-expanding the explicit scope restores the earlier actions to their
        # sensible required state and keeps the supersession history.
        self.run_action("record-intent", {
            "instruction": "Resume fetching and comparing every registered citation.",
            "scope": "all_registered_materials",
            "requested_actions": all_actions,
            "reason": "The deferred comparison phase is now in scope.",
        })
        state = self.read_state()
        obligations = state["coordination"]["obligations"]
        for candidate_id in (candidate_one, candidate_two, candidate_three):
            for action in all_actions:
                obligation = obligations[f"obl_{candidate_id}_{action}"]
                if candidate_id == candidate_one and action == "resolve":
                    self.assertEqual(obligation, fulfilled_before)
                    continue
                self.assertEqual(
                    obligation["status"],
                    "blocked" if candidate_id == candidate_three and action in {"fetch", "compare"} else "required",
                )
                if action == "compare" or (candidate_id == candidate_two and action == "fetch"):
                    self.assertEqual(obligation.get("restored_by_intent_id"), "intent_0004")
                if action == "compare":
                    self.assertTrue(obligation.get("supersessions"))
            self.assertEqual(state["coordination"]["candidates"][candidate_id]["requested_actions"], all_actions)

        # An instruction without requested_actions only adds context. It keeps
        # the effective all-material action set for subsequent new materials.
        obligations_before = json.loads(json.dumps(obligations))
        self.run_action("record-intent", {
            "instruction": "Also preserve the source publication dates in the notes.",
            "reason": "Additional reporting detail.",
        })
        state = self.read_state()
        self.assertEqual(state["coordination"]["obligations"], obligations_before)
        self.assertEqual(state["coordination"]["intent"]["current"]["scope"], "all_registered_materials")
        self.assertEqual(state["coordination"]["intent"]["current"]["requested_actions"], all_actions)
        _, new_candidates = self.register_material("four.md", "CN117000001A\n")
        new_candidate = new_candidates[0]
        state = self.read_state()
        self.assertEqual(state["coordination"]["candidates"][new_candidate]["requested_actions"], all_actions)
        for action in all_actions:
            self.assertEqual(state["coordination"]["obligations"][f"obl_{new_candidate}_{action}"]["required_by"], "user_explicit_all")


if __name__ == "__main__":
    unittest.main()
