import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "validate_workflow_contract.py"
SPEC = importlib.util.spec_from_file_location("validate_workflow_contract_cf_top_level", SCRIPT)
VALIDATOR = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(VALIDATOR)


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def attempt_files(root: Path, family: str, result: dict, *, artifact: Path | None = None) -> dict:
    attempt_dir = root / "attempts" / family / "attempt_001"
    output = attempt_dir / "result.json"
    write_json(output, result)
    return {
        "attempt_id": "attempt_001",
        "attempt_dir": str(attempt_dir.relative_to(root)),
        "output_file": str(output.relative_to(root)),
        "artifact_files": [str(artifact.relative_to(root))] if artifact is not None else [],
        "status": "completed",
    }


class CFTopLevelContractTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tempdir.cleanup()

    def make_workspace(self, compare_specs=None):
        root = Path(self.tempdir.name)
        target_dir = root / "attempts" / "fetch_target" / "attempt_001"
        target_dir.mkdir(parents=True)
        target_fulltext = target_dir / "fulltext.md"
        target_text = "## Claims\n1. 一种方法包括：第一步骤；第二步骤。\n"
        target_fulltext.write_text(target_text, encoding="utf-8")
        target_result = {
            "task_key": "target_patent",
            "attempt_id": "attempt_001",
            "task_id": "CN123A",
            "mode": "target_patent",
            "status": "success",
            "method": "existing_file",
            "file_path": str(target_fulltext.relative_to(root)),
            "char_count": len(target_text),
            "attempts": [{"source": "existing_file", "status": "success"}],
            "error_code": None,
            "error": None,
            "batch_id": "target_patent",
            "doc_id": "CN123A",
            "patent_title": "Synthetic target",
            "publication_date": "20210101",
            "filing_date": "20200102",
            "priority_dates": ["20200101"],
            "claims_count": 1,
            "claims_section": {
                "status": "complete",
                "source": "selected_fulltext",
                "claim_count": 1,
                "claim_numbers": [1],
                "section_boundary": "eof",
            },
            "has_formula": False,
            "formula_count": 0,
        }
        target_result_path = target_dir / "result.json"
        write_json(target_result_path, target_result)
        state = {
            "contract_version": 5,
            "revision": 0,
            "target_patent": {
                "task_key": "target_patent",
                "selected_f_attempt": "attempt_001",
                "selected_result_file": str(target_result_path.relative_to(root)),
                "selected_fulltext_file": str(target_fulltext.relative_to(root)),
            },
            "search_source_priority": {
                "status": "resolved",
                "preferred": "patent",
                "fallback": "paper",
                "basis": "synthetic",
            },
            "search_gap_exists": False,
            "search_gap_source_files": [],
            "gap_source_routes": {},
            "search_loops": {"novelty_search": {"status": "completed", "termination_reason": "full_coverage_doc_found"}},
            "paper_search_loops": {"novelty_search": {"status": "completed", "termination_reason": "full_coverage_doc_found"}},
            "tasks": {},
            "running_tasks": [],
        }
        write_json(root / "workflow_state.json", state)
        task_info = VALIDATOR.TASK_INFO_BUILDER.build_task_info(root)
        VALIDATOR.TASK_INFO_BUILDER.write_task_info(root, task_info)
        task_info_hash = VALIDATOR.sha256_file(root / "task_info.json")
        claims_hash = VALIDATOR.sha256_json(task_info["claims"])
        claim_text = task_info["claims"][0]["text"]
        first, second = claim_text.split("；", 1)
        features = [
            {
                "id": "F1",
                "source_claim": 1,
                "source_claim_type": "independent",
                "source_claim_category": "method",
                "claim_quote": first,
                "feature_cn": first,
                "claim_anchor": {"start": 0, "end": len(first)},
                "feature_en": "first step",
                "feature_native_en": "first step",
                "synonyms_cn": ["第一步骤"],
                "key_terms_cn": ["第一步骤", "初始操作"],
                "synonyms_en": ["initial operation"],
                "translation_variants_en": ["first procedure", "first processing step"],
                "key_terms_en": ["first", "step*"],
                "is_essential": True,
            },
            {
                "id": "F2",
                "source_claim": 1,
                "source_claim_type": "independent",
                "source_claim_category": "method",
                "claim_quote": second,
                "feature_cn": second,
                "claim_anchor": {"start": len(first) + 1, "end": len(claim_text)},
                "feature_en": "second step",
                "feature_native_en": "second step",
                "synonyms_cn": ["第二步骤"],
                "key_terms_cn": ["第二步骤", "后续操作"],
                "synonyms_en": ["follow-up operation"],
                "translation_variants_en": ["second procedure", "second processing step"],
                "key_terms_en": ["second", "step*"],
                "is_essential": True,
            },
        ]
        feature_result = {
            "retrieval_contract_version": 3,
            "feature_scope": "claim_only",
            "task_id": "CN123A",
            "task_key": "feature",
            "attempt_id": "attempt_001",
            "publication_number": "CN123A",
            "task_info_file": "task_info.json",
            "task_info_sha256": task_info_hash,
            "claims_sha256": claims_hash,
            "atomic_features": features,
            "claim_feature_sets": [{
                "claim_number": 1,
                "own_feature_ids": ["F1", "F2"],
                "inherited_feature_ids": [],
                "necessary_feature_ids": ["F1", "F2"],
            }],
        }
        feature_dir = root / "attempts" / "feature" / "attempt_001"
        feature_path = feature_dir / "result.json"
        write_json(feature_path, feature_result)
        feature_hash = VALIDATOR.sha256_file(feature_path)
        state = json.loads((root / "workflow_state.json").read_text(encoding="utf-8"))
        state["tasks"]["feature"] = {
            "agent": "feature",
            "selected_attempt": "attempt_001",
            "attempts": [attempt_files(root, "feature", feature_result)],
        }
        compare_specs = compare_specs or [("D1", ["full", "full"])]
        compare_records = []
        for doc_id, statuses in compare_specs:
            fetch_dir = root / "attempts" / f"fetch_{doc_id}" / "attempt_001"
            fetch_dir.mkdir(parents=True)
            fulltext = fetch_dir / "fulltext.md"
            candidate_text = f"candidate {doc_id}\n{claim_text}\n"
            fulltext.write_text(candidate_text, encoding="utf-8")
            fetch_result = {
                "task_key": f"fetch_{doc_id}",
                "attempt_id": "attempt_001",
                "task_id": doc_id,
                "mode": "comparative_docs",
                "status": "success",
                "method": "existing_file",
                "file_path": str(fulltext.relative_to(root)),
                "char_count": len(candidate_text),
                "attempts": [{"source": "existing_file", "status": "success"}],
                "error_code": None,
                "error": None,
                "batch_id": f"fetch_{doc_id}",
                "doc_id": doc_id,
                "source_round_id": "round_001",
                "search_goal": "novelty_search",
                "d_result_file": None,
                "publication_date": "20200101",
                "filing_date": "20190101",
                "priority_dates": ["20190101"],
                "has_formula": False,
                "formula_count": 0,
            }
            fetch_result_path = fetch_dir / "result.json"
            write_json(fetch_result_path, fetch_result)
            state["tasks"][f"fetch_{doc_id}"] = {
                "agent": "fetch",
                "selected_attempt": "attempt_001",
                "attempts": [attempt_files(root, f"fetch_{doc_id}", fetch_result, artifact=fulltext)],
            }
            matrix = []
            for index, feature in enumerate(features):
                status = statuses[index]
                if status in {"full", "equivalent", "partial"}:
                    evidence_type = "direct_quote"
                    evidence_quote = feature["claim_quote"]
                    location = f"全文:{doc_id}:{index + 1}"
                    reason = "selected fulltext contains the quoted claim fragment"
                else:
                    evidence_type = "none"
                    evidence_quote = ""
                    location = ""
                    reason = "selected fulltext does not disclose this feature"
                matrix.append({
                    "feature_id": feature["id"],
                    "feature_text": feature["claim_quote"],
                    "match_status": status,
                    "disclosure_location": location,
                    "evidence_type": evidence_type,
                    "evidence_quote": evidence_quote,
                    "evidence_ref_feature_id": None,
                    "reason": reason,
                })
            matched = [row["feature_id"] for row in matrix if row["match_status"] == "full"]
            equivalent = [row["feature_id"] for row in matrix if row["match_status"] == "equivalent"]
            partial = [row["feature_id"] for row in matrix if row["match_status"] == "partial"]
            missing = [row["feature_id"] for row in matrix if row["match_status"] == "missing"]
            compare_result = {
                "task_id": "CN123A",
                "task_key": f"compare_{doc_id}",
                "attempt_id": "attempt_001",
                "task_info_file": "task_info.json",
                "task_info_sha256": task_info_hash,
                "claims_sha256": claims_hash,
                "feature_result_file": str(feature_path.relative_to(root)),
                "feature_result_sha256": feature_hash,
                "doc_id": doc_id,
                "a_result_file": f"attempts/compare_{doc_id}/attempt_001/result.json",
                "source_round_id": "round_001",
                "search_goal": "novelty_search",
                "d_result_file": None,
                "h_result_file": None,
                "doc_type": "patent",
                "external_doc_id": None,
                "selected_fulltext_file": str(fulltext.relative_to(root)),
                "selected_fulltext_sha256": VALIDATOR.sha256_file(fulltext),
                "feature_matrix": matrix,
                "matched_features": matched,
                "equivalent_features": equivalent,
                "partially_matched_features": partial,
                "unmatched_features": missing,
                "claim_results": [{
                    "claim_number": 1,
                    "necessary_feature_ids": [feature["id"] for feature in features],
                    "matched_feature_ids": matched,
                    "equivalent_feature_ids": equivalent,
                    "partially_matched_feature_ids": partial,
                    "unmatched_feature_ids": missing,
                }],
            }
            compare_dir = root / "attempts" / f"compare_{doc_id}" / "attempt_001"
            compare_path = compare_dir / "result.json"
            write_json(compare_path, compare_result)
            state["tasks"][f"compare_{doc_id}"] = {
                "agent": "compare",
                "source_fetch_task_key": f"fetch_{doc_id}",
                "selected_attempt": "attempt_001",
                "attempts": [attempt_files(root, f"compare_{doc_id}", compare_result)],
            }
            compare_records.append((doc_id, compare_result, compare_path))
        judge_dir = root / "attempts" / "judge" / "attempt_001"
        judge_path = judge_dir / "result.json"
        compare_files = [str(path.relative_to(root)) for _doc_id, _result, path in compare_records]
        compare_hashes = [VALIDATOR.sha256_file(path) for _doc_id, _result, path in compare_records]
        first_doc = compare_records[0][0]
        judge_result = {
            "task_id": "CN123A",
            "task_key": "judge",
            "attempt_id": "attempt_001",
            "task_info_file": "task_info.json",
            "task_info_sha256": task_info_hash,
            "claims_sha256": claims_hash,
            "feature_result_file": str(feature_path.relative_to(root)),
            "feature_result_sha256": feature_hash,
            "compare_result_files": compare_files,
            "compare_result_sha256s": compare_hashes,
            "claims_allowable": False,
            "rejection_type": "novelty",
            "closest_prior_art_id": first_doc,
            "secondary_prior_art_ids": [],
            "missing_features": [],
            "claim_results": [{
                "claim_number": 1,
                "claims_allowable": False,
                "rejection_type": "novelty",
                "missing_features": [],
                "compare_doc_ids": [first_doc],
            }],
        }
        write_json(judge_path, judge_result)
        state["tasks"]["judge"] = {
            "agent": "judge",
            "selected_attempt": "attempt_001",
            "attempts": [attempt_files(root, "judge", judge_result)],
        }
        write_json(root / "workflow_state.json", state)
        return root

    def result_path(self, root: Path, family: str) -> Path:
        return root / "attempts" / family / "attempt_001" / "result.json"

    def validate(self, root: Path):
        return VALIDATOR.validate_task_workspace(root)

    def test_report_preparation_and_publication_without_runtime_profile(self):
        root = self.make_workspace()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text())
        self.assertNotIn("validation_contract", state)
        judge_path = self.result_path(root, "judge")
        judge = json.loads(judge_path.read_text())
        evidence_paths = ["task_info.json", judge["feature_result_file"], *judge["compare_result_files"]]
        judge.update(
            publication_number="CN123A", legal_conclusion_ready=True,
            prior_art_cutoff_date=state["prior_art_cutoff_date"],
            conclusion_status="complete", novelty_conclusion="not_novel",
            inventive_step_conclusion="not_applicable",
            input_manifest=[{"path": path, "sha256": VALIDATOR.sha256_file(root / path)} for path in evidence_paths],
        )
        write_json(judge_path, judge)
        for task in state["tasks"].values():
            task["status"] = "completed"
            attempt = task["attempts"][0]
            attempt["result_sha256"] = VALIDATOR.sha256_file(root / attempt["output_file"])
        attempt_dir = "attempts/report/attempt_001"
        report_path = root / attempt_dir / "report.md"
        manifest_path = report_path.with_name("report.json")
        report_path.parent.mkdir(parents=True)
        attempt = {
            "attempt_id": "attempt_001", "attempt_dir": attempt_dir,
            "output_file": f"{attempt_dir}/report.md", "delivery_file": "report.md",
            "input_files": [*evidence_paths, str(judge_path.relative_to(root))],
            "artifact_files": [], "status": "running",
        }
        state["tasks"]["report"] = {
            "agent": "report", "status": "running", "selected_attempt": None,
            "attempts": [attempt],
        }
        state["running_tasks"] = [{**attempt, "task_key": "report", "agent": "report"}]
        write_json(state_path, state)
        command = [sys.executable, str(SCRIPT.with_name("prepare_report_manifest.py")),
                   "--workspace-root", str(root), "--attempt-id", "attempt_001"]
        discovered = subprocess.run([*command, "--follow-up-context"], capture_output=True, text=True)
        self.assertEqual(discovered.returncode, 0, discovered.stderr)
        context = json.loads(discovered.stdout)
        self.assertEqual(context["follow_up_search"]["reason"], "case_level_final_rejection")
        self.assertFalse(manifest_path.exists())
        write_json(manifest_path, {"follow_up_search": context["follow_up_search"]})
        prepared = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        report_path.write_text("# 新颖性\n## 创造性\n## 检索\n## 最终结论\n<!-- REPORT_END -->\n")
        attempt["status"] = "completed"
        state["tasks"]["report"]["status"] = "completed"
        state["running_tasks"] = []
        write_json(state_path, state)
        self.assertEqual(self.validate(root), [])

        manifest_bytes = manifest_path.read_bytes()
        invalid = json.loads(manifest_bytes)
        invalid.pop("follow_up_search")
        write_json(manifest_path, invalid)
        self.assertTrue(any("requires follow_up_search" in error for error in self.validate(root)))
        manifest_path.write_bytes(manifest_bytes)

        state["tasks"]["report"]["selected_attempt"] = "attempt_001"
        (root / "report.md").write_bytes(report_path.read_bytes())
        (root / "report.json").write_bytes(manifest_bytes)
        write_json(state_path, state)
        self.assertEqual(self.validate(root), [])
        (root / "report.md").write_text("changed delivery")
        self.assertTrue(any("differs from validated attempt-local draft" in error for error in self.validate(root)))

    def running_compare_draft(self):
        root = self.make_workspace()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        task = state["tasks"]["compare_D1"]
        attempt = task["attempts"][0]
        draft_path = self.result_path(root, "compare_D1").with_name("result.preflight.json")
        write_json(draft_path, json.loads(self.result_path(root, "compare_D1").read_text(encoding="utf-8")))
        self.result_path(root, "compare_D1").unlink()
        task.update(status="running", selected_attempt=None)
        attempt["status"] = "running"
        attempt["input_files"] = []
        state["tasks"].pop("judge", None)
        state["running_tasks"] = [{
            "task_key": "compare_D1",
            "agent": "compare",
            "attempt_id": "attempt_001",
            "attempt_dir": attempt["attempt_dir"],
            "output_file": attempt["output_file"],
            "input_files": attempt["input_files"],
            "status": "running",
        }]
        write_json(state_path, state)
        return root, draft_path

    def test_real_entrypoint_accepts_multi_feature_chain(self):
        self.assertEqual(self.validate(self.make_workspace()), [])

    def test_cli_entrypoint_checks_fresh_synthetic_workspace(self):
        root = self.make_workspace()
        command = [sys.executable, str(SCRIPT), "--task", str(root)]
        accepted = subprocess.run(command, capture_output=True, text=True, check=False)
        self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)

        task_info_path = root / "task_info.json"
        task_info = json.loads(task_info_path.read_text(encoding="utf-8"))
        task_info["claims"][0]["text"] += "说明书扩展限定"
        write_json(task_info_path, task_info)
        rejected = subprocess.run(command, capture_output=True, text=True, check=False)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("not mechanically identical", rejected.stdout)

    def test_compare_draft_preflight_catches_case_identity_before_publish(self):
        root, draft_path = self.running_compare_draft()
        self.assertEqual(VALIDATOR.validate_compare_attempt_draft(root, draft_path), [])
        write_json(self.result_path(root, "compare_D1"), json.loads(draft_path.read_text(encoding="utf-8")))
        direct_errors = VALIDATOR.validate_compare_attempt_draft(root, self.result_path(root, "compare_D1"))
        self.assertTrue(any("result.preflight.json, not output_file" in error for error in direct_errors), direct_errors)
        self.result_path(root, "compare_D1").unlink()
        accepted = subprocess.run(
            [sys.executable, str(SCRIPT), "--task", str(root), "--compare-attempt-draft", str(draft_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)

        draft = json.loads(draft_path.read_text(encoding="utf-8"))
        draft["task_id"] = draft["doc_id"]
        write_json(draft_path, draft)
        errors = VALIDATOR.validate_compare_attempt_draft(root, draft_path)
        self.assertTrue(any("Compare task_id must use canonical publication identity" in error for error in errors), errors)
        draft["task_id"] = "CN123A"
        draft["source_round_id"] = "round_999"
        write_json(draft_path, draft)
        errors = VALIDATOR.validate_compare_attempt_draft(root, draft_path)
        self.assertTrue(any("source_round_id must bind selected source" in error for error in errors), errors)

    def test_compare_draft_publish_is_locked_and_no_clobber(self):
        root, draft_path = self.running_compare_draft()
        command = [
            sys.executable, str(SCRIPT), "--task", str(root),
            "--publish-compare-attempt-draft", str(draft_path),
        ]
        published = subprocess.run(command, capture_output=True, text=True, check=False)
        self.assertEqual(published.returncode, 0, published.stdout + published.stderr)
        self.assertEqual(self.result_path(root, "compare_D1").read_bytes(), draft_path.read_bytes())
        collision = subprocess.run(command, capture_output=True, text=True, check=False)
        self.assertNotEqual(collision.returncode, 0)
        self.assertIn("output_file already exists", collision.stdout)

    def test_compare_draft_publish_rechecks_state_and_canonical_namespace(self):
        root, draft_path = self.running_compare_draft()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        task = state["tasks"]["compare_D1"]
        task.update(status="completed", selected_attempt="attempt_001")
        task["attempts"][0]["status"] = "completed"
        state["running_tasks"] = []
        write_json(state_path, state)
        errors = VALIDATOR.publish_compare_attempt_draft(root, draft_path)
        self.assertTrue(any("exact running attempt" in error for error in errors), errors)
        self.assertFalse(self.result_path(root, "compare_D1").exists())

        task.update(status="running", selected_attempt=None)
        attempt = task["attempts"][0]
        attempt.update({
            "status": "running",
            "attempt_dir": "attempts/reply_compare_oa_01_D1/attempt_001",
            "output_file": "attempts/reply_compare_oa_01_D1/attempt_001/result.json",
        })
        moved_draft = root / attempt["attempt_dir"] / "result.preflight.json"
        write_json(moved_draft, json.loads(draft_path.read_text(encoding="utf-8")))
        state["running_tasks"] = [{
            "task_key": "compare_D1", "agent": "compare", "attempt_id": "attempt_001",
            "attempt_dir": attempt["attempt_dir"], "output_file": attempt["output_file"],
            "status": "running",
        }]
        write_json(state_path, state)
        errors = VALIDATOR.validate_compare_attempt_draft(root, moved_draft)
        self.assertTrue(any("document namespace mismatch" in error for error in errors), errors)

    def test_real_entrypoint_rejects_description_expanded_claim(self):
        root = self.make_workspace()
        path = root / "task_info.json"
        task_info = json.loads(path.read_text(encoding="utf-8"))
        task_info["claims"][0]["text"] += "说明书扩展限定"
        write_json(path, task_info)
        self.assertTrue(any("not mechanically identical" in error for error in self.validate(root)))

    def test_real_entrypoint_rejects_tail_claim_omission(self):
        root = self.make_workspace()
        result_path = root / "attempts" / "fetch_target" / "attempt_001" / "result.json"
        fulltext_path = root / "attempts" / "fetch_target" / "attempt_001" / "fulltext.md"
        result = json.loads(result_path.read_text(encoding="utf-8"))
        text = fulltext_path.read_text(encoding="utf-8") + "2. 尾部限定。\n"
        fulltext_path.write_text(text, encoding="utf-8")
        result["char_count"] = len(text)
        result["claims_count"] = 2
        result["claims_section"]["claim_count"] = 2
        result["claims_section"]["claim_numbers"] = [1, 2]
        write_json(result_path, result)
        self.assertTrue(any("not mechanically identical" in error for error in self.validate(root)))

    def test_real_entrypoint_rejects_non_retrieval_derived_field(self):
        root = self.make_workspace()
        path = self.result_path(root, "feature")
        feature = json.loads(path.read_text(encoding="utf-8"))
        feature["atomic_features"][0]["technical_problem"] = "同义词替换填补缺失状态"
        write_json(path, feature)
        self.assertTrue(any("unsupported fields" in error for error in self.validate(root)))

    def test_real_entrypoint_binds_feature_task_info_hash_to_bytes(self):
        root = self.make_workspace()
        path = self.result_path(root, "feature")
        feature = json.loads(path.read_text(encoding="utf-8"))
        feature["task_info_sha256"] = "0" * 64
        write_json(path, feature)
        self.assertTrue(any("task_info_sha256 does not bind task_info.json bytes" in error for error in self.validate(root)))

    def test_real_entrypoint_binds_compare_task_info_hash_to_bytes(self):
        root = self.make_workspace()
        path = self.result_path(root, "compare_D1")
        compare = json.loads(path.read_text(encoding="utf-8"))
        compare["task_info_sha256"] = "0" * 64
        write_json(path, compare)
        self.assertTrue(any("Compare task_info_sha256 does not bind task_info.json bytes" in error for error in self.validate(root)))

    def test_selected_v2_feature_cannot_enter_cf_chain(self):
        root = self.make_workspace()
        path = self.result_path(root, "feature")
        feature = json.loads(path.read_text(encoding="utf-8"))
        feature["retrieval_contract_version"] = 2
        write_json(path, feature)
        self.assertTrue(any("selected Feature for Compare/Judge must be v3 claim_only" in error for error in self.validate(root)))

    def test_selected_root_compare_or_judge_requires_selected_feature(self):
        root = self.make_workspace()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["feature"]["selected_attempt"] = None
        write_json(state_path, state)
        self.assertTrue(any("requires exactly one selected v3 claim_only root Feature" in error for error in self.validate(root)))

    def test_no_prior_art_judge_without_compare_still_requires_feature(self):
        root = self.make_workspace()
        state_path = root / "workflow_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["compare_D1"]["selected_attempt"] = None
        write_json(state_path, state)
        path = self.result_path(root, "judge")
        judge = json.loads(path.read_text(encoding="utf-8"))
        judge.update({
            "compare_result_files": [],
            "compare_result_sha256s": [],
            "claims_allowable": True,
            "rejection_type": "no_prior_art",
            "closest_prior_art_id": None,
            "secondary_prior_art_ids": [],
            "missing_features": ["F1", "F2"],
            "claim_results": [{
                "claim_number": 1,
                "claims_allowable": True,
                "rejection_type": "no_prior_art",
                "missing_features": ["F1", "F2"],
                "compare_doc_ids": [],
            }],
        })
        write_json(path, judge)
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["tasks"]["feature"]["selected_attempt"] = None
        write_json(state_path, state)
        self.assertTrue(any("requires exactly one selected v3 claim_only root Feature" in error for error in self.validate(root)))

    def test_retrieval_expansion_cannot_enter_compare_feature_text(self):
        root = self.make_workspace()
        feature_path = self.result_path(root, "feature")
        feature = json.loads(feature_path.read_text(encoding="utf-8"))
        expansion = "同义词替换填补缺失状态"
        feature["atomic_features"][0]["synonyms_en"].append(expansion)
        write_json(feature_path, feature)
        compare_path = self.result_path(root, "compare_D1")
        compare = json.loads(compare_path.read_text(encoding="utf-8"))
        compare["feature_matrix"][0]["feature_text"] = expansion
        write_json(compare_path, compare)
        self.assertTrue(any("byte-for-byte" in error for error in self.validate(root)))

    def test_real_entrypoint_rejects_compare_missing_feature(self):
        root = self.make_workspace()
        path = self.result_path(root, "compare_D1")
        compare = json.loads(path.read_text(encoding="utf-8"))
        compare["feature_matrix"].pop()
        compare["matched_features"] = ["F1"]
        write_json(path, compare)
        self.assertTrue(any("exactly one row per selected F" in error for error in self.validate(root)))

    def test_compare_full_without_evidence_fails(self):
        root = self.make_workspace()
        path = self.result_path(root, "compare_D1")
        compare = json.loads(path.read_text(encoding="utf-8"))
        for field in ("evidence_type", "evidence_quote", "disclosure_location", "reason"):
            compare["feature_matrix"][0].pop(field, None)
        write_json(path, compare)
        self.assertTrue(any("full/equivalent requires direct_quote evidence" in error for error in self.validate(root)))

    def test_compare_direct_quote_must_be_in_selected_fulltext(self):
        root = self.make_workspace()
        path = self.result_path(root, "compare_D1")
        compare = json.loads(path.read_text(encoding="utf-8"))
        compare["feature_matrix"][0]["evidence_quote"] = "not in selected candidate"
        write_json(path, compare)
        self.assertTrue(any("not present in selected Fetch fulltext" in error for error in self.validate(root)))

    def test_compare_evidence_ref_cannot_self_reference(self):
        root = self.make_workspace()
        path = self.result_path(root, "compare_D1")
        compare = json.loads(path.read_text(encoding="utf-8"))
        compare["feature_matrix"][0]["evidence_ref_feature_id"] = "F1"
        write_json(path, compare)
        self.assertTrue(any("cannot self-reference evidence" in error for error in self.validate(root)))

    def test_compare_cannot_self_select_unregistered_fulltext(self):
        root = self.make_workspace()
        path = self.result_path(root, "compare_D1")
        compare = json.loads(path.read_text(encoding="utf-8"))
        target_fulltext = "attempts/fetch_target/attempt_001/fulltext.md"
        compare["selected_fulltext_file"] = target_fulltext
        compare["selected_fulltext_sha256"] = VALIDATOR.sha256_file(root / target_fulltext)
        write_json(path, compare)
        self.assertTrue(any("Compare fulltext pointer mismatch" in error for error in self.validate(root)))

    def test_real_entrypoint_binds_judge_compare_hash_to_file_bytes(self):
        root = self.make_workspace()
        path = self.result_path(root, "judge")
        judge = json.loads(path.read_text(encoding="utf-8"))
        compare = json.loads(self.result_path(root, "compare_D1").read_text(encoding="utf-8"))
        judge["compare_result_sha256s"] = [VALIDATOR.sha256_json(compare)]
        write_json(path, judge)
        self.assertTrue(any("Compare file bytes" in error for error in self.validate(root)))

    def test_real_entrypoint_rejects_invalid_judge_feature_reference(self):
        root = self.make_workspace()
        path = self.result_path(root, "judge")
        judge = json.loads(path.read_text(encoding="utf-8"))
        judge["claim_results"][0]["compare_doc_ids"] = ["NO_SUCH_F"]
        write_json(path, judge)
        self.assertTrue(any("invalid feature ID" in error for error in self.validate(root)))

    def test_real_entrypoint_rejects_claim_and_global_contradiction(self):
        root = self.make_workspace()
        path = self.result_path(root, "judge")
        judge = json.loads(path.read_text(encoding="utf-8"))
        judge["claim_results"][0]["claims_allowable"] = True
        judge["missing_features"] = ["F1"]
        write_json(path, judge)
        receipt = VALIDATOR.validate_task_workspace(root, diagnostics=True)
        self.assertTrue(any("conclusion is not derived" in issue["message"] for issue in receipt["warnings"]))
        self.assertTrue(any("global missing_features must derive" in issue["message"] for issue in receipt["hard"]))

    def test_provisional_judge_retains_coverage_checks(self):
        root = self.make_workspace()
        path = self.result_path(root, "judge")
        judge = json.loads(path.read_text(encoding="utf-8"))
        judge.update(legal_conclusion_ready=False, conclusion_status="insufficient_coverage",
                     claims_allowable=None, rejection_type="none")
        write_json(path, judge)
        self.assertEqual(self.validate(root), [])
        for field, value, message in (
            ("claims_allowable", True, "provisional global claims_allowable must be null"),
            ("rejection_type", "novelty", "provisional global rejection_type"),
            ("missing_features", ["F1"], "global missing_features must derive"),
        ):
            with self.subTest(field=field):
                invalid = dict(judge, **{field: value})
                write_json(path, invalid)
                self.assertTrue(any(message in error for error in self.validate(root)))

    def test_union_without_combination_evidence_cannot_be_inventive_step(self):
        root = self.make_workspace([("D1", ["full", "missing"]), ("D2", ["missing", "full"])])
        path = self.result_path(root, "judge")
        judge = json.loads(path.read_text(encoding="utf-8"))
        judge["compare_result_files"] = [
            "attempts/compare_D1/attempt_001/result.json",
            "attempts/compare_D2/attempt_001/result.json",
        ]
        judge["compare_result_sha256s"] = [
            VALIDATOR.sha256_file(root / path_value)
            for path_value in judge["compare_result_files"]
        ]
        judge["claims_allowable"] = False
        judge["rejection_type"] = "inventive_step"
        judge["closest_prior_art_id"] = "D1"
        judge["secondary_prior_art_ids"] = ["D2"]
        judge["claim_results"] = [{
            "claim_number": 1,
            "claims_allowable": False,
            "rejection_type": "inventive_step",
            "missing_features": [],
            "compare_doc_ids": ["D1", "D2"],
        }]
        write_json(path, judge)
        self.assertTrue(any("combination_analysis" in error for error in self.validate(root)))

    def test_common_knowledge_cannot_reuse_adopted_d1_as_documented_evidence(self):
        root = self.make_workspace([("D1", ["full", "missing"])])
        path = self.result_path(root, "judge")
        judge = json.loads(path.read_text(encoding="utf-8"))
        judge.update({
            "claims_allowable": False,
            "rejection_type": "inventive_step",
            "closest_prior_art_id": "D1",
            "secondary_prior_art_ids": ["COMMON_KNOWLEDGE"],
            "missing_features": [],
            "common_knowledge_evidence": [{
                "feature_id": "F2",
                "ck_type": "documented",
                "evidence": ["D1"],
                "reasoning": "D1 is incorrectly reused as the common-knowledge source",
            }],
            "claim_results": [{
                "claim_number": 1,
                "claims_allowable": False,
                "rejection_type": "inventive_step",
                "missing_features": [],
                "compare_doc_ids": ["D1"],
                "combination_analysis": {
                    "d1_doc_id": "D1",
                    "secondary_doc_ids": ["COMMON_KNOWLEDGE"],
                    "d1_missing_features": ["F2"],
                    "secondary_feature_coverage": [{"doc_id": "COMMON_KNOWLEDGE", "feature_ids": ["F2"]}],
                    "motivation_hint": {
                        "evidence": [{"source_id": "D1", "location": "伪造位置"}],
                        "conclusion": "组合启示",
                    },
                },
            }],
        })
        write_json(path, judge)
        self.assertTrue(any("cannot reuse a Compare adopted by this Judge" in error for error in self.validate(root)))

    def test_common_knowledge_documented_evidence_may_use_independent_selected_compare(self):
        root = self.make_workspace([("D1", ["full", "missing"]), ("D3", ["missing", "full"])])
        path = self.result_path(root, "judge")
        judge = json.loads(path.read_text(encoding="utf-8"))
        judge.update({
            "claims_allowable": False,
            "rejection_type": "inventive_step",
            "closest_prior_art_id": "D1",
            "secondary_prior_art_ids": ["COMMON_KNOWLEDGE"],
            "missing_features": [],
            "common_knowledge_evidence": [{
                "feature_id": "F2",
                "ck_type": "documented",
                "evidence": ["D3"],
                "reasoning": "D3 is a separately selected and validated source for the common-knowledge assertion",
            }],
            "claim_results": [{
                "claim_number": 1,
                "claims_allowable": False,
                "rejection_type": "inventive_step",
                "missing_features": [],
                "compare_doc_ids": ["D1"],
                "combination_analysis": {
                    "d1_doc_id": "D1",
                    "secondary_doc_ids": ["COMMON_KNOWLEDGE"],
                    "d1_missing_features": ["F2"],
                    "secondary_feature_coverage": [{"doc_id": "COMMON_KNOWLEDGE", "feature_ids": ["F2"]}],
                    "motivation_hint": {
                        "evidence": [{"source_id": "D1", "location": "D1:组合定位"}],
                        "conclusion": "组合启示有结构化证据",
                    },
                },
            }],
        })
        write_json(path, judge)
        self.assertEqual(self.validate(root), [])


if __name__ == "__main__":
    unittest.main()
