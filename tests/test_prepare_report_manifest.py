import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "prepare_report_manifest.py"
SPEC = importlib.util.spec_from_file_location("prepare_report_manifest", SCRIPT)
PREPARER = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(PREPARER)


def write_json(path: Path, value: object) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    return hashlib.sha256(path.read_bytes()).hexdigest()


class PrepareReportManifestTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self._make_workspace()

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def _make_workspace(self) -> None:
        task_info = {
            "task_id": "CN123A",
            "publication_number": "CN123A",
            "claims": [{"claim_number": 1, "text": "一种方法。"}],
        }
        task_info_hash = write_json(self.root / "task_info.json", task_info)

        feature = {
            "task_key": "feature",
            "attempt_id": "attempt_001",
            "retrieval_contract_version": 3,
            "feature_scope": "claim_only",
            "atomic_features": [{"id": "F1", "claim_quote": "一种方法。"}],
            "claim_feature_sets": [{"claim_number": 1, "own_feature_ids": ["F1"], "inherited_feature_ids": [], "necessary_feature_ids": ["F1"]}],
        }
        feature_path = self.root / "attempts/feature/attempt_001/result.json"
        feature_hash = write_json(feature_path, feature)

        compare = {
            "task_key": "compare_D1",
            "attempt_id": "attempt_001",
            "doc_id": "D1",
            "feature_matrix": [{"feature_id": "F1", "match_status": "missing", "evidence_type": "none", "evidence_quote": "", "disclosure_location": "", "evidence_ref_feature_id": None}],
        }
        compare_path = self.root / "attempts/compare_D1/attempt_001/result.json"
        compare_hash = write_json(compare_path, compare)

        judge = {
            "task_id": "CN123A",
            "publication_number": "CN123A",
            "task_key": "judge",
            "attempt_id": "attempt_001",
            "prior_art_cutoff_date": "20240101",
            "task_info_file": "task_info.json",
            "task_info_sha256": task_info_hash,
            "claims_sha256": PREPARER.sha256_json(task_info["claims"]),
            "feature_result_file": "attempts/feature/attempt_001/result.json",
            "feature_result_sha256": feature_hash,
            "compare_result_files": ["attempts/compare_D1/attempt_001/result.json"],
            "compare_result_sha256s": [compare_hash],
            "input_manifest": [
                {"path": "task_info.json", "sha256": task_info_hash},
                {"path": "attempts/feature/attempt_001/result.json", "sha256": feature_hash},
                {"path": "attempts/compare_D1/attempt_001/result.json", "sha256": compare_hash},
            ],
            "legal_conclusion_ready": True,
            "conclusion_status": "complete",
            "claims_allowable": False,
            "rejection_type": "novelty",
            "novelty_conclusion": "not_novel",
            "inventive_step_conclusion": "not_applicable",
        }
        judge_path = self.root / "attempts/judge/attempt_001/result.json"
        judge_hash = write_json(judge_path, judge)
        previous_report = {
            "schema_version": 1,
            "contract_version": 5,
            "task_id": "CN123A",
            "publication_number": "CN123A",
            "selected_evidence_manifest": judge["input_manifest"],
            "judge_summary": {
                "claims_allowable": None,
                "rejection_type": None,
                "novelty_conclusion": None,
                "inventive_step_conclusion": None,
            },
            "selected_judge": {
                "path": "attempts/judge/attempt_001/result.json",
                "sha256": judge_hash,
            },
        }
        previous_report_path = self.root / "attempts/report/attempt_001/report.json"
        write_json(previous_report_path, previous_report)

        state = {
            "task_id": "CN123A",
            "contract_version": 5,
            "prior_art_cutoff_date": "20240101",
            "tasks": {
                "feature": {
                    "agent": "feature",
                    "status": "completed",
                    "selected_attempt": "attempt_001",
                    "attempts": [{
                        "attempt_id": "attempt_001",
                        "status": "completed",
                        "attempt_dir": "attempts/feature/attempt_001",
                        "output_file": "attempts/feature/attempt_001/result.json",
                        "result_sha256": feature_hash,
                    }],
                },
                "compare_D1": {
                    "agent": "compare",
                    "status": "completed",
                    "selected_attempt": "attempt_001",
                    "attempts": [{
                        "attempt_id": "attempt_001",
                        "status": "completed",
                        "attempt_dir": "attempts/compare_D1/attempt_001",
                        "output_file": "attempts/compare_D1/attempt_001/result.json",
                        "result_sha256": compare_hash,
                    }],
                },
                "judge": {
                    "agent": "judge",
                    "status": "completed",
                    "selected_attempt": "attempt_001",
                    "attempts": [{
                        "attempt_id": "attempt_001",
                        "status": "completed",
                        "attempt_dir": "attempts/judge/attempt_001",
                        "output_file": "attempts/judge/attempt_001/result.json",
                        "result_sha256": judge_hash,
                    }],
                },
                "report": {
                    "agent": "report",
                    "status": "running",
                    "selected_attempt": None,
                    "attempts": [
                        {
                            "attempt_id": "attempt_001",
                            "status": "failed",
                            "attempt_dir": "attempts/report/attempt_001",
                            "output_file": "attempts/report/attempt_001/report.md",
                            "input_files": ["task_info.json"],
                            "artifact_files": ["attempts/report/attempt_001/report.json"],
                        },
                        {
                            "attempt_id": "attempt_002",
                            "status": "running",
                            "attempt_dir": "attempts/report/attempt_002",
                            "output_file": "attempts/report/attempt_002/report.md",
                            "input_files": ["task_info.json"],
                            "artifact_files": [],
                        },
                    ],
                },
            },
            "running_tasks": [{
                "task_key": "report",
                "agent": "report",
                "attempt_id": "attempt_002",
                "attempt_dir": "attempts/report/attempt_002",
                "output_file": "attempts/report/attempt_002/report.md",
                "input_files": ["task_info.json"],
                "status": "running",
            }],
        }
        write_json(self.root / "workflow_state.json", state)
        (self.root / "attempts/report/attempt_001").mkdir(parents=True, exist_ok=True)
        (self.root / "attempts/report/attempt_002").mkdir(parents=True)

    def test_syncs_summary_and_selected_judge_into_new_attempt(self) -> None:
        old = {"judge_summary": {}}
        result = PREPARER.prepare_report_manifest(
            self.root,
            "attempt_002",
            base_manifest={
                **old,
                "selected_evidence_manifest": [{"path": "task_info.json", "sha256": PREPARER.sha256_file(self.root / "task_info.json")}],
            },
        )
        self.assertEqual(result["status"], "prepared")
        manifest = json.loads((self.root / result["output_file"]).read_text(encoding="utf-8"))
        self.assertEqual(manifest["selected_judge"]["path"], "attempts/judge/attempt_001/result.json")
        self.assertEqual(manifest["selected_judge"]["sha256"], self._judge_hash())
        self.assertEqual(manifest["judge_summary"], {
            "claims_allowable": False,
            "rejection_type": "novelty",
            "novelty_conclusion": "not_novel",
            "inventive_step_conclusion": "not_applicable",
        })
        self.assertIn(
            {
                "path": "attempts/judge/attempt_001/result.json",
                "sha256": self._judge_hash(),
            },
            manifest["selected_evidence_manifest"],
        )

    def test_supports_v7_preflight_manifest_destination_without_changing_legacy_default(self) -> None:
        base = {
            "selected_evidence_manifest": [{"path": "task_info.json", "sha256": PREPARER.sha256_file(self.root / "task_info.json")}],
            "judge_summary": {},
        }
        result = PREPARER.prepare_report_manifest(
            self.root,
            "attempt_002",
            attempt_dir="attempts/report/attempt_002",
            manifest_file="attempts/report/attempt_002/report.preflight.json",
            base_manifest=base,
        )
        self.assertEqual(result["output_file"], "attempts/report/attempt_002/report.preflight.json")
        self.assertTrue((self.root / result["output_file"]).is_file())
        self.assertFalse((self.root / "attempts/report/attempt_002/report.json").exists())

    def test_does_not_modify_old_template_and_reuses_identical_output(self) -> None:
        base = {
            "selected_evidence_manifest": [{"path": "task_info.json", "sha256": PREPARER.sha256_file(self.root / "task_info.json")}],
            "judge_summary": {},
        }
        first = PREPARER.prepare_report_manifest(self.root, "attempt_002", base_manifest=base)
        before = dict(base)
        second = PREPARER.prepare_report_manifest(self.root, "attempt_002")
        self.assertEqual(first["status"], "prepared")
        self.assertEqual(second["status"], "reused")
        self.assertEqual(base, before)

    def test_uses_existing_live_destination_as_base_and_replaces_atomically(self) -> None:
        base = {
            "selected_evidence_manifest": [{"path": "task_info.json", "sha256": PREPARER.sha256_file(self.root / "task_info.json")}],
            "judge_summary": {"rejection_type": None},
        }
        destination = self.root / "attempts/report/attempt_002/report.json"
        write_json(destination, base)
        result = PREPARER.prepare_report_manifest(self.root, "attempt_002")
        self.assertEqual(result["status"], "prepared")
        manifest = json.loads(destination.read_text(encoding="utf-8"))
        self.assertEqual(manifest["judge_summary"]["rejection_type"], "novelty")

    def test_requires_base_when_destination_is_absent(self) -> None:
        with self.assertRaisesRegex(PREPARER.ManifestError, "base report manifest is required"):
            PREPARER.prepare_report_manifest(self.root, "attempt_002")

    def test_explicit_previous_failed_base_installs_into_empty_retry(self) -> None:
        base = PREPARER._load_base_manifest(
            self.root.resolve(),
            "attempts/report/attempt_001/report.json",
        )
        assert base is not None
        result = PREPARER.prepare_report_manifest(
            self.root,
            "attempt_002",
            base_manifest=base,
        )
        self.assertEqual(result["status"], "prepared")
        self.assertTrue((self.root / "attempts/report/attempt_002/report.json").is_file())

    def test_explicit_base_must_be_registered_failed_report_artifact(self) -> None:
        with self.assertRaisesRegex(PREPARER.ManifestError, "previous report attempt artifact"):
            PREPARER._load_base_manifest(self.root.resolve(), "task_info.json")

        state_path = self.root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["report"]["attempts"][0]["status"] = "completed"
        write_json(state_path, state)
        with self.assertRaisesRegex(PREPARER.ManifestError, "previous failed attempt"):
            PREPARER._load_base_manifest(
                self.root.resolve(),
                "attempts/report/attempt_001/report.json",
            )

    def test_explicit_base_rejects_nonempty_destination(self) -> None:
        destination = self.root / "attempts/report/attempt_002/report.json"
        write_json(destination, {"selected_evidence_manifest": []})
        with self.assertRaisesRegex(PREPARER.ManifestError, "explicit base manifest requires an empty"):
            PREPARER.prepare_report_manifest(self.root, "attempt_002", base_manifest={})

    def test_non_dry_run_requires_live_marker_and_blocks_terminal_attempt(self) -> None:
        state_path = self.root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["running_tasks"] = []
        write_json(state_path, state)
        with self.assertRaisesRegex(PREPARER.ManifestError, "matching running_tasks marker"):
            PREPARER.prepare_report_manifest(self.root, "attempt_002", base_manifest={})

        state["running_tasks"] = [{
            "task_key": "report",
            "agent": "report",
            "attempt_id": "attempt_002",
            "attempt_dir": "attempts/report/attempt_002",
            "output_file": "attempts/report/attempt_002/report.md",
            "input_files": ["task_info.json"],
            "status": "running",
        }]
        state["tasks"]["report"]["status"] = "failed"
        state["tasks"]["report"]["attempts"][1]["status"] = "failed"
        write_json(state_path, state)
        destination = self.root / "attempts/report/attempt_002/report.json"
        write_json(destination, {"selected_evidence_manifest": []})
        with self.assertRaisesRegex(PREPARER.ManifestError, "report task must be an unselected running task"):
            PREPARER.prepare_report_manifest(self.root, "attempt_002")

    def test_rejects_non_null_stale_binding(self) -> None:
        base = {
            "selected_evidence_manifest": [{"path": "task_info.json", "sha256": PREPARER.sha256_file(self.root / "task_info.json")}],
            "judge_summary": {"rejection_type": "inventive_step"},
        }
        with self.assertRaisesRegex(PREPARER.ManifestError, "judge_summary.rejection_type is stale"):
            PREPARER.prepare_report_manifest(self.root, "attempt_002", base_manifest=base)

        base["judge_summary"] = {"rejection_type": "novelty"}
        base["selected_judge"] = {"path": "attempts/judge/attempt_001/result.json", "sha256": "1" * 64}
        with self.assertRaisesRegex(PREPARER.ManifestError, "selected_judge.sha256 is stale"):
            PREPARER.prepare_report_manifest(self.root, "attempt_002", base_manifest=base)

    def test_repairs_null_summary_placeholders(self) -> None:
        base = {
            "selected_evidence_manifest": [{"path": "task_info.json", "sha256": PREPARER.sha256_file(self.root / "task_info.json")}],
            "judge_summary": {"rejection_type": None},
            "selected_judge": {"path": "attempts/judge/attempt_001/result.json", "sha256": self._judge_hash()},
        }
        repaired = PREPARER.prepare_report_manifest(self.root, "attempt_002", base_manifest=base)
        self.assertEqual(repaired["judge_summary"]["rejection_type"], "novelty")

    def test_rejects_selected_judge_hash_and_provenance_drift(self) -> None:
        state_path = self.root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["judge"]["attempts"][0]["result_sha256"] = "0" * 64
        write_json(state_path, state)
        with self.assertRaisesRegex(PREPARER.ManifestError, "result_sha256 does not match output bytes"):
            PREPARER.prepare_report_manifest(
                self.root,
                "attempt_002",
                base_manifest={"selected_evidence_manifest": [{
                    "path": "task_info.json",
                    "sha256": PREPARER.sha256_file(self.root / "task_info.json"),
                }]},
            )

    def test_judge_identity_uses_task_id_but_rejects_explicit_conflict(self) -> None:
        judge_path = self.root / "attempts/judge/attempt_001/result.json"
        judge = json.loads(judge_path.read_text())
        state_path = self.root / "workflow_state.json"
        state = json.loads(state_path.read_text())
        judge.pop("publication_number")
        state["tasks"]["judge"]["attempts"][0]["result_sha256"] = write_json(judge_path, judge)
        write_json(state_path, state)
        result = PREPARER.prepare_report_manifest(
            self.root, "attempt_002", base_manifest={"selected_evidence_manifest": judge["input_manifest"]})
        self.assertEqual(result["status"], "prepared")
        judge["publication_number"] = "CN999A"
        state["tasks"]["judge"]["attempts"][0]["result_sha256"] = write_json(judge_path, judge)
        write_json(state_path, state)
        with self.assertRaisesRegex(PREPARER.ManifestError, "identity"):
            PREPARER.prepare_report_manifest(self.root, "attempt_002")

    def test_accepts_provisional_null_claims_allowable_from_selected_judge(self) -> None:
        judge_path = self.root / "attempts/judge/attempt_001/result.json"
        judge = json.loads(judge_path.read_text(encoding="utf-8"))
        judge.update({
            "claims_allowable": None,
            "rejection_type": "none",
            "novelty_conclusion": "insufficient_coverage",
            "inventive_step_conclusion": "insufficient_coverage",
            "legal_conclusion_ready": False,
            "conclusion_status": "insufficient_coverage",
        })
        judge_hash = write_json(judge_path, judge)
        state_path = self.root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["judge"]["attempts"][0]["result_sha256"] = judge_hash
        write_json(state_path, state)
        result = PREPARER.prepare_report_manifest(
            self.root,
            "attempt_002",
            base_manifest={"selected_evidence_manifest": judge["input_manifest"]},
        )
        self.assertEqual(result["judge_summary"], {
            "claims_allowable": None,
            "rejection_type": "none",
            "novelty_conclusion": "insufficient_coverage",
            "inventive_step_conclusion": "insufficient_coverage",
        })

    def _judge_hash(self) -> str:
        return PREPARER.sha256_file(self.root / "attempts/judge/attempt_001/result.json")


if __name__ == "__main__":
    unittest.main()
