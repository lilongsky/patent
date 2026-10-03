"""Offline checks for Report's frozen evidence and obligation inputs."""

import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("report_dispatch_context_v7", ROOT / "scripts/workflow_v7.py")
V7 = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(V7)


class ReportDispatchContextTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="report-dispatch-context-")
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def _selected_task(self, tasks, key, agent, result, *, source_fetch_task_key=None):
        attempt_id = "attempt_001"
        relative = f"attempts/{key.replace(':', '_')}/{attempt_id}/result.json"
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"task_key": key, "attempt_id": attempt_id, **result}
        raw = (json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n").encode()
        path.write_bytes(raw)
        tasks[key] = {
            "agent": agent,
            "status": "completed",
            "selected_attempt": attempt_id,
            "attempts": [{
                "attempt_id": attempt_id,
                "status": "completed",
                "output_file": relative,
                "result_sha256": hashlib.sha256(raw).hexdigest(),
            }],
        }
        if source_fetch_task_key is not None:
            tasks[key]["source_fetch_task_key"] = source_fetch_task_key
            tasks[key]["attempts"][0]["source_fetch_task_key"] = source_fetch_task_key
        return {"path": relative, "sha256": hashlib.sha256(raw).hexdigest()}

    def _case_state(self):
        task_info = b'{"task_id":"CN123A","publication_number":"CN123A","prior_art_cutoff_date":"20250101"}\n'
        (self.root / "task_info.json").write_bytes(task_info)
        materials = {
            "material-1": {"path": "manual_inputs/material-1.md", "sha256": hashlib.sha256(b"source material\n").hexdigest(), "purposes": ["novelty_search"]},
        }
        (self.root / "manual_inputs").mkdir()
        (self.root / materials["material-1"]["path"]).write_bytes(b"source material\n")
        normalized = b"# normalized material\n"
        (self.root / "attempts/material-normalization/attempt_001").mkdir(parents=True)
        normalized_path = "attempts/material-normalization/attempt_001/fulltext.md"
        (self.root / normalized_path).write_bytes(normalized)
        materials["material-1"]["normalization"] = {
            "status": "completed",
            "normalized_file": normalized_path,
            "normalized_sha256": hashlib.sha256(normalized).hexdigest(),
        }

        target_fulltext = b"target full text\n"
        (self.root / "attempts/target-fulltext").mkdir(parents=True)
        target_file = "attempts/target-fulltext/fulltext.md"
        (self.root / target_file).write_bytes(target_fulltext)
        candidate_fulltext = b"candidate full text\n"
        (self.root / "attempts/candidate-fulltext").mkdir(parents=True)
        candidate_file = "attempts/candidate-fulltext/fulltext.md"
        (self.root / candidate_file).write_bytes(candidate_fulltext)
        candidate_fulltext_hash = hashlib.sha256(candidate_fulltext).hexdigest()

        task_keys = {
            "feature": ("feature", {"feature_scope": "claim_only", "atomic_features": [{"id": "F1", "claim_quote": "target claim"}], "claim_feature_sets": [{"claim_number": 1, "necessary_feature_ids": ["F1"]}]}),
            "target_patent": ("fetch", {"mode": "target_patent"}),
            "search:round_001": ("search", {"round_id": "round_001"}),
            "screen:round_001": ("screen", {"round_id": "round_001"}),
            "paper:round_001": ("paper", {"round_id": "round_001"}),
            "pscreen:round_001": ("pscreen", {"round_id": "round_001"}),
            "compare_candidate_cand1": ("compare", {
                "candidate_id": "cand1", "doc_id": "CN123456A", "doc_type": "patent",
                "source": "user_material", "purpose": "novelty_search",
                "selected_fulltext_file": candidate_file, "selected_fulltext_sha256": candidate_fulltext_hash,
                "feature_matrix": [{"feature_id": "F1", "match_status": "missing", "evidence_quote": "", "disclosure_location": "No matching source passage", "evidence_type": "none"}],
            }),
            "judge": ("judge", {"legal_conclusion_ready": False}),
            "fetch_candidate_cand1": ("fetch", {
                "mode": "candidate_document", "source_candidate_id": "cand1", "doc_id": "CN123456A",
                "doc_type": "patent", "identity_kind": "publication_number", "identity_check": {"status": "verified"},
                "publication_date": "20200101", "publication_date_status": "verified",
                "selected_fulltext_file": candidate_file, "selected_fulltext_sha256": candidate_fulltext_hash,
            }),
        }
        tasks = {}
        outputs = {}
        for key, (agent, extra) in task_keys.items():
            outputs[key] = self._selected_task(
                tasks, key, agent, extra,
                source_fetch_task_key="fetch_candidate_cand1" if agent == "compare" else None,
            )

        state = {
            "task_id": "CN123A",
            "tasks": tasks,
            "target_patent": {
                "selected_fulltext_file": target_file,
                "selected_fulltext_sha256": hashlib.sha256(target_fulltext).hexdigest(),
            },
            "documents": {"cand1": {
                "selected_fulltext_file": candidate_file,
                "selected_fulltext_sha256": hashlib.sha256(candidate_fulltext).hexdigest(),
                "fulltext_sha256": hashlib.sha256(candidate_fulltext).hexdigest(),
            }},
            "coordination": {
                "intent": {"current": {"instruction": "review the selected case"}, "history": []},
                "materials": materials,
                "candidates": {"cand1": {
                    "material_id": "material-1", "quote": "CN123456A", "disposition": "proceed",
                }},
                "obligations": {
                    "fetch-cand1": {"status": "fulfilled", "candidate_id": "cand1"},
                    "compare-cand1": {"status": "open", "candidate_id": "cand1"},
                },
                "maintenance": [{"status": "open", "summary": "unrelated validator repair"}],
                "evidence_revision": 4,
            },
        }
        return state, outputs

    def test_report_dispatch_binds_selected_result_fulltext_and_material_hashes(self):
        state, outputs = self._case_state()
        role_io = V7.derive_role_io(self.root, state, "report", {"judge_task_key": "judge"})

        group = role_io["compare_document_groups"][0]
        self.assertEqual(group["identity"], {"kind": "publication_number", "value": "CN123456A"})
        occurrence = group["occurrences"][0]
        self.assertEqual(occurrence["fetch_result_file"], outputs["fetch_candidate_cand1"]["path"])
        self.assertEqual(occurrence["selected_fulltext_sha256"], hashlib.sha256(b"candidate full text\n").hexdigest())
        self.assertTrue(occurrence["eligible_prior_art"])

        bindings = {item["path"]: item for item in role_io["selected_inputs"]}
        for key in outputs:
            self.assertIn(outputs[key]["path"], bindings)
            self.assertEqual(bindings[outputs[key]["path"]]["sha256"], outputs[key]["sha256"])
        for relative in (
            "task_info.json",
            "attempts/target-fulltext/fulltext.md",
            "attempts/candidate-fulltext/fulltext.md",
            "manual_inputs/material-1.md",
            "attempts/material-normalization/attempt_001/fulltext.md",
        ):
            self.assertIn(relative, bindings)
            self.assertEqual(bindings[relative]["sha256"], hashlib.sha256((self.root / relative).read_bytes()).hexdigest())

        result_kinds = {"fetch", "search", "screen", "paper", "pscreen", "compare", "judge"}
        selected_evidence_results = [item for item in role_io["selected_inputs"] if item["kind"] in result_kinds]
        self.assertEqual({item["kind"] for item in selected_evidence_results}, result_kinds)
        self.assertNotIn("target_fulltext", {item["kind"] for item in selected_evidence_results})
        self.assertNotIn("material", {item["kind"] for item in selected_evidence_results})

    def test_report_context_freezes_intent_materials_candidates_obligations_and_maintenance(self):
        state, _outputs = self._case_state()
        binding = V7.report_context(state)
        summary = binding["summary"]
        self.assertEqual(summary["current_intent"]["instruction"], "review the selected case")
        self.assertEqual(summary["materials"]["material-1"]["purposes"], ["novelty_search"])
        self.assertEqual(summary["candidates"]["cand1"]["quote"], "CN123456A")
        self.assertEqual(summary["required_obligations"], ["compare-cand1"])
        self.assertEqual(summary["maintenance"][0]["status"], "open")
        self.assertEqual(summary["evidence_revision"], 4)
        expected_hash = hashlib.sha256(json.dumps(
            summary, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")).hexdigest()
        self.assertEqual(binding["sha256"], expected_hash)

        changed = json.loads(json.dumps(state))
        changed["coordination"]["obligations"]["compare-cand1"]["status"] = "fulfilled"
        self.assertNotEqual(V7.report_context(changed)["sha256"], binding["sha256"])


if __name__ == "__main__":
    unittest.main()
